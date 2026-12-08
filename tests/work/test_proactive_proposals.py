import unittest
from unittest.mock import Mock, patch

from robert_agent.work import proactive_proposals as policy
from robert_agent.work.application import proactive_publication as publication


class ProactiveProposalTests(unittest.TestCase):
    def test_sensitive_and_uncertain_findings_cannot_reach_github(self):
        for risk in ("security", "uncertain", None):
            with self.subTest(risk=risk):
                self.assertNotEqual(
                    policy.destination({"risk": risk, "kind": "regression"}, {"auto_github": True}),
                    "github",
                )
        self.assertEqual(
            policy.destination({"risk": "security"}, {"security_tapd_project": "tapd.example.test/123"}),
            "tapd",
        )

    def test_recommendations_require_triage(self):
        settings = {"auto_github": True}
        self.assertEqual(policy.destination({"risk": "ordinary", "kind": "architecture"}, settings), None)
        self.assertEqual(policy.destination({"risk": "ordinary", "kind": "dependency"}, settings), None)

    def test_ordinary_regression_requires_separate_public_copy(self):
        finding = {"risk": "ordinary", "kind": "regression"}
        settings = {"auto_github": True}
        self.assertIsNone(policy.destination(finding, settings))
        self.assertEqual(policy.destination({**finding, "public_copy": {"title": "Regression"}}, settings), "github")

    def test_unknown_github_post_can_only_reconcile(self):
        adapter = Mock()
        adapter.find_created.return_value = []
        intent = {
            "marker": "finding-abc",
            "created_at": "2026-12-06T00:00:00Z",
            "actor": "robot",
            "repository": "owner/repo",
            "title": "Title",
            "body": "Body",
            "destination": "github",
        }
        with patch.object(publication, "issues", adapter):
            self.assertIsNone(publication.remote_receipt({}, intent, create=False))
        adapter.create.assert_not_called()

    def test_public_review_withholds_sensitive_paths_and_public_copy(self):
        finding = {
            "risk": "ordinary",
            "title": "Routing issue",
            "summary": "Unexpected result",
            "scope": "Check boundary",
            "verification": "Use fixture",
            "evidence": [{"path": "auth/policy.py"}],
        }
        self.assertFalse(policy.permits_disclosure_review(finding))
        self.assertIsNone(policy.public_copy({"decision": "publish", "title": "Token handling", "body": "Unexpected."}))

    def test_security_receipt_is_only_read_from_selected_tapd_project(self):
        client = Mock()
        client.create_reflection_bug.return_value = "91"
        client.get_item.return_value = Mock(
            title="[reflection-abc] Restricted", description="reflection-abc", external_id="91"
        )
        config = {"tapd": {}, "data_dir": "/unused"}
        intent = {
            "marker": "reflection-abc",
            "repository": "owner/repo",
            "title": "Restricted",
            "body": "Private note",
            "destination": "tapd",
            "project": "tapd.example.test/123",
        }
        with (
            patch.object(publication, "issues") as github,
            patch.object(publication.tapd_client, "client_for", return_value=client),
        ):
            receipt = publication.remote_receipt(config, intent, create=True)
            client.find_reflection_bugs.return_value = [client.get_item.return_value]
            self.assertEqual(publication.remote_receipt(config, intent, create=False), receipt)
        self.assertEqual(receipt["identity"], "tapd:tapd.example.test/123/bug/91")
        client.create_reflection_bug.assert_called_once()
        client.get_item.assert_called_once_with("123", "bug", "91")
        client.find_reflection_bugs.assert_called_once_with("123", "reflection-abc")
        github.create.assert_not_called()
