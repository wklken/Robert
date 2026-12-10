"""The compact submission owns semantics; Robert owns publication metadata."""

from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

from tests.support import PACKAGE_ROOT  # noqa: F401
from robert_agent.delivery.application import submission as result
from robert_agent.execution import spool as result_spool
from robert_agent.delivery import contract as result_contract
from robert_agent.delivery.application import audit as audit_result
from tests.support.compact_result import CompactResultFixture


class CompactResultTests(CompactResultFixture):
    def test_single_review_addresses_pr_author_even_when_requester_differs(self):
        for owner in ({"login": "requester"}, None):
            with self.subTest(owner=owner):
                envelope = self.envelope("t", "a")
                envelope["output_type"] = "pr_review_comment"
                settings = self.settings()
                settings["action_scope"].update(
                    sources=[{"source_type": "pull_request", "number": 1}],
                    pr_authors={"https://github.com/x/y/pull/1": "RimuruChan"},
                    github_account="robert-bot",
                    decision_owner=owner,
                )
                normalized = result_contract.normalize(envelope, settings)
                action = normalized["planned_github_actions"][0]
                self.assertEqual(action["decision_owner_login"], "RimuruChan")
                self.assertTrue(action["body"].startswith("@RimuruChan\n\n"))

    def test_single_review_mentions_original_owner_separately_from_pr_author(self):
        for owner, mention in (({"login": "Alice"}, "Alice"), (None, "wklken")):
            with self.subTest(owner=owner):
                envelope = self.envelope("t", "a")
                envelope["output_type"] = "pr_review_comment"
                settings = self.settings()
                settings["action_scope"].update(
                    sources=[{"source_type": "pull_request", "number": 1}],
                    pr_authors={"https://github.com/x/y/pull/1": "robert-bot"},
                    github_account="robert-bot",
                    decision_owner=owner,
                )
                result = result_contract.normalize(envelope, settings)
                action = result["planned_github_actions"][0]
                self.assertEqual(action["pr_author_login"], "robert-bot")
                self.assertTrue(action["body"].startswith(f"@{mention}\n\n"))
                self.assertEqual(action["decision_owner_login"], mention)

    def test_classification_without_route_normalizes_to_waiting(self):
        for origin in ("github", "web"):
            for route in (None, "", " \n\t"):
                with self.subTest(origin=origin, route=route):
                    envelope = self.envelope("t", "a")
                    envelope["output_type"] = "classification_result"
                    submission = envelope["submission"]
                    submission.update(
                        planned_github_actions=[],
                        consumed_work_item_event_ids=["wie-1"],
                        handoff="Recommend route new-pr",
                    )
                    if route is not None:
                        submission["recommended_route"] = route
                    normalized = result_contract.normalize(envelope, {**self.settings(), "origin_type": origin})

                    self.assertEqual(normalized["recommended_route"], "waiting-for-user")
                    self.assertEqual(normalized["output_type"], "classification_result")
                    self.assertEqual(normalized["planned_github_actions"], [])
                    self.assertEqual(normalized["handoff"], "Recommend route new-pr")
                    self.assertEqual(submission.get("recommended_route"), route)

    def test_compact_comments_get_distinct_program_markers(self):
        db, task, attempt, _, _ = self.prepare("comment")
        receipt = result.record_result(
            db,
            self.envelope(
                task,
                attempt,
                [
                    {"type": "comment", "body": "First"},
                    {"type": "comment", "body": "Second"},
                ],
            ),
        )
        self.assertTrue(receipt["ok"], receipt)
        with closing(sqlite3.connect(db)) as conn:
            actions = [
                json.loads(row[0])
                for row in conn.execute("SELECT metadata_json FROM github_actions ORDER BY created_at")
            ]
        self.assertIn("action_index=0", actions[0]["body"])
        self.assertIn("action_index=1", actions[1]["body"])
        self.assertEqual(actions[0]["target_url"], "https://github.com/example/backend/pull/456")

    def test_frontend_literals_are_quoted_before_saving_github_comment(self):
        db, task, attempt, _, _ = self.prepare("comment")
        body = (
            "@Carlmac，参见 PR #555 和 owner/repo#555。\n\n"
            "| @include custom-scrollbar | hover #555、active #5e5e5e |\n"
            "显式@use引入。颜色 #123456。"
        )
        envelope = self.envelope(task, attempt, [{"type": "comment", "body": body}])

        receipt = result.record_result(db, envelope)
        self.assertTrue(receipt["ok"], receipt)
        with closing(sqlite3.connect(db)) as conn:
            (metadata,) = conn.execute("SELECT metadata_json FROM github_actions").fetchone()
        self.assertEqual(
            json.loads(metadata)["body"],
            "@Carlmac，参见 PR #555 和 owner/repo#555。\n\n"
            "| `@include` custom-scrollbar | hover `#555`、active `#5e5e5e` |\n"
            "显式`@use`引入。颜色 `#123456`。\n\n" + result_contract.comment_marker(task, attempt, 0),
        )
        self.assertEqual(envelope["submission"]["planned_github_actions"][0]["body"], body)
        self.assertEqual(result.record_result(db, envelope)["result_id"], receipt["result_id"])

    def test_github_comment_literal_fallback_preserves_markdown_and_mentions(self):
        body = (
            "请@use确认 #555 和 @org/team。Thanks @include.\n\n"
            "[see @use](https://example.com/@use#555) and `@include custom-scrollbar`.\n"
            "``code with ` and hover #555`` and `code\nwith hover #555`.\n\n"
            "~~~~scss\n@mixin custom-scrollbar { color: #555; }\n~~~\n@use 'tokens';\n~~~~~\n\n"
            "> ```scss\n> @use 'tokens';\n> ```\n\n"
            "    @use 'tokens';\n\n"
            "<code>@use \"tokens\"</code> <!-- @use 'tokens' -->\n\n"
            "```inline code```\n"
            "Use @use 'tokens', with color: #555."
        )
        envelope = self.envelope("t", "a", [{"type": "comment", "body": body}])
        settings = self.settings()
        settings["action_scope"]["decision_owner"] = {"login": "use"}

        normalized = result_contract.normalize(envelope, settings)

        self.assertEqual(
            normalized["planned_github_actions"][0]["body"],
            body.replace("Use @use 'tokens', with color: #555.", "Use `@use` 'tokens', with color: `#555`.")
            + "\n\n"
            + result_contract.comment_marker("t", "a", 0),
        )

    def test_mechanical_fields_are_rejected_without_reserving_a_slot(self):
        db, task, attempt, _, _ = self.prepare("comment")
        envelope = self.envelope(task, attempt)
        envelope["submission"]["planned_github_actions"][0]["repo"] = "example/backend"
        receipt = result.record_result(db, envelope)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["status"], "failed_validation")
        self.assertEqual(list(result_spool.directory(db).glob("*.json")), [])
        del envelope["submission"]["planned_github_actions"][0]["repo"]
        self.assertTrue(result.record_result(db, envelope)["ok"])

    def test_same_semantics_do_not_reenter_normalizer(self):
        db, task, attempt, _, _ = self.prepare("comment")
        envelope = self.envelope(task, attempt)
        first = result.record_result(db, envelope)
        self.assertTrue(first["ok"], first)
        with patch(
            "robert_agent.delivery.contract.normalize",
            side_effect=AssertionError("must reuse persisted result"),
        ):
            again = result.record_result(db, envelope)
        self.assertEqual(again["result_id"], first["result_id"])
        envelope["submission"]["handoff"] = "Different semantics"
        self.assertEqual(result.record_result(db, envelope)["status"], "result_conflict")

    def test_missing_attempt_contract_is_not_accepted(self):
        db, task, attempt, _, _ = self.prepare("comment")
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE attempts SET metadata_json=json_remove(metadata_json,'$.result_contract')")
        self.assertEqual(
            result.record_result(db, self.envelope(task, attempt))["status"],
            "unsupported_contract",
        )

    def test_deferred_result_replays_saved_normalization(self):
        db, task, attempt, _, _ = self.prepare("comment")
        envelope = self.envelope(task, attempt)
        with patch.object(
            result,
            "_record_result_db",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            receipt = result.record_result(db, envelope)
        self.assertEqual(receipt["status"], "deferred", receipt)
        pending = list(result_spool.directory(db).glob("*.json"))
        self.assertEqual(len(pending), 1)
        saved = json.loads(pending[0].read_text())
        self.assertEqual(saved["result_contract"], result_contract.CONTRACT_ID)
        with patch.object(
            result_contract,
            "normalize",
            side_effect=AssertionError("must not normalize replay"),
        ):
            self.assertEqual(result.replay_pending_results(db)["recorded"], 1)
        with closing(sqlite3.connect(db)) as conn:
            metadata = json.loads(conn.execute("SELECT metadata_json FROM worker_results").fetchone()[0])
        self.assertEqual(
            metadata["normalized_payload"]["planned_github_actions"],
            saved["payload"]["planned_github_actions"],
        )

    def test_pending_result_keeps_first_semantic_slot_and_cancellation_refuses_it(self):
        db, task, attempt, _, _ = self.prepare("comment")
        envelope = self.envelope(task, attempt)
        with patch.object(
            result,
            "_record_result_db",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.assertEqual(result.record_result(db, envelope)["status"], "deferred")
        changed = self.envelope(task, attempt)
        changed["submission"]["handoff"] = "different"
        self.assertEqual(result.record_result(db, changed)["status"], "result_conflict")
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE tasks SET lifecycle='canceled' WHERE task_id=?", (task,))
        self.assertEqual(result.record_result(db, envelope)["status"], "rejected_by_supervisor")
        self.assertEqual(list(result_spool.directory(db).glob("*.json")), [])

    def test_unknown_spool_format_is_preserved_and_not_replayed(self):
        db, task, attempt, _, _ = self.prepare("comment")
        with result_spool.locked_record(db, attempt) as path:
            result_spool.atomic_write(
                path,
                {
                    "status": "pending",
                    "payload": {"task_id": task, "attempt_id": attempt},
                },
            )
        self.assertEqual(result.replay_pending_results(db)["rejected"], 1)
        self.assertTrue(path.with_suffix(".invalid").exists())
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM worker_results").fetchone()[0], 0)

    def test_issue_resolution_is_explicit_and_program_generates_reference(self):
        for resolution, reference in (("complete", "Fixes #1"), ("partial", "Refs #1")):
            envelope = self.envelope(
                "t",
                "a",
                [
                    {"type": "push_existing_pr"},
                    {
                        "type": "open_pr",
                        "title": "Fix",
                        "body": "Implemented change.",
                        "issue_resolution": resolution,
                        "remaining_scope": "Follow-up",
                    },
                ],
            )
            envelope["output_type"] = "new_pr"
            normalized = result_contract.normalize(envelope, self.settings())
            self.assertEqual(normalized["planned_github_actions"][0]["branch"], "codex/fix")
            self.assertIn(reference, normalized["planned_github_actions"][1]["body"])
            self.assertEqual(normalized["planned_github_actions"][1]["repo"], "x/y")

    def test_inline_closing_and_url_references_are_rejected(self):
        for body in (
            "This fixes #99.",
            "- Closes x/y#2",
            "Fixes https://github.com/x/y/issues/2",
        ):
            envelope = self.envelope(
                "t",
                "a",
                [
                    {
                        "type": "open_pr",
                        "title": "Fix",
                        "body": body,
                        "issue_resolution": "partial",
                        "remaining_scope": "Later",
                    }
                ],
            )
            envelope["output_type"] = "new_pr"
            with (
                self.subTest(body=body),
                self.assertRaises(result_contract.InvalidSubmission),
            ):
                result_contract.normalize(envelope, self.settings())

    def test_classification_cannot_skip_verification_shape_validation(self):
        submission = self.envelope("t", "a")["submission"]
        submission["verification"] = [
            {
                "source": "worker_reported",
                "command": {},
                "status": "bogus",
                "purpose": None,
                "required": "yes",
                "exit_code": 1,
            }
        ]
        with self.assertRaises(result_contract.InvalidSubmission):
            result_contract.validate_submission(submission, "classification_result", "github")

    def test_ambiguous_publication_target_requires_selection(self):
        settings = self.settings()
        settings["action_scope"]["sources"].append({"source_type": "pull_request", "number": 2})
        with self.assertRaises(result_contract.InvalidSubmission):
            result_contract.normalize(self.envelope("t", "a"), settings)
        envelope = self.envelope("t", "a")
        envelope["submission"]["planned_github_actions"][0]["target_url"] = "https://github.com/x/y/pull/2"
        self.assertEqual(
            result_contract.normalize(envelope, settings)["planned_github_actions"][0]["target_url"],
            "https://github.com/x/y/pull/2",
        )

    def test_output_cardinality_is_checked_even_with_broad_action_permissions(self):
        for output, types in (
            ("local_result", ["comment"]),
            ("classification_result", ["comment"]),
            ("pr_review_comment", ["comment", "comment"]),
            ("waiting_for_user", ["push_existing_pr", "comment"]),
        ):
            with self.subTest(output=output):
                self.assertIsNotNone(audit_result._audit_expected_actions(output, types))

    def test_completed_attempt_cannot_prepare_a_new_spooled_submission(self):
        db, task, attempt, _, _ = self.prepare("comment")
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE attempts SET status='completed' WHERE attempt_id=?", (attempt,))
        with patch.object(result_contract, "normalize", wraps=result_contract.normalize) as normalize:
            receipt = result.record_result(db, self.envelope(task, attempt))
        self.assertEqual(receipt["status"], "rejected_by_supervisor")
        normalize.assert_not_called()
        self.assertEqual(list(result_spool.directory(db).glob("*.json")), [])

    def test_memory_validation_blocks_secret_and_oversized_payload_before_spooling(self):
        for value in ("password=private-test-value", "x" * 70000):
            envelope = self.envelope("t", "a")
            envelope["submission"]["memory_delta"] = {
                "status": "has_memory",
                "entries": [{"title": value, "short_summary": "Context"}],
            }
            with self.subTest(kind=value[:20]), self.assertRaises(result_contract.InvalidSubmission):
                result_contract.normalize(envelope, self.settings())

    def test_redactable_memory_does_not_block_result_or_mutate_submission(self):
        db, task, attempt, _, _ = self.prepare("comment")
        envelope = self.envelope(task, attempt)
        envelope["submission"]["memory_delta"] = {
            "status": "has_memory",
            "entries": [
                {
                    "title": "Test setup",
                    "short_summary": "Use /tmp/robert-cache with 10.1.2.3",
                    "evidence": [{"path": "/Users/sample/project", "nested": ["service.corp"]}],
                }
            ],
        }
        normalized = result_contract.normalize(envelope, self.settings())
        entry = normalized["memory_delta"]["entries"][0]
        self.assertEqual(entry["short_summary"], "Use <local-path> with <internal-ip>")
        self.assertEqual(entry["evidence"], [{"path": "<local-path>", "nested": ["<internal-domain>"]}])
        self.assertIn("/tmp/robert-cache", envelope["submission"]["memory_delta"]["entries"][0]["short_summary"])
        receipt = result.record_result(db, envelope)
        self.assertTrue(receipt["ok"], receipt)
        replay = result.record_result(db, envelope)
        self.assertTrue(replay["ok"], replay)
        self.assertEqual(replay["result_id"], receipt["result_id"])

    def test_redaction_expansion_omits_optional_memory_without_blocking_result(self):
        db, task, attempt, _, _ = self.prepare("comment")
        envelope = self.envelope(task, attempt)
        envelope["submission"]["memory_delta"] = {
            "status": "has_memory",
            "entries": [{"title": "Endpoints", "short_summary": "10.0.0.1 " * 7000}],
        }
        normalized = result_contract.normalize(envelope, self.settings())
        self.assertEqual(normalized["memory_delta"]["status"], "none")
        self.assertIn("redacted", normalized["memory_delta"]["reason"])
        self.assertNotIn("entries", normalized["memory_delta"])
        receipt = result.record_result(db, envelope)
        self.assertTrue(receipt["ok"], receipt)


if __name__ == "__main__":
    unittest.main()
