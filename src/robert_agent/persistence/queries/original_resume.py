"""Materialized source and repair records used by original-work recovery."""

from sqlalchemy import case, func, or_, select

from robert_agent.persistence import statements
from robert_agent.persistence.catalog import tables


def due_incident(conn, canonical_id, *, now=None, queued_only=False):
    link = tables["supervision_checkpoints"].alias("link")
    progress = tables["supervision_checkpoints"].alias("progress")
    stmt = (
        select(link.c.scope_id)
        .select_from(
            link.outerjoin(
                progress,
                (progress.c.scope_type == "repair")
                & (progress.c.rule_id == "original_progress")
                & (progress.c.scope_id == link.c.scope_id),
            )
        )
        .where(
            link.c.scope_type == "repair",
            or_(
                (link.c.scope_id == canonical_id) & (link.c.rule_id == "engineering"),
                (link.c.rule_id == "related")
                & (func.json_extract(link.c.metadata_json, "$.repair_incident_id") == canonical_id),
            ),
            or_(
                progress.c.scope_id.is_(None),
                func.json_extract(progress.c.metadata_json, "$.status").not_in(("verified", "stopped", "failed")),
            ),
        )
        .order_by(
            func.json_extract(progress.c.metadata_json, "$.next_check_at"),
            case((link.c.scope_id == canonical_id, 0), else_=1),
            link.c.scope_id,
        )
        .limit(1)
    )
    if now is not None:
        due = func.json_extract(progress.c.metadata_json, "$.next_check_at")
        stmt = stmt.where(or_(due.is_(None), func.julianday(due) <= func.julianday(now)))
    if queued_only:
        stmt = stmt.where(func.json_extract(progress.c.metadata_json, "$.status") == "queued")
    return statements.read(conn, stmt)


def task_source(conn, task_id):
    task, stream, repo, source, item = (
        tables[name] for name in ("tasks", "workstreams", "repos", "github_sources", "work_items")
    )
    items = select(1).where(item.c.workstream_id == stream.c.workstream_id)
    stmt = (
        select(
            task.c.task_id,
            task.c.task_kind,
            task.c.route_id,
            task.c.lifecycle,
            task.c.metadata_json,
            stream.c.workstream_id,
            stream.c.active_task_id,
            stream.c.repo_id,
            stream.c.lifecycle.label("workstream_lifecycle"),
            source.c.state.label("source_state"),
            source.c.number,
            source.c.source_type,
            source.c.provider,
            source.c.source_updated_at,
            source.c.source_key,
            source.c.metadata_json.label("source_metadata_json"),
            repo.c.full_name.label("repository"),
            repo.c.enabled.label("repo_enabled"),
            items.where(item.c.canceled_at.is_not(None)).exists().label("item_canceled"),
            items.where(item.c.completed_at.is_not(None)).exists().label("item_completed"),
        )
        .select_from(
            task.join(stream, task.c.workstream_id == stream.c.workstream_id)
            .join(repo, stream.c.repo_id == repo.c.repo_id)
            .outerjoin(source, stream.c.primary_source_id == source.c.source_id)
        )
        .where(task.c.task_id == task_id)
    )
    return statements.read(conn, stmt)


def previous_wakeup(conn, task_id):
    wakeup = tables["wakeups"]
    return statements.read(
        conn,
        select(wakeup.c.wakeup_id, wakeup.c.status, wakeup.c.metadata_json)
        .where(
            wakeup.c.task_id == task_id,
            func.json_extract(wakeup.c.metadata_json, "$.kind") == "github_retrigger",
        )
        .order_by(wakeup.c.created_at.desc(), wakeup.c.wakeup_id.desc())
        .limit(1),
    )


def wakeup_state(conn, wakeup_id):
    wakeup = tables["wakeups"]
    return statements.read(conn, select(wakeup.c.status, wakeup.c.metadata_json).where(wakeup.c.wakeup_id == wakeup_id))


def child(conn, parent_task_id, wakeup_id, lineage):
    task = tables["tasks"]
    return statements.read(
        conn,
        select(task.c.task_id, task.c.lifecycle)
        .where(
            task.c.parent_task_id == parent_task_id,
            func.json_extract(task.c.metadata_json, "$.supervision_lineage_key") == lineage,
            func.json_extract(task.c.metadata_json, "$.supervision_repair_resume.wakeup_id") == wakeup_id,
        )
        .limit(2),
    )
