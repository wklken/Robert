"""Native controller crash receipts flow through decide-mode maintenance admission."""

import json
import sys
import time
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from tests.support import PACKAGE_ROOT  # noqa: F401
from robert_agent.adapters.processes import attempt as attempt_process
from robert_agent.configuration.command import validate_config
from robert_agent.delivery.application.review_publication import Publication
from robert_agent.execution.application import evidence, monitor
from robert_agent.execution.controller_failure import observe_native_crash
from robert_agent.foundation.contracts.execution import CONTROLLER_FAILURE_STATUS
from robert_agent.supervision import diagnosis, store
from robert_agent.supervision.application import checks
from robert_agent.workflows.maintenance import repair
from robert_agent.workflows.pre_pr_review import coordinator
from robert_agent.workflows.review import coordinator as review
from tests.support import database
from tests.support.pre_pr_publication import PrePRPublicationFixture


DIAGNOSE = """
import json, sys
bundle = json.load(sys.stdin)
json.dump({
    'bundle_id': bundle['bundle_id'], 'bundle_sha256': bundle['bundle_sha256'],
    'diagnosis_class': sys.argv[1], 'evidence_ids': [bundle['evidence'][0]['id']],
    'recommended_action': 'repair_task', 'expected_progress': 'The controller accepts its normalized PR receipt',
}, sys.stdout)
"""


class SupervisionSelfRepairTests(PrePRPublicationFixture):
    def config_for_repair(self, *, opted_in=True, classification="product_defect"):
        config = validate_config(self.config_path, skip_external=True)
        self.assertTrue(config["ok"], config)
        config["workers"].append({"name": "repair", "agent": "command", "command_argv": [sys.executable, "-c", "pass"]})
        config["supervision"].update(
            mode="decide",
            decision={"command": [sys.executable, "-c", "pass"]},
            diagnosis={"command": [sys.executable, "-c", DIAGNOSE, classification], "cooldown_seconds": 1},
            repair={
                "mode": "auto",
                "self_repair": opted_in,
                "repository": "example/backend",
                "worker": "repair",
                "launcher": [sys.executable],
                "allowed_actions": ["push_existing_pr", "open_pr"],
                "verification_commands": [[sys.executable, "-c", "pass"]],
            },
        )
        self.addCleanup(diagnosis.shutdown, config)
        return config

    def crashed_review(self, driver):
        original_pull = Publication._pull

        def read_without_html_url(publication, *args, **kwargs):
            pull = original_pull(publication, *args, **kwargs)
            return {key: value for key, value in pull.items() if key != "html_url"}

        with (
            patch.object(Publication, "_pull", read_without_html_url),
            patch.object(coordinator, "Coordinator", return_value=driver),
            patch.object(coordinator.signal, "signal"),
            self.assertRaisesRegex(KeyError, "html_url"),
        ):
            coordinator.main(["--db", str(self.db), "--task-id", driver.task_id, "--attempt-id", driver.attempt_id])

    def record_failure(self, driver, config):
        now = driver.store.now()
        with database.connect(self.db) as conn:
            conn.execute(
                """UPDATE attempts SET status='running', started_at=?, heartbeat_at=?,
                       metadata_json=json_set(metadata_json,'$.dispatch.model_coordinator',json('true'))
                       WHERE attempt_id=?""",
                (now, now, driver.attempt_id),
            )
        with (
            database.connect(self.db) as conn,
            patch.object(attempt_process, "dispatch_status", return_value={"status": "dead"}),
            patch.object(attempt_process, "terminate_attempt", return_value={"status": "already_dead"}),
        ):
            monitor.supervise_running_attempts(
                conn,
                "repo:example/backend",
                config,
                now,
                data_dir=self.db.parent,
                db_path=self.db,
                repo=config["repos"][0],
                resume_attempt=None,
            )
        result = checks.check(config, record=True, now=now)
        self.assertTrue(result["ok"], result)
        return next(
            item["incident"]
            for item in result["changes"]
            if item["incident"]["scope_id"] == driver.task_id and item["incident"]["rule_id"] == "execution_failed"
        )

    def finish_diagnosis(self, config, incident_id):
        launch = diagnosis.poll(config)
        self.assertEqual(launch, {"ok": True, "status": "launched", "incident_id": incident_id})
        deadline = time.monotonic() + 5
        while (result := diagnosis.poll(config))["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(result, {"ok": True, "status": "succeeded", "incident_id": incident_id})

    def replicate_terminal_failure(self, driver, config, name, *, parent=None):
        now = driver.store.now()
        with database.connect(self.db) as conn:
            conn.execute(
                """INSERT INTO workstreams(workstream_id,repo_id,origin_workstream_id,lifecycle,created_at,updated_at)
                   SELECT ?,repo_id,?,'failed',?,? FROM workstreams WHERE workstream_id=?""",
                (name, parent, now, now, driver.scope["workstream_id"]),
            )
            conn.execute(
                """INSERT INTO tasks(task_id,workstream_id,lifecycle,route_id,created_at,updated_at)
                   SELECT ?,?,'failed',route_id,?,? FROM tasks WHERE task_id=?""",
                (name, name, now, now, driver.task_id),
            )
            conn.execute(
                """INSERT INTO attempts(attempt_id,task_id,attempt_no,status,started_at,finished_at,failure_json,metadata_json)
                   SELECT ?,?,1,'failed',started_at,?,failure_json,metadata_json FROM attempts WHERE attempt_id=?""",
                (name, name, now, driver.attempt_id),
            )
        result = checks.check(config, record=True, now=now)
        self.assertTrue(result["ok"], result)
        return next(
            item["incident"]["incident_id"]
            for item in result["changes"]
            if item["incident"]["scope_id"] == name and item["incident"]["rule_id"] == "execution_failed"
        )

    def test_native_key_error_is_observed_then_activates_one_restricted_repair_only_when_opted_in(self):
        driver, _remote = self.setup_publication()
        self.crashed_review(driver)
        config = self.config_for_repair()
        incident = self.record_failure(driver, config)
        self.assertEqual(incident["reason_code"], CONTROLLER_FAILURE_STATUS)
        receipt = incident["evidence"]["controller_failure"]
        self.assertEqual(receipt["exception"], "KeyError")
        self.assertEqual(receipt["module"], "robert_agent.delivery.application.review_publication")
        self.assertEqual(receipt["function"], "Publication.preliminary")
        self.assertNotIn("html_url", json.dumps(receipt))

        policy = config["supervision"]["repair"]
        del policy["self_repair"]
        self.assertEqual(diagnosis.poll(config)["status"], "disabled")
        self.assertEqual(repair.poll(config)["status"], "disabled")
        policy["self_repair"] = True
        self.finish_diagnosis(config, incident["incident_id"])
        sibling_id = self.replicate_terminal_failure(driver, config, "sibling")
        later = datetime.fromisoformat(driver.store.now()) + timedelta(seconds=2)
        self.assertEqual(diagnosis.poll(config, now=later)["status"], "cooldown")
        policy["self_repair"] = False
        self.assertEqual(repair.poll(config)["status"], "disabled")
        self.assertEqual(repair.propose(config, incident["incident_id"])["status"], "no_current_repair_diagnosis")
        policy["self_repair"] = True
        with patch.object(
            repair, "probe_restricted_launcher", return_value={"ok": True, "status": "restricted"}
        ) as probe:
            activation = repair.poll(config)
            self.assertEqual(activation["status"], "activated", activation)
            self.assertEqual(activation["original_task_id"], driver.task_id)
            self.assertEqual(activation["original_attempt_id"], driver.attempt_id)
            sibling = repair.poll(config)
            self.assertEqual(sibling["status"], "related", sibling)
            self.assertEqual(sibling["task_id"], activation["task_id"])
            self.assertEqual(sibling["repair_incident_id"], incident["incident_id"])
            self.assertEqual(repair.status(config, sibling_id)["root_key"], activation["root_key"])
            self.assertEqual(repair.poll(config)["status"], "idle")
            self.assertEqual(repair.propose(config, incident["incident_id"]), activation)
            probe.assert_called_once()
        with database.connect(self.db) as conn:
            works = conn.execute(
                "SELECT created_by, description FROM work_items WHERE created_by='system:supervisor'"
            ).fetchall()
            self.assertEqual(len(works), 1)
            work = works[0]
            self.assertEqual(work[0], "system:supervisor")
            self.assertIn(receipt["function"], work[1])
            active = store.list_incidents(conn, status="active")
            self.assertIn(incident["incident_id"], [item["incident_id"] for item in active])
            repair_stream = conn.execute(
                "SELECT workstream_id FROM tasks WHERE task_id=?", (activation["task_id"],)
            ).fetchone()[0]
        self.replicate_terminal_failure(driver, config, "maintenance-descendant", parent=repair_stream)
        self.assertEqual(repair.poll(config)["status"], "idle")
        self.assertEqual(diagnosis.poll(config, now=later)["status"], "idle")

    def test_expected_review_stop_is_not_a_self_repair_candidate(self):
        driver, _remote = self.setup_publication()
        with (
            patch.object(coordinator, "Coordinator", return_value=driver),
            patch.object(driver, "run", side_effect=coordinator.StageStopped("business validation blocked")),
            patch.object(coordinator.signal, "signal"),
            self.assertRaises(coordinator.StageStopped),
        ):
            coordinator.main(["--db", str(self.db), "--task-id", driver.task_id, "--attempt-id", driver.attempt_id])
        config = self.config_for_repair()
        incident = self.record_failure(driver, config)
        self.assertEqual(incident["reason_code"], "execution_failed")
        self.assertEqual(diagnosis.poll(config)["status"], "idle")
        self.assertEqual(repair.poll(config)["status"], "idle")

    def test_new_attempt_invalidates_diagnosis_and_refuses_late_receipt(self):
        driver, _remote = self.setup_publication()
        self.crashed_review(driver)
        config = self.config_for_repair()
        incident = self.record_failure(driver, config)
        self.finish_diagnosis(config, incident["incident_id"])
        with database.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO attempts(attempt_id,task_id,attempt_no,status) VALUES('replacement',?,2,'prepared')",
                (driver.task_id,),
            )
            conn.execute(
                "UPDATE attempts SET metadata_json=json_remove(metadata_json,'$.controller_failure') WHERE attempt_id=?",
                (driver.attempt_id,),
            )
        with (
            self.assertRaises(KeyError),
            observe_native_crash(self.db, driver.task_id, driver.attempt_id),
        ):
            review.same_revision({}, {"state": "open", "head": {"sha": "untrusted"}})
        self.assertEqual(repair.poll(config)["status"], "idle")
        with database.connect(self.db) as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT json_extract(metadata_json,'$.controller_failure') FROM attempts WHERE attempt_id=?",
                    (driver.attempt_id,),
                ).fetchone()[0]
            )

    def test_non_product_diagnosis_cannot_propose_repair(self):
        driver, _remote = self.setup_publication()
        self.crashed_review(driver)
        config = self.config_for_repair(classification="transient_failure")
        incident = self.record_failure(driver, config)
        self.finish_diagnosis(config, incident["incident_id"])
        self.assertEqual(repair.propose(config, incident["incident_id"])["status"], "no_current_repair_diagnosis")

    def add_stale_inbox(self, incident_id, *, diagnosed=False):
        with database.connect(self.db) as conn:
            for index in range(40):
                stale = f"a-stale-{index:03}"
                conn.execute(
                    """INSERT INTO supervision_incidents (
                       incident_id,scope_type,scope_id,rule_id,status,reason_code,severity,evidence_json,
                       expected_progress_json,first_observed_at,last_observed_at)
                       SELECT ?,scope_type,?,rule_id,status,reason_code,severity,evidence_json,
                              expected_progress_json,'2026-01-01','2026-01-01'
                       FROM supervision_incidents WHERE incident_id=?""",
                    (stale, stale, incident_id),
                )
                if diagnosed:
                    conn.execute(
                        """INSERT INTO supervision_checkpoints(scope_type,scope_id,rule_id,updated_at,metadata_json)
                           SELECT scope_type,?,rule_id,'2026-01-01',metadata_json FROM supervision_checkpoints
                           WHERE scope_type='diagnosis' AND scope_id=? AND rule_id='analysis'""",
                        (stale, incident_id),
                    )

    def test_stale_backlog_cannot_starve_diagnosis_proposal_or_sibling(self):
        driver, _remote = self.setup_publication()
        self.crashed_review(driver)
        config = self.config_for_repair()
        incident = self.record_failure(driver, config)
        incident_id = incident["incident_id"]
        self.add_stale_inbox(incident_id)
        self.assertNotEqual(diagnosis.poll(config)["status"], "launched")
        self.finish_diagnosis(config, incident_id)
        with database.connect(self.db) as conn:
            conn.execute("DELETE FROM supervision_incidents WHERE incident_id LIKE 'a-stale-%'")
        self.add_stale_inbox(incident_id, diagnosed=True)
        with patch.object(repair, "probe_restricted_launcher", return_value={"ok": True, "status": "restricted"}):
            for _ in range(4):
                result = repair.poll(config)
                if result["status"] == "activated":
                    break
        self.assertEqual(result["status"], "activated", result)
        sibling = self.replicate_terminal_failure(driver, config, "sibling")
        for _ in range(4):
            linked = repair.poll(config)
            if linked["status"] == "related":
                break
        self.assertEqual(linked["status"], "related", linked)
        self.assertEqual(repair.status(config, sibling)["work_item_id"], result["work_item_id"])

    def test_previous_canceled_repair_repository_cannot_own_a_new_repair(self):
        driver, _remote = self.setup_publication()
        self.crashed_review(driver)
        config = self.config_for_repair()
        incident = self.record_failure(driver, config)
        self.finish_diagnosis(config, incident["incident_id"])
        with patch.object(repair, "probe_restricted_launcher", return_value={"ok": True, "status": "restricted"}):
            old = repair.poll(config)
        self.assertEqual(old["status"], "activated", old)
        with database.connect(self.db) as conn:
            conn.execute(
                "UPDATE work_items SET canceled_at=? WHERE work_item_id=?", (driver.store.now(), old["work_item_id"])
            )
            conn.execute(
                """INSERT INTO repos(repo_id,full_name,github_account,default_base_branch,repo_root,worktree_root)
                   SELECT 'maintenance','example/maintenance',github_account,default_base_branch,repo_root,worktree_root
                   FROM repos WHERE full_name='example/backend'"""
            )
        old_sibling = self.replicate_terminal_failure(driver, config, "old-sibling")
        self.assertEqual(repair.poll(config)["status"], "repair_canceled")
        self.assertEqual(repair.status(config, old_sibling)["status"], "repair_canceled")
        config["repos"].append({**config["repos"][0], "full_name": "example/maintenance"})
        config["supervision"]["repair"]["repository"] = "example/maintenance"
        sibling = self.replicate_terminal_failure(driver, config, "new-sibling")
        self.finish_diagnosis(config, sibling)
        with patch.object(repair, "probe_restricted_launcher", return_value={"ok": True, "status": "restricted"}):
            new = repair.poll(config)
        self.assertEqual(new["status"], "activated", new)
        self.assertNotEqual(new["root_key"], old["root_key"])
        self.assertNotEqual(new["work_item_id"], old["work_item_id"])

    def test_running_coordinator_retains_its_startup_source_digest(self):
        driver, _remote = self.setup_publication()
        source = Path(review.__file__).resolve()
        old_digest = sha256(source.read_bytes()).hexdigest()
        read_bytes = Path.read_bytes
        changed = False

        def read_source(path):
            if path == source and changed:
                return b"# changed module installed while the old process was running\n"
            return read_bytes(path)

        with (
            patch.object(Path, "read_bytes", read_source),
            self.assertRaises(KeyError),
            observe_native_crash(self.db, driver.task_id, driver.attempt_id),
        ):
            changed = True
            review.same_revision({}, {"state": "open", "head": {"sha": "untrusted"}})
        config = self.config_for_repair()
        incident = self.record_failure(driver, config)
        self.assertEqual(incident["evidence"]["controller_failure"]["source_sha256"], old_digest)

    def test_unavailable_startup_source_cannot_create_a_controller_receipt(self):
        driver, _remote = self.setup_publication()
        source = Path(review.__file__).resolve()
        read_bytes = Path.read_bytes

        def read_source(path):
            if path == source:
                raise FileNotFoundError(path)
            return read_bytes(path)

        with (
            patch.object(Path, "read_bytes", read_source),
            self.assertRaises(KeyError),
            observe_native_crash(self.db, driver.task_id, driver.attempt_id),
        ):
            review.same_revision({}, {"state": "open", "head": {"sha": "untrusted"}})
        config = self.config_for_repair()
        incident = self.record_failure(driver, config)
        self.assertEqual(incident["reason_code"], "execution_failed")
        self.assertIsNone(incident["evidence"].get("controller_failure"))

    def test_positive_native_checkpoint_keeps_existing_decision_recovery(self):
        driver, _remote = self.setup_publication()
        self.crashed_review(driver)
        config = self.config_for_repair()
        with patch.object(evidence, "_pre_pr_deadline_checkpoint", return_value=True):
            incident = self.record_failure(driver, config)
        self.assertEqual(incident["reason_code"], "execution_failed")
        self.assertEqual(incident["evidence"]["failure_status"], "waiting_for_model_decision")
        self.assertEqual(diagnosis.poll(config)["status"], "idle")
