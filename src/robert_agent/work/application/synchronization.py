"""application synchronization responsibilities."""

from robert_agent.persistence.queries import github_events as db_read_github_events

from robert_agent.persistence import database as db_database
from robert_agent.persistence import errors as db_errors, transactions

from robert_agent.persistence.queries import github_scan_batches as db_read_github_scan_batches
from robert_agent.persistence.queries import wakeups as db_read_wakeups
from robert_agent.persistence.queries import workstreams as db_read_workstreams
from robert_agent.persistence.stores import github_scan_schedule
from robert_agent.persistence.stores import wakeups as db_write_wakeups
from robert_agent.adapters.github import sources as github_sources
from contextlib import closing
import hashlib
import json
import os
import subprocess
import time
from robert_agent.adapters.github import discovery as discover
from robert_agent.workflows import pr_health
from robert_agent.persistence.schema import database as storage
from robert_agent.configuration import command as validate_config
from robert_agent.foundation.commands import ControlDeadlineExceeded, ScopedDeadlineExceeded
from robert_agent.foundation.commands import control_deadline, current_command_deadline, limit_command_deadline
from robert_agent.foundation import tapd_identity
from robert_agent.foundation.timestamps import utc_timestamp
from robert_agent.adapters.github import read as github_read
from robert_agent.adapters.github import recording as github_recording
from robert_agent.adapters.github import budget as github_budget
from robert_agent.adapters.notifications import wakeup as wakeup_notifier
from robert_agent.work import queries as work_queries
from robert_agent.work import repositories as work_repositories
from robert_agent.work import scan_batches as scan_batches
from robert_agent.work import tapd_policy, wakeup
from robert_agent.work.application import tapd_scan
from robert_agent.work import dependency_merge

from robert_agent.work import source_policy as source_policy

_PR_RECHECK_SECONDS = 180
_PR_SIGNAL_MAX_SECONDS = 5


class _RepositoryScanTimeout(ScopedDeadlineExceeded):
    def __init__(self, error, batch_id):
        super().__init__(error.cmd, error.timeout)
        self.batch_id = batch_id


def review_allowlist(config, repo):
    from robert_agent.configuration import routes as route_config

    if config is None:
        return []
    settings = route_config.resolve_route_config(config, repo, route_config.ROUTE_POLICIES["review-pr"]).get(
        "multi_agent_review", {}
    )
    return (
        sorted(settings.get("author_allowlist") or [])
        if settings.get("enabled") and len(settings.get("workers", [])) > 1
        else []
    )


def context_digest(repo, known_workstreams, *, config=None):
    values = [
        discover.SOURCE_CONTEXT_VERSION,
        repo["full_name"],
        repo["github_account"],
        sorted(repo.get("trusted_actors", [])),
        sorted(item for item in known_workstreams if not tapd_identity.is_source_key(item)),
        review_allowlist(config, repo),
        os.environ.get("GH_HOST", "github.com"),
    ]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _pr_signals(repo_name, numbers, session):
    if len(numbers) < 2:
        return {}
    now = time.monotonic()
    deadline = current_command_deadline()
    budget = _PR_SIGNAL_MAX_SECONDS if deadline is None else min(_PR_SIGNAL_MAX_SECONDS, (deadline - now) / 4)
    if budget <= 0:
        return {}
    return github_sources.read_pr_signals(repo_name, numbers, session, deadline=now + budget)


def scan_repo(config, repo, session, hints):
    db_path = config["db_path"]
    automation = repo.get("pr_automation") or {}
    ci = automation.get("ci") or {}
    recorded = github_recording.RecordingRunner(session, max_job_log_chars=ci.get("max_failure_summary_chars", 0))
    with closing(db_database.connect(db_path, timeout=5)) as conn, conn:
        repo_id = work_repositories.upsert_repo(conn, repo)
        known = {
            workstream_id
            for workstream_id in work_queries.load_known_workstreams(conn, repo_id)
            if not tapd_identity.is_source_key(workstream_id)
        }
        health_sources = {(row[0], row[1]) for row in db_read_workstreams.find_for_scan_repo(conn, repo_id)}
        sources = list(
            dict.fromkeys(
                (row[4], row[5], (row[4], row[5]) in health_sources)
                for row in work_queries.remote_source_rows(conn, repo_id)
                if row[6] == "github"
            )
        )
        dependency_numbers = {
            int(json.loads(registration["metadata_json"])["dependency"]["pr_url"].rsplit("/", 1)[1])
            for registration in dependency_merge.pending(conn, repo_id)
        }
        pending_rows = db_read_github_scan_batches.find_for_scan_repo(conn, repo_id)
        pending_events = [raw for row in pending_rows for raw in json.loads(row[2])]
        # A successful batch is not proof that every driving event created a
        # task. Reobserve orphaned requests; never dispatch their saved payload
        # or its historical authorization without fresh source reads.
        trusted = list(repo.get("trusted_actors") or [])
        unlinked = db_read_github_events.scan_repo_filtered(conn, trusted, repo_id, repo["github_account"])
        tapd = config.get("tapd") or {}
        review_targets = (
            {
                number
                for _stream, _source, number, project_key, _closed_at in db_read_workstreams.find_tapd_pull_requests_for_review_sync(
                    conn, repo_id
                )
                if tapd_policy.project_for(tapd, project_key)
            }
            if tapd.get("enabled")
            else set()
        )
    tracked_sources = {(kind, number) for kind, number, _ in sources}
    hints = list(hints)
    recovery_events = [json.loads(encoded) for (encoded,) in unlinked]
    for raw in [
        *pending_events,
        *(raw for raw in recovery_events if raw.get("drives_execution")),
    ]:
        source = (raw.get("source_type", "issue"), raw["number"])
        if not any((kind, number) == source for kind, number, _ in sources):
            sources.append((*source, False))
        if not any(
            h.get("number") == raw["number"] and h.get("source_type") == raw.get("source_type", "issue") for h in hints
        ):
            hints.append(
                {
                    "id": str(raw.get("id") or raw.get("event_fingerprint")),
                    "repo_full_name": repo["full_name"],
                    "number": raw["number"],
                    "source_type": raw.get("source_type", "issue"),
                    "event_type": "notification",
                    "event_at": raw.get("event_at"),
                }
            )
    remote_states = {}
    context = context_digest(repo, known, config=config)
    identifier = None
    discovery_complete = False
    observations_saved = False
    observed = set()
    checkpoints = {}
    incomplete = set()
    saved_notification_events = set()

    def complete_sources(sources):
        return {
            source
            for source in sources
            if remote_states.get(source) is not None
            and source not in incomplete
            and discover.source_key(repo["full_name"], *source) not in session.failed_sources
        }

    def save_notification_events(events):
        nonlocal identifier
        fresh = {
            event["event_fingerprint"]: event
            for event in events
            if event.get("event_fingerprint")
            and event["event_fingerprint"] not in saved_notification_events
            and event.get("authorization_lookup_complete") is True
            and (event.get("event_type") != "notification" or event.get("trusted_trigger_found"))
        }
        if not fresh:
            return
        with closing(db_database.connect(db_path, timeout=5)) as conn:
            existing = {row[0] for row in db_read_github_events.find_existing_fingerprints(conn, fresh)}
        if not (new := [event for fingerprint, event in fresh.items() if fingerprint not in existing]):
            return
        sources = {(event.get("source_type", "issue"), event["number"]) for event in new}
        for source in sources:
            if source not in remote_states:
                remote_states[source] = github_sources.read_source_state(repo["full_name"], *source, recorded)
        covered = {source for source in complete_sources(sources) if remote_states[source]["state"] == "open"}
        ready = [event for event in new if (event.get("source_type", "issue"), event["number"]) in covered]
        if ready:
            batch_id = scan_batches.save_batch(
                db_path, repo_id, context, ready, recorded.responses, complete_sources=covered
            )
            identifier = identifier or batch_id
            saved_notification_events.update(event["event_fingerprint"] for event in ready)

    try:
        # Recheck pending work even when discovery fails. Its older safety
        # evidence may otherwise outlive a source closure or failed read.
        for source in dict.fromkeys((raw.get("source_type", "issue"), raw["number"]) for raw in pending_events):
            remote_states[source] = github_sources.read_source_state(repo["full_name"], *source, recorded)
        events = session.collect_events(
            repo,
            known_workstreams=known,
            notification_hints=hints,
            include_notifications=False,
            review_author_allowlist=review_allowlist(config, repo),
            on_notification_events=save_notification_events,
        )
        # Notification lookup can return only the latest mention (or an older
        # assignment). Read the full discussion for each orphaned source so an
        # earlier unconsumed request cannot be hidden by a newer comment.
        for source_type, number in dict.fromkeys(
            (raw.get("source_type", "issue"), raw["number"]) for raw in recovery_events if raw.get("drives_execution")
        ):
            source = (source_type, number)
            if source not in remote_states:
                remote_states[source] = github_sources.read_source_state(repo["full_name"], *source, recorded)
            if remote_states[source] is None:
                continue
            raw = {"number": number, "source_type": source_type, "event_type": "notification"}
            enriched, state = discover.refresh_source_metadata(raw, repo, session)
            if (state or "").lower() != "open":
                continue
            enriched = discover._enrich_pull_request_metadata(enriched, repo, session)
            discussion = session.source_events(
                repo,
                enriched,
                lambda enriched=enriched: discover._enrich_known_workstream_contexts(enriched, repo, session),
                known_workstreams=known,
                notification_hints=[h for h in hints if h["number"] == number and h["source_type"] == source_type],
            )
            events.extend(event for event in discussion if event.get("event_type") != "notification")
        for raw in events:
            source = (raw.get("source_type", "issue"), raw["number"])
            if source not in remote_states:
                remote_states[source] = github_sources.read_source_state(repo["full_name"], *source, recorded)
        incomplete = {
            (raw.get("source_type", "issue"), raw["number"])
            for raw in events
            if raw.get("authorization_lookup_complete") is False
        }
        covered = complete_sources(remote_states)
        with closing(db_database.connect(db_path, timeout=5)) as conn, conn:
            for old_id, old_context, encoded, retry_at in pending_rows:
                old_sources = {(raw.get("source_type", "issue"), raw["number"]) for raw in json.loads(encoded)}
                if old_context != context and retry_at <= time.time() and not old_sources <= covered:
                    scan_batches.fail_batch(conn, old_id, "source_refresh_unavailable", time.time())
        events = source_policy.refresh_pending_events(events, pending_events, covered, repo)
        events = [event for event in events if event.get("event_fingerprint") not in saved_notification_events]
        discovery_complete = True
        if events or pending_rows:
            batch_id = scan_batches.save_batch(
                db_path, repo_id, context, events, recorded.responses, complete_sources=covered
            )
            identifier = identifier or batch_id

        tracked = {(kind, number): health for kind, number, health in sources}
        for number in dependency_numbers | review_targets:
            tracked.setdefault(("pull_request", number), False)
        pr_numbers = [number for kind, number in tracked if kind == "pull_request"]
        previous = session.pr_poll_checkpoints(repo["full_name"], pr_numbers) if pr_numbers else {}
        signals = _pr_signals(repo["full_name"], pr_numbers, session)

        def last_attempt(entry):
            kind, number = entry[0]
            return previous.get(number, {}).get("attempted", 0) if kind == "pull_request" else 0

        for source, health in sorted(tracked.items(), key=last_attempt):
            source_type, number = source
            checkpoint = previous.get(number, {}) if source_type == "pull_request" else {}
            signal = signals.get(number) if source_type == "pull_request" else None
            version = [context, automation, signal]
            if (
                signal
                and checkpoint.get("version") == version
                and session.now() < checkpoint["attempted"] + _PR_RECHECK_SECONDS
            ):
                continue
            if source_type == "pull_request":
                checkpoints[number] = {"attempted": session.now()}
            if source not in remote_states:
                remote_states[source] = github_sources.read_source_state(repo["full_name"], *source, recorded)
            state = remote_states[source]
            review_due = source_type == "pull_request" and number in review_targets
            if state is None and not review_due:
                continue
            complete = _observe_pr_details(repo, source_type, number, state, health, review_due, recorded)
            if complete and state is not None and source_type == "pull_request":
                checkpoints[number]["version"] = version
            if (
                review_due
                or source in tracked_sources
                or dependency_merge.merge_proven(state, f"https://github.com/{repo['full_name']}/pull/{number}")
            ):
                observed.add(source)

        if observed:
            background_batch = scan_batches.save_batch(
                db_path, repo_id, context, [], recorded.responses, complete_sources=complete_sources(observed) | covered
            )
            identifier = identifier or background_batch
        elif not identifier or checkpoints:
            with closing(db_database.connect(db_path, timeout=5)) as conn, conn:
                scan_batches.save_reads(conn, repo_id, recorded.responses, time.time())
        observations_saved = True
    except Exception as exc:
        scoped_timeout = isinstance(exc, ScopedDeadlineExceeded)
        if scoped_timeout and observed:
            background_batch = scan_batches.save_batch(
                db_path, repo_id, context, [], recorded.responses, complete_sources=complete_sources(observed)
            )
            identifier = identifier or background_batch
            observations_saved = True
        else:
            # Keep failed-read markers so a newer failure cannot expose an older safety read.
            with closing(db_database.connect(db_path, timeout=5)) as conn, conn:
                scan_batches.save_reads(conn, repo_id, recorded.responses, time.time())
                if not discovery_complete:
                    for old_id, old_context, _encoded, retry_at in pending_rows:
                        if old_context != context and retry_at <= time.time():
                            scan_batches.fail_batch(conn, old_id, "discovery_refresh_failed", time.time())
        if scoped_timeout:
            raise _RepositoryScanTimeout(exc, identifier) from exc
        raise
    finally:
        if checkpoints:
            if not observations_saved:
                for checkpoint in checkpoints.values():
                    checkpoint.pop("version", None)
            session.save_pr_poll_checkpoints(repo["full_name"], checkpoints)
    with closing(db_database.connect(db_path, timeout=5)) as conn, conn:
        db_write_wakeups.update_for_scan_repo(conn, repo_id)
    return identifier


def _observe_pr_details(repo, source_type, number, state, health, review_due, recorded):
    if source_type != "pull_request":
        return True
    name, account = repo["full_name"], repo["github_account"]
    automation = repo.get("pr_automation") or {}
    ci = automation.get("ci") or {}
    health_enabled = ci.get("enabled") or (automation.get("conflict") or {}).get("enabled")
    if health and state and state["state"] == "open" and health_enabled:
        snapshot = pr_health.fetch_pr_snapshot(name, number, runner=recorded)
        if snapshot is None:
            return False
        if (
            ci.get("enabled")
            and snapshot.get("author_login", "").casefold() == account.casefold()
            and snapshot.get("head_sha")
        ):
            pr_health.collect_ci_observations(
                name,
                snapshot["head_sha"],
                check_allowlist=ci["check_allowlist"],
                workflow_path_allowlist=ci.get("workflow_path_allowlist", []),
                max_summary_chars=ci["max_failure_summary_chars"],
                runner=recorded,
            )
    if review_due:
        # A newly closed PR's final review read must follow its state observation.
        try:
            return discover.reviewed_revisions(name, number, recorded, own_login=account) is not None
        except ControlDeadlineExceeded:
            raise
        except (OSError, subprocess.TimeoutExpired):
            return False
    return True


def _wake_tapd_repositories(config, repos):
    db_path = config["db_path"]
    now = wakeup.utc_now()
    ready = 0
    with closing(db_database.connect(db_path, timeout=5)) as conn, conn:
        for repo in repos:
            repo_id = work_repositories.lookup_id(conn, repo["full_name"])
            if not repo_id:
                continue
            pending = db_read_github_events.find_tapd_pending_triggers(conn, repo_id, 1)
            ended = any(
                provider == "tapd" and state == "closed"
                for _stream, _task, _source, _key, _kind, _number, provider, state in work_queries.remote_source_rows(
                    conn, repo_id
                )
            )
            if not pending and not ended:
                continue
            wakeup.request_tapd_observation(conn, repo_id, now)
            ready += 1
    if ready:
        wakeup_notifier.notify(db_path)


def _scan_deadline(remaining_units, weight=1):
    deadline = control_deadline()
    now = time.monotonic()
    if deadline is None or deadline <= now:
        return None
    available = deadline - now
    # Leave bounded time to commit observations and return the result to the parent.
    return now + (available - min(5, available / 10)) * weight / remaining_units


def _repo_scan_weights(db_path, repos, buckets):
    now = time.time()
    with closing(db_database.connect(db_path, timeout=5)) as conn:
        for repo in repos:
            name = repo["full_name"]
            hints = buckets[repo["github_account"]].get(name, [])
            activity = {
                (hint.get("source_type"), hint.get("number"))
                for hint in hints
                if hint.get("notification_reason") in discover.TRIGGER_NOTIFICATION_REASONS
                and (occurred := utc_timestamp(hint.get("event_at")))
                and 0 <= now - occurred.timestamp() <= 1800
            }
            repo_id = work_repositories.lookup_id(conn, name)
            tracked_prs = len(db_read_workstreams.find_for_scan_repo(conn, repo_id)) if repo_id else 0
            yield repo, hints, 1 + min(3, (tracked_prs + 5) // 6) + min(3, len(activity))


def scan(config_path, *, runner=subprocess.run, refresh_context=False, tapd_runner=None):
    config = validate_config.validate_config(config_path, skip_external=True)
    if not config["ok"]:
        return config
    db_path = config["db_path"]
    storage.init_database(db_path)
    repos = config["repos"]
    if refresh_context:
        with closing(db_database.connect(db_path, timeout=5)) as conn:
            pending = {row[0] for row in db_read_wakeups.find_for_scan(conn)}
        repos = [repo for repo in repos if repo["full_name"] in pending]
    if len(repos) > 1:
        with closing(db_database.connect(db_path, timeout=5)) as conn, conn:
            transactions.begin(conn, immediate=True)
            offset = github_scan_schedule.advance(conn, "context_refresh" if refresh_context else "poll", len(repos))
        repos = repos[offset:] + repos[:offset]
    account_repositories = {}
    for repo in repos:
        account_repositories.setdefault(repo["github_account"], []).append(repo)
    scan_tapd = not refresh_context and bool((config.get("tapd") or {}).get("enabled"))
    remaining = len(account_repositories) + len(repos) + int(scan_tapd)
    sessions, buckets, failures, batches = {}, {}, [], set()
    for account, account_repos in account_repositories.items():
        deadline = _scan_deadline(remaining)
        remaining -= 1
        session = github_read.GitHubReadSession(
            db_path, account=account, host=os.environ.get("GH_HOST", "github.com"), runner=runner
        )
        sessions[account] = session
        try:
            with limit_command_deadline(deadline):
                if not github_budget.budget(session, config):
                    failures.append({"account": account, "reason": "core_rate_limit_floor"})
                    continue
                try:
                    buckets[account] = (
                        session.cached_notifications(account_repos)
                        if refresh_context
                        else session.collect_notifications(account_repos)
                    )
                except ScopedDeadlineExceeded:
                    buckets[account] = {}
                    failures.append({"account": account, "reason": "notification_read_timeout"})
                except ControlDeadlineExceeded:
                    raise
                except (subprocess.SubprocessError, OSError, ValueError):
                    # Search remains a fallback when notification lookup fails.
                    buckets[account] = {}
                    failures.append({"account": account, "reason": "notification_read_failed"})
        except ScopedDeadlineExceeded:
            failures.append({"account": account, "reason": "rate_limit_check_timeout"})
        except ControlDeadlineExceeded:
            raise
        except (subprocess.SubprocessError, OSError, ValueError):
            failures.append({"account": account, "reason": "rate_limit_check_failed"})
    eligible = [repo for repo in repos if repo["github_account"] in buckets]
    weighted_repos = list(_repo_scan_weights(db_path, eligible, buckets))

    def scan_repositories(plans, *, reserve=0):
        remaining_weight = sum(weight for _, _, weight in plans) + reserve
        deferred = []
        for repo, hints, weight in plans:
            deadline = _scan_deadline(remaining_weight, weight)
            remaining_weight -= weight
            identifier = None
            try:
                with limit_command_deadline(deadline):
                    identifier = scan_repo(config, repo, sessions[repo["github_account"]], hints)
            except ScopedDeadlineExceeded as exc:
                if isinstance(exc, _RepositoryScanTimeout):
                    identifier = exc.batch_id
                    deferred.append((repo, hints, weight))
                failures.append({"repo": repo["full_name"], "reason": "repository_scan_timeout"})
            except ControlDeadlineExceeded:
                raise
            except (subprocess.SubprocessError, OSError, ValueError, db_errors.Error):
                failures.append({"repo": repo["full_name"], "reason": "repo_scan_failed"})
            if identifier is not None:
                batches.add(repo["full_name"])
        return deferred

    deferred = scan_repositories(weighted_repos, reserve=int(scan_tapd))
    try:
        with limit_command_deadline(_scan_deadline(1) if scan_tapd else None):
            tapd = {} if refresh_context else tapd_scan.scan(config, runner=tapd_runner)
    except ScopedDeadlineExceeded:
        failures.append({"provider": "tapd", "reason": "tapd_scan_timeout"})
        tapd = {"enabled": True, "projects": [], "status": "timed_out"}
    if tapd.get("enabled"):
        _wake_tapd_repositories(config, repos)
    deadline = control_deadline()
    if deferred and deadline is not None and deadline - time.monotonic() > 10:
        retrying = {repo["full_name"] for repo, _, _ in deferred}
        failures[:] = [
            item for item in failures if item["reason"] != "repository_scan_timeout" or item["repo"] not in retrying
        ]
        scan_repositories(deferred)
    intervals = [session.poll_interval_seconds for session in sessions.values() if session.poll_interval_seconds]
    return {
        **({"tapd": tapd} if tapd.get("enabled") else {}),
        "ok": not failures,
        "status": "scanned",
        "context_refresh": refresh_context,
        "batch_count": len(batches),
        "failures": failures,
        "poll_interval_seconds": max(intervals, default=60),
        "retry_after_seconds": max(intervals, default=0)
        if any(item["reason"] == "core_rate_limit_floor" for item in failures)
        else 0,
        "failure_scope": "repository" if failures else None,
        "github_reads": {account: session.metrics() for account, session in sessions.items()},
    }
