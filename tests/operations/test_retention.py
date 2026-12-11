from robert_agent.readmodels import dashboard
from contextlib import closing, redirect_stdout
import io
import json
import sqlite3
from unittest import mock

from tests.support import PACKAGE_ROOT  # noqa: F401
from robert_agent.runtime import daemon
from robert_agent.readmodels import status
from tests.support import maintenance_config
from robert_agent.execution import journal as run_journal
from tests.support.retention import NOW, OLD, RetentionFixture


RECENT_FAILURE = "2026-10-01T00:00:00+00:00"


class RetentionTests(RetentionFixture):
    def test_heartbeat_renews_lease_without_growing_event_history(self):
        daemon._heartbeat(self.context, now=NOW)
        daemon._heartbeat(self.context, now=NOW)
        with self.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT heartbeat_at FROM leases WHERE lease_id=?", (self.lease,)).fetchone()[0], NOW
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM daemon_events WHERE event_type='daemon_heartbeat'").fetchone()[0], 0
            )

    def test_daemon_keeps_bounded_diagnostics_and_returns_full_result(self):
        result = {
            "ok": False,
            "status": "failed",
            "safe_error": "failure " * 1000,
            "run_id": "run-a",
            "cycle_results": [{"run_id": "run-b", "status": "failed", "repo_summaries": ["x" * 10000]}],
            "child": {"returncode": 1, "stdout": "x" * 100000, "stderr": "diagnostic"},
        }
        actual = daemon._run_live_poll(self.context, child_runner=lambda *a, **k: result, now=NOW)
        self.assertEqual(actual, result)
        with self.connect() as conn:
            raw = conn.execute("SELECT metadata_json FROM daemon_events WHERE status='failed'").fetchone()[0]
        payload = json.loads(raw)
        self.assertLess(len(raw), 5000)
        self.assertEqual(payload["run_id"], "run-a")
        self.assertEqual(payload["run_ids"], ["run-b"])
        self.assertNotIn("stdout", payload.get("child", {}))
        self.assertTrue(payload["safe_error"].startswith("failure"))

    def test_summary_is_stored_once_and_cli_and_web_keep_full_output(self):
        self.add_run("run")
        summary = {"repo_summaries": [{"full_name": "example/repo", "status": "completed"}], "dispatch_count": 2}
        with self.connect() as conn:
            conn.execute("UPDATE agent_runs SET summary_json=? WHERE run_id='run'", (json.dumps(summary),))
            run_journal.mark_run_step(conn, "run", "summarize", "succeeded", NOW, output=summary)
            raw = conn.execute("SELECT output_json FROM run_steps WHERE run_id='run'").fetchone()[0]
            self.assertNotIn("repo_summaries", raw)
            cli_run = status.build_run(conn, "run")
        self.assertEqual(cli_run["steps"][0]["output"], summary)
        dashboard_data = dashboard.build_dashboard_data(self.db)
        run = next(r for r in dashboard_data["recent_runs"] if r["run_id"] == "run")
        self.assertEqual(run["steps"][0]["output"], summary)

    def test_prune_preserves_recovery_references_and_core_history(self):
        from robert_agent.operations import retention

        for name in ("expired-success", "source", "consumed", "leased"):
            self.add_run(name)
        self.add_run("expired-failure", "failed")
        self.add_run("recent-failure", "failed", RECENT_FAILURE)
        self.add_run("running", "running", finished=False)
        self.add_run("unfinished", finished=False)
        self.add_run("latest", when=NOW)
        self.add_lease("active", "active", "leased")
        self.add_lease("old-release")
        self.add_lease("old-expired", "expired")
        self.add_lease("running-owner", owner="running")
        self.add_event("old-event")
        self.add_event("recent-error", "failed", RECENT_FAILURE)
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO wakeups(wakeup_id,repo_id,reason,dedupe_key,source_run_id,consumed_run_id,status,not_before_at,created_at,updated_at) VALUES ('wake','repo','manual_operator_request','key','source','consumed','consumed',?,?,?)",
                (OLD, OLD, OLD),
            )
        before = self.core_rows()
        planned = retention.prune_database(self.db, now=NOW)
        self.assertTrue(planned["ok"], planned)
        self.assertEqual(planned["counts"]["agent_runs"], 2)
        with self.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM agent_runs").fetchone()[0], 9)
        applied = retention.prune_database(self.db, now=NOW, apply=True)
        self.assertEqual(applied["counts"], planned["counts"])
        self.assertEqual(self.core_rows(), before)
        with self.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM leases WHERE lease_id IN ('active','running-owner')").fetchone()[0],
                2,
            )
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM daemon_events WHERE daemon_event_id='recent-error'").fetchone()
            )
        again = retention.prune_database(self.db, now=NOW, apply=True)
        self.assertEqual(sum(again["counts"].values()), 0)

    def test_summary_reference_reads_completed_summary_during_concurrent_commit(self):
        self.add_run("run", "running", finished=False)
        summary = {"dispatch_count": 3, "repo_summaries": [{"status": "completed"}]}
        real_connect = sqlite3.connect
        db = self.db

        class CompletingCursor(sqlite3.Cursor):
            completed = False

            def execute(self, sql, parameters=()):
                if "FROM run_steps" in sql and not self.completed:
                    self.completed = True
                    with closing(real_connect(db)) as writer, writer:
                        writer.execute(
                            "UPDATE agent_runs SET status='completed', summary_json=? WHERE run_id='run'",
                            (json.dumps(summary),),
                        )
                        run_journal.mark_run_step(writer, "run", "summarize", "succeeded", NOW, output=summary)
                return super().execute(sql, parameters)

        class CompletingConnection(sqlite3.Connection):
            def cursor(self, factory=CompletingCursor):
                return super().cursor(factory)

        for reader in ("cli", "web"):
            with self.subTest(reader=reader):
                with self.connect() as conn:
                    conn.execute("UPDATE agent_runs SET status='running', summary_json='{}' WHERE run_id='run'")
                    conn.execute("UPDATE run_steps SET status='running', output_json='{}' WHERE run_id='run'")
                with closing(real_connect(db, factory=CompletingConnection)) as conn:
                    conn.row_factory = sqlite3.Row
                    if reader == "cli":
                        run = status.build_run(conn, "run")
                    else:
                        with mock.patch(
                            "robert_agent.persistence.database.sqlite3.connect",
                            side_effect=lambda *a, **k: real_connect(*a, **k, factory=CompletingConnection),
                        ):
                            run = dashboard.build_dashboard_data(db)["recent_runs"][0]
                    self.assertEqual(run["steps"][0]["status"], "succeeded")
                    self.assertEqual(run["steps"][0]["output"], summary)
                    self.assertNotIn("referenced_summary_json", run["steps"][0])

    def test_batches_bound_work_and_timestamp_offsets_are_compared_as_instants(self):
        from robert_agent.operations import retention

        for i in range(5):
            self.add_run("old-" + str(i))
        self.add_run("latest", when=NOW)
        self.add_run("boundary", when="2026-10-16T00:00:00Z")
        self.add_run("recent-offset", when="2026-10-15T23:30:00-02:00")
        first = retention.prune_database(self.db, now=NOW, apply=True, batch_size=2)
        self.assertEqual(first["counts"]["agent_runs"], 2)
        second = retention.prune_database(self.db, now=NOW, apply=True, batch_size=2, max_batches=3)
        self.assertEqual(second["counts"]["agent_runs"], 3)
        with self.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM agent_runs").fetchone()[0], 3)

    @mock.patch("robert_agent.runtime.daemon.loop_engine.has_runnable_local_work", return_value=False)
    def test_maintenance_runs_again_in_resident_daemon_and_can_be_disabled(self, _local_work):
        self.add_run("old")
        self.add_run("latest", when=NOW)
        with mock.patch("robert_agent.runtime.daemon.time.monotonic", return_value=1):
            daemon.run_once_decision(self.context, now=NOW)
        with self.connect() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM agent_runs WHERE run_id='old'").fetchone())
        self.add_run("another-old")
        with mock.patch("robert_agent.runtime.daemon.time.monotonic", return_value=2):
            daemon.run_once_decision(self.context, now=NOW)
        with self.connect() as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM agent_runs WHERE run_id='another-old'").fetchone())
        with mock.patch("robert_agent.runtime.daemon.time.monotonic", return_value=10000):
            daemon.run_once_decision(self.context, now=NOW)
        with self.connect() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM agent_runs WHERE run_id='another-old'").fetchone())
        self.add_run("disabled")
        self.context.runtime_config["maintenance"]["enabled"] = False
        with mock.patch("robert_agent.runtime.daemon.time.monotonic", return_value=20000):
            daemon.run_once_decision(self.context, now=NOW)
        with self.connect() as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM agent_runs WHERE run_id='disabled'").fetchone())

    def test_deadline_interrupts_first_batch_and_releases_writer_without_partial_deletes(self):
        from robert_agent.operations import retention

        self.add_run("old")
        self.add_run("latest", when=NOW)
        with self.connect() as conn:
            conn.execute(
                "CREATE TRIGGER slow_delete AFTER DELETE ON run_steps BEGIN "
                "SELECT sum(n) FROM (WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL "
                "SELECT n+1 FROM seq WHERE n<20000) SELECT n FROM seq); END"
            )
        clock = mock.Mock(return_value=0.0)
        prune_rows = retention.diagnostic_store.prune_rows

        def expire_during_delete(*args, **kwargs):
            clock.return_value = 2.0
            return prune_rows(*args, **kwargs)

        with (
            mock.patch.object(retention, "time", monotonic=clock),
            mock.patch.object(retention.diagnostic_store, "prune_rows", side_effect=expire_during_delete),
        ):
            result = retention.prune_database(self.db, now=NOW, apply=True, max_seconds=1)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(result["batches"], 0)
        self.assertEqual(sum(result["counts"].values()), 0)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.assertEqual(conn.execute("SELECT count(*) FROM run_steps").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM agent_runs").fetchone()[0], 2)
        self.assertEqual(retention.prune_database(self.db, now=NOW, apply=True)["counts"]["agent_runs"], 1)

    def test_busy_database_rolls_back_and_is_retryable(self):
        from robert_agent.operations import retention

        self.add_run("old")
        self.add_run("latest", when=NOW)
        with closing(sqlite3.connect(self.db)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            result = retention.prune_database(self.db, now=NOW, apply=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "busy")
        with self.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM agent_runs").fetchone()[0], 2)

    def test_missing_database_is_not_created(self):
        from robert_agent.operations import retention

        path = self.db.with_name("missing.sqlite3")
        for apply in (False, True):
            result = retention.prune_database(path, apply=apply, now=NOW)
            self.assertFalse(result["ok"])
        self.assertFalse(path.exists())

    def test_cli_defaults_to_read_only_then_applies_bounded_batches(self):
        from robert_agent.cli.main import main

        self.add_run("old-a")
        self.add_run("old-b")
        self.add_run("latest", when=NOW)
        validated = {"ok": True, "db_path": str(self.db), "maintenance": maintenance_config()}
        before = self.db.read_bytes()
        with mock.patch("robert_agent.cli.main.validate_config.validate_config", return_value=validated) as validate:
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["maintenance", "prune", "--output", "json", "--batch-size", "1"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(output.getvalue())["dry_run"])
            validate.assert_called_once_with(mock.ANY, skip_external=True)
        self.assertEqual(self.db.read_bytes(), before)
        with mock.patch("robert_agent.cli.main.validate_config.validate_config", return_value=validated):
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(
                    ["maintenance", "prune", "--apply", "--output", "json", "--batch-size", "1", "--batches", "2"]
                )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["counts"]["agent_runs"], 2)

    def test_invalid_limits_cannot_delete_data(self):
        from robert_agent.operations import retention

        for kwargs in (
            {"batch_size": 0},
            {"batch_size": 501},
            {"batch_size": True},
            {"max_batches": 0},
            {"run_retention_days": -1},
            {"now": "2026-10-23T00:00:00"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                retention.prune_database(self.db, apply=True, **kwargs)

    def test_failed_batch_rolls_back_already_deleted_steps(self):
        from robert_agent.operations import retention

        self.add_run("old")
        self.add_run("latest", when=NOW)
        with self.connect() as conn:
            conn.execute(
                "CREATE TRIGGER refuse_delete BEFORE DELETE ON run_repo_steps BEGIN SELECT RAISE(ABORT,'blocked for test'); END"
            )
        result = retention.prune_database(self.db, now=NOW, apply=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")
        with self.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM run_steps").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM agent_runs").fetchone()[0], 2)

    def test_reference_and_legacy_summary_have_identical_compact_cli_output(self):
        self.add_run("run")
        summary = {"items": ["x" * 1000] * 20, **{str(i): i for i in range(12)}}
        with self.connect() as conn:
            conn.execute("UPDATE agent_runs SET summary_json=? WHERE run_id='run'", (json.dumps(summary),))
            conn.execute("UPDATE run_steps SET output_json=? WHERE run_id='run'", (json.dumps(summary),))
            legacy = status.build_run(conn, "run")
            run_journal.mark_run_step(conn, "run", "summarize", "succeeded", NOW, output=summary)
            current = status.build_run(conn, "run")
            self.assertEqual(current["steps"][0]["output"], legacy["steps"][0]["output"])

    def test_child_diagnostic_secret_is_omitted(self):
        result = {"ok": False, "safe_error": "Authorization: sensitive", "status": "failed"}
        daemon._run_local_drain(self.context, child_runner=lambda *a, **k: result, now=NOW)
        with self.connect() as conn:
            raw = conn.execute("SELECT metadata_json FROM daemon_events WHERE status='failed'").fetchone()[0]
        self.assertNotIn("Authorization:", raw)
        self.assertIn("omitted", raw)
