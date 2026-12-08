"""File a reflection without admitting execution, and reconcile unknown effects."""

from contextlib import closing
import json
import subprocess

from robert_agent.adapters.github import issues
from robert_agent.adapters.tapd import client as tapd_client
from robert_agent.delivery.lock import task_publication_lock
from robert_agent.foundation import commands, tapd_identity, values
from robert_agent.persistence import database, transactions
from robert_agent.persistence.queries import proposals as queries
from robert_agent.persistence.stores import proposals as stores
from robert_agent.work import proactive_proposals as policy


def receipt(conn, proposal_id):
    row = queries.scan_result(conn, "reflection-ticket:" + proposal_id)
    return values.json_object(row["result_json"]) if row else {}


def _write(conn, proposal_id, now, record):
    stores.record_scan(conn, "reflection-ticket:" + proposal_id, now, json.dumps(record, ensure_ascii=False))


def remote_receipt(config, intent, *, create):
    repository, marker = intent["repository"], intent["marker"]
    title, body = intent["title"], intent["body"]
    if intent["destination"] == "github":
        body += f"\n\n<!-- robert-dispatch request_id={marker} -->"
        if create:
            matches = [issues.create(repository, title=title, body=body)]
        else:
            matches = issues.find_created(repository, marker, intent["actor"], intent["created_at"])
        confirmed = [
            item
            for item in matches
            if item.get("body") == body
            and item.get("title") == title
            and item["user"]["login"].casefold() == intent["actor"].casefold()
        ]
        if len(confirmed) == 1:
            item = confirmed[0]
            return {"identity": f"github:{repository.casefold()}:{item['id']}", "url": item["html_url"]}
        return None
    host, workspace = intent["project"].split("/", 1)
    client = tapd_client.client_for(config["tapd"], config["data_dir"])
    title = f"[{marker}] {title}"
    body += f"\n\nRobert reference {marker}"
    if create:
        matches = [client.get_item(workspace, "bug", client.create_reflection_bug(workspace, title, body))]
    else:
        matches = client.find_reflection_bugs(workspace, marker)
    confirmed = [item for item in matches if item.title == title and marker in item.description]
    if len(confirmed) != 1:
        return None
    item = confirmed[0]
    return {
        "identity": f"tapd:{host}/{workspace}/bug/{item.external_id}",
        "url": tapd_identity.ticket_url(host, workspace, "bug", item.external_id),
    }


def _request(source, report, repo, settings, proposal_id, now):
    provider = policy.destination(source, settings)
    if not provider:
        return None
    if provider == "github":
        copy = source["public_copy"]
        title = copy["title"]
        body = copy["body"]
        if source.get("public_pr"):
            body += f"\n\nRelated change: https://github.com/{repo['full_name']}/pull/{source['public_pr']}"
    else:
        title = "Robert 发现待复核的安全问题"
        body = "\n\n".join(report[key] for key in ("summary", "scope", "verification"))
        locations = [f"{item['path']}:{item['line']}" for item in report["evidence"] if item.get("path")]
        body += f"\n\n{repo['full_name']} @ {source['commit']}\n" + "\n".join(locations)
    return {
        "marker": "reflection-" + proposal_id,
        "created_at": now,
        "actor": repo["github_account"],
        "repository": repo["full_name"],
        "destination": provider,
        "project": settings.get("security_tapd_project"),
        "title": title,
        "body": body,
        "status": "creating",
    }


def advance(config, repo, settings, proposal_id, *, head, now, allow_create):
    errors = (OSError, ValueError, subprocess.SubprocessError, tapd_client.TapdError)
    with task_publication_lock(config["db_path"], "reflection-ticket:" + proposal_id) as acquired:
        if not acquired:
            return None
        with closing(database.connect(config["db_path"])) as conn:
            existing = receipt(conn, proposal_id)
            rows = queries.current(conn, proposal_id=proposal_id)
        if not rows or existing.get("status") == "confirmed":
            return None
        row = rows[0]
        source = values.json_object(row["source_json"])
        if source.get("provider") != policy.PROVIDER or source.get("repository") != repo["full_name"]:
            return None
        if existing:
            if existing.get("destination") == "tapd" and existing.get("project") != settings.get(
                "security_tapd_project"
            ):
                return None
            if existing.get("destination") == "github" and not settings.get("auto_github"):
                return None
            intent, create = existing, False
        else:
            if not allow_create or row["status"] != "pending" or source.get("commit") != head:
                return None
            intent = _request(source, values.json_object(row["report_json"]), repo, settings, proposal_id, now)
            if not intent:
                return None
            if intent["destination"] == "github":
                try:
                    issues.check_identity(intent["actor"])
                except commands.ControlDeadlineExceeded:
                    raise
                except errors:
                    return "preflight_failed"
            with closing(database.connect(config["db_path"])) as conn, conn:
                transactions.begin_immediate(conn)
                latest = queries.current(conn, proposal_id=proposal_id)
                if not latest or latest[0]["version"] != row["version"]:
                    return None
                _write(conn, proposal_id, now, intent)
            create = True
        try:
            confirmed = remote_receipt(config, intent, create=create)
        except commands.ControlDeadlineExceeded:
            raise
        except errors:
            confirmed = None
        state = "confirmed" if confirmed else "uncertain"
        with closing(database.connect(config["db_path"])) as conn, conn:
            if confirmed:
                _write(conn, proposal_id, now, {"status": state, "destination": intent["destination"], **confirmed})
                stores.record_scan(conn, "reflection-bound:" + confirmed["identity"], now, "{}")
            else:
                _write(conn, proposal_id, now, {**intent, "status": state})
        return state if create else ("reconciled" if confirmed else "reconciling")
