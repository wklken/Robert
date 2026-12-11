from robert_agent.work import dispatch_requests as issue_dispatch
from robert_agent.work.application import proposal_scan
from robert_agent.persistence import errors as db_errors
from robert_agent.persistence.queries import notifications as db_read_notifications
from robert_agent.supervision import health as supervision_health

#!/usr/bin/env python3
from robert_agent.adapters.processes import attempt as attempt_process
import argparse
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import uuid4

from robert_agent.foundation.commands import emit
from robert_agent.execution import runtime_state as daemon_state
from robert_agent.execution import capacity
from robert_agent.execution import journal as run_journal
from robert_agent.execution import notifications as execution_notifications
from robert_agent.work import repositories as work_repositories
from robert_agent.delivery import queries as delivery_queries
from robert_agent.security import redaction
from robert_agent.operations import retention
from robert_agent.persistence.schema import database as storage
from robert_agent.adapters.notifications import wakeup as wakeup_notifier
from robert_agent.adapters.notifications import messaging as message_transport
from robert_agent.work import wakeup
from robert_agent.adapters.processes import identity as worker_identity
from robert_agent.runtime import loop as loop_engine
from robert_agent.configuration import command as validate_config
from robert_agent.delivery.application import notifications as notify
from robert_agent.delivery.application import proposal_feedback, receipt_notifications


SCRIPT_ROOT = Path(__file__).resolve().parents[1]
AGENTS_ROOT = SCRIPT_ROOT.parents[1]
_STOP_REQUESTED = False
_ACTIVE_CHILD_PGID = None
RATE_LIMIT_TIMEOUT_SECONDS = 30
CONTROL_TERM_GRACE_SECONDS = 2
CONTROL_KILL_REAP_SECONDS = 2
# worker_identity.live_process_group bounds its ps inspection at five seconds.
CONTROL_GROUP_PROOF_SECONDS = 5
STOP_SLEEP_SLICE_SECONDS = 1
LEASE_WAIT_MAX_SLICE_SECONDS = 5
CONTROL_MAX_ATTEMPTS = 3


@dataclass
class DaemonContext:
    config_path: str
    workflow_path: str | None
    db_path: Path
    repo_id: str
    max_concurrency: int
    daemon_config: dict
    daemon_run_id: str
    lease_id: str
    repo_ids: list[str] | None = None
    dry_run: bool = False
    next_live_poll_at: str | None = None
    startup_live_poll_pending: bool = False
    rate_limit_decision_cache: dict | None = None
    rate_limit_cache_expires_at: str | None = None
    next_maintenance_at: float = 0.0
    runtime_config: dict | None = None
    next_health_at: float = 0.0
    publisher_retry_at: float = 0.0
    proposer_retry_at: float = 0.0
    background_lanes: dict | None = None
    scan_context_refresh: bool = False
    context_refresh_retry_at: float = 0.0
    control_failures: dict = field(default_factory=dict)
    control_retry_at: dict = field(default_factory=dict)
    control_attention: dict = field(default_factory=dict)
    runtime_identity: dict | None = None


def _script_path(name):
    return str(SCRIPT_ROOT / name)


def _workflow_args(workflow_path):
    return ["--workflow", str(workflow_path)] if workflow_path else []


def build_run_once_command(
    config_path, workflow_path=None, *, dry_run=False, max_dispatches=None, max_publish_actions=None
):
    command = [
        sys.executable,
        "-B",
        _script_path("runtime/cycle.py"),
        "--config",
        str(config_path),
        *_workflow_args(workflow_path),
    ]
    if dry_run:
        command.append("--dry-run")
    if max_dispatches is not None:
        command.extend(["--max-dispatches", str(max_dispatches)])
    if max_publish_actions is not None:
        command.extend(["--max-publish-actions", str(max_publish_actions)])
    return command


def build_loop_command(
    config_path,
    workflow_path=None,
    *,
    dry_run=False,
    max_seconds=180,
    skip_publish=False,
    consume_observations=False,
):
    command = [
        sys.executable,
        "-B",
        _script_path("runtime/loop.py"),
        "--config",
        str(config_path),
        "--skip-external",
        "--max-seconds",
        str(max_seconds),
        *_workflow_args(workflow_path),
    ]
    if dry_run:
        command.append("--dry-run")
    if skip_publish:
        command.append("--skip-publish")
    if consume_observations:
        command.append("--consume-observations")
    return command


def _short_text(value, max_chars=2000):
    text = str(value or "")
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}...[truncated {len(text) - max_chars} chars]"


def _signal_child_group(pgid, signum):
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        pass  # The owned group already exited.


def _child_stopped_result(command, timeout_seconds, executor_id, group_stopped):
    return {
        "ok": False,
        "status": "child_stopped",
        "safe_error": "daemon stop requested; child was terminated",
        "child": {
            "command": command,
            "timeout_seconds": timeout_seconds,
            "executor_id": executor_id,
            "process_group_stopped": group_stopped,
        },
    }


def run_child_json(command, *, timeout_seconds, runner=subprocess.run):
    global _ACTIVE_CHILD_PGID
    executor_id = None
    group_stopped = False
    try:
        if runner is subprocess.run:
            if _STOP_REQUESTED:
                return _child_stopped_result(command, timeout_seconds, None, True)
            executor_id = uuid4().hex
            margin = min(30, max(0.05, timeout_seconds * 0.1))
            environment = {
                **os.environ,
                "_ROBERT_EXECUTOR_ID": executor_id,
                "_ROBERT_CONTROL_DEADLINE": str(time.monotonic() + max(0.01, timeout_seconds - margin)),
            }
            process = subprocess.Popen(
                command,
                cwd=str(AGENTS_ROOT),
                env=environment,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            # The stop handler terminates this group so communicate() returns
            # promptly; Python would otherwise resume the wait after the handler.
            _ACTIVE_CHILD_PGID = process.pid
            if _STOP_REQUESTED:
                _signal_child_group(process.pid, signal.SIGTERM)
            try:
                try:
                    stdout, stderr = process.communicate(timeout=timeout_seconds)
                except subprocess.TimeoutExpired:
                    _signal_child_group(process.pid, signal.SIGTERM)
                    try:
                        process.communicate(timeout=min(CONTROL_TERM_GRACE_SECONDS, max(0.1, margin)))
                    except subprocess.TimeoutExpired:
                        _signal_child_group(process.pid, signal.SIGKILL)
                        process.communicate(timeout=CONTROL_KILL_REAP_SECONDS)
                    group_stopped = attempt_process.group_stopped(process.pid)
                    raise
            finally:
                _ACTIVE_CHILD_PGID = None
            if _STOP_REQUESTED:
                # Members that outlived the leader's TERM must not survive the daemon.
                _signal_child_group(process.pid, signal.SIGKILL)
                group_stopped = attempt_process.group_stopped(process.pid)
                return _child_stopped_result(command, timeout_seconds, executor_id, group_stopped)
            completed = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            group_stopped = attempt_process.group_stopped(process.pid)
        else:
            completed = runner(
                command, cwd=str(AGENTS_ROOT), text=True, capture_output=True, timeout=timeout_seconds, check=False
            )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "status": "child_timeout",
            "safe_error": f"child timed out after {timeout_seconds}s",
            "child": {
                "command": command,
                "timeout_seconds": timeout_seconds,
                "stdout": _short_text(getattr(exc, "stdout", "")),
                "stderr": _short_text(getattr(exc, "stderr", "")),
                "executor_id": executor_id,
                "process_group_stopped": group_stopped,
            },
        }
    stdout = completed.stdout.strip()
    child = {
        "command": command,
        "returncode": completed.returncode,
        "stdout": _short_text(completed.stdout),
        "stderr": _short_text(completed.stderr),
        "executor_id": executor_id,
        "process_group_stopped": group_stopped,
    }
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return {
            "ok": False,
            "status": "child_failed",
            "safe_error": _short_text(completed.stderr or completed.stdout or "child returned non-JSON output"),
            "child": child,
        }
    payload = payload if isinstance(payload, dict) else {"payload": payload}
    if completed.returncode != 0:
        return {
            **payload,
            "ok": False,
            "status": payload.get("status") or "child_failed",
            "safe_error": payload.get("safe_error") or _short_text(completed.stderr or "child failed"),
            "child": child,
        }
    return {**payload, "child": child}


def parse_rate_limit(payload):
    resources = payload.get("resources") if isinstance(payload, dict) else {}
    resources = resources if isinstance(resources, dict) else {}
    core = resources.get("core") if isinstance(resources.get("core"), dict) else {}
    search = resources.get("search") if isinstance(resources.get("search"), dict) else {}
    return {
        "core": {
            "remaining": int(core.get("remaining", 0)),
            "reset": core.get("reset"),
        },
        "search": {
            "remaining": int(search.get("remaining", 0)),
            "reset": search.get("reset"),
        },
    }


def should_skip_live_poll_for_rate_limit(rate_limit, daemon_config):
    core = rate_limit.get("core") or {}
    search = rate_limit.get("search") or {}
    if search.get("remaining", 0) < daemon_config["min_search_remaining"]:
        return {
            "skip": True,
            "reason": "search_rate_limit_floor",
            "rate_limit": rate_limit,
        }
    if core.get("remaining", 0) < daemon_config["min_core_remaining"]:
        return {
            "skip": True,
            "reason": "core_rate_limit_floor",
            "rate_limit": rate_limit,
        }
    return {"skip": False, "reason": "rate_limit_ok", "rate_limit": rate_limit}


def fetch_rate_limit(runner=subprocess.run):
    result = run_child_json(
        ["gh", "api", "rate_limit"],
        timeout_seconds=RATE_LIMIT_TIMEOUT_SECONDS,
        runner=runner,
    )
    if not result.get("ok", True):
        return result
    return {
        "ok": True,
        "status": "rate_limit_loaded",
        "rate_limit": parse_rate_limit(result),
    }


def _request_stop(_signum, _frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    if _ACTIVE_CHILD_PGID is not None:
        _signal_child_group(_ACTIVE_CHILD_PGID, signal.SIGTERM)


def _install_stop_handlers(db_path):
    """Make SIGTERM/SIGINT interrupt the idle wait, not only set a flag."""

    def handler(signum, frame):
        _request_stop(signum, frame)
        # Python retries select() after a handler returns, so wake the
        # listener explicitly; notify() never raises.
        wakeup_notifier.notify(db_path)

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def _stop_aware_sleep(seconds):
    deadline = time.monotonic() + max(0, seconds)
    while not _STOP_REQUESTED:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(STOP_SLEEP_SLICE_SECONDS, remaining))


def _daemon_run_id():
    return f"daemon-run-{uuid4().hex[:12]}"


def _daemon_resource_key(config_result):
    db_path = Path(config_result["db_path"]).expanduser().resolve()
    return f"database:{db_path}"


def _parse_time(value):
    if isinstance(value, datetime):
        return value
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value)


def _iso_after(now, seconds):
    return (_parse_time(now) + timedelta(seconds=seconds)).isoformat()


def _lease_ttl_seconds(daemon_config):
    heartbeat_margin = max(daemon_config["local_poll_seconds"] * 3, 30)
    # A live decision performs the rate query, live child, and local child in
    # sequence before the next heartbeat. Each child may need timeout cleanup.
    child_cleanup = CONTROL_TERM_GRACE_SECONDS + CONTROL_KILL_REAP_SECONDS + CONTROL_GROUP_PROOF_SECONDS
    return (
        RATE_LIMIT_TIMEOUT_SECONDS
        + 3 * child_cleanup
        + daemon_config["live_run_timeout_seconds"]
        + daemon_config["local_drain_timeout_seconds"]
        + heartbeat_margin
    )


def _live_poll_interval_seconds(context, *, capacity_full):
    if capacity_full:
        return context.daemon_config["github_poll_when_full_seconds"]
    return context.daemon_config["github_poll_seconds"]


def _schedule_next_live_poll(context, *, now, capacity_full):
    interval_seconds = _live_poll_interval_seconds(context, capacity_full=capacity_full)
    context.next_live_poll_at = _iso_after(now, interval_seconds)
    return interval_seconds


def _idle_sleep_seconds(context, *, now=None):
    now = now or daemon_state.utc_now()
    local_poll_seconds = context.daemon_config["local_poll_seconds"]
    if context.background_lanes is not None and context.background_lanes["scan"].process is not None:
        return local_poll_seconds
    if _control_blocked(context, "scan"):
        return local_poll_seconds
    if context.next_live_poll_at is None:
        return local_poll_seconds
    remaining_seconds = max(
        0,
        (_parse_time(context.next_live_poll_at) - _parse_time(now)).total_seconds(),
    )
    return min(local_poll_seconds, remaining_seconds)


def _sleep_seconds_after_decision(context, result, *, now=None):
    if result.get("decision") == "control_attention":
        return context.daemon_config["local_poll_seconds"]
    if result.get("decision") == "idle":
        return _idle_sleep_seconds(context, now=now)
    if result.get("decision") == "local_drain":
        if not result.get("ok", False):
            return context.daemon_config["local_poll_seconds"]
        if (result.get("result") or {}).get("stop_reason") == "no_progress":
            return context.daemon_config["local_poll_seconds"]
    return 0


def _wait_for_next_decision(
    context,
    result,
    *,
    listener=None,
    sleeper=time.sleep,
    now=None,
):
    sleep_seconds = _sleep_seconds_after_decision(context, result, now=now)
    if sleep_seconds <= 0:
        return False
    if listener is not None:
        return listener.wait(sleep_seconds)
    sleeper(sleep_seconds)
    return False


def _load_context(config_path, workflow_path=None, *, dry_run=False, now=None):
    config_result = validate_config.validate_config(config_path, skip_external=True)
    if not config_result.get("ok"):
        return None, config_result
    db_path = Path(config_result["db_path"])
    storage.init_database(db_path)
    if not config_result["daemon"]["enabled"]:
        return None, {
            "ok": True,
            "status": "disabled",
            "decision": "disabled",
            "db_path": str(db_path),
        }
    daemon_run_id = _daemon_run_id()
    resource_key = _daemon_resource_key(config_result)
    daemon_config = config_result["daemon"]
    ttl_seconds = _lease_ttl_seconds(daemon_config)
    with closing(daemon_state.connect(db_path)) as conn, conn:
        lease = daemon_state.acquire_daemon_lease(
            conn,
            resource_key=resource_key,
            owner_id=daemon_run_id,
            ttl_seconds=ttl_seconds,
            now=now,
        )
        if not lease["ok"]:
            return None, {"ok": True, "status": lease["status"], "lease": lease}
        repo_ids = [
            work_repositories.lookup_id(
                conn,
                repo["full_name"],
                fallback=daemon_state.repo_id_for_full_name(repo["full_name"]),
            )
            for repo in config_result["repos"]
        ]
        daemon_state.start_daemon_run(
            conn,
            config_path=str(config_path),
            owner_id=daemon_run_id,
            now=now,
        )
        daemon_state.record_event(
            conn,
            daemon_run_id,
            "daemon_started",
            "ok",
            {"resource_key": resource_key, "dry_run": dry_run},
            now=now,
        )
    context = DaemonContext(
        config_path=str(config_path),
        workflow_path=str(workflow_path) if workflow_path else None,
        db_path=db_path,
        repo_id=repo_ids[0],
        max_concurrency=config_result["max_concurrency"],
        daemon_config=daemon_config,
        daemon_run_id=daemon_run_id,
        lease_id=lease["lease_id"],
        repo_ids=repo_ids,
        dry_run=dry_run,
        startup_live_poll_pending=daemon_config.get("run_on_start", False),
        runtime_config=config_result,
    )
    _record_runtime_tick(context, now=now)
    _reconcile_abandoned_executors(context)
    return context, None


def _event_result(result):
    """Keep links and bounded diagnostics, not another copy of worker output."""
    payload = {}
    for key in ("ok", "status", "run_id", "cycles", "stop_reason"):
        value = result.get(key)
        if isinstance(value, (str, int, float, bool)):
            payload[key] = value[:200] if isinstance(value, str) else value
    cycles = result.get("cycle_results")
    if isinstance(cycles, list):
        payload["run_ids"] = [
            item["run_id"][:128]
            for item in cycles[:20]
            if isinstance(item, dict) and isinstance(item.get("run_id"), str)
        ]
    cause = next((item for item in reversed(cycles or []) if isinstance(item, dict) and not item.get("ok")), result)
    if not result.get("ok"):
        if isinstance(cause.get("status"), str):
            payload["cause_status"] = cause["status"][:200]
        if isinstance(cause.get("required_action"), str):
            payload["required_action"] = cause["required_action"][:2000]
        if isinstance(cause.get("blockers"), list):
            payload["blockers"] = [
                {
                    key: str(value)[:200]
                    for key, value in item.items()
                    if key in {"kind", "task_id", "attempt_id", "result_id"}
                }
                for item in cause["blockers"][:50]
                if isinstance(item, dict)
            ]
    child = result.get("child")
    child = child if isinstance(child, dict) else {}
    if isinstance(child.get("returncode"), int):
        payload["returncode"] = child["returncode"]
    if not result.get("ok", False):
        error = result.get("safe_error") or child.get("stderr")
        if not error and isinstance(cycles, list):
            error = next(
                (item.get("safe_error") for item in cycles if isinstance(item, dict) and item.get("safe_error")), None
            )
        if error:
            safe = redaction.redact_and_truncate(str(error), 2000)
            payload["safe_error"] = safe.get("text") if safe["ok"] else "[sensitive diagnostic omitted]"
    # Status and identifiers also originate in child output. Fail closed if
    # a malformed response embeds a credential in those otherwise small fields.
    safe = redaction.redact_text(json.dumps(payload, ensure_ascii=False))
    return json.loads(safe["text"]) if safe["ok"] else {"status": "omitted_sensitive"}


def _finish_stopped_executor(context, executor_id):
    """Only a proven-stopped managed executor may release its repository leases."""
    now = daemon_state.utc_now()
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        run_journal.finish_stopped_executor(conn, executor_id, now)


def _reconcile_child_result(context, result):
    child = result.get("child") or {}
    if child.get("executor_id") and child.get("process_group_stopped"):
        _finish_stopped_executor(context, child["executor_id"])


def _reconcile_abandoned_executors(context):
    with closing(daemon_state.connect(context.db_path)) as conn:
        rows = run_journal.running_executors(conn)
    for executor_id, raw in rows:
        identity = json.loads(raw)
        if (
            not executor_id
            or identity.get("process_group_id") != identity.get("pid")
            or worker_identity.inspect_recorded_identity(identity) != "dead"
        ):
            continue
        if attempt_process.group_stopped(identity["pid"]):
            _finish_stopped_executor(context, executor_id)


def _maybe_prune(context, *, now):
    if not context.runtime_config["maintenance"]["enabled"]:
        return
    current = time.monotonic()
    if current < context.next_maintenance_at:
        return
    config = context.runtime_config["maintenance"]
    result = retention.prune_database(
        context.db_path,
        apply=True,
        now=now,
        batch_size=config["batch_size"],
        max_batches=3,
        max_seconds=1,
        run_retention_days=config["retention"]["runs_days"],
        failed_run_retention_days=config["retention"]["failed_runs_days"],
        event_retention_days=config["retention"]["daemon_events_days"],
    )
    delay = (
        context.daemon_config["local_poll_seconds"]
        if result["status"] == "busy" or (result.get("more_work") and result["status"] != "budget_exhausted")
        else config["interval_seconds"]
    )
    context.next_maintenance_at = current + delay
    if result["status"] != "busy":
        try:
            with closing(daemon_state.connect(context.db_path, busy_timeout_ms=100)) as conn, conn:
                wakeup.expire_due_wakeups(conn, now=now)
        except db_errors.OperationalError:
            pass
    if result["status"] != "busy" and current >= context.next_health_at:
        context.next_health_at = current + config["interval_seconds"]
        try:
            from robert_agent.operations import health as reliability_health

            health_options = (
                {"supervision_owns_alerts": True}
                if supervision_health.owns_health_alerts(context.runtime_config, now)
                else {}
            )
            health = reliability_health.collect(
                context.db_path, now=now, repo_ids=context.repo_ids or [context.repo_id], **health_options
            )
            if not health.get("alerts_persisted", True):
                context.next_health_at = current + context.daemon_config["local_poll_seconds"]
                context.next_maintenance_at = min(context.next_maintenance_at, context.next_health_at)
            with closing(daemon_state.connect(context.db_path, busy_timeout_ms=100)) as conn, conn:
                daemon_state.record_event(conn, context.daemon_run_id, "reliability_health", "ok", health, now=now)
        except db_errors.OperationalError:
            context.next_health_at = current + context.daemon_config["local_poll_seconds"]
            context.next_maintenance_at = min(context.next_maintenance_at, context.next_health_at)
    if (
        any(result["counts"].values())
        or result.get("deduplicated_summaries")
        or result.get("referenced_step_outputs")
        or result.get("pruned_shared_summaries")
        or (not result["ok"] and result["status"] != "busy")
    ):
        try:
            with closing(daemon_state.connect(context.db_path, busy_timeout_ms=100)) as conn, conn:
                daemon_state.record_event(
                    conn,
                    context.daemon_run_id,
                    "diagnostics_pruned",
                    "ok" if result["ok"] else "failed",
                    result,
                    now=now,
                )
        except db_errors.OperationalError:
            # Maintenance must not prevent the next lease renewal or worker poll.
            pass


def _supervise_paused_workers(context, *, child_runner=run_child_json, now=None):
    if context.dry_run:
        return {"ok": True, "status": "dry_run"}
    repo_ids = context.repo_ids or [context.repo_id]
    with closing(daemon_state.connect(context.db_path)) as conn:
        occupied = capacity.has_occupied_runnable_attempt(conn, repo_ids)
    if not occupied:
        return {"ok": True, "status": "idle"}
    result = child_runner(
        [sys.executable, "-B", "-m", "robert_agent.runtime.paused_monitor", "--config", str(context.config_path)],
        timeout_seconds=context.daemon_config["local_drain_timeout_seconds"],
    )
    _reconcile_child_result(context, result)
    # The supervision outcome never clears the failure latch or permits admission.
    if not result.get("ok") or result.get("supervised_count"):
        with closing(daemon_state.connect(context.db_path)) as conn, conn:
            daemon_state.record_event(
                conn,
                context.daemon_run_id,
                "paused_worker_supervision",
                "ok" if result.get("ok") else "failed",
                _event_result(result),
                now=now,
            )
    return result


def _run_local_drain(context, *, skip_publish=False, child_runner=run_child_json, now=None):
    blocked = _control_blocked(context, "local")
    if blocked:
        return blocked
    command = build_loop_command(
        context.config_path,
        context.workflow_path,
        dry_run=context.dry_run,
        max_seconds=max(1, int(context.daemon_config["local_drain_timeout_seconds"] * 0.9)),
        skip_publish=skip_publish,
        consume_observations=context.background_lanes is not None,
    )
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        started = daemon_state.record_event(
            conn,
            context.daemon_run_id,
            "local_drain_started",
            "running",
            {"command": command},
            now=now,
        )
    started_mono = time.monotonic()
    result = child_runner(
        command,
        timeout_seconds=context.daemon_config["local_drain_timeout_seconds"],
    )
    duration = max(0.0, time.monotonic() - started_mono)
    finished_at = daemon_state.utc_now()
    _reconcile_child_result(context, result)
    _record_control_outcome(context, "local", result, now=now)
    metadata = {**_event_result(result), "control_lane": "local"}
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        merged = daemon_state.local_drain_is_idle(result) and daemon_state.complete_idle_drain(
            conn, started, metadata, duration_seconds=duration, now=finished_at
        )
        if not merged:
            daemon_state.record_event(
                conn,
                context.daemon_run_id,
                "local_drain_completed" if result.get("ok") else result.get("status", "child_failed"),
                "ok" if result.get("ok") else "failed",
                metadata,
                now=finished_at,
            )
    return result


def _run_live_poll(context, child_runner=run_child_json, now=None):
    blocked = _control_blocked(context, "scan")
    if blocked:
        return blocked
    command = build_run_once_command(
        context.config_path,
        context.workflow_path,
        dry_run=context.dry_run,
        max_dispatches=(context.runtime_config or {}).get("max_dispatches", 2),
        max_publish_actions=(context.runtime_config or {}).get("max_publish_actions", 5),
    )
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        daemon_state.record_event(
            conn,
            context.daemon_run_id,
            "live_poll_started",
            "running",
            {"command": command},
            now=now,
        )
    result = child_runner(
        command,
        timeout_seconds=context.daemon_config["live_run_timeout_seconds"],
    )
    _reconcile_child_result(context, result)
    _record_control_outcome(context, "scan", result, now=now)
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        daemon_state.record_event(
            conn,
            context.daemon_run_id,
            "live_poll_completed" if result.get("ok") else result.get("status", "child_failed"),
            "ok" if result.get("ok") else "failed",
            {**_event_result(result), "control_lane": "scan"},
            now=now,
        )
    return result


def _control_blocked(context, lane):
    if lane in context.control_attention:
        return {**context.control_attention[lane], "ok": False, "status": "control_plane_attention"}
    if time.monotonic() < context.control_retry_at.get(lane, 0):
        return {"ok": True, "status": "control_backoff", "stop_reason": "no_progress"}
    return None


def _record_control_outcome(context, lane, result, *, now=None):
    """Bound each control lane independently; an attention latch stays resident."""
    quota_wait = (
        result.get("status") == "core_rate_limit_floor"
        or bool(result.get("failures"))
        and all(item.get("reason") == "core_rate_limit_floor" for item in result["failures"])
    )
    domain_failure = result.get("failure_scope") in {"repository", "task"}
    scan_busy = lane == "scan" and result.get("status") == "database_busy"
    if quota_wait or domain_failure or scan_busy:
        # Defer the affected domain without turning healthy controller execution
        # into a permanent lane stop. Real crashes/deadlines still consume budget.
        context.control_failures[lane] = 0
        context.control_retry_at[lane] = time.monotonic() + max(
            context.daemon_config["local_poll_seconds"], int(result.get("retry_after_seconds") or 0)
        )
        return
    if result.get("ok"):
        context.control_failures[lane] = 0
        context.control_retry_at.pop(lane, None)
        if lane in context.control_attention:
            return  # A completed child cannot clear an operator stop or its notice.
        with closing(daemon_state.connect(context.db_path)) as conn, conn:
            execution_notifications.resolve_control_failure(conn, lane)
        return
    failures = context.control_failures.get(lane, 0) + 1
    context.control_failures[lane] = failures
    context.control_retry_at[lane] = time.monotonic() + context.daemon_config["local_poll_seconds"] * 2 ** (
        failures - 1
    )
    diagnostic = _event_result(result)
    permanent = (
        diagnostic.get("cause_status") == "blocked_result_contract_cutover" or result.get("status") == "attention"
    )
    if context.control_attention.get(lane, {}).get("cause_status") == "blocked_result_contract_cutover":
        return  # Preserve the global stop while recording child outcomes separately.
    if not permanent and failures < CONTROL_MAX_ATTEMPTS:
        return
    attention = {
        "control_lane": lane,
        "reason_code": "control_plane_failed",
        "failure_count": failures,
        "retryable": False,
        "required_action": diagnostic.get("required_action")
        or "Automatic retries stopped. Inspect the control failure, repair its cause, then restart the daemon.",
        **diagnostic,
    }
    context.control_attention[lane] = attention
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        execution_notifications.record_control_stop(
            conn,
            context.daemon_run_id,
            lane,
            now or daemon_state.utc_now(),
            attention,
        )
        daemon_state.record_event(
            conn, context.daemon_run_id, "control_plane_attention", "attention", attention, now=now
        )


def _rate_limit_decision(context, rate_limit_runner, *, now=None):
    now = now or daemon_state.utc_now()
    cached_decision = context.rate_limit_decision_cache
    cached_until = context.rate_limit_cache_expires_at
    if cached_decision is not None and cached_until is not None and _parse_time(now) < _parse_time(cached_until):
        return {**cached_decision, "cached": True}
    rate_limit_result = fetch_rate_limit(runner=rate_limit_runner)
    if not rate_limit_result.get("ok", False):
        decision = {
            "skip": True,
            "reason": "rate_limit_check_failed",
            "rate_limit": rate_limit_result,
        }
    else:
        decision = should_skip_live_poll_for_rate_limit(
            rate_limit_result["rate_limit"],
            context.daemon_config,
        )
    context.rate_limit_decision_cache = decision
    context.rate_limit_cache_expires_at = _iso_after(
        now,
        context.daemon_config["rate_limit_cache_seconds"],
    )
    return {**decision, "cached": False}


def run_once_decision(
    context,
    *,
    now=None,
    child_runner=run_child_json,
    rate_limit_runner=subprocess.run,
):
    now = now or daemon_state.utc_now()
    from robert_agent.execution.application import cutover as result_cutover

    _poll_background_lanes(context, now=now)
    if _control_blocked(context, "local") or any(
        item.get("cause_status") == "blocked_result_contract_cutover" for item in context.control_attention.values()
    ):
        _supervise_paused_workers(context, child_runner=child_runner, now=now)
    if any(
        item.get("cause_status") == "blocked_result_contract_cutover" for item in context.control_attention.values()
    ):
        _maybe_prune(context, now=now)
        if not context.dry_run:
            result_cutover.prepare(context.db_path, now=now, isolated_only=True)
            notify.deliver_pending(
                context.db_path, config=context.runtime_config, now=now, repo_ids=context.repo_ids or [context.repo_id]
            )
        return {"ok": True, "decision": "control_attention"}
    cutover = (
        result_cutover.check(context.db_path) if context.dry_run else result_cutover.prepare(context.db_path, now=now)
    )
    if not cutover["ok"]:
        _record_control_outcome(context, "local", cutover, now=now)
        if not context.dry_run:
            notify.deliver_pending(
                context.db_path, config=context.runtime_config, now=now, repo_ids=context.repo_ids or [context.repo_id]
            )
        return {"ok": False, "decision": "control_attention", "result": cutover}
    if context.background_lanes is not None:
        return _background_decision(context, now=now, child_runner=child_runner)
    _maybe_prune(context, now=now)
    if not context.dry_run:
        from robert_agent.delivery.application.submission import replay_pending_results

        replay_pending_results(
            context.db_path, config=None if "local" in context.control_attention else context.runtime_config
        )
        notify.deliver_pending(
            context.db_path, config=context.runtime_config, now=now, repo_ids=context.repo_ids or [context.repo_id]
        )
        receipt_notifications.deliver_pending(
            context.runtime_config, now=now, repo_ids=context.repo_ids or [context.repo_id]
        )
    repo_ids = context.repo_ids or [context.repo_id]
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        local_work = loop_engine.has_runnable_local_work(
            conn,
            repo_ids=repo_ids,
            config_result=context.runtime_config,
            now=now,
        )
        capacity_full = capacity.capacity_full_for_repos(
            conn,
            repo_ids,
            context.max_concurrency,
        )
    live_poll_due = False
    if context.startup_live_poll_pending:
        context.startup_live_poll_pending = False
        live_poll_due = True
    elif context.next_live_poll_at is None:
        _schedule_next_live_poll(context, now=now, capacity_full=capacity_full)
    elif _parse_time(now) >= _parse_time(context.next_live_poll_at):
        live_poll_due = True
    if live_poll_due:
        _schedule_next_live_poll(context, now=now, capacity_full=capacity_full)
        rate_decision = _rate_limit_decision(context, rate_limit_runner, now=now)
        if rate_decision["skip"]:
            with closing(daemon_state.connect(context.db_path)) as conn, conn:
                daemon_state.record_event(
                    conn,
                    context.daemon_run_id,
                    "live_poll_skipped_rate_limit",
                    "skipped",
                    rate_decision,
                    now=now,
                )
            return {
                "ok": True,
                "decision": "live_poll_skipped_rate_limit",
                "rate_limit": rate_decision,
            }
        live_result = _run_live_poll(context, child_runner=child_runner, now=now)
        drain_result = _run_local_drain(context, child_runner=child_runner, now=now)
        return {
            "ok": bool(live_result.get("ok") and drain_result.get("ok")),
            "decision": "live_poll",
            "live_result": live_result,
            "drain_result": drain_result,
        }
    if local_work:
        if _control_blocked(context, "local"):
            return {"ok": True, "decision": "control_attention"}
        rate_decision = _rate_limit_decision(context, rate_limit_runner, now=now)
        result = _run_local_drain(
            context,
            skip_publish=bool(
                rate_decision["skip"]
                and (
                    rate_decision.get("reason") != "search_rate_limit_floor"
                    or (rate_decision.get("rate_limit") or {}).get("core", {}).get("remaining", 0)
                    < context.daemon_config["min_core_remaining"]
                )
            ),
            child_runner=child_runner,
            now=now,
        )
        return {
            "ok": result.get("ok", False),
            "decision": "local_drain",
            "result": result,
            "rate_limit": rate_decision,
        }
    return {"ok": True, "decision": "idle"}


def _poll_background_lanes(context, *, now):
    # Admission can pause independently of supervision of children we own.
    for name, lane in (context.background_lanes or {}).items():
        result = lane.poll()
        if result is not None:
            _record_control_outcome(context, name, result, now=now)
            if name == "proposer":
                context.proposer_retry_at = time.monotonic() + (60 if result.get("ok") else 300)
            if name == "publish":
                context.publisher_retry_at = time.monotonic() + (5 if result.get("ok") else 30)
            if name == "scan" and context.scan_context_refresh:
                context.context_refresh_retry_at = time.monotonic() + max(
                    5 if result.get("ok") else 30, int(result.get("retry_after_seconds") or 0)
                )
                context.scan_context_refresh = False
            elif name == "scan":
                interval = max(
                    1, int(result.get("poll_interval_seconds") or context.daemon_config["github_poll_seconds"])
                )
                context.next_live_poll_at = _iso_after(now, interval)
            with closing(daemon_state.connect(context.db_path)) as conn, conn:
                daemon_state.record_event(
                    conn,
                    context.daemon_run_id,
                    name + "_completed",
                    "ok" if result.get("ok") else "failed",
                    result,
                    now=now,
                )


def _background_decision(context, *, now, child_runner=run_child_json):
    from robert_agent.delivery.application.submission import replay_pending_results

    _maybe_prune(context, now=now)
    if not context.dry_run:
        replay_pending_results(
            context.db_path, config=None if "local" in context.control_attention else context.runtime_config
        )
    lanes = context.background_lanes
    with closing(daemon_state.connect(context.db_path)) as conn:
        repo_ids = context.repo_ids or [context.repo_id]
        local_work = loop_engine.has_runnable_local_work(
            conn,
            repo_ids=repo_ids,
            config_result=context.runtime_config,
            now=now,
            consume_observations=True,
            include_publication=False,
        )
        pending_publish = any(delivery_queries.ready_actions(conn, 1, repo_id=repo_id) for repo_id in repo_ids)
        pending_publish = pending_publish or bool(
            issue_dispatch.pending(conn, context.runtime_config, remote=True, repo_ids=repo_ids)
        )
        if ((context.runtime_config or {}).get("tapd") or {}).get("enabled"):
            pending_publish = pending_publish or bool(db_read_notifications.find_pending_tapd(conn, now, 1))
        pending_publish = pending_publish or proposal_feedback.due(conn, context.runtime_config or {}, now)
        pending_delivery = bool(
            message_transport.configured(context.runtime_config)
            and execution_notifications.has_pending_local_delivery(conn, repo_ids, now, config=context.runtime_config)
        )
        if not pending_delivery and not context.dry_run:
            pending_delivery = receipt_notifications.has_due(conn, context.runtime_config, now, repo_ids=repo_ids)
        refresh_pending = wakeup.has_due_context_refresh(conn, repo_ids, now)
        proposer_due = (
            "proposer" in lanes
            and not context.dry_run
            and not local_work
            and time.monotonic() >= context.proposer_retry_at
            and proposal_scan.due(conn, context.runtime_config or {}, now)
        )
    due = context.startup_live_poll_pending or (
        context.next_live_poll_at is not None and _parse_time(now) >= _parse_time(context.next_live_poll_at)
    )
    if context.next_live_poll_at is None and not due:
        context.next_live_poll_at = _iso_after(now, context.daemon_config["github_poll_seconds"])
    command = [sys.executable, "-B", _script_path("runtime/scan.py"), "--config", context.config_path]
    refresh_due = refresh_pending and time.monotonic() >= context.context_refresh_retry_at
    if (due or refresh_due) and lanes["scan"].process is None and not _control_blocked(context, "scan"):
        context.scan_context_refresh = not due
        if context.scan_context_refresh:
            scan_command = command + ["--refresh-context"]
        else:
            scan_command = command
            context.startup_live_poll_pending = False
        lanes["scan"].start(scan_command, timeout_seconds=context.daemon_config["live_run_timeout_seconds"])
    if (
        (pending_publish or pending_delivery)
        and lanes["publish"].process is None
        and time.monotonic() >= context.publisher_retry_at
        and not _control_blocked(context, "publish")
    ):
        publish_command = command + ["--publish"]
        if context.dry_run:
            publish_command.append("--dry-run")
        lanes["publish"].start(publish_command, timeout_seconds=context.daemon_config["local_drain_timeout_seconds"])
    if proposer_due and lanes["proposer"].process is None and not _control_blocked(context, "proposer"):
        lanes["proposer"].start(command + ["--proposals"], timeout_seconds=600)
    if local_work:
        if _control_blocked(context, "local"):
            return {"ok": True, "decision": "control_attention"}
        result = _run_local_drain(context, skip_publish=True, child_runner=child_runner, now=now)
        return {"ok": result.get("ok", False), "decision": "local_drain", "result": result}
    return {"ok": True, "decision": "idle"}


def _record_runtime_tick(context, *, status="running", now=None):
    # This marker proves a controller opportunity, never task progress. Keep a
    # startup snapshot so an on-disk upgrade cannot relabel a running process.
    config = context.runtime_config
    if not config or not config.get("data_dir"):
        return
    from robert_agent.adapters.processes import runtime_identity

    observed_at = now or daemon_state.utc_now()
    if context.runtime_identity is None:
        with closing(daemon_state.connect(context.db_path)) as conn:
            started_at = daemon_state.started_at(conn, context.daemon_run_id)
        context.runtime_identity = runtime_identity.runtime_snapshot(
            run_id=context.daemon_run_id,
            started_at=started_at if started_at is not None else observed_at,
            manifest_path=config.get("supervision", {}).get("build_manifest"),
        )
    try:
        supervision_health.atomic_json(
            supervision_health.runtime_dir(config) / "daemon.json",
            {**context.runtime_identity, "observed_at": observed_at, "status": status, "lease_id": context.lease_id},
        )
    except OSError:
        print("Robert daemon: runtime identity marker unavailable", file=sys.stderr)


def _finish_context(context, status, *, summary=None, error=None, now=None):
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        daemon_state.release_daemon_lease(conn, context.lease_id, now=now)
        daemon_state.finish_daemon_run(
            conn,
            context.daemon_run_id,
            status,
            summary=summary,
            error=error,
            now=now,
        )
    _record_runtime_tick(context, status=status, now=now)


def _heartbeat(context, now=None):
    ttl_seconds = _lease_ttl_seconds(context.daemon_config)
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        daemon_state.heartbeat_daemon_lease(conn, context.lease_id, ttl_seconds, now=now)
    _record_runtime_tick(context, now=now)


def _resident_loop(
    context,
    *,
    listener_factory=wakeup_notifier.WakeupListener,
    sleeper=_stop_aware_sleep,
):
    global _STOP_REQUESTED
    _STOP_REQUESTED = False
    _install_stop_handlers(context.db_path)
    listener = None
    from robert_agent.runtime.control import ControlLane, recover

    recovery = recover(
        context.db_path, scope_key=_daemon_resource_key(context.runtime_config), current_owner=context.daemon_run_id
    )
    if recovery["unscoped_children"]:
        _finish_context(
            context,
            "failed",
            error={
                "reason_code": "control_child_attention",
                "safe_error": "Previous control child ownership needs inspection",
            },
        )
        return {"ok": False, "status": "attention", "safe_error": "Previous control child ownership needs inspection"}
    for lane in recovery["blocked_lanes"]:
        _record_control_outcome(
            context,
            lane,
            {
                "ok": False,
                "status": "attention",
                "cause_status": "control_child_attention",
                "safe_error": f"Previous {lane} child ownership needs inspection",
                "required_action": "Inspect the previous control child and confirm its exit, then restart the daemon.",
            },
        )
    context.background_lanes = {
        name: ControlLane(context.db_path, name, context.daemon_run_id) for name in ("scan", "publish")
    }
    proposer = (context.runtime_config or {}).get("proposer", {})
    if proposer.get("enabled") and not proposer.get("schedule", {}).get("enabled") and not context.dry_run:
        context.background_lanes["proposer"] = ControlLane(context.db_path, "proposer", context.daemon_run_id)
    try:
        try:
            listener = listener_factory(context.db_path)
        except OSError as exc:
            with closing(daemon_state.connect(context.db_path)) as conn, conn:
                daemon_state.record_event(
                    conn,
                    context.daemon_run_id,
                    "wakeup_listener_unavailable",
                    "degraded",
                    {"safe_error": str(exc)},
                )
        else:
            with closing(daemon_state.connect(context.db_path)) as conn, conn:
                daemon_state.record_event(
                    conn,
                    context.daemon_run_id,
                    "wakeup_listener_started",
                    "ok",
                    {"path": str(getattr(listener, "path", ""))},
                )
        while not _STOP_REQUESTED:
            result = run_once_decision(context)
            _wait_for_next_decision(
                context,
                result,
                listener=listener,
                sleeper=sleeper,
            )
            _heartbeat(context)
    finally:
        stopped = [lane.stop() for lane in context.background_lanes.values()]
        cleanup_proven = all(stopped) and recovery["ok"]
        context.background_lanes = None
        if listener is not None:
            listener.close()
    with closing(daemon_state.connect(context.db_path)) as conn, conn:
        daemon_state.record_event(
            conn,
            context.daemon_run_id,
            "daemon_stopping",
            "ok",
            {},
        )
    status = "stopped" if cleanup_proven else "attention"
    _finish_context(
        context,
        "stopped" if cleanup_proven else "failed",
        summary={"reason": "signal" if cleanup_proven else "control_child_attention", "cleanup_proven": cleanup_proven},
    )
    return {"ok": cleanup_proven, "status": status, "daemon_run_id": context.daemon_run_id}


def run_daemon(
    config_path,
    workflow_path=None,
    *,
    dry_run=False,
    once=False,
    wait_for_lease=False,
    child_runner=run_child_json,
    rate_limit_runner=subprocess.run,
    now=None,
):
    global _STOP_REQUESTED
    _STOP_REQUESTED = False
    wait_for_lease = wait_for_lease and not once
    if wait_for_lease:
        _install_stop_handlers(validate_config.validate_config(config_path, skip_external=True).get("db_path") or "")
    while True:
        context, error = _load_context(
            config_path,
            workflow_path=workflow_path,
            dry_run=dry_run,
            now=now,
        )
        if not (wait_for_lease and error and error.get("status") == "skipped_active_daemon"):
            break
        # A killed daemon cannot release its lease. Exiting 0 here makes
        # supervisord give up (FATAL) and systemd never restart, so a service
        # instance waits in-process until the holder heartbeats or it expires.
        expires_at = (error.get("lease") or {}).get("expires_at")
        remaining = (_parse_time(expires_at) - _parse_time(daemon_state.utc_now())).total_seconds() if expires_at else 0
        _stop_aware_sleep(min(LEASE_WAIT_MAX_SLICE_SECONDS, max(STOP_SLEEP_SLICE_SECONDS, remaining)))
        if _STOP_REQUESTED:
            return {"ok": True, "status": "stopped_waiting_for_lease", "lease": error.get("lease")}
    if error:
        return error
    try:
        if once:
            result = run_once_decision(
                context,
                now=now,
                child_runner=child_runner,
                rate_limit_runner=rate_limit_runner,
            )
            _finish_context(context, "stopped", summary=result, now=now)
            return {**result, "status": "stopped", "daemon_run_id": context.daemon_run_id}
        return _resident_loop(context)
    except Exception as exc:
        error_payload = {
            "status": "failed",
            "safe_error": str(exc),
            "error_type": type(exc).__name__,
        }
        _finish_context(context, "failed", error=error_payload, now=now)
        return {"ok": False, **error_payload}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--workflow", help="Compatibility path check. The Python runtime defines the workflow.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--wait-for-lease",
        action="store_true",
        help="wait for another daemon's lease instead of exiting (service managers)",
    )
    args = parser.parse_args(argv)
    result = run_daemon(
        args.config,
        workflow_path=args.workflow,
        dry_run=args.dry_run,
        once=args.once,
        wait_for_lease=args.wait_for_lease,
    )
    return emit(result, 0 if result.get("ok") else 3)


if __name__ == "__main__":
    raise SystemExit(main())
