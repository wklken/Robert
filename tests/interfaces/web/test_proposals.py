from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from robert_agent.interfaces.web.server import ControlContext, build_http_response, handle_dashboard_post
from robert_agent.persistence import database
from robert_agent.persistence.schema.database import init_database
from robert_agent.persistence.stores import proposals as store
from robert_agent.persistence.stores import repos
from robert_agent.work.application.web_setup import prepare_repositories


class ProposalWebTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.database = Path(workspace.name) / "robert.db"
        init_database(self.database)

    def test_proposals_page_and_collection_are_available_read_only(self):
        status, _, page = build_http_response("/proposals", self.database)
        self.assertEqual(status, 200)
        self.assertIn(b"proposals.js", page)
        status, _, body = build_http_response("/api/proposals", self.database)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"proposals": []})

    def test_unsupported_filter_is_rejected(self):
        status, _, _ = build_http_response("/api/proposals?status=unknown", self.database)
        self.assertEqual(status, 400)

    def test_overview_shows_pending_clarification_when_todays_recommendations_are_empty(self):
        with closing(database.connect(self.database)) as conn, conn:
            self._proposal(conn, 1, feasibility="needs_clarification")
        status, _, body = build_http_response("/api/proposals/overview", self.database)
        self.assertEqual(status, 200)
        categories = {section["status"]: section for section in json.loads(body)["categories"]}
        self.assertEqual(categories["today"], {"status": "today", "count": 0, "proposals": []})
        self.assertEqual(categories["pending"]["count"], 1)
        self.assertEqual(categories["pending"]["proposals"][0]["proposal_id"], "p-1")
        self.assertEqual(categories["pending"]["proposals"][0]["report"]["feasibility"], "needs_clarification")
        self.assertEqual(
            set(categories),
            {"today", "pending", "blocked", "investigating", "held", "approved", "admitted", "discarded"},
        )

    def test_overview_counts_all_visible_rows_and_pages_past_the_previews(self):
        with closing(database.connect(self.database)) as conn, conn:
            for name in ("a/b", "c/d"):
                repos.insert_for_upsert_control_repo(conn, f"repo:{name}", name, "worker", "main", ".", ".")
            for index in range(1, 107):
                self._proposal(conn, index, repository_candidates=["a/b"])
            self._proposal(conn, 107, repository_candidates=["a/b", "c/d"])
            self._proposal(conn, 108, repository_candidates=["a/b"], status="held")
            self._proposal(conn, 109, recommendation="high", repository_candidates=["a/b"])
            self._proposal(conn, 110, repository_candidates=["a/b"], feasibility="unassessed")
        context = ControlContext(
            str(self.database), "web-operator", frozenset({"repo:a/b"}), frozenset(), frozenset(), "csrf", True, None
        )
        status, _, body = build_http_response("/api/proposals/overview", self.database, context)
        self.assertEqual(status, 200)
        categories = {section["status"]: section for section in json.loads(body)["categories"]}
        self.assertEqual(categories["today"]["count"], 107)
        self.assertEqual(categories["pending"]["count"], 108)
        self.assertEqual(categories["held"]["count"], 1)
        self.assertEqual(
            [proposal["proposal_id"] for proposal in categories["today"]["proposals"]],
            ["p-109", "p-106", "p-105", "p-104", "p-103"],
        )
        self.assertEqual(
            [proposal["proposal_id"] for proposal in categories["pending"]["proposals"]],
            ["p-110", "p-109", "p-106", "p-105", "p-104"],
        )
        url = "/api/proposals?status=pending&offset="
        status, _, body = build_http_response(url + "5", self.database, context)
        self.assertEqual(status, 200)
        page = json.loads(body)
        self.assertTrue(page["has_more"])
        self.assertEqual([p["proposal_id"] for p in page["proposals"]], [f"p-{i}" for i in range(103, 3, -1)])
        status, _, body = build_http_response(url + "105", self.database, context)
        self.assertEqual(status, 200)
        page = json.loads(body)
        self.assertFalse(page["has_more"])
        self.assertEqual([p["proposal_id"] for p in page["proposals"]], ["p-3", "p-2", "p-1"])
        for invalid in ("", "-1", "invalid", "99999999999999999999", "1&offset=2"):
            self.assertEqual(build_http_response(url + invalid, self.database, context)[0], 400)

    @staticmethod
    def _proposal(
        conn, index, *, status="pending", repository_candidates=(), feasibility="ready", recommendation="low"
    ):
        now = f"2026-11-22T01:{index // 60:02d}:{index % 60:02d}+00:00"
        proposal_id = f"p-{index}"
        store.create(
            conn,
            {
                "proposal_id": proposal_id,
                "source_identity": f"source-{index}",
                "source_key": f"source-{index}",
                "status": status,
                "version": 1,
                "revision": 1,
                "fingerprint": "abc",
                "created_at": now,
                "updated_at": now,
            },
        )
        store.record_revision(
            conn,
            {
                "proposal_id": proposal_id,
                "revision": 1,
                "source_json": json.dumps(
                    {
                        "title": proposal_id,
                        "repository_candidates": [{"repository": name} for name in repository_candidates],
                    }
                ),
                "report_json": json.dumps({"feasibility": feasibility, "recommendation": recommendation}),
                "created_at": now,
            },
        )

    def test_web_approval_requires_csrf_and_returns_one_durable_decision(self):
        config = {
            "db_path": str(self.database),
            "repos": [
                {
                    "full_name": "a/b",
                    "github_account": "worker",
                    "default_base_branch": "main",
                    "worktree_root": ".",
                    "repo_root": ".",
                }
            ],
        }
        prepare_repositories(config)
        now = "2026-11-22T01:00:00+00:00"
        with closing(database.connect(self.database)) as conn, conn:
            store.create(
                conn,
                {
                    "proposal_id": "p-1",
                    "source_identity": "github:a/b:1",
                    "repo_id": "repo:a/b",
                    "status": "pending",
                    "version": 1,
                    "revision": 1,
                    "source_key": "github:a/b:issue:1",
                    "fingerprint": "abc",
                    "created_at": now,
                    "updated_at": now,
                },
            )
            store.record_revision(
                conn,
                {
                    "proposal_id": "p-1",
                    "revision": 1,
                    "source_json": "{}",
                    "report_json": "{}",
                    "created_at": now,
                },
            )
        context = ControlContext(
            str(self.database),
            "web-operator",
            frozenset({"repo:a/b"}),
            frozenset(),
            frozenset({"http://localhost:8765"}),
            "csrf",
            True,
            None,
            proposal_enabled=True,
        )
        url = "/api/proposals/p-1/decisions"
        body = b'{"action":"approve","expected_version":1}'
        headers = {
            "host": "localhost:8765",
            "origin": "http://localhost:8765",
            "content-type": "application/json",
            "x-idempotency-key": "abc",
        }
        self.assertEqual(handle_dashboard_post(url, body, self.database, context, headers)[0], 403)
        headers["x-robert-csrf-token"] = "csrf"
        for _ in range(2):
            status, _, result = handle_dashboard_post(url, body, self.database, context, headers)
            self.assertEqual(status, 200, result)
            result = json.loads(result)
            self.assertEqual(result["status"], "approved")
            self.assertEqual(len(result["decisions"]), 1)
            self.assertEqual(result["decisions"][0]["actor"], "web-operator")
