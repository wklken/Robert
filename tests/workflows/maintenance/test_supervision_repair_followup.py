from contextlib import closing
from datetime import timedelta
from hashlib import sha256
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.support import supervision_repair as fixtures
from robert_agent.adapters.processes import deployment_bridge, identity as worker_identity
from robert_agent.configuration import supervision as supervision_config
from robert_agent.configuration.command import validate_config
from robert_agent.execution import runtime_state as daemon_state
from robert_agent.supervision import health as supervision_health
from robert_agent.workflows.maintenance import followup as supervision_repair_followup
from robert_agent.workflows.maintenance import original_resume
from robert_agent.workflows.maintenance import repair as supervision_repair
from robert_agent.supervision import store as supervision_store


class RepairFollowupTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.RepairFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.config = self.fixture.config
        self.incident = self.fixture.incident_id
        self.now = self.fixture.when
        self.db = self.fixture.db
        self.checkout = self.fixture.worktree_root / "delivery"
        self.checkout.mkdir()

    def delivery(self, revision):
        self.fixture.auto_policy()
        self.fixture.repo["github_account"] = "bot"
        self.write_config()
        normalized = validate_config(self.fixture.config_file, skip_external=True)
        self.assertTrue(normalized["ok"], normalized.get("safe_error"))
        self.config["workers"] = normalized["workers"]
        with patch.object(
            supervision_repair,
            "probe_restricted_launcher",
            return_value={"ok": True, "status": "verified"},
        ):
            item = supervision_repair.propose(self.config, self.incident, now=self.now)
        task = item["task_id"]
        self.assertTrue(task, item)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO attempts(attempt_id,task_id,attempt_no,status,worktree_path) VALUES('delivery',?,1,'completed',?)",
                (task, str(self.checkout)),
            )
            conn.execute(
                """INSERT INTO worker_results(result_id,task_id,attempt_id,output_type,created_at,metadata_json)
                VALUES('result',?,'delivery','new_pr',?,?)""",
                (
                    task,
                    self.now.isoformat(),
                    json.dumps(
                        {
                            "audit": {
                                "status": "accepted",
                                "action_scope": {"result_head_sha": revision},
                            },
                        }
                    ),
                ),
            )
        return task

    def publish(self, task, revision):
        url = "https://github.com/acme/robert/pull/42"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            for action, external_id in (("push_existing_pr", "repair"), ("open_pr", "42")):
                receipt = {
                    "schema_version": 1,
                    "action_id": action,
                    "action_type": action,
                    "result_id": "result",
                    "task_id": task,
                    "scope": {"result_head_sha": revision},
                    "external_id": external_id,
                    "result_head_sha": revision,
                    "target_url": url,
                    "confirmation_method": "publisher_acknowledgement",
                    "confirmed_at": self.now.isoformat(),
                }
                conn.execute(
                    """INSERT INTO github_actions(action_id,result_id,task_id,action_type,audit_status,publish_status,
                    created_at,external_id,target_url,metadata_json) VALUES (?,'result',?,?,'accepted','published',?,?,?,?)""",
                    (
                        action,
                        task,
                        action,
                        self.now.isoformat(),
                        external_id,
                        url,
                        json.dumps({"publish": {"receipt": receipt}}),
                    ),
                )
                conn.execute(
                    """INSERT INTO publication_intents(publication_id,action_id,idempotency_key,request_fingerprint,
                    status,created_at,updated_at,remote_evidence_json) VALUES (?,?,?,?,'published',?,?,?)""",
                    (
                        action,
                        action,
                        action,
                        "request",
                        self.now.isoformat(),
                        self.now.isoformat(),
                        json.dumps({"status": "confirmed_effect", "receipt": receipt}),
                    ),
                )
        return url

    def test_completed_followup_picks_up_a_late_related_incident(self):
        self.delivery("a" * 40)
        with patch.object(supervision_repair, "verify", return_value={"status": "verified"}) as verify:
            first = supervision_repair_followup.poll(self.config, now=self.now)
            self.assertEqual(first["status"], "verified")
            self.assertEqual(supervision_repair_followup.poll(self.config, now=self.now)["status"], "idle")
            with closing(supervision_repair._connect(self.config)) as conn, conn:
                supervision_repair._store(
                    conn,
                    ("repair", "late-peer", "related"),
                    {"status": "related", "repair_incident_id": self.incident},
                    self.now,
                )
            later = supervision_repair_followup.poll(self.config, now=self.now + timedelta(seconds=1))
            self.assertEqual(later["incident_id"], self.incident)
            self.assertEqual(verify.call_count, 2)

    def test_terminal_bridge_failure_reports_once_without_retrying_the_original(self):
        task_id = self.delivery("a" * 40)
        self.publish(task_id, "a" * 40)
        proof = {
            "status": "pending",
            "bridge_status": "rolled_back",
            "deployment_id": "b" * 64,
            "reason_code": "deployment_bridge_rolled_back",
        }
        verification = {"deployed_verified": proof}
        with closing(supervision_repair._connect(self.config)) as conn, conn:
            supervision_repair._store(conn, ("repair", self.incident, "verification"), verification, self.now)
        with closing(sqlite3.connect(self.db)) as conn:
            before = conn.execute("SELECT count(*) FROM wakeups WHERE reason='manual_operator_request'").fetchone()[0]
        with patch.object(
            supervision_repair,
            "verify",
            return_value={"status": "verification_pending", "verification": verification},
        ):
            outcome = supervision_repair_followup.poll(self.config, now=self.now)
        self.assertEqual(outcome["status"], "deployment_ended")
        self.assertTrue(supervision_repair_followup._finish_deployment(self.config, self.incident, proof, self.now))
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM notifications WHERE notification_type='supervision_notice'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM wakeups WHERE reason='manual_operator_request'").fetchone()[0],
                before,
            )

    def test_exact_live_deployment_runs_original_followup_before_pr_merge(self):
        self.delivery("a" * 40)
        proof = {"status": "verified", "deployment_id": "b" * 64}
        verification = {"deployed_verified": proof, "mainline_verified": {"status": "pending"}}
        with (
            patch.object(
                supervision_repair,
                "verify",
                return_value={"status": "verification_pending", "verification": verification},
            ),
            patch.object(original_resume, "poll", return_value={"status": "queued"}) as resume,
        ):
            outcome = supervision_repair_followup.poll(self.config, now=self.now)
        resume.assert_called_once_with(self.config, self.incident, deployment=proof, now=self.now)
        self.assertEqual(outcome["original_resume"], {"status": "queued"})
        self.assertEqual(outcome["verification"]["mainline_verified"]["status"], "pending")

    def configure_bridge(self, source):
        self.fixture.repo["github_account"] = "bot"
        bridge = self.fixture.launcher.parent / "bridge.py"
        bridge.write_text(f"#!{sys.executable}\n{source}")
        bridge.chmod(0o700)
        settings = self.config["supervision"]
        settings["repair"]["deployment_command"] = [str(bridge)]
        sidecar = self.fixture.launcher.parent / "provenance.json"
        manifest = {
            "schema_version": 1,
            "source_revision": "b" * 40,
            "source_digest": "c" * 64,
            "artifact_sha256": "d" * 64,
        }
        manifest["build_id"] = (
            "robert-build-" + sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        )
        sidecar.write_text(json.dumps(manifest))
        settings["build_manifest"] = str(sidecar)
        self.write_config()
        return bridge

    def write_config(self, *, settings=None):
        (self.fixture.checkout / ".git").mkdir(exist_ok=True)
        self.fixture.config_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "data_dir": str(self.db.parent),
                    "database": self.db.name,
                    "github": {"account": "bot"},
                    "supervision": settings if settings is not None else self.config["supervision"],
                    "workers": {
                        "repair": {
                            "adapter": "command",
                            "command": [sys.executable, "-c", "pass"],
                            "model": "test",
                            "effort": "medium",
                        },
                    },
                    "default_worker": "repair",
                    "repos": [
                        {
                            "full_name": "acme/robert",
                            "checkout": str(self.fixture.checkout),
                            "worktrees": str(self.fixture.worktree_root),
                            "default_branch": "main",
                            "trusted_actors": ["maintainer"],
                        }
                    ],
                }
            )
        )

    def confirmed_remote(self, revision, url):
        return {
            "head_sha": revision,
            "base_ref": "main",
            "repository": "acme/robert",
            "author": "bot",
            "html_url": url,
            "state": "open",
            "merged": False,
        }

    def running_build(self, revision, started, *, owner="fixture-daemon", previous=None):
        identity = worker_identity.capture_process_identity(os.getpid())
        with closing(sqlite3.connect(self.db)) as conn, conn:
            if previous:
                daemon_state.release_daemon_lease(conn, previous["lease_id"], now=started.isoformat())
                daemon_state.finish_daemon_run(conn, previous["run_id"], "stopped", now=started.isoformat())
            run = daemon_state.start_daemon_run(
                conn, owner_id=owner, config_path=self.fixture.config_file, now=started.isoformat()
            )
            lease = daemon_state.acquire_daemon_lease(
                conn,
                resource_key=f"database:{self.db}",
                owner_id=run["daemon_run_id"],
                ttl_seconds=3600,
                now=started.isoformat(),
            )
        return {
            "status": "running",
            "run_id": run["daemon_run_id"],
            "lease_id": lease["lease_id"],
            "pid": os.getpid(),
            "process_identity": identity,
            "started_at": started.isoformat(),
            "observed_at": started.isoformat(),
            "build_status": "verified",
            "build_id": "fixture-build",
            "source_revision": revision,
        }

    def test_verified_pr_is_handed_to_deployment_bridge(self):
        revision = "a" * 40
        task = self.delivery(revision)
        url = self.publish(task, revision)
        bridge = self.configure_bridge(
            "import json, sys\n"
            "from pathlib import Path\n"
            "request = json.load(sys.stdin)\n"
            "Path(__file__).with_suffix('.json').write_text(json.dumps(request))\n"
            "print(json.dumps(dict(deployment_id=request['deployment_id'], status='queued')))\n"
        )
        remote = self.confirmed_remote(revision, url)
        with (
            patch.object(supervision_repair, "_code_proof", return_value={"status": "verified", "revision": revision}),
            patch.object(supervision_repair, "_clean_revision", return_value=True),
            patch.object(supervision_repair, "_github", return_value=remote),
        ):
            explicit = supervision_repair.verify(self.config, self.incident, checkout=self.checkout, now=self.now)
            self.assertEqual(explicit["verification"]["deployed_verified"]["reason_code"], "deployment_not_requested")
            self.assertFalse(bridge.with_suffix(".json").exists())
            outcome = supervision_repair_followup.poll(self.config, now=self.now)
        request = json.loads(bridge.with_suffix(".json").read_text())
        self.assertEqual(
            request,
            {
                "schema_version": 1,
                "deployment_id": request["deployment_id"],
                "repository": "acme/robert",
                "revision": revision,
                "base_branch": "main",
                "pr_url": url,
            },
        )
        self.assertRegex(request["deployment_id"], r"^[a-f0-9]{64}$")
        self.assertEqual(outcome["verification"]["deployed_verified"]["bridge_status"], "queued")

    def test_restart_reconciles_the_same_request_and_requires_exact_live_build(self):
        revision = "a" * 40
        url = self.publish(self.delivery(revision), revision)
        bridge = self.configure_bridge(
            "import json, sys, time\n"
            "from pathlib import Path\n"
            "request = json.load(sys.stdin)\n"
            "log = Path(__file__).with_suffix('.jsonl')\n"
            "first = not log.exists()\n"
            "with log.open('a') as stream: stream.write(json.dumps(request) + '\\n')\n"
            "if first: time.sleep(60)\n"
            "print(json.dumps(dict(deployment_id=request['deployment_id'], status='applied')))\n"
        )
        runtime = self.running_build("b" * 40, self.now + timedelta(minutes=1))
        path = supervision_health.runtime_dir(self.config) / "daemon.json"
        supervision_health.atomic_json(path, runtime)
        with (
            patch.object(supervision_repair, "_code_proof", return_value={"status": "verified", "revision": revision}),
            patch.object(supervision_repair, "_clean_revision", return_value=True),
            patch.object(supervision_repair, "_github", return_value=self.confirmed_remote(revision, url)),
        ):
            with patch.object(deployment_bridge, "_TIMEOUT_SECONDS", 1):
                first = supervision_repair_followup.poll(self.config, now=self.now)["verification"]["deployed_verified"]
            self.assertEqual(first["reason_code"], "deployment_bridge_timeout")
            self.assertEqual(first["bridge_status"], "unknown")
            self.assertEqual(first["requested_at"], self.now.isoformat())
            self.write_config()
            self.assertEqual(
                supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=4))["status"], "idle"
            )
            second = supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=5))["verification"]
            self.assertEqual(second["deployed_verified"]["bridge_status"], "applied")
            self.assertEqual(second["deployed_verified"]["status"], "pending")
            self.assertEqual(second["deployed_verified"]["requested_at"], first["requested_at"])
            self.assertEqual(second["mainline_verified"]["status"], "pending")
            runtime = self.running_build(
                revision, self.now + timedelta(minutes=6), owner="deployed-daemon", previous=runtime
            )
            supervision_health.atomic_json(path, {**runtime, "lease_id": "other-lease"})
            mismatched = supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=10))
            self.assertEqual(mismatched["verification"]["deployed_verified"]["status"], "pending")
            supervision_health.atomic_json(path, runtime)
            verified = supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=15))[
                "verification"
            ]
            self.assertEqual(verified["deployed_verified"]["status"], "verified")
            self.assertEqual(verified["deployed_verified"]["source_revision"], revision)
            self.assertEqual(verified["deployed_verified"]["lease_id"], runtime["lease_id"])
            self.assertEqual(verified["deployed_verified"]["run_id"], runtime["run_id"])
            self.assertEqual(verified["mainline_verified"]["status"], "pending")
            self.assertEqual(verified["original_progress"]["status"], "pending")
        requests = [json.loads(line) for line in bridge.with_suffix(".jsonl").read_text().splitlines()]
        self.assertEqual(requests, [requests[0], requests[0]])
        self.assertEqual(requests[0]["deployment_id"], first["deployment_id"])

    def test_reload_after_bridge_exit_reconciles_the_durable_reservation(self):
        revision = "a" * 40
        url = self.publish(self.delivery(revision), revision)
        bridge = self.configure_bridge(
            "import json, sys\n"
            "from pathlib import Path\n"
            "request = json.load(sys.stdin)\n"
            "log = Path(__file__).with_suffix('.jsonl')\n"
            "first = not log.exists()\n"
            "with log.open('a') as stream: stream.write(json.dumps(request) + '\\n')\n"
            "print(json.dumps(dict(deployment_id=request['deployment_id'], status='queued' if first else 'applied')))\n"
        )
        submit = deployment_bridge.submit

        def reload_after_submit(*args):
            self.assertEqual(submit(*args), ("queued", None))
            raise SystemExit("supervisor reload after submit")

        with (
            patch.object(supervision_repair, "_code_proof", return_value={"status": "verified", "revision": revision}),
            patch.object(supervision_repair, "_clean_revision", return_value=True),
            patch.object(supervision_repair, "_github", return_value=self.confirmed_remote(revision, url)),
        ):
            with patch.object(deployment_bridge, "submit", side_effect=reload_after_submit):
                with self.assertRaisesRegex(SystemExit, "supervisor reload after submit"):
                    supervision_repair_followup.poll(self.config, now=self.now)
            original = json.loads(bridge.with_suffix(".jsonl").read_text())
            with closing(sqlite3.connect(self.db)) as conn:
                saved = supervision_store.get_checkpoint(conn, "repair", original["deployment_id"], "host_deployment")
            self.assertEqual(saved["metadata"]["status"], "requesting")
            self.assertEqual(saved["metadata"]["request"], original)
            self.assertEqual(
                supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=6))["status"], "idle"
            )
            latest = supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=7))
            self.assertEqual(latest["verification"]["deployed_verified"]["bridge_status"], "applied")
        requests = [json.loads(line) for line in bridge.with_suffix(".jsonl").read_text().splitlines()]
        self.assertEqual(requests, [original, original])

    def test_disk_policy_revocation_blocks_a_stale_config_object(self):
        revision = "a" * 40
        url = self.publish(self.delivery(revision), revision)
        self.configure_bridge("raise AssertionError('must not run')\n")
        settings = self.config["supervision"]
        self.write_config(settings={**settings, "repair": {**settings["repair"], "deployment_command": []}})
        with (
            patch.object(supervision_repair, "_code_proof", return_value={"status": "verified", "revision": revision}),
            patch.object(supervision_repair, "_clean_revision", return_value=True),
            patch.object(supervision_repair, "_github", return_value=self.confirmed_remote(revision, url)),
            patch.object(deployment_bridge, "submit", side_effect=AssertionError("revoked")),
        ):
            outcome = supervision_repair_followup.poll(self.config, now=self.now)
        self.assertEqual(outcome["verification"]["deployed_verified"]["reason_code"], "deployment_policy_changed")

    def test_published_repair_cannot_deploy_after_its_worker_is_replaced(self):
        revision = "a" * 40
        url = self.publish(self.delivery(revision), revision)
        self.configure_bridge("raise AssertionError('must not run')\n")
        path = self.fixture.config_file
        changed = json.loads(path.read_text())
        changed["workers"]["repair"]["command"] = [sys.executable, "-c", "raise SystemExit(1)"]
        path.write_text(json.dumps(changed))
        with (
            patch.object(supervision_repair, "_code_proof", return_value={"status": "verified", "revision": revision}),
            patch.object(supervision_repair, "_clean_revision", return_value=True),
            patch.object(supervision_repair, "_github", return_value=self.confirmed_remote(revision, url)),
            patch.object(deployment_bridge, "submit", side_effect=AssertionError("revoked")),
        ):
            outcome = supervision_repair_followup.poll(self.config, now=self.now)
        self.assertEqual(
            outcome["verification"]["deployed_verified"]["reason_code"], "deployment_repair_authority_revoked"
        )

    def test_merged_repair_requests_deployment_only_without_a_verified_live_fix(self):
        revision = "a" * 40
        url = self.publish(self.delivery(revision), revision)
        self.configure_bridge("raise AssertionError('acts through mocked bridge')\n")
        merged = "b" * 40
        runtime = self.running_build(merged, self.now)
        remote = {**self.confirmed_remote(revision, url), "merged": True, "state": "closed", "merge_commit_sha": merged}

        def github(path, jq):
            return remote if path.endswith("/pulls/42") else {"sha": merged}

        with (
            patch.object(supervision_repair, "_code_proof", return_value={"status": "verified", "revision": revision}),
            patch.object(supervision_repair, "_clean_revision", return_value=True),
            patch.object(supervision_repair, "_github", side_effect=github),
            patch.object(deployment_bridge, "submit", return_value=("queued", None)) as bridge,
        ):
            live = supervision_repair_followup.poll(self.config, now=self.now, runtime=runtime)
            self.assertEqual(live["verification"]["deployed_verified"]["status"], "verified")
            bridge.assert_not_called()
            absent = supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=5))
            self.assertEqual(absent["verification"]["mainline_verified"]["status"], "verified")
            self.assertEqual(absent["verification"]["deployed_verified"]["bridge_status"], "queued")
            bridge.assert_called_once()

    def test_unconfirmed_publication_live_pr_and_manifest_cannot_start_deployment(self):
        revision = "a" * 40
        task = self.delivery(revision)
        self.configure_bridge("raise AssertionError('must not run')\n")
        with (
            patch.object(supervision_repair, "_code_proof", return_value={"status": "verified", "revision": revision}),
            patch.object(supervision_repair, "_clean_revision", return_value=True),
            patch.object(deployment_bridge, "submit", side_effect=AssertionError("must not start deployment")),
        ):
            unpublished = supervision_repair_followup.poll(self.config, now=self.now)
            self.assertEqual(
                unpublished["verification"]["deployed_verified"]["reason_code"], "deployment_pr_not_confirmed"
            )
            url = self.publish(task, revision)
            remote = self.confirmed_remote("b" * 40, url)
            with patch.object(supervision_repair, "_github", return_value=remote):
                mismatched = supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=5))
            self.assertEqual(
                mismatched["verification"]["deployed_verified"]["reason_code"], "deployment_pr_identity_mismatch"
            )
            del self.config["supervision"]["build_manifest"]
            with patch.object(supervision_repair, "_github", return_value=self.confirmed_remote(revision, url)):
                no_manifest = supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=10))
            self.assertEqual(
                no_manifest["verification"]["deployed_verified"]["reason_code"], "deployment_build_manifest_unavailable"
            )

    def test_default_deployment_setting_preserves_legacy_policy_shape(self):
        policy = self.fixture.auto_policy()
        baseline = supervision_config.normalize_repair(policy)
        self.assertEqual(supervision_config.normalize_repair({**policy, "deployment_command": []}), baseline)
        for argv in ("/absolute/bridge", ["relative/bridge"], ["/absolute/bridge", "\0"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, "deployment_command"):
                supervision_config.normalize_repair({**policy, "deployment_command": argv})

    def test_waits_for_audited_delivery_before_claim(self):
        from robert_agent.workflows.maintenance import (
            followup as supervision_repair_followup,
        )

        supervision_repair.propose(self.config, self.incident, now=self.now)
        with patch.object(supervision_repair, "verify", side_effect=AssertionError("no delivery")):
            self.assertEqual(
                supervision_repair_followup.poll(self.config, now=self.now)["status"],
                "idle",
            )
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertIsNone(supervision_store.get_checkpoint(conn, "repair", self.incident, "followup"))

    def test_claim_is_durable_before_io_and_complete_stops_polling(self):
        from robert_agent.workflows.maintenance import (
            followup as supervision_repair_followup,
        )

        self.delivery("a" * 40)
        visits = []

        def verify(config, incident_id, *, checkout, runtime, now, expected_delivery, request_deployment):
            self.assertEqual((incident_id, checkout), (self.incident, self.checkout.resolve()))
            self.assertEqual(expected_delivery, ("result", "a" * 40))
            self.assertTrue(request_deployment)
            with closing(sqlite3.connect(self.db)) as conn:
                state = supervision_store.get_checkpoint(conn, "repair", self.incident, "followup")["metadata"]
            self.assertEqual(state["status"], "checking")
            self.assertTrue(state["claim_id"])
            self.assertGreaterEqual(state["next_check_at"], (now + timedelta(minutes=5)).isoformat())
            self.assertEqual(supervision_repair_followup.poll(config, now=now)["status"], "busy")
            visits.append(now)
            return {"status": "verification_pending" if len(visits) == 1 else "verified"}

        with patch.object(supervision_repair, "verify", side_effect=verify):
            self.assertEqual(
                supervision_repair_followup.poll(self.config, now=self.now)["status"],
                "verification_pending",
            )
            self.assertEqual(
                supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=4))["status"],
                "idle",
            )
            self.assertEqual(
                supervision_repair_followup.poll(self.config, now=self.now + timedelta(minutes=5))["status"],
                "verified",
            )
            self.assertEqual(
                supervision_repair_followup.poll(self.config, now=self.now + timedelta(days=1))["status"],
                "idle",
            )
        self.assertEqual(len(visits), 2)

    def test_verified_code_reuses_only_matching_policy_and_clean_revision(self):
        def git(*args):
            return subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    *args,
                ],
                cwd=self.checkout,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "repair")
        self.delivery(git("rev-parse", "HEAD"))
        with patch.object(supervision_repair, "probe_restricted_launcher", return_value={"ok": True}) as probe:
            first = supervision_repair.verify(self.config, self.incident, checkout=self.checkout, now=self.now)
            self.assertEqual(first["verification"]["code_verified"]["status"], "verified")
            second = supervision_repair.verify(self.config, self.incident, checkout=self.checkout, now=self.now)
            self.assertEqual(
                second["verification"]["code_verified"],
                first["verification"]["code_verified"],
            )
            self.assertEqual(probe.call_count, 1)
            self.config["supervision"]["repair"]["verification_commands"] = [[sys.executable, "-c", "assert True"]]
            changed = supervision_repair.verify(self.config, self.incident, checkout=self.checkout, now=self.now)
            self.assertEqual(changed["verification"]["code_verified"]["status"], "verified")
            self.assertEqual(probe.call_count, 2)
            (self.checkout / "dirty").write_text("unexpected")
            dirty = supervision_repair.verify(self.config, self.incident, checkout=self.checkout, now=self.now)
            self.assertEqual(dirty["verification"]["code_verified"]["status"], "unobservable")
            self.assertEqual(probe.call_count, 2)

    def test_mainline_checks_immutable_remote_shas_when_local_history_is_absent(self):
        revision, merged, tip = "a" * 40, "b" * 40, "c" * 40
        delivery = {
            "revision": revision,
            "pr_url": "https://github.com/acme/robert/pull/42",
        }
        policy = {"repository": "acme/robert"}
        for comparison_status, expected in [
            ("ahead", "verified"),
            ("diverged", "unobservable"),
        ]:
            with self.subTest(comparison=comparison_status):

                def remote(path, _jq):
                    if path.endswith("/pulls/42"):
                        return {
                            "merged": True,
                            "head_sha": revision,
                            "merge_commit_sha": merged,
                            "base_ref": "main",
                            "repository": "acme/robert",
                        }
                    if path.endswith("/git/ref/heads/main"):
                        return {"sha": tip}
                    self.assertEqual(path, f"repos/acme/robert/compare/{merged}...{tip}?per_page=1")
                    return {
                        "status": comparison_status,
                        "base_sha": merged,
                        "merge_base_sha": merged,
                    }

                with patch.object(supervision_repair, "_github", side_effect=remote):
                    self.assertEqual(
                        supervision_repair._merged_on_target(delivery, policy, self.fixture.repo, "main")["status"],
                        expected,
                    )


if __name__ == "__main__":
    unittest.main()
