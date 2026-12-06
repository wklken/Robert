"""Proposal previews, findings, and operator decisions."""

from contextlib import closing
from pathlib import Path

from robert_agent.foundation.values import json_object
from robert_agent.persistence import database, transactions
from robert_agent.persistence.queries import proposal_feedback, proposals, sqlite_master


CATEGORIES = ("today", "pending", "blocked", "investigating", "held", "approved", "admitted", "discarded")
VISIBLE_STATES = frozenset(CATEGORIES)
LIST_LIMIT = 100
PREVIEW_LIMIT = 5


def _view(row):
    source = json_object(row["source_json"])
    reflective = source.get("provider") == "reflection"
    report = json_object(row["report_json"])
    restricted = reflective and source.get("risk") != "ordinary"
    if restricted:
        report = {
            "summary": "这条发现需要在内部安全队列复核。",
            "feasibility": "ready",
            "recommendation": report.get("recommendation", "medium"),
        }
    return {
        **{
            key: row[key]
            for key in (
                "proposal_id",
                "repo_id",
                "version",
                "revision",
                "status",
                "created_at",
                "updated_at",
                "work_item_id",
                "task_id",
                "workstream_id",
                "blocked_reason",
                "defer_until",
                "investigation_task_id",
            )
        },
        "title": "受限的仓库反思提案" if restricted else source.get("title", ""),
        "source_url": source.get("url", ""),
        "provider": source.get("provider", ""),
        "repository": source.get("repository", ""),
        "repository_candidates": [] if source.get("routing_conflict") else source.get("repository_candidates", []),
        "report": report,
        **({"reflection": source.get("source_type"), "restricted": restricted} if reflective else {}),
    }


def overview(db_path, *, repo_ids=None):
    categories = [{"status": status, "count": 0, "proposals": []} for status in CATEGORIES]
    path = Path(db_path)
    if not path.is_file():
        return categories
    with closing(database.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        transactions.begin(conn)
        if not sqlite_master.table_exists(conn, "proposals"):
            return categories
        counts = {row["status"]: row for row in proposals.current_counts(conn, repo_ids=repo_ids)}
        for category in categories:
            ranked = category["status"] == "today"
            status = "pending" if ranked else category["status"]
            count = counts.get(status, {}).get("recommended_count" if ranked else "count", 0)
            if count:
                rows = proposals.current(conn, status=status, repo_ids=repo_ids, limit=PREVIEW_LIMIT, ranked=ranked)
                category.update(count=count, proposals=[_view(row) for row in rows])
    return categories


def read(db_path, *, status=None, proposal_id=None, repo_ids=None, offset=0, limit=LIST_LIMIT):
    path = Path(db_path)
    if not path.is_file():
        return []
    with closing(database.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not sqlite_master.table_exists(conn, "proposals"):
            return []
        rows = proposals.current(
            conn,
            proposal_id=proposal_id,
            status="pending" if status == "today" else status,
            repo_ids=repo_ids,
            offset=offset,
            limit=limit,
            ranked=status == "today",
        )
        views = [_view(row) for row in rows]
        if proposal_id is not None and views:
            if views[0].get("reflection"):
                row = proposals.scan_result(conn, "reflection-ticket:" + proposal_id)
                receipt = json_object(row["result_json"]) if row else {}
                views[0]["ticket"] = {key: receipt[key] for key in ("status", "url") if key in receipt}
            views[0]["decisions"] = [
                {key: decision[key] for key in ("revision", "action", "actor", "reason", "created_at")}
                for decision in proposals.decision_history(conn, proposal_id)
            ]
            views[0]["feedback"] = [
                {
                    "event": receipt["notification_type"],
                    "status": receipt["status"],
                    "comment_id": (json_object(receipt["metadata_json"]).get("delivery") or {}).get("comment_id"),
                }
                for receipt in proposal_feedback.status(conn, proposal_id)
            ]
            task_id = rows[0]["task_id"] or rows[0]["investigation_task_id"]
            if task_id:
                progress = proposals.work_progress(conn, task_id)
                if progress:
                    pr = proposal_feedback.pull_request(conn, task_id)
                    lifecycle = progress["lifecycle"]
                    state = (
                        {
                            "open": "in_review",
                            "merged": "pr_merged",
                            "closed": "pr_closed",
                        }.get(pr["state"], lifecycle)
                        if pr and lifecycle == "completed"
                        else lifecycle
                    )
                    views[0]["work"] = {
                        "state": state,
                        "terminal": state in ("completed", "failed", "canceled", "pr_merged", "pr_closed"),
                        "pr": pr,
                    }
    return views
