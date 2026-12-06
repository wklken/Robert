"""A verified host repair resumes one existing native request and closes its incident."""

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import sys
from unittest.mock import patch

import yaml

from robert_agent.adapters.git.review_revision import git
from robert_agent.adapters.processes import attempt, identity
from robert_agent.configuration.validation import validate_config
from robert_agent.delivery import messages
from robert_agent.delivery.application.review_publication import Publication
from robert_agent.execution import runtime_state
from robert_agent.execution.application import monitor
from robert_agent.persistence.rounds import pre_pr_review
from robert_agent.supervision import health, store
from robert_agent.supervision.application import checks
from robert_agent.work import wakeup
from robert_agent.work.application import commands, preparation
from robert_agent.workflows.maintenance import original_resume, repair
from robert_agent.workflows.pre_pr_review import coordinator
from tests.support import database
from tests.support.pre_pr_publication import PrePRPublicationFixture


class OriginalResumeTests(PrePRPublicationFixture):
    repair_repo = "example/robert"
    repair_pr = "https://github.com/example/robert/pull/171"
    revision = "a" * 40

    def configure(self):
        raw = yaml.safe_load(self.config_path.read_text())
        checkout = self.root / "robert"
        git(self.root, "init", "-b", "main", checkout)
        raw["repos"].append(
            {
                **raw["repos"][0],
                "full_name": self.repair_repo,
                "checkout": str(checkout),
                "worktrees": str(self.root / "robert-trees"),
                "routes": {},
            }
        )
        bridge = self.root / "deployment.py"
        bridge.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\nrequest = json.load(sys.stdin)\n"
            "print(json.dumps({'deployment_id': request['deployment_id'], 'status': 'applied'}))\n"
        )
        bridge.chmod(0o700)
        manifest = self.root / "build.json"
        evidence = {
            "schema_version": 1,
            "source_revision": self.revision,
            "source_digest": "b" * 64,
            "artifact_sha256": "c" * 64,
        }
        evidence["build_id"] = (
            "robert-build-" + sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        )
        manifest.write_text(json.dumps(evidence))
        raw["workers"]["repair"] = {
            **raw["workers"]["codex"],
            "adapter": "command",
            "command": [sys.executable, "-c", "pass"],
        }
        raw["supervision"] = {
            "mode": "decide",
            "decision": {"command": [sys.executable, "-c", "pass"]},
            "diagnosis": {"command": [sys.executable, "-c", "pass"]},
            "build_manifest": str(manifest),
            "repair": {
                "mode": "auto",
                "self_repair": True,
                "repository": self.repair_repo,
                "worker": "repair",
                "launcher": [sys.executable],
                "allowed_actions": ["push_existing_pr", "open_pr"],
                "verification_commands": [[sys.executable, "-c", "pass"]],
                "deployment_command": [str(bridge)],
            },
        }
        self.config_path.write_text(yaml.safe_dump(raw))
        return evidence["build_id"]

    def failure(self, *, tapd=False):
        self.driver, self.remote = self.setup_publication(tapd=tapd)
        build_id = self.configure()
        config = validate_config(self.config_path, skip_external=True)
        self.assertTrue(config["ok"], config)
        original_pull = Publication._pull

        def missing_url(publication, *args, **kwargs):
            return {
                key: value for key, value in original_pull(publication, *args, **kwargs).items() if key != "html_url"
            }

        with (
            patch.object(Publication, "_pull", missing_url),
            patch.object(coordinator, "Coordinator", return_value=self.driver),
            patch.object(coordinator.signal, "signal"),
            self.assertRaisesRegex(KeyError, "html_url"),
        ):
            coordinator.main(
                ["--db", str(self.db), "--task-id", self.driver.task_id, "--attempt-id", self.driver.attempt_id]
            )
        failure_at = datetime.now(timezone.utc) - timedelta(seconds=30)
        now = failure_at.isoformat()
        with database.connect(self.db) as conn:
            conn.execute(
                """UPDATE attempts SET status='running', started_at=?, heartbeat_at=?,
                       metadata_json=json_set(metadata_json,'$.dispatch.model_coordinator',json('true'))
                       WHERE attempt_id=?""",
                (now, now, self.driver.attempt_id),
            )
        with (
            database.connect(self.db) as conn,
            patch.object(attempt, "dispatch_status", return_value={"status": "dead"}),
            patch.object(attempt, "terminate_attempt", return_value={"status": "already_dead"}),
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
        checked = checks.check(config, record=True)
        self.assertTrue(checked["ok"], checked)
        self.incident = next(
            change["incident"]
            for change in checked["changes"]
            if change["incident"]["scope_id"] == self.driver.task_id
            and change["incident"]["rule_id"] == "execution_failed"
        )
        self.config = config
        self.incident_id = self.incident["incident_id"]
        return build_id

    def deliver_repair(self, build_id):
        requested = datetime.now(timezone.utc) - timedelta(seconds=15)
        stamp = requested.isoformat()
        repair_repo = self.config["repos"][1]
        policy = repair._policy(self.config)
        authorization = repair._auto_authorization(self.config, policy, repair_repo)
        self.assertIsNotNone(authorization)
        checkout = self.root / "robert-trees" / "repair"
        checkout.mkdir(parents=True)
        with database.connect(self.db) as conn:
            repo_id = "repo:" + self.repair_repo
            conn.execute(
                "INSERT INTO repos(repo_id,full_name,github_account,default_base_branch,repo_root,worktree_root) VALUES(?,?,?,?,?,?)",
                (
                    repo_id,
                    self.repair_repo,
                    repair_repo["github_account"],
                    repair_repo["default_base_branch"],
                    repair_repo["repo_root"],
                    repair_repo["worktree_root"],
                ),
            )
            provenance = {
                "incident_id": self.incident_id,
                "root_key": "fixture-fault",
                "repository": self.repair_repo,
                "automatic": True,
                "worker": "repair",
                "policy_digest": authorization["policy_digest"],
            }
            item, _ = commands.create_supervision_repair(
                conn,
                repo_id=repo_id,
                title="Repair the controller",
                description="Correct the fixture fault",
                repair=provenance,
                now=stamp,
                idempotency_key="repair-fixture",
            )
            task = item["task_id"]
            self.assertTrue(task, item)
            store.update_checkpoint(
                conn,
                "repair",
                self.incident_id,
                "engineering",
                now=stamp,
                metadata={
                    "status": "activated",
                    "task_id": task,
                    "repo_id": repo_id,
                    "work_item_id": item["item"]["work_item_id"],
                    "root_key": provenance["root_key"],
                    "controller_failure": self.incident["evidence"]["controller_failure"],
                    "original_task_id": self.driver.task_id,
                    "original_attempt_id": self.driver.attempt_id,
                    "base_branch": repair_repo["default_base_branch"],
                },
            )
            conn.execute(
                """INSERT INTO attempts(attempt_id,task_id,attempt_no,status,worktree_path)
                       VALUES('repair-attempt',?,1,'completed',?)""",
                (task, str(checkout)),
            )
            conn.execute(
                """INSERT INTO worker_results(result_id,task_id,attempt_id,output_type,created_at,metadata_json)
                       VALUES('repair-result',?,'repair-attempt','new_pr',?,?)""",
                (
                    task,
                    stamp,
                    json.dumps(
                        {
                            "result_contract": "compact-v1",
                            "audit": {"status": "accepted", "action_scope": {"result_head_sha": self.revision}},
                        }
                    ),
                ),
            )
            conn.execute("UPDATE tasks SET lifecycle='completed' WHERE task_id=?", (task,))
            conn.execute(
                "UPDATE workstreams SET lifecycle='completed', active_task_id=NULL WHERE active_task_id=?", (task,)
            )
            for action, external_id in (("push_existing_pr", "repair"), ("open_pr", "171")):
                receipt = {
                    "schema_version": 1,
                    "action_id": action,
                    "action_type": action,
                    "result_id": "repair-result",
                    "task_id": task,
                    "scope": {"result_head_sha": self.revision},
                    "external_id": external_id,
                    "result_head_sha": self.revision,
                    "target_url": self.repair_pr,
                    "confirmation_method": "publisher_acknowledgement",
                    "confirmed_at": stamp,
                }
                conn.execute(
                    """INSERT INTO github_actions(action_id,result_id,task_id,action_type,audit_status,publish_status,
                           created_at,external_id,target_url,metadata_json)
                           VALUES (?,'repair-result',?,?,'accepted','published',?,?,?,?)""",
                    (
                        action,
                        task,
                        action,
                        stamp,
                        external_id,
                        self.repair_pr,
                        json.dumps({"publish": {"receipt": receipt}}),
                    ),
                )
                conn.execute(
                    """INSERT INTO publication_intents(publication_id,action_id,idempotency_key,request_fingerprint,
                           status,created_at,updated_at,remote_evidence_json)
                           VALUES (?,?,?,'request','published',?,?,?)""",
                    (
                        action,
                        action,
                        action,
                        stamp,
                        stamp,
                        json.dumps({"status": "confirmed_effect", "receipt": receipt}),
                    ),
                )
        self.checkout = checkout
        self.remote_repair = {
            "html_url": self.repair_pr,
            "state": "open",
            "merged": False,
            "head_sha": self.revision,
            "base_ref": repair_repo["default_base_branch"],
            "repository": self.repair_repo,
            "author": repair_repo["github_account"],
        }
        with self.verify_environment():
            application = repair.verify(
                self.config, self.incident_id, checkout=checkout, now=requested, request_deployment=True
            )
        self.assertEqual(application["verification"]["deployed_verified"]["bridge_status"], "applied")
        started = (requested + timedelta(seconds=5)).isoformat()
        with database.connect(self.db) as conn:
            run = runtime_state.start_daemon_run(
                conn, owner_id="fixture-build", config_path=self.config_path, now=started
            )
            lease = runtime_state.acquire_daemon_lease(
                conn, resource_key=f"database:{self.db}", owner_id=run["daemon_run_id"], ttl_seconds=3600, now=started
            )
        self.runtime = {
            "status": "running",
            "run_id": run["daemon_run_id"],
            "lease_id": lease["lease_id"],
            "pid": os.getpid(),
            "process_identity": identity.capture_process_identity(os.getpid()),
            "started_at": started,
            "observed_at": started,
            "build_status": "verified",
            "build_id": build_id,
            "source_revision": self.revision,
        }
        health.atomic_json(health.runtime_dir(self.config) / "daemon.json", self.runtime)
        with self.verify_environment():
            checked = repair.verify(self.config, self.incident_id, checkout=checkout)
        self.deployment = checked["verification"]["deployed_verified"]
        self.assertEqual(self.deployment["status"], "verified", checked)

    def verify_environment(self):
        stack = ExitStack()
        stack.enter_context(
            patch.object(repair, "_code_proof", return_value={"status": "verified", "revision": self.revision})
        )
        stack.enter_context(patch.object(repair, "_clean_revision", return_value=True))
        stack.enter_context(patch.object(repair, "_github", return_value=self.remote_repair))
        return stack

    def original_remote(self, state="open"):
        stack = ExitStack()
        source = stack.enter_context(
            patch.object(original_resume.github, "try_read_json", return_value={"number": 42, "state": state})
        )
        stack.enter_context(patch.object(Publication, "_run", side_effect=self.remote))
        return stack, source

    def poll(self, **kwargs):
        fixture, _ = self.original_remote()
        with fixture, patch.object(attempt, "dispatch_status", return_value={"status": "dead"}):
            return original_resume.poll(self.config, self.incident_id, deployment=self.deployment, **kwargs)

    def saved(self):
        with database.connect(self.db) as conn:
            return original_resume.status(conn, self.incident_id)

    def test_original_retry_is_durable_and_rebinds_the_reconciled_draft(self):
        self.deliver_repair(self.failure())
        outcome = self.poll()
        self.assertEqual(outcome["status"], "queued", self.saved())
        queued = self.saved()
        self.assertEqual(self.poll()["status"], "pending")
        self.assertEqual(self.saved(), queued)
        with database.connect(self.db) as conn:
            ledger = store.get_checkpoint(conn, "repair_retry", self.incident_id, self.driver.task_id)
            self.assertEqual(ledger["metadata"]["wakeup_id"], outcome["wakeup_id"])
        with database.connect(self.db) as conn:
            wakeups = [row for row in wakeup.list_wakeups(conn) if row["task_id"] == self.driver.task_id]
            self.assertEqual(len(wakeups), 1)
            self.assertEqual(wakeups[0]["metadata"]["requested_by"], wakeup.SELF_REPAIR_ACTOR)
            self.assertEqual(
                wakeups[0]["metadata"]["supervision_repair_resume"]["deployment_id"], self.deployment["deployment_id"]
            )
        prepare = preparation.prepare_pre_pr_retrigger_worktree
        fixture, _ = self.original_remote()
        with (
            fixture,
            patch.object(
                preparation,
                "prepare_pre_pr_retrigger_worktree",
                side_effect=lambda repo, review, event, route, dry_run: prepare(repo, review, event, route, False),
            ),
        ):
            self.cycle([])
        with database.connect(self.db) as conn:
            child, child_attempt = conn.execute(
                """SELECT t.task_id, a.attempt_id FROM tasks t JOIN attempts a USING(task_id)
                      WHERE t.parent_task_id=?""",
                (self.driver.task_id,),
            ).fetchone()
            rebound = pre_pr_review.session(conn, task_id=child)
            self.assertEqual(rebound["round_id"], self.driver.round_id)
        resumed = coordinator.Coordinator(
            self.db, child, child_attempt, launcher=self.driver.launcher, poll_seconds=0.01
        )
        resumed.publication_config = self.config_path
        resumed.publication_runner = self.remote
        result = resumed.run()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.remote.events.count("open"), 1)
        self.cycle([])
        now = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
        observed = checks.check(self.config, record=True, now=now)
        receipt = next(
            change["incident"]["resolution_evidence"]
            for change in observed["changes"]
            if change["transition"] == "resolved" and change["incident"]["incident_id"] == self.incident_id
        )
        self.assertEqual(receipt["successor_task_id"], child)
        self.assertEqual(receipt["result_id"], result["result_id"])
        self.assertEqual(self.poll(now=now), {"status": "complete", "outcome": "verified"})
        self.assertEqual(self.poll(now=now), {"status": "complete"})
        with database.connect(self.db) as conn:
            identifier = "supervision-" + self.incident_id + "-repair-closeout"
            envelope = messages.envelope(conn, identifier)
            self.assertEqual(envelope["result_url"], self.repair_pr)
            self.assertIn(child, envelope["summary"])

    def test_authority_revocation_under_the_writer_prevents_queuing(self):
        self.deliver_repair(self.failure())
        raw = yaml.safe_load(self.config_path.read_text())
        raw["repos"][0]["trusted_actors"] = ["different-maintainer"]

        def revoke_after_source_read(*_args, **_kwargs):
            self.config_path.write_text(yaml.safe_dump(raw))
            return {"number": 42, "state": "open"}

        with (
            patch.object(original_resume.github, "try_read_json", side_effect=revoke_after_source_read),
            patch.object(Publication, "_run", side_effect=self.remote),
            patch.object(attempt, "dispatch_status", return_value={"status": "dead"}),
        ):
            outcome = original_resume.poll(self.config, self.incident_id, deployment=self.deployment)
        self.assertEqual(outcome["outcome"], "stopped")
        self.assertEqual(self.saved()["reason_code"], "original_request_authority_rejected")

    def test_changed_remote_draft_and_wrong_daemon_cannot_queue(self):
        self.deliver_repair(self.failure())
        health.atomic_json(
            health.runtime_dir(self.config) / "daemon.json", {**self.runtime, "source_revision": "e" * 40}
        )
        self.assertEqual(self.poll()["status"], "deployment_unverified")
        self.assertEqual(self.saved(), {})
        health.atomic_json(health.runtime_dir(self.config) / "daemon.json", self.runtime)
        self.remote.pr["body"] = "Edited after the crash"
        self.assertEqual(self.poll()["status"], "pending")
        self.assertEqual(self.saved()["reason_code"], "original_publication_unreconciled")
        self.assertNotIn("wakeup_id", self.saved())

    def test_canceled_original_cannot_queue(self):
        self.deliver_repair(self.failure())
        with database.connect(self.db) as conn:
            conn.execute(
                "UPDATE workstreams SET lifecycle='canceled' WHERE workstream_id=?",
                (self.driver.scope["workstream_id"],),
            )
        self.assertEqual(self.poll(), {"status": "complete", "outcome": "stopped"})
        self.assertEqual(self.saved()["reason_code"], "original_work_closed_or_canceled")
        self.assertNotIn("wakeup_id", self.saved())

    def test_same_input_replaced_by_operator_cannot_queue(self):
        self.deliver_repair(self.failure())
        with database.connect(self.db) as conn:
            conn.execute(
                """INSERT INTO tasks(task_id,workstream_id,lifecycle,route_id,parent_task_id,created_at,updated_at,metadata_json)
                   SELECT 'operator-retry',workstream_id,'failed',route_id,task_id,?,?,metadata_json FROM tasks WHERE task_id=?""",
                (datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat(), self.driver.task_id),
            )
        self.assertEqual(self.poll(), {"status": "complete", "outcome": "stopped"})
        self.assertEqual(self.saved()["reason_code"], "original_task_superseded")
        self.assertNotIn("wakeup_id", self.saved())

    def test_tapd_original_uses_the_same_retrigger(self):
        self.deliver_repair(self.failure(tapd=True))
        self.assertEqual(self.poll()["status"], "queued", self.saved())
        self.assertEqual(self.saved()["lineage_key"], self.incident["lineage_key"])

    def test_queued_original_cancels_on_closed_source(self):
        self.deliver_repair(self.failure())
        self.assertEqual(self.poll()["status"], "queued")
        with database.connect(self.db) as conn:
            conn.execute("UPDATE github_sources SET state='closed' WHERE source_type='issue'")
        now = datetime.now(timezone.utc) + timedelta(minutes=2)
        self.assertEqual(self.poll(now=now), {"status": "complete", "outcome": "stopped"})
        self.assertEqual(self.saved()["reason_code"], "original_source_closed")
        with database.connect(self.db) as conn:
            [request] = [row for row in wakeup.list_wakeups(conn) if row["task_id"] == self.driver.task_id]
            self.assertEqual(request["status"], "canceled")

    def test_registered_retry_expires_after_the_exact_build_is_replaced(self):
        self.deliver_repair(self.failure())
        self.assertEqual(self.poll()["status"], "queued")
        now = datetime.now(timezone.utc) + timedelta(days=2)
        with patch.object(original_resume.health, "runtime_status", return_value=None):
            self.assertEqual(self.poll(now=now), {"status": "complete", "outcome": "failed"})
        self.assertEqual(self.saved()["reason_code"], "original_retry_progress_unverified")
        with database.connect(self.db) as conn:
            [request] = [row for row in wakeup.list_wakeups(conn) if row["task_id"] == self.driver.task_id]
            self.assertEqual(request["status"], "canceled")

    def test_queued_retry_reobserves_source_and_effects_before_workspace_io(self):
        self.deliver_repair(self.failure())
        self.assertEqual(self.poll()["status"], "queued")

        runtime_path = health.runtime_dir(self.config) / "daemon.json"
        health.atomic_json(runtime_path, {**self.runtime, "source_revision": "e" * 40})
        fixture, live_source = self.original_remote()
        with fixture, patch.object(preparation, "prepare_pre_pr_retrigger_worktree") as prepare:
            self.cycle([])
            live_source.assert_not_called()
            prepare.assert_not_called()

            health.atomic_json(runtime_path, self.runtime)
            self.remote.pr["body"] = "Edited after queuing"
            self.cycle([])
            live_source.assert_called_once()
            prepare.assert_not_called()
            with database.connect(self.db) as conn:
                [request] = [row for row in wakeup.list_wakeups(conn) if row["task_id"] == self.driver.task_id]
                self.assertEqual(request["status"], "pending")

            live_source.return_value = {"number": 42, "state": "closed"}
            self.cycle([])
            prepare.assert_not_called()
        with database.connect(self.db) as conn:
            [request] = [row for row in wakeup.list_wakeups(conn) if row["task_id"] == self.driver.task_id]
            self.assertEqual(request["status"], "canceled")
            child = conn.execute("SELECT task_id FROM tasks WHERE parent_task_id=?", (self.driver.task_id,)).fetchone()
            self.assertIsNone(child)

    def test_queued_retry_rejects_source_generation_change_during_workspace_io(self):
        self.deliver_repair(self.failure())
        self.assertEqual(self.poll()["status"], "queued")

        def change_source(*_args):
            with database.connect(self.db) as conn:
                conn.execute("UPDATE github_sources SET source_updated_at='2026-12-06T00:00:00+00:00'")
            return {"ok": True}

        fixture, _ = self.original_remote()
        with fixture, patch.object(preparation, "prepare_pre_pr_retrigger_worktree", side_effect=change_source):
            self.cycle([])
        with database.connect(self.db) as conn:
            child = conn.execute("SELECT task_id FROM tasks WHERE parent_task_id=?", (self.driver.task_id,)).fetchone()
            self.assertIsNone(child)
