"""Run read-only repository reviews and record their findings in Proposer."""

from contextlib import closing
from datetime import timedelta
import json
import subprocess
from urllib.parse import quote

from robert_agent.adapters.git import proposal_evidence as git
from robert_agent.adapters.github import reflection as github
from robert_agent.adapters.services import reflection_feed, supervision_model as gateway
from robert_agent.context import proposal_prompts
from robert_agent.foundation import commands, values
from robert_agent.foundation.timestamps import utc_timestamp
from robert_agent.persistence import database, transactions
from robert_agent.persistence.queries import proposals as queries
from robert_agent.persistence.stores import model_usage, proposals as stores
from robert_agent.security.text import safe_text
from robert_agent.work import proactive_proposals as policy, proposals
from robert_agent.work.application import proactive_publication


_ERRORS = (ValueError, OSError, subprocess.SubprocessError)
_MAX_PUBLICATIONS = 2


def slot(repository, job):
    return f"reflection-run:{repository.casefold()}:{job}"


def _fact(conn, key):
    row = queries.scan_result(conn, key)
    return values.json_object(row["result_json"]) if row else {}


def due(conn, repository, job, schedule, local):
    if local.strftime("%H:%M") < schedule["time"]:
        return False
    prior = _fact(conn, slot(repository, job))
    now = local.isoformat()
    completed_at = prior.get("completed_at")
    if (
        completed_at
        and (local.date() - utc_timestamp(completed_at).astimezone(local.tzinfo).date()).days
        < schedule["interval_days"]
    ):
        return False
    attempted_at = prior.get("attempted_at")
    return not attempted_at or utc_timestamp(now) >= utc_timestamp(attempted_at) + timedelta(minutes=15)


def _record_run(config, key, now, data):
    with closing(database.connect(config["db_path"])) as conn, conn:
        stores.record_scan(conn, key, now, proposals.encoded(data))


def _existing(conn, repo):
    known = queries.reflection_targets(conn, values.repository_id(repo["full_name"]))
    return {
        row["proposal_id"]: {
            "id": row["proposal_id"],
            "title": source.get("title", ""),
            "summary": safe_text(source.get("description", ""), 260),
            "url": source.get("url", ""),
        }
        for row in known
        if (source := values.json_object(row["source_json"]))
    }


def _external(settings, previous):
    entries, failed = {}, 0
    for read, sources in (
        (github.releases, settings.get("release_repositories", ())),
        (reflection_feed.read, settings.get("news_feeds", ())),
    ):
        for source in sources:
            try:
                for item in read(source):
                    fingerprint = proposals.digest([item["url"], item["text"]])
                    entries[fingerprint] = item
            except commands.ControlDeadlineExceeded:
                raise
            except _ERRORS:
                failed += 1
    return {key: item for key, item in entries.items() if key not in previous}, failed


def _evidence_link(repo, commit, item):
    if "path" in item:
        return f"https://github.com/{repo['full_name']}/blob/{commit}/{quote(item['path'])}#L{item['line']}"
    return item["url"]


def _evaluate(config, repo, endpoint, head, scope, code, tickets, metadata, *, record_usage):
    bounded = {"items": [], "context": metadata, "tickets": list(tickets.values())}
    for item in code:
        bounded["items"].append(item)
        if len(json.dumps(bounded, ensure_ascii=False).encode()) > 56_000:
            bounded["items"].pop()
    evidence = {item["id"]: item for item in bounded["items"]}
    if not evidence:
        return []
    setting = config["proposer"]
    prompt = proposal_prompts.reflection(repo["full_name"], scope)
    usage, call_id = {}, values.new_id("proposer-reflection")
    try:
        output = gateway.request_json(
            instructions=prompt.text,
            evidence=bounded,
            endpoint=endpoint,
            model=setting["model"],
            timeout=60,
            session_id=call_id,
            on_usage=usage.update,
        )
    finally:
        if record_usage:
            with closing(database.connect(config["db_path"])) as conn, conn:
                model_usage.record(
                    conn, "proposer", call_id, values.repository_id(repo["full_name"]), values.utc_now(), usage
                )
    findings = policy.validate_findings(output, evidence, tickets)
    for finding in findings:
        for item in finding["evidence"]:
            item["url"] = _evidence_link(repo, head, item)
            item["reason"] = "Robert repository reflection"
        if any(evidence[item["id"]].get("unchanged_since_change") for item in finding["evidence"]):
            finding["public_pr"] = metadata.get("pull_request")
    return findings


def _disclosure(repo, finding, endpoint, model):
    try:
        prompt = proposal_prompts.disclosure(repo["full_name"])
        return policy.public_copy(
            gateway.request_json(
                instructions=prompt.text,
                evidence={key: finding[key] for key in ("title", "summary", "scope", "verification", "risk")},
                endpoint=endpoint,
                model=model,
                timeout=30,
                session_id=values.new_id("reflection-disclosure"),
            )
        )
    except commands.ControlDeadlineExceeded:
        raise
    except _ERRORS:
        return None


def _priority(conn, finding, repo, now):
    target = finding["ticket"]
    matches = queries.current(conn, proposal_id=target, repo_ids=[values.repository_id(repo["full_name"])])
    if not matches or matches[0]["status"] not in {"pending", "held", "blocked"}:
        return
    item = matches[0]
    key = "reflection-priority:" + target
    prior = _fact(conn, key)
    update = {"summary": finding["summary"], "evidence": finding["evidence"], "priority": finding["priority"]}
    if {key: prior.get(key) for key in update} == update:
        return
    stores.record_scan(conn, key, now, proposals.encoded({**update, "observed_at": now}))
    report = with_priority(conn, target, values.json_object(item["report_json"]), now)
    stores.revise(
        conn, target, item["version"], version=item["version"] + 1, revision=item["revision"] + 1, updated_at=now
    )
    stores.record_revision(
        conn,
        {
            "proposal_id": target,
            "revision": item["revision"] + 1,
            "source_json": item["source_json"],
            "report_json": proposals.encoded(report),
            "created_at": now,
        },
    )


def with_priority(conn, proposal_id, report, now):
    update = _fact(conn, "reflection-priority:" + proposal_id)
    if update and utc_timestamp(update["observed_at"]) >= utc_timestamp(now) - timedelta(days=14):
        levels = ("low", "medium", "high")
        old = report.get("recommendation", "low")
        old = old if old in levels else "low"
        return {
            **report,
            "recommendation": levels[max(levels.index(old), levels.index(update["priority"]))],
            "recommendation_reason": update["summary"],
            "reflection_priority": update,
        }
    return report


def _save(config, repo, job, head, finding, now):
    with closing(database.connect(config["db_path"])) as conn, conn:
        transactions.begin_immediate(conn)
        existing = finding.get("ticket")
        if existing and finding["risk"] == "ordinary":
            _priority(conn, finding, repo, now)
            return None
        if finding["kind"] == "priority":
            return None
        identity = policy.finding_identity(repo["full_name"], finding)
        prior = queries.observation(conn, identity)
        if prior and prior["status"] not in {"pending", "blocked", "held"}:
            return None
        proposal_id = prior["proposal_id"] if prior else values.new_id("p")
        previous = queries.current(conn, proposal_id=proposal_id)
        old_source = values.json_object(previous[0]["source_json"]) if previous else {}
        risk = finding["risk"]
        if old_source.get("risk") in {"security", "uncertain"} and risk == "ordinary":
            return None
        revision = prior["revision"] + 1 if prior else 1
        source = {
            "provider": policy.PROVIDER,
            "source_type": job,
            "kind": finding["kind"],
            "risk": risk,
            "identity": identity,
            "source_key": identity,
            "repository": repo["full_name"],
            "commit": head,
            "title": finding["title"],
            "description": finding["summary"],
            "public_copy": finding.get("public_copy"),
            "public_pr": finding.get("public_pr"),
        }
        report = {
            **{key: finding[key] for key in ("summary", "scope", "verification", "evidence")},
            "kind": finding["kind"],
            "feasibility": "ready",
            "recommendation": finding["priority"],
            "recommendation_reason": finding["summary"],
            "analyzed_at": now,
            "commit": head,
        }
        fingerprint = proposals.digest([source, {key: value for key, value in report.items() if key != "analyzed_at"}])
        if prior and prior["fingerprint"] == fingerprint:
            return proposal_id
        record = {
            "repo_id": values.repository_id(repo["full_name"]),
            "status": prior["status"] if prior else "pending",
            "version": prior["version"] + 1 if prior else 1,
            "revision": revision,
            "source_key": identity,
            "fingerprint": fingerprint,
            "updated_at": now,
        }
        if prior:
            stores.revise(conn, proposal_id, prior["version"], **record)
        else:
            stores.create(conn, {**record, "proposal_id": proposal_id, "source_identity": identity, "created_at": now})
        stores.record_revision(
            conn,
            {
                "proposal_id": proposal_id,
                "revision": revision,
                "source_json": proposals.encoded(source),
                "report_json": proposals.encoded(report),
                "created_at": now,
            },
        )
        return proposal_id


def _batches(repo, job, head, cursor, job_settings, settings):
    if job == "architecture_review":
        index = cursor.get("module_index", 0)
        modules = job_settings["modules"]
        for current in range(index, index + len(modules)):
            module = modules[current % len(modules)]
            offset = (current // len(modules)) * 7
            evidence = git.reflection_excerpts(repo, head, scope=module, offset=offset)
            if not any(not item["manifest"] for item in evidence):
                continue
            yield (
                evidence,
                {
                    "module": module,
                    "repository_modules": modules,
                    "commit": head,
                },
                {"module_index": current + 1},
            )
            return
        raise ValueError("architecture review modules have no reviewable source")
    for commit, title in git.recent_changes(repo, head, cursor.get("commit"), job_settings["commit_limit"]):
        prs = github.pull_requests(repo["full_name"], commit, repo["default_base_branch"])
        paths = git.changed_paths(repo, commit)
        evidence = git.reflection_excerpts(repo, head, paths=paths, change=commit)
        yield (
            evidence,
            {
                "change": commit,
                "subject": safe_text(title, 220),
                "pull_requests": prs,
                "pull_request": prs[0]["number"] if len(prs) == 1 else None,
            },
            {"commit": commit},
        )
    external, failures = _external(settings, cursor.get("external", []))
    if external:
        manifests = git.dependency_excerpts(repo, head)
        signals = [
            {**item, "id": f"signal-{idx}", "origin": "external", "start": 1, "end": 1}
            for idx, item in enumerate(list(external.values())[:12], 1)
        ]
        yield (
            [*signals, *manifests],
            {"upstream_signals": True, "failed_sources": failures},
            {"external": list(dict.fromkeys([*cursor.get("external", []), *list(external)[:12]]))[-120:]},
        )
    elif failures:
        yield [], {"failed_sources": failures}, {}


def run(config, repo, settings, job, *, now, dry_run=False):
    db_path = config["db_path"]
    key = slot(repo["full_name"], job)
    with closing(database.connect(db_path)) as conn:
        prior = _fact(conn, key)
        tickets = _existing(conn, repo)
        pending = queries.reflection_pending_publication(conn, values.repository_id(repo["full_name"]))
    cursor = dict(prior.get("cursor", {}))
    result = {
        "status": "completed",
        "findings": 0,
        "filed": 0,
        "reviewed": 0,
        "failed_sources": 0,
        "dry_run": dry_run,
        "publication_attempts": 0,
        "publication_uncertain": 0,
        "publication_preflight_failures": 0,
    }
    if not dry_run:
        _record_run(config, key, now, {**prior, "attempted_at": now, "status": "running"})
    created = []
    phase = "pin_repository"
    try:
        head = git.pinned_commit(repo)
        phase = "model_gateway"
        endpoint = gateway.load_gateway(config["proposer"]["gateway_metadata"])
        phase = "review"
        for evidence, metadata, checkpoint in _batches(repo, job, head, cursor, settings[job], settings):
            findings = _evaluate(
                config, repo, endpoint, head, job, evidence, tickets, metadata, record_usage=not dry_run
            )
            result["reviewed"] += bool(evidence)
            result["failed_sources"] += metadata.get("failed_sources", 0)
            result["findings"] += len(findings)
            if not dry_run:
                for finding in findings:
                    if finding["risk"] == "ordinary" and not policy.permits_disclosure_review(finding):
                        finding["risk"] = "uncertain"
                    if (
                        settings.get("auto_github")
                        and finding["risk"] == "ordinary"
                        and finding["kind"] == "regression"
                        and not finding.get("ticket")
                        and finding.get("public_pr")
                    ):
                        finding["public_copy"] = _disclosure(repo, finding, endpoint, config["proposer"]["model"])
                    if proposal_id := _save(config, repo, job, head, finding, now):
                        created.append(proposal_id)
            cursor.update(checkpoint)
            if not dry_run:
                _record_run(config, key, now, {**prior, "attempted_at": now, "cursor": cursor, "status": "running"})
    except commands.ControlDeadlineExceeded:
        raise
    except _ERRORS:
        result.update(status="failed", failed_step=phase)
    if not dry_run and (created or pending):
        try:
            _publish(config, repo, settings, now, dict.fromkeys([*created, *pending]), result)
        except commands.ControlDeadlineExceeded:
            raise
        except _ERRORS:
            result.update(status="failed", failed_step="publication")
    if result["failed_sources"] and result["status"] == "completed":
        result["status"] = "partial"
    result["ok"] = result["status"] != "failed"
    if not dry_run:
        completed_at = now if result["status"] == "completed" else prior.get("completed_at")
        _record_run(config, key, now, {**result, "attempted_at": now, "completed_at": completed_at, "cursor": cursor})
    return result


def _publish(config, repo, settings, now, proposal_ids, result):
    head = git.pinned_commit(repo) if settings.get("auto_github") or settings.get("security_tapd_project") else None
    for proposal_id in proposal_ids:
        status = proactive_publication.advance(
            config,
            repo,
            settings,
            proposal_id,
            head=head,
            now=now,
            allow_create=result["publication_attempts"] + result["publication_preflight_failures"] < _MAX_PUBLICATIONS,
        )
        result["filed"] += status in {"confirmed", "reconciled"}
        result["publication_attempts"] += status in {"confirmed", "uncertain"}
        result["publication_uncertain"] += status in {"uncertain", "reconciling"}
        result["publication_preflight_failures"] += status == "preflight_failed"
