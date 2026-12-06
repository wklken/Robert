"""Shared queries operations for supervision_incidents."""

from robert_agent.foundation.contracts.execution import AttemptStatus, CONTROLLER_FAILURE_STATUS
from robert_agent.foundation.contracts.supervision import IncidentStatus
from robert_agent.foundation.contracts.work import TaskLifecycle, WorkstreamLifecycle

from robert_agent.persistence.expressions import sql_constant

from sqlalchemy import (
    select,
    column,
    bindparam,
    and_,
    not_,
    null,
    case,
    func,
    or_,
    tuple_,
    LABEL_STYLE_NONE,
)


from robert_agent.persistence.catalog import tables
from robert_agent.persistence import statements


def find_for_reserve(conn, task_id, lineage, rule):
    query1 = (
        select(tables["supervision_incidents"].c["incident_id"])
        .select_from(tables["supervision_incidents"])
        .where(
            and_(
                tables["supervision_incidents"].c["scope_type"] == sql_constant("task"),
                tables["supervision_incidents"].c["scope_id"] == bindparam("p0"),
                tables["supervision_incidents"].c["lineage_key"] == bindparam("p1"),
                tables["supervision_incidents"].c["rule_id"] == bindparam("p2"),
                not_(
                    tables["supervision_incidents"]
                    .c["status"]
                    .in_([sql_constant(IncidentStatus.RESOLVED.value), sql_constant(IncidentStatus.DISMISSED.value)])
                ),
            )
        )
        .correlate_except(tables["supervision_incidents"])
        .set_label_style(LABEL_STYLE_NONE)
    )
    return statements.read(conn, query1, {"p0": task_id, "p1": lineage, "p2": rule})


def find_for_execution_recovery(conn, task_id, lineage):
    query1 = (
        select(sql_constant(1))
        .select_from(tables["supervision_incidents"])
        .where(
            and_(
                tables["supervision_incidents"].c["scope_type"] == sql_constant("task"),
                tables["supervision_incidents"].c["scope_id"] == bindparam("p0"),
                tables["supervision_incidents"].c["rule_id"] == sql_constant("execution_failed"),
                tables["supervision_incidents"].c["lineage_key"] == bindparam("p1"),
                tables["supervision_incidents"].c["status"] != sql_constant(IncidentStatus.DISMISSED.value),
            )
        )
        .correlate_except(tables["supervision_incidents"])
        .set_label_style(LABEL_STYLE_NONE)
    )
    return statements.read(conn, query1, {"p0": task_id, "p1": lineage})


def find_for_targets(conn, cutoff, *, after=None, limit=32):
    table1 = tables["supervision_incidents"].alias("i")
    table2 = tables["supervision_checkpoints"].alias("c")
    query3 = (
        select(
            table1.c["incident_id"],
            table1.c["scope_type"],
            table1.c["scope_id"],
            table1.c["rule_id"],
            table1.c["lineage_key"],
        )
        .select_from(
            table1.join(
                table2,
                and_(
                    table2.c["scope_type"] == sql_constant("diagnosis"),
                    table2.c["scope_id"] == table1.c["incident_id"],
                    table2.c["rule_id"] == sql_constant("analysis"),
                ),
                isouter=True,
            )
        )
        .where(
            and_(
                table1.c["status"].in_(
                    [
                        sql_constant(IncidentStatus.OPEN.value),
                        sql_constant(IncidentStatus.NEEDS_ATTENTION.value),
                        sql_constant(IncidentStatus.DIAGNOSING.value),
                    ]
                ),
                (
                    func.coalesce(
                        func.json_extract(
                            table2.c["metadata_json"],
                            sql_constant("$.evidence_retry_at"),
                        ),
                        sql_constant(""),
                    )
                    <= bindparam("p0")
                ),
            )
        )
        .order_by(
            func.coalesce(table2.c["updated_at"], sql_constant("")).asc(),
            table1.c["first_observed_at"].asc(),
            table1.c["incident_id"].asc(),
        )
        .limit(limit)
        .correlate_except(table1, table2)
        .set_label_style(LABEL_STYLE_NONE)
    )
    if after is not None:
        link = tables["supervision_checkpoints"].alias("repair_link")
        query3 = (
            query3.where(
                table1.c.reason_code == CONTROLLER_FAILURE_STATUS,
                table1.c.rule_id == "execution_failed",
                table1.c.incident_id > after,
                ~select(1)
                .where(
                    link.c.scope_type == "repair",
                    link.c.scope_id == table1.c.incident_id,
                    link.c.rule_id.in_(("engineering", "related")),
                )
                .exists(),
            )
            .order_by(None)
            .order_by(table1.c.incident_id)
        )
    return statements.read(conn, query3, {"p0": cutoff})


def find_for_read_subject(conn, id):
    query1 = (
        select(
            tables["supervision_incidents"].c["scope_type"],
            tables["supervision_incidents"].c["scope_id"],
            tables["supervision_incidents"].c["rule_id"],
            tables["supervision_incidents"].c["lineage_key"],
            tables["supervision_incidents"].c["status"],
            tables["supervision_incidents"].c["reason_code"],
            case(
                (
                    (func.length(tables["supervision_incidents"].c["evidence_json"]) <= sql_constant(12000)),
                    tables["supervision_incidents"].c["evidence_json"],
                )
            ).label("evidence_json"),
            case(
                (
                    (func.length(tables["supervision_incidents"].c["expected_progress_json"]) <= sql_constant(3000)),
                    tables["supervision_incidents"].c["expected_progress_json"],
                )
            ).label("expected_json"),
        )
        .select_from(tables["supervision_incidents"])
        .where((tables["supervision_incidents"].c["incident_id"] == bindparam("p0")))
        .correlate_except(tables["supervision_incidents"])
        .set_label_style(LABEL_STYLE_NONE)
    )
    return statements.read(conn, query1, {"p0": id})


def find_record_by_incident_id(conn, incident_id):
    query1 = (
        select(tables["supervision_incidents"])
        .select_from(tables["supervision_incidents"])
        .where((tables["supervision_incidents"].c["incident_id"] == bindparam("p0")))
        .correlate_except(tables["supervision_incidents"])
        .set_label_style(LABEL_STYLE_NONE)
    )
    return statements.read(conn, query1, {"p0": incident_id})


def _repair_recommendation(analysis):
    return and_(
        func.json_extract(analysis.c.metadata_json, "$.status") == "succeeded",
        func.json_extract(analysis.c.metadata_json, "$.diagnosis.diagnosis_class") == "product_defect",
        func.json_extract(analysis.c.metadata_json, "$.diagnosis.recommended_action") == "repair_task",
    )


def find_for_poll(conn):
    table1 = tables["supervision_incidents"].alias("i")
    table2 = tables["supervision_checkpoints"].alias("d")
    table3 = tables["supervision_checkpoints"].alias("r")
    query4 = (
        select(table1.c["incident_id"])
        .select_from(
            table1.join(
                table2,
                and_(
                    table2.c["scope_type"] == sql_constant("diagnosis"),
                    table2.c["scope_id"] == table1.c["incident_id"],
                    table2.c["rule_id"] == sql_constant("analysis"),
                ),
                isouter=False,
            ).join(
                table3,
                and_(
                    table3.c["scope_type"] == sql_constant("repair"),
                    table3.c["scope_id"] == table1.c["incident_id"],
                    table3.c["rule_id"] == sql_constant("engineering"),
                ),
                isouter=True,
            )
        )
        .where(
            and_(
                table1.c["status"].in_(
                    [
                        sql_constant(IncidentStatus.OPEN.value),
                        sql_constant(IncidentStatus.NEEDS_ATTENTION.value),
                        sql_constant(IncidentStatus.DIAGNOSING.value),
                    ]
                ),
                table3.c["scope_id"].is_(null()),
                _repair_recommendation(table2),
            )
        )
        .order_by(table2.c["updated_at"].asc(), table1.c["incident_id"].asc())
        .limit(sql_constant(16))
        .correlate_except(table1, table2, table3)
        .set_label_style(LABEL_STYLE_NONE)
    )
    return statements.read(conn, query4, {})


def current_controller_failure(conn, task_id, attempt_id):
    """Find the latest terminal failure on a workstream that still needs the task."""
    task, attempt, stream, repo, source, item, result = (
        tables[name]
        for name in ("tasks", "attempts", "workstreams", "repos", "github_sources", "work_items", "worker_results")
    )
    newer_task = task.alias("newer_task")
    latest_attempt = attempt.alias("latest_attempt")
    crash = func.json_extract(attempt.c.failure_json, "$.controller_failure")
    stmt = (
        select(
            task.c.task_id,
            task.c.route_id,
            stream.c.workstream_id,
            repo.c.full_name.label("repository"),
            attempt.c.attempt_id,
            attempt.c.finished_at,
            crash.label("controller_failure"),
        )
        .select_from(
            task.join(stream, stream.c.workstream_id == task.c.workstream_id)
            .join(repo, repo.c.repo_id == stream.c.repo_id)
            .join(attempt, attempt.c.task_id == task.c.task_id)
            .outerjoin(source, source.c.source_id == stream.c.primary_source_id)
        )
        .where(
            task.c.task_id == task_id,
            task.c.lifecycle == TaskLifecycle.FAILED,
            stream.c.lifecycle == WorkstreamLifecycle.FAILED,
            stream.c.active_task_id.is_(None),
            repo.c.enabled == 1,
            func.coalesce(func.lower(source.c.state), "") != "closed",
            ~select(1).where(item.c.workstream_id == stream.c.workstream_id, item.c.canceled_at.is_not(None)).exists(),
            ~select(1)
            .where(
                newer_task.c.workstream_id == stream.c.workstream_id,
                tuple_(newer_task.c.created_at, newer_task.c.task_id) > tuple_(task.c.created_at, task.c.task_id),
            )
            .exists(),
            attempt.c.attempt_id == attempt_id,
            attempt.c.status == AttemptStatus.FAILED,
            attempt.c.finished_at.is_not(None),
            func.json_extract(attempt.c.failure_json, "$.status") == CONTROLLER_FAILURE_STATUS,
            func.json_type(attempt.c.failure_json, "$.controller_failure") == "object",
            func.json_extract(attempt.c.metadata_json, "$.controller_failure") == crash,
            ~select(1)
            .where(latest_attempt.c.task_id == task.c.task_id, latest_attempt.c.attempt_no > attempt.c.attempt_no)
            .exists(),
            ~select(1).where(result.c.attempt_id == attempt.c.attempt_id).exists(),
        )
    )
    return statements.read(conn, stmt)


def find_self_repair_proposals(conn, repository, after, limit):
    """Page new engineering proposals and same-site relationships in one inbox."""
    incident, checkpoint = (tables[name] for name in ("supervision_incidents", "supervision_checkpoints"))
    link = checkpoint.alias("engineering_link")
    analysis = checkpoint.alias("diagnosis_analysis")
    stmt = (
        select(incident.c.incident_id)
        .where(
            incident.c.scope_type == "task",
            incident.c.rule_id == "execution_failed",
            incident.c.reason_code == CONTROLLER_FAILURE_STATUS,
            incident.c.incident_id > after,
            incident.c.status.in_((IncidentStatus.OPEN, IncidentStatus.DIAGNOSING, IncidentStatus.NEEDS_ATTENTION)),
            or_(
                select(1)
                .where(
                    link.c.scope_type == "repair",
                    link.c.rule_id == "engineering",
                    func.json_extract(link.c.metadata_json, "$.repository") == repository,
                    func.json_extract(link.c.metadata_json, "$.controller_failure")
                    == func.json_extract(incident.c.evidence_json, "$.controller_failure"),
                )
                .exists(),
                select(1)
                .where(
                    analysis.c.scope_type == "diagnosis",
                    analysis.c.scope_id == incident.c.incident_id,
                    analysis.c.rule_id == "analysis",
                    _repair_recommendation(analysis),
                )
                .exists(),
            ),
            ~select(1)
            .where(
                checkpoint.c.scope_type == "repair",
                checkpoint.c.scope_id == incident.c.incident_id,
                checkpoint.c.rule_id.in_(("engineering", "related")),
            )
            .exists(),
        )
        .order_by(incident.c.incident_id)
        .limit(limit)
    )
    return statements.read(conn, stmt)


def find_for_confirmed(conn, value_1, value_2, value_3, value_4):
    query1 = (
        select(tables["supervision_incidents"].c["incident_id"])
        .select_from(tables["supervision_incidents"])
        .where(
            and_(
                tables["supervision_incidents"].c["scope_type"] == bindparam("p0"),
                tables["supervision_incidents"].c["scope_id"] == bindparam("p1"),
                tables["supervision_incidents"].c["rule_id"] == bindparam("p2"),
                tables["supervision_incidents"].c["lineage_key"] == bindparam("p3"),
            )
        )
        .order_by(
            tables["supervision_incidents"].c["first_observed_at"].desc(),
            column("rowid").desc(),
        )
        .limit(sql_constant(1))
        .correlate_except(tables["supervision_incidents"])
        .set_label_style(LABEL_STYLE_NONE)
    )
    return statements.read(conn, query1, {"p0": value_1, "p1": value_2, "p2": value_3, "p3": value_4})


def find_for_apply_observations(conn, value_1, value_2, value_3, value_4):
    query1 = (
        select(
            tables["supervision_incidents"].c["incident_id"],
            tables["supervision_incidents"].c["status"],
            tables["supervision_incidents"].c["expected_progress_json"],
            tables["supervision_incidents"].c["first_observed_at"],
        )
        .select_from(tables["supervision_incidents"])
        .where(
            and_(
                tables["supervision_incidents"].c["scope_type"] == bindparam("p0"),
                tables["supervision_incidents"].c["scope_id"] == bindparam("p1"),
                tables["supervision_incidents"].c["rule_id"] == bindparam("p2"),
                tables["supervision_incidents"].c["lineage_key"] == bindparam("p3"),
                not_(
                    tables["supervision_incidents"]
                    .c["status"]
                    .in_([sql_constant(IncidentStatus.RESOLVED.value), sql_constant(IncidentStatus.DISMISSED.value)])
                ),
            )
        )
        .correlate_except(tables["supervision_incidents"])
        .set_label_style(LABEL_STYLE_NONE)
    )
    return statements.read(conn, query1, {"p0": value_1, "p1": value_2, "p2": value_3, "p3": value_4})


def list_incidents(conn, status=None, limit=100):
    query1 = (
        select(tables["supervision_incidents"])
        .select_from(tables["supervision_incidents"])
        .order_by(
            tables["supervision_incidents"].c["last_observed_at"].desc(),
            tables["supervision_incidents"].c["incident_id"].desc(),
        )
        .limit(bindparam("p0"))
        .correlate_except(tables["supervision_incidents"])
        .set_label_style(LABEL_STYLE_NONE)
    )
    if status == "active":
        query1 = query1.where(
            tables["supervision_incidents"].c.status.not_in(
                (sql_constant(IncidentStatus.RESOLVED.value), sql_constant(IncidentStatus.DISMISSED.value))
            )
        )
    elif status is not None:
        query1 = query1.where(tables["supervision_incidents"].c.status == status)
    return statements.read(conn, query1, {"p0": limit})
