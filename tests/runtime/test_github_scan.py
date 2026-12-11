import time
from robert_agent.adapters.github import client as github_client
from robert_agent.adapters.github import read as github_read
from robert_agent.work import source_policy as source_policy
from robert_agent.adapters.github import recording as github_recording
from robert_agent.delivery.application import lane as delivery_lane
from robert_agent.adapters.github import budget as github_budget
from robert_agent.work.application import synchronization as synchronization
from robert_agent.work import scan_batches as scan_batches
from robert_agent.adapters.github import sources as github_sources
from tests import support  # noqa: F401
from contextlib import closing
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from robert_agent.persistence import errors as db_errors
from robert_agent.persistence.schema import database as storage
from robert_agent.adapters.processes import worker
from robert_agent.execution.application import dispatch as dispatch_queue
from robert_agent.application import repository_cycle


class ScanEntrypointTests(unittest.TestCase):
    def test_busy_scan_is_deferred_without_latching_the_lane(self):
        from robert_agent.runtime import daemon, scan

        context = daemon.DaemonContext(
            "fixture", None, Path("unused"), "repo", 1, {"local_poll_seconds": 5}, "owner", "lease"
        )
        with (
            mock.patch.object(synchronization, "scan", side_effect=db_errors.OperationalError("database is locked")),
            mock.patch.object(scan, "emit", return_value=3) as emit,
        ):
            self.assertEqual(scan.main(["--config", "fixture.json"]), 3)
        result, code = emit.call_args.args
        self.assertEqual(code, 3)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "database_busy")
        self.assertEqual(result["poll_interval_seconds"], 30)
        start = time.monotonic()
        for _ in range(4):
            daemon._record_control_outcome(context, "scan", result)
        self.assertGreaterEqual(context.control_retry_at["scan"], start + 30)
        self.assertNotIn("scan", context.control_attention)
        self.assertEqual(context.control_failures.get("scan", 0), 0)

    def test_other_scan_database_errors_still_fail(self):
        from robert_agent.runtime import scan

        with (
            mock.patch.object(synchronization, "scan", side_effect=db_errors.OperationalError("disk I/O error")),
            self.assertRaisesRegex(db_errors.OperationalError, "disk I/O error"),
        ):
            scan.main(["--config", "fixture.json"])

    def test_scan_and_publish_flags_dispatch_to_their_use_cases(self):
        from robert_agent.runtime import scan

        for flags, expected in (([], "scan"), (["--publish", "--dry-run"], "publish")):
            with (
                self.subTest(flags=flags),
                mock.patch.object(synchronization, "scan", return_value={"ok": True}) as synchronize,
                mock.patch.object(delivery_lane, "publish", return_value={"ok": True}) as publish,
                mock.patch.object(scan, "emit", return_value=0),
            ):
                self.assertEqual(scan.main(["--config", "fixture.json", *flags]), 0)
                if expected == "scan":
                    synchronize.assert_called_once_with("fixture.json", refresh_context=False)
                    publish.assert_not_called()
                else:
                    publish.assert_called_once_with("fixture.json", dry_run=True)
                    synchronize.assert_not_called()


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "state.sqlite3"
        storage.init_database(self.db)

    def test_failed_route_batch_survives_and_retries_without_remote_reads(self):
        scan_batches.save_batch(self.db, "repo", "context", [{"id": "one"}], [], now=100)
        batch = scan_batches.next_batch(self.db, "repo", now=100)
        self.assertEqual(batch["raw_events"], [{"id": "one"}])
        scan_batches.finish_batch(self.db, batch["batch_id"], success=False, now=100)
        self.assertIsNone(scan_batches.next_batch(self.db, "repo", now=101))
        self.assertEqual(scan_batches.next_batch(self.db, "repo", now=131)["batch_id"], batch["batch_id"])
        scan_batches.finish_batch(self.db, batch["batch_id"], success=True, now=131)
        self.assertIsNone(scan_batches.next_batch(self.db, "repo", now=132))

    def test_new_batch_does_not_overwrite_unseen_events(self):
        scan_batches.save_batch(self.db, "repo", "context", [{"id": "one"}], [], now=100)
        scan_batches.save_batch(self.db, "repo", "context", [{"id": "two"}], [], now=101)
        first = scan_batches.next_batch(self.db, "repo", now=102)
        self.assertEqual(first["raw_events"], [{"id": "one"}])
        scan_batches.finish_batch(self.db, first["batch_id"], success=True, now=102)
        self.assertEqual(scan_batches.next_batch(self.db, "repo", now=102)["raw_events"], [{"id": "two"}])

    def test_replay_missing_remote_response_never_falls_through(self):
        from robert_agent.adapters.github.recording import ReplayRunner

        with mock.patch("subprocess.run", side_effect=AssertionError("network called")):
            with self.assertRaises(subprocess.CalledProcessError):
                ReplayRunner([])(["gh", "api", "repos/example/repo/issues/1"], check=True)

    def test_open_pr_reconcile_does_not_fetch_pull_details(self):
        calls = []

        def runner(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps({"state": "open"}), "")

        result = github_sources.read_source_state("example/repo", "pull_request", 1, runner)
        self.assertEqual(result["state"], "open")
        self.assertEqual(len(calls), 1)

    def test_old_batch_uses_latest_remote_state(self):
        key = github_client.command_key(["gh", "api", "repos/example/repo/issues/1"])
        scan_batches.save_batch(self.db, "repo", "context", [{"id": "one"}], {key: '{"state":"open"}'}, now=100)
        scan_batches.save_batch(self.db, "repo", "context", [], {key: '{"state":"closed"}'}, now=101)
        batch = scan_batches.next_batch(self.db, "repo", now=102)
        response = github_recording.ReplayRunner(batch["responses"])(["gh", "api", "repos/example/repo/issues/1"])
        self.assertEqual(json.loads(response.stdout)["state"], "closed")

    def test_owned_background_process_does_not_hold_local_database(self):
        import sys
        import time
        from robert_agent.runtime.control import ControlLane

        lane = ControlLane(self.db, "scan", "test-owner")
        self.assertTrue(lane.start([sys.executable, "-c", "import time; time.sleep(30)"], timeout_seconds=40))
        self.addCleanup(lane.stop)
        self.assertIsNone(lane.poll())
        scan_batches.save_batch(self.db, "repo", "context", [{"id": "ready"}], [], now=100)
        started = time.monotonic()
        batch = scan_batches.next_batch(self.db, "repo", now=100)
        scan_batches.finish_batch(self.db, batch["batch_id"], success=True, now=100)
        self.assertLess(time.monotonic() - started, 2)
        self.assertIsNone(lane.poll())
        self.assertTrue(lane.stop())

    def test_new_read_failure_invalidates_old_success(self):
        key = github_client.command_key(["gh", "api", "repos/example/repo/issues/1"])
        scan_batches.save_batch(self.db, "repo", "context", [{"id": "one"}], {key: '{"state":"open"}'}, now=100)
        scan_batches.save_batch(self.db, "repo", "context", [], {key: None}, now=101)
        batch = scan_batches.next_batch(self.db, "repo", now=102)
        with self.assertRaises(subprocess.CalledProcessError):
            github_recording.ReplayRunner(batch["responses"])(["gh", "api", "repos/example/repo/issues/1"], check=True)

    def test_same_pending_batch_coalesces_and_context_change_waits_for_refresh(self):
        event = {"id": "one", "number": 7, "source_type": "issue"}
        first = scan_batches.save_batch(self.db, "repo", "old", [event], {}, now=100)
        self.assertEqual(scan_batches.save_batch(self.db, "repo", "old", [event], {}, now=101), first)
        self.assertIsNone(scan_batches.next_batch(self.db, "repo", context="new", now=102))
        fresh = scan_batches.save_batch(self.db, "repo", "new", [], {}, now=103, complete_sources=[("issue", 7)])
        scan_batches.finish_batch(self.db, fresh, success=True, now=104)
        self.assertEqual(scan_batches.next_batch(self.db, "repo", now=104)["raw_events"], [event])

    def test_spawn_failure_closes_handles_and_cancels_starting_row(self):
        from robert_agent.runtime.control import ControlLane
        import sqlite3

        lane = ControlLane(self.db, "scan", "owner")
        with mock.patch("subprocess.Popen", side_effect=OSError("spawn failed")):
            with self.assertRaises(OSError):
                lane.start(["invalid"], timeout_seconds=10)
        self.assertIsNone(lane.output)
        self.assertIsNone(lane.error)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT status FROM github_control_children").fetchone()[0], "stopped")

    def test_recovery_ignores_other_scope_and_live_owner(self):
        from robert_agent.runtime import control as control_lane
        from robert_agent.execution import runtime_state as daemon_state
        import sqlite3

        with closing(sqlite3.connect(self.db)) as conn, conn:
            for owner, scope, when, ttl in [
                ("other", "other-scope", "2020-01-01T00:00:00+00:00", 1),
                ("healthy", "current-scope", "2099-01-01T00:00:00+00:00", 99999),
            ]:
                daemon_state.start_daemon_run(conn, config_path="/config", owner_id=owner, now=when)
                daemon_state.acquire_daemon_lease(conn, resource_key=scope, owner_id=owner, ttl_seconds=ttl, now=when)
                conn.execute(
                    "INSERT INTO github_control_children VALUES (?,?,?,'{}','running')", (owner, owner, "scan")
                )
        with mock.patch.object(
            control_lane.worker_identity,
            "terminate_recorded_identity",
            side_effect=AssertionError("must not stop healthy/unrelated child"),
        ):
            self.assertTrue(control_lane.recover(self.db, scope_key="current-scope", current_owner="new")["ok"])

    def test_real_local_routing_and_finalization_while_scanner_is_running(self):
        import sqlite3
        import sys
        from tests.support.repository_cycle import RepositoryCycleFixture
        from robert_agent.runtime import cycle as run_once
        from robert_agent.configuration import command as validate_config
        from robert_agent.work import repositories as work_repositories
        from robert_agent.runtime.control import ControlLane
        from robert_agent.delivery.application import submission as worker_result

        fixture = RepositoryCycleFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = validate_config.validate_config(fixture.config_path, skip_external=True)
        db = config["db_path"]
        storage.init_database(db)
        with closing(sqlite3.connect(db)) as conn, conn:
            repo_id = work_repositories.upsert_repo(conn, config["repos"][0])
        lane = ControlLane(db, "scan", "test-owner")
        lane.start([sys.executable, "-c", "import time; time.sleep(30)"], timeout_seconds=40)
        self.addCleanup(lane.stop)
        publisher_lane = ControlLane(db, "publish", "test-owner")
        publisher_lane.start([sys.executable, "-c", "import time; time.sleep(30)"], timeout_seconds=40)
        self.addCleanup(publisher_lane.stop)
        event = {
            "id": "analysis-one",
            "number": 123,
            "source_type": "issue",
            "event_type": "comment",
            "actor_login": "wklken",
            "body": "@robert-bot please analyze this",
            "intent": "analysis",
            "state": "open",
            "url": "https://github.com/example/backend/issues/123",
        }
        reads = {github_client.command_key(["gh", "api", "repos/example/backend/issues/123"]): '{"state":"open"}'}
        scan_batches.save_batch(db, repo_id, synchronization.context_digest(config["repos"][0], []), [event], reads)
        launched = []

        def launch(**kwargs):
            launched.append(kwargs["task_id"])
            return {
                "ok": True,
                "status": "running",
                "task_id": kwargs["task_id"],
                "attempt_id": kwargs["attempt_id"],
                "pid": None,
                "command": ["mock"],
            }

        with mock.patch.object(worker, "dispatch_worker", side_effect=launch):
            first = run_once.run_once(
                fixture.config_path, dry_run=False, skip_external=True, skip_publish=True, consume_observations=True
            )
        self.assertTrue(first["ok"], first)
        self.assertEqual(len(launched), 1)
        self.assertIsNone(lane.poll())
        with closing(sqlite3.connect(db)) as conn, conn:
            task, attempt = conn.execute("SELECT task_id,attempt_id FROM attempts").fetchone()
        payload = {
            "task_id": task,
            "attempt_id": attempt,
            "output_type": "comment_analysis",
            "submission": {
                "planned_github_actions": [{"type": "comment", "target_url": event["url"], "body": "Ready"}],
                "consumed_event_fingerprints": ["comment:analysis-one"],
                "verification": [],
                "used_skills": [],
                "handoff": "ready",
            },
        }
        self.assertTrue(worker_result.record_result(db, payload)["ok"])
        run_once.run_once(
            fixture.config_path, dry_run=False, skip_external=True, skip_publish=True, consume_observations=True
        )
        with closing(sqlite3.connect(db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT audit_status FROM github_actions").fetchone()[0], "accepted")
            # Publisher completion is already recorded; local completion must
            # proceed without invoking publication from this drain.
            conn.execute("UPDATE github_actions SET publish_status='published'")
            from robert_agent.runtime import loop as loop_engine

            self.assertTrue(loop_engine.has_runnable_local_work(conn, repo_id=repo_id))
        second = run_once.run_once(
            fixture.config_path, dry_run=False, skip_external=True, skip_publish=True, consume_observations=True
        )
        self.assertTrue(second["ok"], second)
        with closing(sqlite3.connect(db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT lifecycle FROM tasks").fetchone()[0], "completed")
        self.assertIsNone(lane.poll())
        self.assertTrue(lane.stop())
        self.assertIsNone(publisher_lane.poll())
        self.assertTrue(publisher_lane.stop())

    def test_effective_global_review_config_changes_context(self):
        from robert_agent.configuration import routes as route_config

        repo = {"full_name": "example/backend", "github_account": "bot"}
        with mock.patch.object(
            route_config,
            "resolve_route_config",
            return_value={
                "multi_agent_review": {"enabled": True, "workers": ["a", "b"], "author_allowlist": ["alice"]}
            },
        ):
            first = synchronization.context_digest(repo, [], config={})
        with mock.patch.object(
            route_config,
            "resolve_route_config",
            return_value={"multi_agent_review": {"enabled": True, "workers": ["a", "b"], "author_allowlist": ["bob"]}},
        ):
            self.assertNotEqual(first, synchronization.context_digest(repo, [], config={}))

    def test_refresh_retains_unconsumed_identity_and_rechecks_trigger(self):
        repo = {"full_name": "example/backend", "github_account": "bot", "trusted_actors": ["new-user"]}
        old = {
            "id": "old",
            "event_type": "notification",
            "number": 7,
            "source_type": "issue",
            "actor_login": "removed-user",
            "trusted_trigger_found": True,
            "body": "@bot old request",
        }
        new = {**old, "id": "new", "actor_login": "new-user"}
        events = source_policy.refresh_pending_events([new], [old], {("issue", 7)}, repo)
        self.assertEqual({event["id"] for event in events}, {"old", "new"})
        self.assertFalse(next(event for event in events if event["id"] == "old")["trusted_trigger_found"])

    def test_ready_repo_dispatches_before_next_local_repo_pipeline(self):
        import yaml
        from tests.support.repository_cycle import RepositoryCycleFixture
        from robert_agent.runtime import cycle as run_once

        fixture = RepositoryCycleFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = yaml.safe_load(fixture.config_path.read_text())
        second = {**config["repos"][0], "full_name": "example/second"}
        config["repos"].append(second)
        fixture.config_path.write_text(yaml.safe_dump(config))
        from robert_agent.runtime import loop
        from robert_agent.work import wakeup
        import sqlite3

        db_path, _ = loop.load_config_scope(fixture.config_path, skip_external=True)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            from robert_agent.work import repositories

            for repo in config["repos"]:
                repo_id = repositories.upsert_repo(
                    conn,
                    {
                        "full_name": repo["full_name"],
                        "github_account": repo["github_account"],
                        "repo_root": repo["checkout"],
                        "worktree_root": repo["worktrees"],
                        "default_base_branch": repo["default_branch"],
                    },
                )
                wakeup.request_wakeup(conn, repo_id=repo_id, reason="manual_operator_request", dedupe_key="ordering")
        original = repository_cycle.run_repo_pipeline
        order = []

        def pipeline(*args, **kwargs):
            order.append(kwargs["repo"]["full_name"])
            result = original(*args, **kwargs)
            if len(order) == 1:
                kwargs["dispatch_queue"].append({"sentinel": True})
            return result

        def dispatch(*args, **kwargs):
            if args[2]:
                order.append("dispatched")
            return []

        with (
            mock.patch.object(repository_cycle, "run_repo_pipeline", side_effect=pipeline),
            mock.patch.object(dispatch_queue, "dispatch_queued", side_effect=dispatch),
        ):
            result = run_once.run_once(
                fixture.config_path, skip_external=True, skip_publish=True, consume_observations=True, dry_run=True
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(order, ["example/backend", "dispatched", "example/second"])

    def test_old_remote_safety_read_expires_even_while_batch_is_pending(self):
        key = github_client.command_key(["gh", "api", "repos/example/repo/issues/1"])
        scan_batches.save_batch(self.db, "repo", "context", [{"id": "one"}], {key: '{"state":"open"}'}, now=100)
        batch = scan_batches.next_batch(self.db, "repo", now=4000)
        with self.assertRaises(subprocess.CalledProcessError):
            github_recording.ReplayRunner(batch["responses"])(["gh", "api", "repos/example/repo/issues/1"], check=True)

    def test_core_quota_floor_uses_reset_before_retrying(self):
        session = mock.Mock()
        session.poll_interval_seconds = None
        config = {"daemon": {"min_core_remaining": 500, "min_search_remaining": 10}}
        with (
            mock.patch.object(
                github_client,
                "read_json",
                return_value={"resources": {"core": {"remaining": 3, "reset": 1500}, "search": {"remaining": 30}}},
            ),
            mock.patch.object(time, "time", return_value=1000),
        ):
            self.assertFalse(github_budget.budget(session, config))
        self.assertEqual(session.poll_interval_seconds, 500)

    def test_background_decision_drains_while_remote_lanes_are_busy(self):
        from types import SimpleNamespace
        from tests.support.retention import RetentionFixture, NOW
        from robert_agent.runtime import daemon

        fixture = RetentionFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        context = fixture.context
        scan = SimpleNamespace(process=object(), poll=mock.Mock(return_value=None), start=mock.Mock())
        publish = SimpleNamespace(process=object(), poll=mock.Mock(return_value=None), start=mock.Mock())
        context.background_lanes = {"scan": scan, "publish": publish}
        context.startup_live_poll_pending = True
        with (
            mock.patch.dict("os.environ", {"ROBERT_NOTIFICATION_COMMAND": "configured-but-not-run"}),
            mock.patch.object(daemon, "_maybe_prune"),
            mock.patch.object(daemon.loop_engine, "has_runnable_local_work", return_value=True),
            mock.patch.object(daemon, "_run_local_drain", return_value={"ok": True}) as drain,
        ):
            result = daemon.run_once_decision(context, now=NOW)
        self.assertEqual(result["decision"], "local_drain")
        self.assertTrue(drain.call_args.kwargs["skip_publish"])
        scan.start.assert_not_called()
        publish.start.assert_not_called()

    def test_context_refresh_does_not_advance_the_notification_poll_interval(self):
        from types import SimpleNamespace
        from tests.support.retention import RetentionFixture, NOW
        from robert_agent.runtime import daemon
        from robert_agent.work import wakeup

        fixture = RetentionFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        context = fixture.context
        context.startup_live_poll_pending = False
        scan = SimpleNamespace(
            process=None, poll=mock.Mock(return_value={"ok": True, "poll_interval_seconds": 90}), start=mock.Mock()
        )
        publish = SimpleNamespace(process=None, poll=mock.Mock(return_value=None), start=mock.Mock())
        context.background_lanes = {"scan": scan, "publish": publish}
        with fixture.connect() as conn:
            wakeup.request_wakeup(
                conn,
                repo_id="repo",
                reason="manual_operator_request",
                dedupe_key="refresh",
                metadata={"kind": "github_context_refresh"},
                now=NOW,
            )
        with (
            mock.patch.object(daemon, "_maybe_prune"),
            mock.patch.object(daemon.loop_engine, "has_runnable_local_work", return_value=False),
        ):
            daemon.run_once_decision(context, now=NOW)
        self.assertEqual(context.next_live_poll_at, "2026-10-23T00:01:30+00:00")
        self.assertIn("--refresh-context", scan.start.call_args.args[0])

    def test_retention_keeps_lease_until_owned_control_children_stop(self):
        from tests.support.retention import RetentionFixture, NOW, OLD
        from robert_agent.operations import retention

        fixture = RetentionFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with fixture.connect() as conn:
            conn.execute("UPDATE daemon_runs SET status='stopped'")
            conn.execute("UPDATE leases SET status='released',released_at=?", (OLD,))
            conn.execute("INSERT INTO github_control_children VALUES ('child','daemon','scan','{}','running')")
        result = retention.prune_database(fixture.db, apply=True, now=NOW)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["counts"]["leases"], 0)
        with fixture.connect() as conn:
            conn.execute("UPDATE github_control_children SET status='stopped'")
        result = retention.prune_database(fixture.db, apply=True, now=NOW)
        self.assertEqual(result["counts"]["leases"], 1)

    def test_scan_failure_preserves_new_safety_read_over_old_success(self):
        from tests.support.repository_cycle import RepositoryCycleFixture
        from robert_agent.configuration import command as validate_config
        from robert_agent.work import repositories as work_repositories

        fixture = RepositoryCycleFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = validate_config.validate_config(fixture.config_path, skip_external=True)
        db = config["db_path"]
        storage.init_database(db)
        import sqlite3

        with closing(sqlite3.connect(db)) as conn, conn:
            repo_id = work_repositories.upsert_repo(conn, config["repos"][0])
        event = {"id": "old", "number": 7, "source_type": "issue", "event_type": "comment"}
        key = github_client.command_key(["gh", "api", "repos/example/backend/issues/7"])
        scan_batches.save_batch(db, repo_id, "context", [event], {key: '{"state":"open"}'})
        session = mock.Mock(
            side_effect=lambda args, **kwargs: subprocess.CompletedProcess(args, 0, '{"state":"closed"}', "")
        )
        session.metrics.return_value = {"errors": 0}
        session.collect_events.side_effect = subprocess.CalledProcessError(1, ["gh", "search"])
        with self.assertRaises(subprocess.CalledProcessError):
            synchronization.scan_repo(config, config["repos"][0], session, [])
        # Failed refresh now backs off, but its newer safety observation is
        # available when that retry becomes due.
        import time

        batch = scan_batches.next_batch(db, repo_id, now=time.time() + 31)
        self.assertEqual(json.loads(batch["responses"][key])["state"], "closed")

    def test_context_refresh_uses_cached_hints_without_repolling_notifications(self):
        from tests.support import repository_cycle as fixtures
        from robert_agent.configuration import command as validate_config
        from robert_agent.work import wakeup
        from robert_agent.work import repositories as work_repositories

        fixture = fixtures.RepositoryCycleFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = validate_config.validate_config(fixture.config_path, skip_external=True)
        storage.init_database(config["db_path"])
        import sqlite3

        with closing(sqlite3.connect(config["db_path"])) as conn, conn:
            repo_id = work_repositories.upsert_repo(conn, config["repos"][0])
            wakeup.request_wakeup(
                conn,
                repo_id=repo_id,
                reason="manual_operator_request",
                dedupe_key="refresh",
                metadata={"kind": "github_context_refresh"},
            )
        session = mock.Mock()
        session.poll_interval_seconds = None
        session.metrics.return_value = {}
        session.cached_notifications.return_value = {"example/backend": [{"id": "hint"}]}
        with (
            mock.patch.object(github_read, "GitHubReadSession", return_value=session),
            mock.patch.object(github_budget, "budget", return_value=True),
            mock.patch.object(synchronization, "scan_repo", return_value="batch") as scan,
        ):
            result = synchronization.scan(fixture.config_path, refresh_context=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["context_refresh"])
        self.assertEqual(scan.call_args.args[-1], [{"id": "hint"}])
        session.collect_notifications.assert_not_called()

    def test_deadlines_escape_budget_notifications_repository_and_publisher(self):
        from tests.support import repository_cycle as fixtures
        from robert_agent.foundation.commands import ControlDeadlineExceeded

        fixture = fixtures.RepositoryCycleFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        failure = ControlDeadlineExceeded("read", 0)
        for phase in ("budget", "notifications", "repo", "publish"):
            with self.subTest(phase=phase):
                session = mock.Mock()
                session.metrics.return_value = {}
                session.collect_notifications.return_value = {}
                if phase == "notifications":
                    session.collect_notifications.side_effect = failure
                with (
                    mock.patch.object(github_read, "GitHubReadSession", return_value=session),
                    mock.patch.object(
                        github_budget,
                        "budget",
                        side_effect=failure if phase in ("budget", "publish") else None,
                        return_value=True,
                    ),
                    mock.patch.object(synchronization, "scan_repo", side_effect=failure if phase == "repo" else None),
                    self.assertRaises(ControlDeadlineExceeded),
                ):
                    if phase == "publish":
                        delivery_lane.publish(fixture.config_path)
                    else:
                        synchronization.scan(fixture.config_path)

    def test_slow_repository_cannot_consume_the_entire_scan_deadline(self):
        from tests.support import repository_cycle as fixtures
        from robert_agent.foundation.commands import run_command
        import os
        import yaml

        fixture = fixtures.RepositoryCycleFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = yaml.safe_load(fixture.config_path.read_text())
        config["repos"].append({**config["repos"][0], "full_name": "example/healthy"})
        fixture.config_path.write_text(yaml.safe_dump(config))
        now = 100.0
        visited = []

        def remote(command, *, timeout):
            nonlocal now
            if command[0] == "example/backend":
                now += timeout
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0)

        def scan_repo(config, repo, session, hints):
            name = repo["full_name"]
            visited.append(name)
            run_command([name], runner=remote)
            return "healthy-batch"

        session = mock.Mock()
        session.metrics.return_value = {}
        session.collect_notifications.return_value = {}
        session.poll_interval_seconds = None
        with (
            mock.patch.dict(os.environ, {"_ROBERT_CONTROL_DEADLINE": "160"}),
            mock.patch.object(time, "monotonic", side_effect=lambda: now),
            mock.patch.object(github_read, "GitHubReadSession", return_value=session),
            mock.patch.object(github_budget, "budget", return_value=True),
            mock.patch.object(synchronization, "scan_repo", side_effect=scan_repo),
        ):
            result = synchronization.scan(fixture.config_path)

        self.assertEqual(visited, ["example/backend", "example/healthy"])
        self.assertEqual(result["failure_scope"], "repository")
        self.assertEqual(result["batch_count"], 1)
        self.assertEqual(result["failures"], [{"repo": "example/backend", "reason": "repository_scan_timeout"}])

    def test_slow_repository_gets_a_larger_budget_on_a_later_scan(self):
        from tests.support import repository_cycle as fixtures
        from robert_agent.foundation.commands import run_command
        import os
        import yaml

        fixture = fixtures.RepositoryCycleFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = yaml.safe_load(fixture.config_path.read_text())
        config["repos"].append({**config["repos"][0], "full_name": "example/healthy"})
        fixture.config_path.write_text(yaml.safe_dump(config))
        elapsed = 0.0
        completed = []

        def remote(command, *, timeout):
            nonlocal elapsed
            duration = 37 if command[0] == "example/backend" else 1
            elapsed += min(duration, timeout)
            if duration > timeout:
                raise subprocess.TimeoutExpired(command, timeout)
            completed.append(command[0])
            return subprocess.CompletedProcess(command, 0)

        def scan_repo(_config, repo, _session, _hints):
            name = repo["full_name"]
            run_command([name], runner=remote)
            return name

        session = mock.Mock()
        session.metrics.return_value = {}
        session.collect_notifications.return_value = {}
        session.poll_interval_seconds = None
        with (
            mock.patch.dict(os.environ, {"_ROBERT_CONTROL_DEADLINE": "60"}),
            mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
            mock.patch.object(github_read, "GitHubReadSession", return_value=session),
            mock.patch.object(github_budget, "budget", return_value=True),
            mock.patch.object(synchronization, "scan_repo", side_effect=scan_repo),
        ):
            first = synchronization.scan(fixture.config_path)
            elapsed = 0
            second = synchronization.scan(fixture.config_path)

        self.assertEqual(first["failures"], [{"repo": "example/backend", "reason": "repository_scan_timeout"}])
        self.assertEqual(first["batch_count"], 1)
        self.assertEqual(second["failures"], [])
        self.assertEqual(second["batch_count"], 2)
        self.assertEqual(completed, ["example/healthy", "example/healthy", "example/backend"])

    def test_spare_time_resumes_a_timed_out_repository_after_other_work(self):
        import os
        from tests.support.repository_cycle import RepositoryCycleFixture
        from robert_agent.foundation.commands import ScopedDeadlineExceeded, run_command
        import yaml

        fixture = RepositoryCycleFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = yaml.safe_load(fixture.config_path.read_text())
        config["repos"].append({**config["repos"][0], "full_name": "example/quiet"})
        fixture.config_path.write_text(yaml.safe_dump(config))
        elapsed = 0.0
        visited = []

        def read(args, *, timeout):
            nonlocal elapsed
            remaining_work = (18 if elapsed == 0 else 5) if args[0] == "example/backend" else 1
            elapsed += min(remaining_work, timeout)
            if remaining_work > timeout:
                raise subprocess.TimeoutExpired(args, timeout)
            return subprocess.CompletedProcess(args, 0)

        def scan_repo(_config, repo, _session, _hints):
            name = repo["full_name"]
            visited.append(name)
            try:
                run_command([name], runner=read)
            except ScopedDeadlineExceeded as exc:
                raise synchronization._RepositoryScanTimeout(exc, "priority-batch") from exc
            return name

        session = mock.Mock()
        session.metrics.return_value = {}
        session.collect_notifications.return_value = {}
        session.poll_interval_seconds = None
        with (
            mock.patch.dict(os.environ, {"_ROBERT_CONTROL_DEADLINE": "35"}),
            mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
            mock.patch.object(github_read, "GitHubReadSession", return_value=session),
            mock.patch.object(github_budget, "budget", return_value=True),
            mock.patch.object(synchronization, "scan_repo", side_effect=scan_repo),
        ):
            result = synchronization.scan(fixture.config_path)

        self.assertEqual(visited, ["example/backend", "example/quiet", "example/backend"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["batch_count"], 2)

    def test_refresh_completion_preserves_poll_schedule_and_applies_its_retry_gate(self):
        from types import SimpleNamespace
        from tests.support import retention as fixtures
        from robert_agent.runtime import daemon
        from robert_agent.work import wakeup

        for ok, retry_after, delay in ((True, 0, 5), (False, 0, 30), (False, 600, 600)):
            with self.subTest(ok=ok, retry_after=retry_after):
                fixture = fixtures.RetentionFixture()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                context = fixture.context
                context.startup_live_poll_pending = False
                context.next_live_poll_at = "2099-01-01T00:00:00+00:00"
                context.scan_context_refresh = True
                scan = SimpleNamespace(
                    process=None,
                    start=mock.Mock(),
                    poll=mock.Mock(
                        return_value={
                            "ok": ok,
                            "context_refresh": True,
                            "poll_interval_seconds": 60,
                            "retry_after_seconds": retry_after,
                        }
                    ),
                )
                context.background_lanes = {
                    "scan": scan,
                    "publish": SimpleNamespace(process=None, start=mock.Mock(), poll=mock.Mock(return_value=None)),
                }
                with fixture.connect() as conn:
                    wakeup.request_wakeup(
                        conn,
                        repo_id="repo",
                        reason="manual_operator_request",
                        dedupe_key="refresh",
                        metadata={"kind": "github_context_refresh"},
                        now=fixtures.NOW,
                    )
                with (
                    mock.patch.object(daemon, "_maybe_prune"),
                    mock.patch.object(daemon.time, "monotonic", return_value=100),
                    mock.patch.object(daemon.loop_engine, "has_runnable_local_work", return_value=False),
                ):
                    daemon.run_once_decision(context, now=fixtures.NOW)
                self.assertEqual(context.next_live_poll_at, "2099-01-01T00:00:00+00:00")
                self.assertFalse(context.scan_context_refresh)
                self.assertEqual(context.context_refresh_retry_at, 100 + delay)
                scan.start.assert_not_called()

    def test_refresh_scans_only_repositories_with_due_context_wakeups(self):
        import sqlite3
        import yaml
        from tests.support import repository_cycle as fixtures
        from robert_agent.configuration import command as validate_config
        from robert_agent.work import wakeup
        from robert_agent.work import repositories as work_repositories

        fixture = fixtures.RepositoryCycleFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        raw = yaml.safe_load(fixture.config_path.read_text())
        for name in ("other", "future", "expired", "canceled", "ordinary"):
            raw["repos"].append({**raw["repos"][0], "full_name": "example/" + name})
        fixture.config_path.write_text(yaml.safe_dump(raw))
        config = validate_config.validate_config(fixture.config_path, skip_external=True)
        storage.init_database(config["db_path"])
        with closing(sqlite3.connect(config["db_path"])) as conn, conn:
            for repo in config["repos"]:
                work_repositories.upsert_repo(conn, repo)
            wakeup.request_wakeup(
                conn,
                repo_id="repo:example/backend",
                reason="manual_operator_request",
                dedupe_key="refresh",
                metadata={"kind": "github_context_refresh"},
            )
            for name in ("future", "expired", "canceled", "ordinary"):
                wakeup.request_wakeup(
                    conn,
                    repo_id="repo:example/" + name,
                    reason="manual_operator_request",
                    dedupe_key="refresh",
                    metadata={} if name == "ordinary" else {"kind": "github_context_refresh"},
                    not_before_at="2099-01-01T00:00:00+00:00" if name == "future" else None,
                    expires_at="2000-01-01T00:00:00+00:00" if name == "expired" else None,
                )
            conn.execute("UPDATE wakeups SET status='canceled' WHERE repo_id='repo:example/canceled'")
        session = mock.Mock()
        session.metrics.return_value = {}
        session.poll_interval_seconds = None
        session.cached_notifications.return_value = {}
        with (
            mock.patch.object(github_read, "GitHubReadSession", return_value=session),
            mock.patch.object(github_budget, "budget", return_value=True),
            mock.patch.object(synchronization, "scan_repo", return_value="batch") as scan,
        ):
            self.assertTrue(synchronization.scan(fixture.config_path, refresh_context=True)["ok"])
        self.assertEqual([call.args[1]["full_name"] for call in scan.call_args_list], ["example/backend"])
