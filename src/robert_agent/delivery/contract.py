"""The sole worker submission contract and deterministic result normalization."""

from robert_agent.context.memory_policy import memory_delta_error, redact_memory_delta

from robert_agent.foundation.contracts.delivery import GitHubActionType, OutputType, ReviewAction, VerificationStatus
from robert_agent.foundation.contracts.work import SourceProvider, TaskKind
from robert_agent.foundation.tapd_identity import KINDS as TAPD_KINDS, ticket_url as tapd_ticket_url

from robert_agent.delivery import policies
from robert_agent.delivery.github_comment import quote_frontend_literals
from robert_agent.foundation.review_recipient import decision_owner as review_decision_owner
from copy import deepcopy
import hashlib
import json
import re

CONTRACT_ID = "compact-v1"
NORMALIZER_VERSION = 6
OUTPUTS = frozenset(output.value for output in OutputType)
FIELDS = {
    "planned_github_actions",
    "used_skills",
    "verification",
    "consumed_event_fingerprints",
    "consumed_work_item_event_ids",
    "handoff",
    "receipt_summary",
    "memory_delta",
    "used_memory_ids",
    "recommended_route",
    "branch_slug",
    "review_point_evaluation",
    "review_input_kind",
    "operator_question",
    "remediation_evidence",
}
ACTION_FIELDS = {
    GitHubActionType.COMMENT.value: {"type", "body", "target_url"},
    GitHubActionType.PUSH_EXISTING_PR.value: {"type"},
    GitHubActionType.OPEN_PR.value: {
        "type",
        "title",
        "body",
        "issue_resolution",
        "remaining_scope",
        "target_url",
    },
    GitHubActionType.SUBMIT_PR_REVIEW.value: {"type", "body", "target_url"},
}
CONTROL_MARKER = re.compile(r"<!--\s*(?:robert|dd)-(?:comment|workstream)\b", re.I)
ISSUE_REFERENCE = re.compile(
    r"(?i)\b(?:close(?:s|d)?|fix(?:es|ed)?|resolve(?:s|d)?|refs?)\s*:?[ \t]+(?:[\w.-]+/[\w.-]+)?(?:#\d+\b|https?://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/\d+\b)"
)


class InvalidSubmission(ValueError):
    def __init__(self, field, message, code="invalid_submission", *, allowed_target_urls=None):
        super().__init__(message)
        self.field, self.code = field, code
        self.allowed_target_urls = allowed_target_urls

    def response(self):
        return {
            "ok": False,
            "status": "failed_validation",
            "reason_code": self.code,
            "field_path": self.field,
            "safe_error": str(self),
            "required_action": "Correct the indicated field and submit again in this attempt.",
            **({"allowed_target_urls": self.allowed_target_urls} if self.allowed_target_urls is not None else {}),
        }


def _require(condition, field, message, code="invalid_submission"):
    if not condition:
        raise InvalidSubmission(field, message, code)


def validate_submission(submission, output_type, origin_type):
    _require(output_type in OUTPUTS, "output_type", "Unsupported output type.")
    _require(isinstance(submission, dict), "result", "Submission must be an object.")
    unknown = set(submission) - FIELDS
    _require(
        not unknown,
        "result",
        "Submission contains unsupported or program-owned fields.",
        "program_owned_field",
    )
    consumed = "consumed_work_item_event_ids" if origin_type == "web" else "consumed_event_fingerprints"
    for field in ("planned_github_actions", "used_skills", "verification", consumed):
        _require(
            field in submission and isinstance(submission[field], list),
            field,
            field + " is a required list.",
        )
    for field in (
        "used_skills",
        "consumed_event_fingerprints",
        "consumed_work_item_event_ids",
        "used_memory_ids",
    ):
        if field in submission:
            _require(
                isinstance(submission[field], list) and all(isinstance(v, str) and v for v in submission[field]),
                field,
                field + " must contain non-empty strings.",
            )
    for field in ("handoff", "recommended_route", "branch_slug"):
        if field in submission:
            _require(isinstance(submission[field], str), field, field + " must be a string.")
    for index, action in enumerate(submission["planned_github_actions"]):
        field = f"planned_github_actions[{index}]"
        _require(
            isinstance(action, dict) and isinstance(action.get("type"), str) and action["type"] in ACTION_FIELDS,
            field + ".type",
            "Action type is unsupported.",
        )
        _require(
            not (set(action) - ACTION_FIELDS[action["type"]]),
            field,
            "Action contains unsupported or program-owned fields.",
            "program_owned_field",
        )
        for name in set(action) - {"type"}:
            _require(
                isinstance(action[name], str) and bool(action[name].strip()),
                field + "." + name,
                "Action field must be a non-empty string.",
            )
        if action["type"] in {
            GitHubActionType.COMMENT.value,
            GitHubActionType.OPEN_PR.value,
            GitHubActionType.SUBMIT_PR_REVIEW.value,
        }:
            _require(
                bool(action.get("body", "").strip()),
                field + ".body",
                "Action body is required.",
            )
            # Native registered reports are verified byte-for-byte by their own auditor.
            if output_type != OutputType.MULTI_AGENT_VOTE_REPORT:
                _require(
                    not CONTROL_MARKER.search(action["body"]),
                    field + ".body",
                    "Control markers are generated by Robert.",
                    "program_owned_marker",
                )
        if action["type"] == GitHubActionType.OPEN_PR.value:
            _require(
                bool(action.get("title", "").strip()),
                field + ".title",
                "PR title is required.",
            )
    types = [action["type"] for action in submission["planned_github_actions"]]
    if output_type in {OutputType.CLASSIFICATION_RESULT, OutputType.LOCAL_RESULT}:
        _require(
            not types,
            "planned_github_actions",
            "This output requires an empty action list.",
        )
    if output_type == OutputType.PR_REVIEW_COMMENT:
        _require(
            types == [GitHubActionType.COMMENT.value],
            "planned_github_actions",
            "A PR review requires exactly one comment.",
        )
    if output_type == OutputType.WAITING_FOR_USER:
        _require(
            not types
            if origin_type == "web"
            else bool(types) and all(kind == GitHubActionType.COMMENT.value for kind in types),
            "planned_github_actions",
            "Waiting requires only deliverable question comments; Web waiting has no publication actions.",
        )
    if "operator_question" in submission:
        question = submission["operator_question"]
        _require(
            isinstance(question, dict) and not (set(question) - {"kind", "summary", "choices"}),
            "operator_question",
            "Question contains unsupported fields.",
        )
        _require(
            isinstance(question.get("kind"), str),
            "operator_question.kind",
            "Question kind must be a string.",
        )
        question_error = policies.validate_operator_question(submission)
        _require(
            question_error is None,
            "operator_question",
            question_error or "Invalid operator question.",
        )
    if "review_input_kind" in submission:
        _require(
            isinstance(submission["review_input_kind"], str)
            and submission["review_input_kind"] in {"request", "review_feedback", "mixed"},
            "review_input_kind",
            "Review input kind is invalid.",
        )
    if "review_point_evaluation" in submission:
        evaluation = submission["review_point_evaluation"]
        _require(
            isinstance(evaluation, list)
            and all(
                isinstance(item, dict)
                and all(
                    isinstance(item.get(field), str) and bool(item[field].strip())
                    for field in ("summary", "verdict", "reasoning", "action")
                )
                for item in evaluation
            ),
            "review_point_evaluation",
            "Review evaluation entries require summary, verdict, reasoning and action.",
        )
        for index, item in enumerate(evaluation):
            field = f"review_point_evaluation[{index}]"
            _require(
                set(item) == {"summary", "verdict", "reasoning", "action"},
                field,
                "Review evaluation contains unsupported fields.",
            )
            _require(
                item["verdict"] in policies.VALID_REVIEW_VERDICTS,
                field + ".verdict",
                "Review verdict is invalid.",
            )
            _require(
                item["action"] in policies.VALID_REVIEW_ACTIONS,
                field + ".action",
                "Review action is invalid.",
            )
            _require(
                item["action"] != ReviewAction.IMPLEMENT or item["verdict"] in policies.IMPLEMENTABLE_VERDICTS,
                field + ".action",
                "Implement requires a supported verdict.",
            )
    if "memory_delta" in submission:
        memory = submission["memory_delta"]
        memory_error = memory_delta_error(memory)
        _require(memory_error is None, "memory_delta", memory_error or "")
        _require(isinstance(memory, dict), "memory_delta", "Memory delta must be an object.")
        for name in ("status", "reason"):
            _require(
                name not in memory or isinstance(memory[name], str),
                "memory_delta." + name,
                "Memory field must be a string.",
            )
        _require(
            "entries" not in memory
            or (isinstance(memory["entries"], list) and all(isinstance(item, dict) for item in memory["entries"])),
            "memory_delta.entries",
            "Memory entries must be objects.",
        )
    for index, entry in enumerate(submission["verification"]):
        field = f"verification[{index}]"
        _require(isinstance(entry, dict), field, "Verification entry must be an object.")
        allowed = {
            "command",
            "status",
            "purpose",
            "required",
            "exit_code",
            "skipped_reason",
            "source",
            "command_record_path",
            "url",
        }
        _require(
            not (set(entry) - allowed),
            field,
            "Verification contains unsupported fields.",
        )
        for name in ("command", "status", "purpose", "required", "source"):
            _require(
                name in entry,
                field + "." + name,
                "Verification field is required: " + name,
            )
        command = entry["command"]
        _require(
            (isinstance(command, str) and bool(command.strip()))
            or (
                isinstance(command, list)
                and bool(command)
                and all(isinstance(arg, str) and bool(arg) for arg in command)
            ),
            field + ".command",
            "Verification command must be non-empty text or an argument list.",
        )
        _require(
            isinstance(entry["status"], str) and entry["status"] in policies.VALID_VERIFICATION_STATUSES,
            field + ".status",
            "Verification status is invalid.",
        )
        _require(
            isinstance(entry["purpose"], str) and bool(entry["purpose"].strip()),
            field + ".purpose",
            "Verification purpose is required.",
        )
        _require(
            type(entry["required"]) is bool,
            field + ".required",
            "Verification required must be a boolean.",
        )
        if entry["status"] == VerificationStatus.SKIPPED.value:
            _require(
                isinstance(entry.get("skipped_reason"), str) and bool(entry["skipped_reason"].strip()),
                field + ".skipped_reason",
                "Skipped verification requires a reason.",
            )
            _require(
                "exit_code" not in entry,
                field + ".exit_code",
                "Skipped verification cannot claim an execution exit code.",
            )
        _require(
            isinstance(entry["source"], str)
            and entry["source"] in {"worker_reported", "runtime_recorded", "external_ci"},
            field + ".source",
            "Verification source is invalid.",
        )
        if entry["status"] != VerificationStatus.SKIPPED.value:
            _require(
                type(entry.get("exit_code")) is int,
                field + ".exit_code",
                "Executed verification requires an exit code.",
            )
            _require(
                (entry["status"] == "passed") == (entry["exit_code"] == 0),
                field + ".exit_code",
                "Verification status and exit code disagree.",
            )
        if entry["source"] == "runtime_recorded":
            _require(
                isinstance(entry.get("command_record_path"), str) and bool(entry["command_record_path"]),
                field + ".command_record_path",
                "Runtime evidence requires its command journal path.",
            )
        if entry["source"] == "external_ci":
            _require(
                isinstance(entry.get("url"), str) and entry["url"].startswith("https://"),
                field + ".url",
                "CI evidence requires its HTTPS run URL.",
            )
    evidence = submission.get("remediation_evidence")
    if evidence is not None:
        _require(
            isinstance(evidence, dict)
            and set(evidence) == {"resolution_summary"}
            and isinstance(evidence["resolution_summary"], str)
            and bool(evidence["resolution_summary"].strip()),
            "remediation_evidence",
            "Provide only a non-empty resolution_summary; Robert binds the episode.",
        )
    return submission


def semantic_fingerprint(envelope):
    data = {
        "contract": CONTRACT_ID,
        "task_id": envelope["task_id"],
        "attempt_id": envelope["attempt_id"],
        "output_type": envelope["output_type"],
        "submission": envelope["submission"],
    }
    return hashlib.sha256(
        json.dumps(
            data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def comment_marker(task_id, attempt_id, index):
    return f"<!-- robert-comment task_id={task_id} attempt_id={attempt_id} action_index={index} -->"


def target_urls(scope):
    """Canonical candidates shared by prompt rendering and submission errors."""
    urls = set()
    sources = scope.get("sources", [])
    tapd_only = any(item.get("provider") == SourceProvider.TAPD for item in sources)
    for item in sources:
        if item.get("provider") == SourceProvider.TAPD:
            host, workspace_id = item["project_key"].split("/", 1)
            urls.add(tapd_ticket_url(host, workspace_id, TAPD_KINDS[item["source_type"]], item["external_id"]))
        elif not tapd_only and item.get("source_type") in {"issue", "pull_request"}:
            kind = "issues" if item["source_type"] == "issue" else "pull"
            urls.add(f"https://github.com/{scope['repo']}/{kind}/{item['number']}")
    return sorted(urls)


def _target(action, scope, index):
    candidates = target_urls(scope)
    target = action.get("target_url")
    field = f"planned_github_actions[{index}].target_url"
    if target is None:
        if len(candidates) != 1:
            raise InvalidSubmission(
                field,
                "Select target_url from allowed_target_urls; an empty list permits no publication target.",
                "ambiguous_target",
                allowed_target_urls=candidates,
            )
        return candidates[0]
    if target not in candidates:
        raise InvalidSubmission(
            field,
            "Copy a target_url exactly from allowed_target_urls, without comment fragments.",
            "action_scope",
            allowed_target_urls=candidates,
        )
    return target


def normalize(envelope, settings):
    submission = envelope["submission"]
    validate_submission(submission, envelope["output_type"], settings["origin_type"])
    output_type = envelope["output_type"]
    scope = settings["action_scope"]
    result = deepcopy(submission)
    if "memory_delta" in result:
        result["memory_delta"] = redact_memory_delta(result["memory_delta"])
    result.update({key: envelope[key] for key in ("task_id", "attempt_id", "output_type")})
    result.setdefault("consumed_event_fingerprints", [])
    result.setdefault("consumed_work_item_event_ids", [])
    if output_type == OutputType.CLASSIFICATION_RESULT and not result.get("recommended_route", "").strip():
        # Persist the safe follow-up before spooling so replay preserves the decision.
        result["recommended_route"] = "waiting-for-user"
        result["classification_route_defaulted"] = True
    for index, action in enumerate(result["planned_github_actions"]):
        field = f"planned_github_actions[{index}]"
        kind = action["type"]
        if kind == GitHubActionType.PUSH_EXISTING_PR.value:
            for source, target in (
                ("worktree_path", "worktree_path"),
                ("branch_name", "branch"),
                ("remote", "remote"),
            ):
                _require(
                    bool(scope.get(source)),
                    field,
                    "Assigned push target is unavailable.",
                )
                action[target] = scope[source]
        elif kind in {GitHubActionType.COMMENT.value, GitHubActionType.SUBMIT_PR_REVIEW.value}:
            action["target_url"] = _target(action, scope, index)
            if output_type == OutputType.MULTI_AGENT_VOTE_REPORT:
                for name in (
                    "vote_round_id",
                    "vote_snapshot_id",
                    "vote_report_path",
                    "vote_report_sha256",
                ):
                    _require(
                        bool(scope.get(name)),
                        field,
                        "Registered vote report is unavailable.",
                    )
                    action[name] = scope[name]
                _require(
                    comment_marker(envelope["task_id"], envelope["attempt_id"], index) in action["body"],
                    field + ".body",
                    "Registered vote report requires its generated action marker.",
                )
            elif kind == GitHubActionType.SUBMIT_PR_REVIEW.value:
                for target, source in {
                    "round_id": "review_round_id",
                    "commit_id": "review_head_sha",
                    "base_sha": "review_base_sha",
                    "base_ref": "review_base_ref",
                    "report_path": "review_report_path",
                    "report_sha256": "review_report_sha256",
                }.items():
                    _require(
                        bool(scope.get(source)),
                        field,
                        "Registered review report is unavailable.",
                    )
                    action[target] = scope[source]
            else:
                if action["target_url"].startswith("https://github.com/"):
                    decision_login = (scope.get("decision_owner") or {}).get("login") or ""
                    action["body"] = quote_frontend_literals(action["body"], decision_login=decision_login)
                if output_type == OutputType.PR_REVIEW_COMMENT:
                    login = scope.get("pr_authors", {}).get(action["target_url"])
                    _require(
                        isinstance(login, str) and bool(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", login)),
                        field + ".body",
                        "Trusted PR author is unavailable.",
                    )
                    action["pr_author_login"] = login
                    owner = (
                        review_decision_owner(scope.get("decision_owner"), login, scope.get("github_account", "")) or {}
                    )
                    decision_login = owner.get("login") or "wklken"
                    _require(
                        isinstance(decision_login, str)
                        and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", decision_login)),
                        field + ".body",
                        "Confirmed decision owner is invalid.",
                    )
                    action["decision_owner_login"] = decision_login
                    action["decision_owner_policy"] = "pr_author"
                    action["body"] = f"@{decision_login}\n\n" + action["body"]
                action["body"] += "\n\n" + comment_marker(envelope["task_id"], envelope["attempt_id"], index)
        elif kind == GitHubActionType.OPEN_PR.value:
            for source in ("repo", "branch_name", "base_branch"):
                _require(bool(scope.get(source)), field, "Assigned PR target is unavailable.")
            action.update(repo=scope["repo"], head=scope["branch_name"], base=scope["base_branch"])
            issues = [item["number"] for item in scope.get("sources", []) if item.get("source_type") == "issue"]
            issue = None
            if "target_url" in action:
                selected = _target(action, scope, index)
                _require(
                    "/issues/" in selected,
                    field + ".target_url",
                    "Select the source issue for this PR.",
                )
            if issues:
                if len(issues) == 1 and "target_url" not in action:
                    issue = issues[0]
                else:
                    selected = _target(action, scope, index)
                    _require(
                        "/issues/" in selected,
                        field + ".target_url",
                        "Select the source issue for this PR.",
                    )
                    issue = int(selected.rsplit("/", 1)[1])
                _require(
                    action.get("issue_resolution") in {"complete", "partial"},
                    field + ".issue_resolution",
                    "Select complete or partial issue resolution.",
                )
                _require(
                    not ISSUE_REFERENCE.search(action["body"]),
                    field + ".body",
                    "Robert generates the issue reference; remove supplied issue/PR closing or reference statements.",
                )
                if action["issue_resolution"] == "partial":
                    _require(
                        bool(action.get("remaining_scope", "").strip()),
                        field + ".remaining_scope",
                        "Partial delivery requires remaining_scope.",
                    )
                action["body"] += f"\n\n{'Fixes' if action['issue_resolution'] == 'complete' else 'Refs'} #{issue}"
                action.pop("target_url", None)
            tapd = any(item.get("provider") == SourceProvider.TAPD for item in scope.get("sources", []))
            _require(not tapd or bool(scope.get("public_ref")), field, "Assigned PR target is unavailable.")
            # GitHub must not learn the TAPD ticket; the public reference maps back locally.
            origin = scope["public_ref"] if tapd else scope["workstream_id"]
            action["body"] += (
                f"\n\n<!-- robert-workstream\norigin_workstream_id: {origin}\nsource_issue: {issue or ''}\ntask_id: {envelope['task_id']}\ncreated_by: robert\n-->"
            )
    if "remediation_evidence" in result:
        episode = settings.get("remediation_context") or {}
        evidence = result["remediation_evidence"]
        for name in ("episode_id", "observed_head_sha", "observed_base_sha"):
            evidence[name] = episode.get(name)
        evidence["kind"] = episode.get("episode_kind")
        if settings["task_kind"] == TaskKind.CI_REMEDIATION:
            evidence["failure_signature"] = episode.get("failure_signature")
    # Source labels are declarations; only controller/independent audits can attest.
    for entry in result["verification"]:
        entry["attested"] = False
    return result
