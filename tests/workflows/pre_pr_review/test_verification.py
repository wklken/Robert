"""Final required gates retain honest historical verification evidence."""

from contextlib import nullcontext
from copy import deepcopy
import json
from pathlib import Path
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from robert_agent.delivery.contract import InvalidSubmission
from robert_agent.workflows.pre_pr_review import coordinator
from robert_agent.workflows.pre_pr_review.verification import candidate_required_commands, final_verification_checks
from tests.support.review_workspace import ReviewWorkspaceFixture


def check(*, required=True, status="passed", purpose="Verify the final repaired source.py."):
    return {
        "command": ["python3", "-B", "-m", "unittest", "tests.test_source"],
        "status": status,
        "purpose": purpose,
        "required": required,
        "exit_code": 0 if status == "passed" else 1,
        "source": "worker_reported",
    }


class FinalVerificationTests(ReviewWorkspaceFixture):
    def test_retry_prompt_name_is_bounded_with_original_request_and_operator_reply(self):
        self.driver.request["operator_reply"] = {"decision": {"stage": "address_findings"}}
        self.driver.original_request = {"path": "/original.md", "sha256": "a" * 64}
        with patch.object(coordinator.verification_retry, "inputs", return_value={"input_sha256": "b" * 64}):
            artifact = self.address()
        self.assertEqual(artifact["head"], self.head)
        self.assertTrue(all(len(path.name.encode()) <= 255 for path in self.root.iterdir()))

    def test_retry_launch_uses_fresh_final_gates_for_both_single_round_policies(self):
        for publication_mode in (None, "pr_first_v1"):
            with self.subTest(publication_mode=publication_mode):
                self.driver.plan.update(
                    review_policy="single_review_single_repair", review_publication=publication_mode
                )
                self.driver.request["plan"] = self.driver.plan
                retry = {"input_sha256": "b" * 64, "handoff_sha256": "c" * 64}
                with patch.object(coordinator.verification_retry, "inputs", return_value=retry):
                    self.assertEqual(self.address()["head"], self.head)
                prompt = next(self.root.glob("address-*.md")).read_text()
                self.assertIn("Keep superseded failed executions in the sealed handoff or command records", prompt)
                self.assertIn("Do not copy intermediate failures into the final verification list", prompt)
                self.assertIn("If a required final check still fails, report it as failed", prompt)

    def setUp(self):
        super().setUp()
        self.output = self.root / "address-output"
        self.output.mkdir()
        self.report = self.root / "report.md"
        self.report.write_text("F1: retain honest regression evidence.\n")
        self.report_sha = coordinator.store.digest(self.report)
        self.candidate = self.root / "candidate.json"
        self.candidate.write_text(
            json.dumps(
                {
                    "planned_github_actions": [
                        {"type": "push_existing_pr"},
                        {"type": "open_pr", "title": "Fix verification", "body": "Verified the final source."},
                    ],
                    "used_skills": [],
                    "consumed_event_fingerprints": ["comment:1"],
                    "verification": [check()],
                }
            )
        )
        self.settings = {
            "origin_type": "github",
            "task_kind": "human_request",
            "allowed_github_actions": ["push_existing_pr", "open_pr", "comment"],
            "expected_output": "new_pr",
            "verification_policy": {"mode": "required", "required_statuses": ["passed"], "allow_skipped": False},
            "action_scope": {
                "repo": "x/y",
                "workstream_id": "github:x/y#42",
                "worktree_path": str(self.repo),
                "branch_name": "feature",
                "base_branch": "main",
                "remote": "upstream",
                "sources": [],
            },
        }
        plan = {}
        self.driver = SimpleNamespace(
            db_path="fixture-unused.sqlite3",
            round_id="round-1",
            task_id="task-1",
            attempt_id="attempt-1",
            manifest={
                "head_sha": self.head,
                "candidate": {
                    "candidate_path": str(self.candidate),
                    "candidate_sha256": coordinator.store.digest(self.candidate),
                },
            },
            request={"plan": plan},
            plan=plan,
            original_request=None,
            final_feedback=None,
            handoff_source_run_id=None,
            implementer={"name": "writer"},
            phase=Mock(),
            address_workspace=Mock(return_value=self.repo),
            prompt=self.prompt,
            run_phase=self.run_phase,
            public_body=coordinator.Coordinator.public_body,
        )
        for name in ("candidate_submission", "validate_submission", "envelope"):
            setattr(self.driver, name, MethodType(getattr(coordinator.Coordinator, name), self.driver))
        self.response = {
            "candidate_sha": self.head,
            "final_sha": self.head,
            "report_sha256": self.report_sha,
            "body": "Verified the final source and retained the historical failures.",
            "dispositions": [{"id": "F1", "status": "dismissed", "reason": "Historical negative control."}],
            "verification": [check()],
        }

    def prompt(self, name, text, **kwargs):
        path = self.root / name
        path.write_text(text)
        return path

    def run_phase(self, stage, worker, prompt, validate, **kwargs):
        self.assertEqual(stage, "address_findings")
        path = self.output / "dispositions.json"
        path.write_text(json.dumps(self.response))
        return validate(self.output, "fixture-model")

    def address(self):
        # These are the registered attempt facts, not a replacement contract or
        # audit. The actual coordinator composes both original validators.
        with (
            patch.object(coordinator.store, "connect", return_value=nullcontext(None)),
            patch.object(coordinator.store, "runs", return_value=[]),
            patch.object(coordinator.validation, "context", return_value=(self.settings, None)),
        ):
            return coordinator.Coordinator.address(self.driver, self.report, self.report_sha, ["F1"])

    def validate_original_delivery(self, checks):
        draft = self.driver.candidate_submission()
        draft["verification"] = checks
        with (
            patch.object(coordinator.store, "connect", return_value=nullcontext(None)),
            patch.object(coordinator.validation, "context", return_value=(self.settings, None)),
        ):
            return self.driver.validate_submission(draft)

    def test_historical_optional_red_and_mutation_failures_preserve_evidence(self):
        historical = [
            check(
                required=False,
                status="failed",
                purpose=f"Historical RED before repair at {self.base}: expected the reported regression to fail.",
            ),
            check(
                required=False,
                status="failed",
                purpose=f"Mutation negative control at {self.head}: removing the guard must fail test_source.",
            ),
        ]
        historical[1]["command"] = "python3 mutation_check.py --remove-guard"
        self.response["verification"] = [*historical, check()]
        before = deepcopy(self.response)

        artifact = self.address()

        self.assertEqual(artifact["head"], self.head)
        self.assertEqual(json.loads(Path(artifact["dispositions_path"]).read_text()), before)
        self.assertEqual(self.response, before)

    def test_required_failure_remains_blocked_alongside_required_success(self):
        self.response["verification"] = [check(status="failed"), check()]
        before = deepcopy(self.response)
        with self.assertRaises(ValueError):
            self.address()
        with self.assertRaisesRegex(
            ValueError, "verification policy failed: route requires every required verification"
        ):
            self.validate_original_delivery(self.response["verification"])
        self.assertEqual(self.response, before)

    def test_only_optional_checks_cannot_satisfy_final_required_gates(self):
        for checks in ([], [check(required=False)], [check(required=False, status="failed")]):
            with self.subTest(checks=checks):
                self.response["verification"] = checks
                with self.assertRaises(ValueError):
                    self.address()
                with self.assertRaisesRegex(
                    ValueError, "verification policy failed: route requires every required verification"
                ):
                    self.validate_original_delivery(checks)

    def test_required_skipped_check_cannot_replace_final_execution(self):
        skipped = check(status="skipped")
        skipped.pop("exit_code")
        skipped["skipped_reason"] = "Required tests were not run."
        self.response["verification"] = [skipped, check()]
        with self.assertRaises(ValueError):
            self.address()
        with self.assertRaisesRegex(ValueError, "verification policy failed: required verification cannot be skipped"):
            self.validate_original_delivery(self.response["verification"])

    def test_original_contract_refuses_malformed_optional_evidence(self):
        cases = [
            ({"exit_code": False}, "exit_code"),
            ({"exit_code": "1"}, "exit_code"),
            ({"exit_code": 0}, "exit_code"),
            ({"status": "passed", "exit_code": 1}, "exit_code"),
            ({"status": "unknown"}, "status"),
            ({"status": []}, "status"),
            ({"source": "invented"}, "source"),
            ({"source": []}, "source"),
            ({"source": "runtime_recorded"}, "command_record_path"),
            ({"source": "runtime_recorded", "command_record_path": ""}, "command_record_path"),
            ({"source": "runtime_recorded", "command_record_path": []}, "command_record_path"),
            ({"source": "external_ci"}, "url"),
            ({"source": "external_ci", "url": "http://ci.invalid/run/1"}, "url"),
            ({"source": "external_ci", "url": []}, "url"),
            ({"required": "false"}, "required"),
            ({"command": []}, "command"),
            ({"purpose": " "}, "purpose"),
            ({"source_commit": self.head}, None),
        ]
        for mutation, field in cases:
            with self.subTest(mutation=mutation):
                evidence = check(required=False, status="failed") | mutation
                self.response["verification"] = [evidence, check()]
                before = deepcopy(self.response)
                with self.assertRaises(InvalidSubmission) as raised:
                    self.address()
                self.assertEqual(raised.exception.field, "verification[0]" + (f".{field}" if field else ""))
                self.assertEqual(self.response, before)

    def test_original_contract_refuses_missing_fields_and_fabricated_skips(self):
        for field in ("command", "status", "purpose", "required", "source", "exit_code"):
            with self.subTest(field=field):
                evidence = check(required=False)
                evidence.pop(field)
                with self.assertRaises(InvalidSubmission) as raised:
                    self.validate_original_delivery([evidence, check()])
                self.assertEqual(raised.exception.field, f"verification[0].{field}")
        for evidence, field in (
            (check(required=False, status="skipped") | {"skipped_reason": "Not executed."}, "exit_code"),
            (
                {key: value for key, value in check(required=False, status="skipped").items() if key != "exit_code"},
                "skipped_reason",
            ),
        ):
            with self.subTest(evidence=evidence):
                with self.assertRaises(InvalidSubmission) as raised:
                    self.validate_original_delivery([evidence, check()])
                self.assertEqual(raised.exception.field, f"verification[0].{field}")

    def test_valid_historical_ci_and_runtime_descriptors_are_preserved(self):
        self.response["verification"] = [
            check(required=False, status="failed") | {"source": "external_ci", "url": "https://ci.invalid/run/42"},
            check(required=False, status="failed")
            | {"source": "runtime_recorded", "command_record_path": "/recorded/history/command.json"},
            check(),
        ]
        before = deepcopy(self.response)
        artifact = self.address()
        self.assertEqual(json.loads(Path(artifact["dispositions_path"]).read_text()), before)

    def test_final_sha_must_match_the_clean_writer_commit(self):
        for sha in (self.base, "a" * 40, self.head[:12], None):
            with self.subTest(sha=sha):
                self.response["final_sha"] = sha
                with self.assertRaisesRegex(ValueError, "final worktree HEAD"):
                    self.address()

    def test_dirty_final_writer_cannot_claim_passed_verification(self):
        (self.repo / "source.py").write_text("value = 99\n")
        with self.assertRaises(ValueError):
            self.address()


class CandidateVerificationPolicyTests(unittest.TestCase):
    def test_pins_only_the_plain_candidate_diff_check(self):
        base, head = "a" * 40, "b" * 40
        checks = [
            check() | {"command": ["git", "diff", "--check", "HEAD^", "HEAD"]},
            check() | {"command": "git diff --check 'HEAD^' HEAD"},
            check() | {"command": "git diff --check HEAD^ HEAD && python -m unittest"},
            check() | {"command": ["git", "diff", "--check", "HEAD^", "HEAD", "--", "source.py"]},
            check() | {"command": ["git", "commit", "-m", "Implement"]},
        ]
        before = deepcopy(checks)

        required, pinned_diff = candidate_required_commands(checks, base=base, head=head)

        self.assertTrue(pinned_diff)
        self.assertEqual(
            required,
            [
                ["git", "diff", "--check", base, head],
                f"git diff --check {base} {head}",
                checks[2]["command"],
                checks[3]["command"],
            ],
        )
        self.assertEqual(checks, before)

    def test_refreshed_gate_names_failed_entries_without_disclosing_commands(self):
        failed = check(status="failed") | {"command": ["tool", "--secret", "test-sensitive-argument"]}
        checks = [check(), failed, check(required=False, status="failed"), check(status="skipped")]
        with self.assertRaisesRegex(ValueError, r"required entries 2, 4 .*candidate-verification[.]json") as caught:
            final_verification_checks(checks, report="candidate-verification.json")
        self.assertNotIn("test-sensitive-argument", str(caught.exception))

    def test_refreshed_gate_keeps_existing_required_policy(self):
        checks = [check(required=False, status="failed"), check()]
        self.assertIs(final_verification_checks(checks, report="candidate-verification.json"), checks)
        with self.assertRaisesRegex(ValueError, "at least one required check"):
            final_verification_checks(checks[:1], report="candidate-verification.json")


class FinalVerificationPolicyTests(unittest.TestCase):
    def test_policy_returns_the_original_list_with_opaque_optional_entries(self):
        checks = [check(required=False, status="failed"), check()]
        before = deepcopy(checks)
        self.assertIs(final_verification_checks(checks), checks)
        self.assertEqual(checks, before)

    def test_optional_failure_is_not_inferred_to_be_historical_from_its_flag(self):
        checks = [
            check(required=False, status="failed", purpose="Investigate an unresolved optional failure."),
            check(),
        ]
        before = deepcopy(checks)
        self.assertIs(final_verification_checks(checks), checks)
        self.assertEqual(checks, before)

    def test_policy_requires_every_declared_required_gate_to_pass(self):
        for checks in ([], [check(required=False)], [check(status="failed"), check()], [check(status="skipped")]):
            with self.subTest(checks=checks):
                before = deepcopy(checks)
                with self.assertRaises(ValueError):
                    final_verification_checks(checks)
                self.assertEqual(checks, before)

    def test_policy_does_not_replace_the_original_schema_validator(self):
        checks = [check() | {"exit_code": "0"}]
        self.assertIs(final_verification_checks(checks), checks)
