from contextlib import closing
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from robert_agent.foundation import values
from robert_agent.persistence import database
from robert_agent.persistence.queries import proposals as queries
from robert_agent.readmodels import proposals
from robert_agent.work import proposal_requests
from robert_agent.work.application import proactive_scan, proposal_commands, web_setup


class ProactiveScanTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        checkout = root / "checkout"
        checkout.mkdir()
        self.repo = {
            "full_name": "owner/repo",
            "github_account": "robot",
            "default_base_branch": "main",
            "repo_root": str(checkout),
            "worktree_root": str(root / "trees"),
        }
        self.config = {
            "db_path": str(root / "database"),
            "data_dir": str(root),
            "repos": [self.repo],
            "proposer": {"enabled": True, "gateway_metadata": "fixture", "model": "test"},
        }
        self.settings = {
            "recent_reflection": {"commit_limit": 2, "interval_days": 1, "time": "07:00"},
            "architecture_review": {"modules": ["router"], "interval_days": 7, "time": "06:00"},
            "auto_github": True,
        }
        self.now = values.utc_now()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Robert")
        self.git("config", "user.email", "fixture@example.test")
        (checkout / "router").mkdir()
        (checkout / "router" / "rules.py").write_text("def normalize():\n    return 1\n")
        self.git("add", "router")
        self.git("commit", "-m", "Initial routing")
        self.git("remote", "add", "upstream", str(checkout))
        web_setup.prepare_repositories(self.config)

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo["repo_root"], check=True, capture_output=True, text=True
        ).stdout.strip()

    def finding(self, kind, risk="ordinary"):
        def model(**kwargs):
            if "items" not in kwargs["evidence"]:
                return {"decision": "publish", "title": "Routing output differs", "body": "Check the returned value."}
            evidence = next(item for item in kwargs["evidence"]["items"] if item.get("path") == "router/rules.py")
            return {
                "findings": [
                    {
                        "kind": kind,
                        "risk": risk,
                        "priority": "high",
                        "title": "Router boundary",
                        "summary": "Fixture detail",
                        "scope": "Change routing",
                        "verification": "Verify the output",
                        "evidence": [{"id": evidence["id"], "line": evidence["start"]}],
                        "ticket": None,
                    }
                ]
            }

        return model

    def run_review(self, kind, model, *, dry_run=False, **mocks):
        with (
            patch.object(proactive_scan.gateway, "load_gateway", return_value="fixture"),
            patch.object(proactive_scan.gateway, "request_json", side_effect=model),
            patch.object(proactive_scan.github, "pull_requests", return_value=[{"number": 101, "title": "routing"}]),
        ):
            return proactive_scan.run(
                self.config, self.repo, self.settings, kind, now=self.now, dry_run=dry_run, **mocks
            )

    def test_architecture_dry_run_and_triage_do_not_enqueue_execution(self):
        result = self.run_review("architecture_review", self.finding("architecture"), dry_run=True)
        self.assertEqual(result["findings"], 1)
        self.assertEqual(proposals.read(self.config["db_path"]), [])
        result = self.run_review("architecture_review", self.finding("architecture"))
        self.assertEqual(result["filed"], 0)
        [row] = proposals.read(self.config["db_path"])
        proposal_commands.decide(
            self.config["db_path"],
            row["proposal_id"],
            action="approve",
            expected_version=row["version"],
            idempotency_key="accept-architecture-fixture",
            context=SimpleNamespace(
                actor_kind="operator", actor_identity="tester", allowed_repo_ids=["repo:owner/repo"]
            ),
        )
        with closing(database.connect(self.config["db_path"])) as conn:
            self.assertEqual(proposal_requests.pending(conn, self.config), [])
        self.assertEqual(proposals.read(self.config["db_path"])[0]["status"], "approved")

    def test_architecture_review_skips_a_module_missing_from_the_pinned_commit(self):
        self.settings["architecture_review"]["modules"] = ["removed-module", "router"]

        result = self.run_review("architecture_review", self.finding("architecture"))

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reviewed"], 1)
        [proposal] = proposals.read(self.config["db_path"])
        self.assertEqual(proposal["report"]["evidence"][0]["path"], "router/rules.py")

    def test_recent_scan_files_and_binds_one_issue_across_replay(self):
        model = self.finding("regression")
        with patch("robert_agent.work.application.proactive_publication.issues") as issues:
            issues.create.side_effect = lambda repo, title, body: {
                "id": 123,
                "html_url": "https://github.com/owner/repo/issues/999",
                "user": {"login": "robot"},
                "title": title,
                "body": body,
            }
            first = self.run_review("recent_reflection", model)
            second = self.run_review("recent_reflection", model)
        self.assertEqual(first["filed"], 1)
        self.assertEqual(second["filed"], 0)
        self.assertEqual(second["reviewed"], 0)
        issues.create.assert_called_once()
        [row] = proposals.read(self.config["db_path"])
        self.assertEqual(row["status"], "pending")
        detail = proposals.read(self.config["db_path"], proposal_id=row["proposal_id"])[0]
        self.assertEqual(detail["ticket"]["url"], "https://github.com/owner/repo/issues/999")
        with closing(database.connect(self.config["db_path"])) as conn:
            self.assertTrue(queries.scan_result(conn, "reflection-bound:github:owner/repo:123"))

    def test_security_result_is_redacted_from_the_proposer_view(self):
        model = self.finding("regression", risk="security")
        with patch("robert_agent.work.application.proactive_publication.issues") as issues:
            result = self.run_review("recent_reflection", model)
            self.assertEqual(result["filed"], 0)
            issues.create.assert_not_called()
        [row] = proposals.read(self.config["db_path"])
        self.assertTrue(row["restricted"])
        self.assertNotIn("Fixture detail", str(row))
        with closing(database.connect(self.config["db_path"])) as conn:
            self.assertEqual(queries.current(conn, include_restricted=False), [])
