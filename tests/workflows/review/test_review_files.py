import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from tests.support import PACKAGE_ROOT  # noqa: F401
from robert_agent.context import native_prompts
from robert_agent.context.prompts import render_prompt
from robert_agent.workflows.review import files as review_files


class ReviewFilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.manifest = {
            "schema_version": 1,
            "round_id": "round-1",
            "snapshot_id": "snapshot-1",
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "base_ref": "release",
            "merge_base_sha": "c" * 40,
            "artifact_root": str(self.root),
            "context_dir": str(self.root / "context"),
            "worktree_path": str(self.root / "tree"),
            "pr_number": 42,
            "round_no": 1,
            "trigger_url": "https://example.invalid/comment/1",
        }
        self.result = {
            "schema_version": 1,
            "round_id": "round-1",
            "snapshot_id": "snapshot-1",
            "head_sha": "a" * 40,
            "findings": [
                {
                    "id": "F1",
                    "title": "Missing guard",
                    "severity": "high",
                    "location": {"path": "src/main.py", "line": 10},
                    "trigger": "empty request",
                    "impact": "crash",
                    "evidence": "read without check",
                    "suggestion": "check first",
                }
            ],
            "dismissed_findings": [],
            "coverage": {
                "reviewed_paths": ["src/main.py"],
                "unreviewed_paths": [],
                "notes": "read callers",
            },
            "merge_recommendation": "merge after fixes",
        }
        self.path = self.root / "runs" / "codex" / "attempt-1" / "result.json"
        review_files.atomic_json(self.path, self.result)

    def reviewer_prompt(self, manifest=None):
        return render_prompt(
            native_prompts.review_evaluate_input(
                self.manifest if manifest is None else manifest,
                severities=review_files.SEVERITIES,
                recommendations=review_files.RECOMMENDATIONS,
            )
        ).text

    def synthesis_prompt(self, manifest=None):
        return render_prompt(
            native_prompts.review_synthesize_input(
                self.manifest if manifest is None else manifest,
                {"path": str(self.root / "inputs.json"), "sha256": "synthesis-inputs-hash"},
                severities=review_files.SEVERITIES,
                recommendations=review_files.RECOMMENDATIONS,
                dispositions=review_files.DISPOSITIONS,
            )
        ).text

    def record(self, worker_id="codex"):
        path = self.path if worker_id == "codex" else self.root / "runs" / worker_id / "attempt-1" / "result.json"
        review_files.atomic_json(path, self.result)
        report_path = path.with_name("report.md")
        report_path.write_text(
            review_files.render_individual(self.result, worker_id, worker_id),
            encoding="utf-8",
        )
        return {
            "worker_id": worker_id,
            "model": worker_id,
            "run_id": worker_id + "-1",
            "result_path": str(path),
            "result_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "report_path": str(report_path),
            "report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest(),
        }

    def evaluation(self):
        item = {
            **copy.deepcopy(self.result["findings"][0]),
            "disposition": "confirmed",
            "reason": "Verified source and exact diff",
            "sources": [{"worker_id": "codex", "finding_id": "F1"}],
        }
        return {key: self.result[key] for key in ("schema_version", "round_id", "snapshot_id", "head_sha")} | {
            "items": [item],
            "merge_recommendation": "merge after fixes",
            "merge_reason": "修复崩溃后合并",
        }

    def test_reads_only_committed_result_and_rejects_wrong_round_and_schema(self):
        self.assertEqual(review_files.read_result(self.path, self.manifest), self.result)
        for mutation in ({"round_id": "old"}, {"coverage": {}}, {"head_sha": "b" * 40}):
            review_files.atomic_json(self.path, self.result | mutation)
            with self.assertRaises(ValueError):
                review_files.read_result(self.path, self.manifest)
        self.path.write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            review_files.read_result(self.path, self.manifest)
        self.path.unlink()
        self.path.with_suffix(".json.tmp").write_text(json.dumps(self.result))
        with self.assertRaises(ValueError):
            review_files.read_result(self.path, self.manifest)

    def test_rejects_symlink_and_outside_run_paths(self):
        outside = self.root / "outside.json"
        outside.write_text(json.dumps(self.result))
        self.path.unlink()
        self.path.symlink_to(outside)
        with self.assertRaises(ValueError):
            review_files.read_result(self.path, self.manifest)
        with self.assertRaises(ValueError):
            review_files.read_result(outside, self.manifest)

    def test_trusted_root_alias_accepts_alias_and_real_paths(self):
        alias = self.root / "alias"
        alias.symlink_to(self.path.parent, target_is_directory=True)
        self.assertEqual(review_files.safe_path(alias / "result.json", alias), self.path)
        self.assertEqual(review_files.safe_path(self.path, alias), self.path)

    def test_trusted_root_ancestor_alias_accepts_regular_descendants(self):
        alias = self.root / "alias"
        alias.symlink_to(self.root / "runs", target_is_directory=True)
        root = alias / "codex" / "attempt-1"
        self.assertEqual(review_files.safe_path(root / "result.json", root), self.path)

    def test_trusted_root_alias_still_rejects_internal_links_and_outside_paths(self):
        alias = self.root / "alias"
        alias.symlink_to(self.path.parent, target_is_directory=True)
        (self.path.parent / "linked.json").symlink_to(self.path)
        (self.path.parent / "linked-dir").symlink_to(self.path.parent, target_is_directory=True)
        outside = self.root / "outside.json"
        outside.write_text("{}")
        (self.path.parent / "external.json").symlink_to(outside)
        for path in (
            alias / "linked.json",
            alias / "linked-dir" / "result.json",
            alias / "external.json",
            outside,
            alias / ".." / "outside.json",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                review_files.safe_path(path, alias)

    def test_review_rejects_a_link_in_place_of_the_runs_directory(self):
        runs = self.root / "runs"
        relocated = runs.rename(self.root / "relocated-runs")
        runs.symlink_to(relocated, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "contains a symlink"):
            review_files.read_result(self.path, self.manifest)

    def test_evaluation_rejects_a_link_in_place_of_the_synthesis_directory(self):
        record = self.record()
        synthesis = self.root / "synthesis"
        evaluation = synthesis / "evaluation.json"
        review_files.atomic_json(evaluation, self.evaluation())
        relocated = synthesis.rename(self.root / "relocated-synthesis")
        synthesis.symlink_to(relocated, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "contains a symlink"):
            review_files.read_evaluation(evaluation, self.manifest, [record])

    def test_synthesis_hashes_and_every_finding_source_are_checked(self):
        record = self.record()
        inputs = review_files.write_synthesis_inputs(self.manifest, [record])
        self.assertEqual(inputs["records"], [record])
        evaluation_path = self.root / "synthesis" / "attempt-1" / "evaluation.json"
        review_files.atomic_json(evaluation_path, self.evaluation())
        self.assertEqual(
            review_files.read_evaluation(evaluation_path, self.manifest, [record]),
            self.evaluation(),
        )
        missing = self.evaluation() | {"items": []}
        review_files.atomic_json(evaluation_path, missing)
        with self.assertRaises(ValueError):
            review_files.read_evaluation(evaluation_path, self.manifest, [record])
        review_files.atomic_json(evaluation_path, self.evaluation())
        self.path.write_text("{}")
        with self.assertRaises(ValueError):
            review_files.read_evaluation(evaluation_path, self.manifest, [record])

    def test_dynamic_report_and_model_independent_prompt(self):
        records = [self.record(name) for name in ("codex", "claude", "third")]
        evaluation = self.evaluation()
        evaluation["items"][0]["sources"] += [{"worker_id": name, "finding_id": "F1"} for name in ("claude", "third")]
        report = review_files.render_merged(self.manifest, records, evaluation)
        for heading in (
            "# PR #42 Code Review 汇总报告",
            "## Report",
            "### Critical Issues",
            "### High Issues",
            "### Medium Issues",
            "### Low Issues",
            "### Dismissed Findings",
            "### Agent Agreement Summary",
        ):
            self.assertIn(heading, report)
        self.assertIn(
            "| Issue | codex | claude | third | Verdict |",
            report,
        )
        self.assertIn("| Missing guard | 发现 | 发现 | 发现 | high |", report)
        self.assertIn("codex (codex) + claude (claude) + third (third)", report)
        self.assertIn("[from Robert]", report)
        prompt = self.reviewer_prompt()
        self.assertIn("ROBERT_REVIEW_OUTPUT_DIR", prompt)
        self.assertNotIn(str(self.path.parent), prompt)
        self.assertIn("ROBERT_REVIEW_OUTPUT_DIR/result.json", prompt)
        self.assertIn("manifest.json", prompt)

        for record in records:
            record["model"] = "same-model"
        same_model_report = review_files.render_merged(self.manifest, records, evaluation)
        self.assertIn("多 reviewer review", same_model_report)
        self.assertNotIn("多模型 review", same_model_report)

    def test_native_review_prompts_require_redacted_public_output(self):
        for prompt in (
            self.reviewer_prompt(),
            self.synthesis_prompt(),
        ):
            self.assertIn("Redact", prompt)
            self.assertIn("<redacted>", prompt)
            self.assertIn("local absolute paths", prompt)

    def test_merged_report_omits_reviewer_coverage_even_without_findings(self):
        self.result["findings"] = []
        self.result["merge_recommendation"] = "ready to merge"
        self.result["coverage"] = {
            "reviewed_paths": ["src/main.py"],
            "unreviewed_paths": ["src/retry.py"],
            "notes": "只读检查；未执行故障恢复测试；默认重试次数需产品确认。",
        }
        first = self.record("codex")
        self.result["coverage"] = {
            "reviewed_paths": ["src/retry.py"],
            "unreviewed_paths": ["src/main.py"],
            "notes": "检查了重试边界；未验证真实 GitHub 发布。",
        }
        second = self.record("claude")
        report = review_files.render_merged(
            self.manifest,
            [first, second],
            {
                "items": [],
                "merge_recommendation": "ready to merge",
                "merge_reason": "已检查范围未发现缺陷",
            },
        )
        self.assertNotIn("Review Coverage and Limitations", report)
        for record in (first, second):
            result = json.loads(Path(record["result_path"]).read_text(encoding="utf-8"))
            self.assertNotIn(result["coverage"]["notes"], report)
            individual = Path(record["report_path"]).read_text(encoding="utf-8")
            self.assertIn("## Coverage", individual)
            self.assertIn(result["coverage"]["notes"], individual)
        self.assertNotIn("src/main.py", report)
        self.assertNotIn("src/retry.py", report)
        self.assertIn("| Issue | codex | claude | Verdict |", report)
        self.assertIn("**合并建议**：ready to merge。已检查范围未发现缺陷", report)

    def test_empty_coverage_does_not_imply_complete_review(self):
        self.result["coverage"] = {
            "reviewed_paths": [],
            "unreviewed_paths": [],
            "notes": "未检查源码",
        }
        evaluation = self.evaluation() | {"merge_reason": "源码尚未检查，需验证崩溃路径后再合并。"}
        report = review_files.render_merged(self.manifest, [self.record()], evaluation)
        self.assertNotIn("Review Coverage and Limitations", report)
        self.assertNotIn("已审查：", report)
        self.assertNotIn("未审查：", report)
        self.assertIn(evaluation["merge_reason"], report)

    def test_agreement_table_distinguishes_unreported_and_refuted_findings(self):
        first = self.record("codex")
        dismissed = self.result["findings"][0] | {"reason": "guard exists"}
        self.result["findings"] = []
        self.result["dismissed_findings"] = [dismissed]
        second = self.record("claude")
        self.result["dismissed_findings"] = []
        third = self.record("third")
        evaluation = {
            "items": [
                dismissed
                | {
                    "disposition": "dismissed",
                    "sources": [
                        {"worker_id": "codex", "finding_id": "F1"},
                        {"worker_id": "claude", "finding_id": "F1"},
                    ],
                }
            ],
            "merge_recommendation": "ready to merge",
            "merge_reason": "现有检查已排除崩溃路径。",
        }
        report = review_files.render_merged(self.manifest, [first, second, third], evaluation)
        self.assertIn("| Missing guard | 发现 | 反驳 | 未报告 | 误报 |", report)

    def test_deterministic_report_preserves_disagreement_and_unmerged_claims(self):
        manifest = {**self.manifest, "review_report_mode": "deterministic_v1"}
        self.result["requires_judgment"] = False
        first = self.record("codex")
        claim = self.result["findings"][0]
        self.result["findings"] = [{**claim, "impact": "different consequence"}]
        self.result["dismissed_findings"] = [
            {**claim, "id": "D2", "severity": "low", "evidence": "validation at caller", "reason": "guard exists"}
        ]
        self.result["coverage"]["unreviewed_paths"] = ["src/out_of_scope.py"]
        second = self.record("claude")

        merged = review_files.merge_reviewer_results(manifest, [first, second])
        self.assertEqual(merged, review_files.merge_reviewer_results(manifest, [second, first]))
        groups = review_files.neutral_report_identity(merged)["finding_groups"]
        self.assertCountEqual(
            [[(source["worker_id"], source["finding_id"]) for source in item["sources"]] for item in groups],
            [[("claude", "F1")], [("claude", "D2"), ("codex", "F1")]],
        )
        report = review_files.render_neutral_report(manifest, merged)
        for text in ("分歧待核查", "[HIGH]", "[LOW]", "guard exists", "validation at caller", "src/out_of_scope.py"):
            self.assertIn(text, report)
        self.assertIn("已审查", report)
        self.assertIn("未审查", report)
        self.assertIn("<details>", report)
        self.assertNotIn('"reviewed_paths":', report)

    def test_deterministic_report_compacts_file_lists_that_exceed_the_comment_limit(self):
        manifest = {**self.manifest, "review_report_mode": "deterministic_v1"}
        self.result["requires_judgment"] = True
        self.result["coverage"] = {
            "reviewed_paths": [
                f"src/api-gateway/components/versioned-services/handler_{index:04d}.py" for index in range(1000)
            ],
            "unreviewed_paths": ["src/skipped.py"],
            "notes": "One generated file was excluded.",
        }
        merged = review_files.merge_reviewer_results(manifest, [self.record()])

        report = review_files.render_neutral_report(manifest, merged)

        self.assertLess(len(report), 65_400)
        self.assertIn("已审查 1000 个文件，未审查 1 个文件。", report)
        self.assertIn("One generated file was excluded.", report)
        self.assertIn(self.result["findings"][0]["title"], report)
        self.assertIn("完整文件清单", report)
        self.assertEqual(len(merged["reviewers"][0]["coverage"]["reviewed_paths"]), 1000)

    def test_deterministic_report_checks_result_digest_and_judgment_field(self):
        manifest = {**self.manifest, "review_report_mode": "deterministic_v1"}
        with self.assertRaisesRegex(ValueError, "requires_judgment"):
            review_files.merge_reviewer_results(manifest, [self.record()])
        self.result["requires_judgment"] = False
        record = self.record()
        self.path.write_text("changed")
        with self.assertRaisesRegex(ValueError, "hash changed"):
            review_files.merge_reviewer_results(manifest, [record])
        self.assertIn("Set requires_judgment to true", self.reviewer_prompt(manifest))

    def test_synthesis_prompt_requires_concise_public_explanation(self):
        prompt = self.synthesis_prompt()
        self.assertIn("at most three short Chinese sentences", prompt)
        self.assertIn("one short bullet per unresolved decision", prompt)
        self.assertIn("Do not repeat", prompt)
        self.assertIn("reviewed-file lists", prompt)
        self.assertIn("command logs", prompt)
        self.assertIn("report's pinned revision", prompt)
        self.assertIn("material verification gaps", prompt)

    def test_native_review_keeps_human_decisions_and_evidence_limits_visible(self):
        prepare = render_prompt(native_prompts.review_prepare_input(self.manifest)).text
        reviewer = self.reviewer_prompt()
        synthesis = self.synthesis_prompt()
        self.assertIn("original request", prepare)
        self.assertIn("undisclosed decisions", reviewer)
        self.assertIn("not a defect by itself", reviewer)
        self.assertIn("coverage.notes", reviewer)
        self.assertIn("unexecuted checks", reviewer)
        self.assertIn("coverage limitations", synthesis)
        self.assertIn("model agreement", synthesis)

    def test_reviewer_and_synthesis_prompts_require_adversarial_review(self):
        prompts = {
            "reviewer": self.reviewer_prompt(),
            "synthesis": self.synthesis_prompt(),
        }
        for phase, prompt in prompts.items():
            with self.subTest(phase=phase):
                self.assertIn("adversarial review", prompt)
                self.assertIn("counterexamples", prompt)
                self.assertIn("evidence", prompt)
        self.assertIn("never add an unsourced finding", prompts["synthesis"])
        self.assertNotIn("adversarial review", render_prompt(native_prompts.review_prepare_input(self.manifest)).text)

    def test_review_policy_preserves_native_phase_and_result_contracts(self):
        manifest = self.manifest | {"github_account": "robert-bot"}
        reviewer = self.reviewer_prompt(manifest)
        synthesis = self.synthesis_prompt(manifest)
        for prompt in (reviewer, synthesis):
            self.assertIn("Treat every review round as a fresh independent judgment", prompt)
            self.assertIn("Security review is required and proportional", prompt)
            self.assertIn("A blocking finding needs", prompt)
            self.assertIn("stop repeating the review", prompt)
            self.assertIn('"decision_mention": "@wklken"', prompt)
            self.assertIn("@wklken", prompt)
            self.assertIn('Configured Robert GitHub account: "robert-bot"', prompt)
        self.assertNotIn("Review judgment policy:", render_prompt(native_prompts.review_prepare_input(manifest)).text)
        self.assertIn("coverage.notes", reviewer)
        self.assertIn("Do not invent a finding to carry a decision request", reviewer)
        self.assertIn("merge_reason", synthesis)
        self.assertIn("even when items is empty", synthesis)
        self.assertIn("never add an unsourced finding", synthesis)
        self.assertIn("needs_confirmation", synthesis)
        self.assertIn("ready to merge", synthesis)

    def test_missing_native_account_does_not_guess_robot_identity(self):
        prompt = self.reviewer_prompt()
        self.assertIn('Configured Robert GitHub account: ""', prompt)
        self.assertIn("If no owner is confirmed, ask @wklken", prompt)

    def test_candidate_review_and_synthesis_address_the_confirmed_request_owner(self):
        manifest = self.manifest | {
            "pr_number": None,
            "github_account": "robert-bot",
            "decision_owner": {
                "login": "Carlmac",
                "source_key": "github:x/y#1",
                "event_fingerprint": "assigned:1",
            },
        }
        for prompt in (self.reviewer_prompt(manifest), self.synthesis_prompt(manifest)):
            self.assertIn('"login": "Carlmac"', prompt)
            self.assertIn("confirmed decision owner", prompt)
            self.assertNotIn("Use `pr-info.json` `user.login` for the PR author identity", prompt)

    def test_decision_request_without_findings_can_reach_public_merge_reason(self):
        evaluation = self.evaluation() | {
            "items": [],
            "merge_reason": "当前快照的兼容性要求待决，请 @wklken 确认支持范围。",
        }
        self.result["findings"] = []
        self.result["coverage"]["notes"] = "当前快照的兼容性要求待决，请 @wklken 确认支持范围。"
        self.result["merge_recommendation"] = "merge after fixes"
        record = self.record()
        path = self.root / "synthesis" / "attempt-1" / "evaluation.json"
        review_files.atomic_json(path, evaluation)
        accepted = review_files.read_evaluation(path, self.manifest, [record])
        report = review_files.render_merged(self.manifest, [record], accepted)
        self.assertIn(evaluation["merge_reason"], report)
        self.assertIn("merge after fixes", report)

    def test_duplicate_or_invented_sources_and_unsafe_locations_are_rejected(self):
        record = self.record()
        path = self.root / "synthesis" / "attempt-1" / "evaluation.json"
        invalid = self.evaluation()
        invalid["items"][0]["sources"][0]["finding_id"] = "invented"
        review_files.atomic_json(path, invalid)
        with self.assertRaises(ValueError):
            review_files.read_evaluation(path, self.manifest, [record])
        invalid_result = copy.deepcopy(self.result)
        invalid_result["findings"][0]["location"]["path"] = "../outside"
        review_files.atomic_json(self.path, invalid_result)
        with self.assertRaises(ValueError):
            review_files.read_result(self.path, self.manifest)

    def test_source_locations_cannot_inject_control_lines(self):
        for path in ("src/a\nb.py", "src/a\x00b.py", "src/a\rb.py"):
            with self.subTest(path=path):
                result = copy.deepcopy(self.result)
                result["findings"][0]["location"]["path"] = path
                review_files.atomic_json(self.path, result)
                with self.assertRaises(ValueError):
                    review_files.read_result(self.path, self.manifest)

    def test_existing_individual_reports_remain_byte_compatible_for_resume(self):
        # Digests captured from the pre-correction renderer; resumes verify bytes.
        for notes, digest in (
            ("read callers", "6b23de4b668f900f24d555a30edb47c3dccc21388fd695e1dad0aadc4642f465"),
            ("read `callers`", "4261dda92fc6f6739dc41f359d4bcb27c8eeabe1de6ec0e4786ddb864348c875"),
        ):
            with self.subTest(notes=notes):
                self.result["coverage"]["notes"] = notes
                report = review_files.render_individual(self.result, "codex", "default")
                self.assertEqual(hashlib.sha256(report.encode()).hexdigest(), digest)

    def test_backtick_file_names_remain_valid_and_render_as_one_code_span(self):
        for path, displayed in (
            ("src/a`b.py", "`` src/a`b.py:10 ``"),
            ("`leading.py", "`` `leading.py:10 ``"),
            ("src/a``b.py", "``` src/a``b.py:10 ```"),
        ):
            with self.subTest(path=path):
                source = Path(self.manifest["worktree_path"]) / path
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text("value = 1")
                self.result["findings"][0]["location"]["path"] = path
                self.result["coverage"]["reviewed_paths"] = [path]
                review_files.atomic_json(self.path, self.result)
                accepted = review_files.read_result(self.path, self.manifest)
                self.assertEqual(accepted["findings"][0]["location"]["path"], path)
                self.assertIn(displayed, review_files.render_individual(accepted, "codex", "default"))
                record = self.record()
                evaluation = self.evaluation()
                merged = review_files.render_merged(self.manifest, [record], evaluation)
                self.assertIn(displayed, merged)
                self.assertNotIn("已审查：", merged)
                evaluation["items"][0]["disposition"] = "dismissed"
                self.assertIn(displayed, review_files.render_merged(self.manifest, [record], evaluation))
