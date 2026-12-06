from robert_agent.supervision.application import checks as supervision_checks
from robert_agent.supervision import health as supervision_health
from contextlib import closing
import json
import subprocess
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests.support import PACKAGE_ROOT  # noqa: F401
from robert_agent.persistence.schema import database as storage


class SupervisorTests(unittest.TestCase):
    def test_database_deadline_reason_survives_health_and_delivery_without_repeat(self):
        from robert_agent.supervision.application.observation import ObservationUnavailable

        calls = []

        def sent(argv, **kwargs):
            calls.append(json.loads(kwargs["input"]))
            return subprocess.CompletedProcess(argv, 0)

        with patch.dict("os.environ", {"ROBERT_NOTIFICATION_COMMAND": "notify-fixture"}):
            for minute, reason in enumerate(
                ("database_observation_deadline", "database_observation_deadline", "database_busy")
            ):
                with patch(
                    "robert_agent.supervision.application.observation.collect",
                    side_effect=ObservationUnavailable(reason),
                ):
                    result = supervision_checks.check(self.config, record=True, now=f"2026-11-09T00:0{minute}:00Z")
                self.assertEqual(result["reason_code"], reason)
                self.assertEqual(supervision_health.read_health(self.config)["reason_code"], reason)
                supervision_checks.deliver_health(self.db, supervision_health.health_path(self.config), runner=sent)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["reason_code"], "database_observation_deadline")
        self.assertIn("超时", calls[0]["safe_error"])
        self.assertIn("查询", calls[0]["required_action"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "state.sqlite3"
        storage.init_database(self.db)
        self.config = {
            "db_path": str(self.db),
            "data_dir": str(self.root),
            "repos": [],
            "config_path": str(self.root / "config.yml"),
            "supervision": {"mode": "observe", "poll_seconds": 60, "batch_size": 100, "stall_seconds": 300},
        }

    def observation(self):
        return {
            "scope_type": "controller",
            "scope_id": "local",
            "rule_id": "controller_or_notice_stalled",
            "classification": "confirmed",
            "severity": "error",
            "reason_code": "controller_stalled",
            "evidence": {"failure_count": 3},
            "expected_progress": {"condition": "successful_cycle"},
            "lineage_key": None,
        }

    def test_check_is_read_only_and_run_records_deduplicated_incident(self):
        findings = {"observations": [self.observation()], "cursor": "", "coverage_complete": True}
        with patch("robert_agent.supervision.application.observation.collect", return_value=findings):
            result = supervision_checks.check(self.config)
            self.assertTrue(result["ok"])
            with closing(sqlite3.connect(self.db)) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM supervision_incidents").fetchone()[0], 0)
            supervision_checks.check(self.config, record=True)
            supervision_checks.check(self.config, record=True)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM supervision_incidents").fetchone()[0], 1)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM notifications WHERE notification_type='supervision_incident'"
                ).fetchone()[0],
                1,
            )

    def test_unreadable_database_records_health_without_creating_database(self):
        self.config["db_path"] = str(self.root / "missing.sqlite3")
        result = supervision_checks.check(self.config, record=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "unobservable")
        self.assertFalse(Path(self.config["db_path"]).exists())
        health = json.loads(supervision_health.health_path(self.config).read_text())
        self.assertEqual(health["status"], "unobservable")

    def test_lock_is_exclusive_and_released(self):
        from robert_agent.runtime import supervisor

        with supervisor.instance_lock(self.config) as first:
            self.assertTrue(first)
            with supervisor.instance_lock(self.config) as second:
                self.assertFalse(second)
        with supervisor.instance_lock(self.config) as third:
            self.assertTrue(third)

    def test_decide_keeps_decision_loop_and_only_runs_diagnosis_with_self_repair_opt_in(self):
        from robert_agent.runtime import supervisor

        for opted_in in (None, False, True):
            with self.subTest(opted_in=opted_in):
                policy = {"repository": "example/robert"}
                if opted_in is not None:
                    policy["self_repair"] = opted_in
                self.config["supervision"].update(
                    mode="decide", diagnosis={"command": ["/usr/bin/false"]}, repair=policy
                )
                with (
                    patch.object(supervisor.supervision_diagnose, "poll", return_value={"status": "idle"}) as diagnose,
                    patch.object(supervisor.DecisionLoop, "poll", return_value={"status": "idle"}) as decide,
                ):
                    result = supervisor.run(self.config, once=True)
                self.assertEqual(result["decision"], {"status": "idle"})
                decide.assert_called_once_with(self.config)
                if opted_in:
                    diagnose.assert_called_once_with(self.config)
                else:
                    diagnose.assert_not_called()

    def test_configuration_rejects_unbounded_or_unknown_settings(self):
        from robert_agent.configuration.supervision import normalize

        for raw in ({"poll_seconds": 0}, {"batch_size": 100000}, {"mode": "magic"}, {"typo": 1}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                normalize(raw)
        self.assertEqual(normalize(None)["mode"], "observe")

    def test_database_outage_notice_is_durable_and_deduplicated(self):
        self.config["db_path"] = str(self.root / "missing.sqlite3")
        supervision_checks.check(self.config, record=True, now="2026-11-06T00:00:00+00:00")
        calls = []

        def sent(argv, **kwargs):
            calls.append(json.loads(kwargs["input"]))
            return subprocess.CompletedProcess(argv, 0)

        with patch.dict("os.environ", {"ROBERT_NOTIFICATION_COMMAND": "notify-fixture"}):
            supervision_checks.deliver_health(
                self.config["db_path"], supervision_health.health_path(self.config), runner=sent
            )
            self.assertEqual(calls, [])
            supervision_checks.check(self.config, record=True, now="2026-11-06T00:00:59+00:00")
            supervision_checks.deliver_health(
                self.config["db_path"], supervision_health.health_path(self.config), runner=sent
            )
            self.assertEqual(calls, [])
            supervision_checks.check(self.config, record=True, now="2026-11-06T00:01:00+00:00")
            supervision_checks.deliver_health(
                self.config["db_path"], supervision_health.health_path(self.config), runner=sent
            )
            supervision_checks.deliver_health(
                self.config["db_path"], supervision_health.health_path(self.config), runner=sent
            )
        self.assertEqual(len(calls), 1)
        self.assertIn("delivery_id", calls[0])
        self.assertFalse(Path(self.config["db_path"]).exists())

    def test_isolated_writer_collisions_record_health_without_notice(self):
        calls = []

        def sent(argv, **kwargs):
            calls.append(json.loads(kwargs["input"]))
            return subprocess.CompletedProcess(argv, 0)

        with patch.dict("os.environ", {"ROBERT_NOTIFICATION_COMMAND": "notify-fixture"}):
            for minute in (0, 2):
                with closing(sqlite3.connect(self.db)) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    result = supervision_checks.check(self.config, record=True, now=f"2026-11-06T00:0{minute}:00+00:00")
                    self.assertFalse(result["ok"])
                    supervision_checks.deliver_health(self.db, supervision_health.health_path(self.config), runner=sent)
                    self.assertEqual(calls, [])
                result = supervision_checks.check(self.config, record=True, now=f"2026-11-06T00:0{minute}:01+00:00")
                self.assertTrue(result["ok"])
                self.assertTrue(json.loads(supervision_health.health_path(self.config).read_text())["ok"])
        self.assertEqual(calls, [])
