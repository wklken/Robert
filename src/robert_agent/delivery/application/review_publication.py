"""Publish a reviewed candidate and later update that exact pull request."""

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import subprocess

from robert_agent.adapters.git.remotes import github_repository
from robert_agent.adapters.git.review_revision import clean_head, git
from robert_agent.adapters.github import client
from robert_agent.adapters.tapd import client as tapd_client
from robert_agent.configuration.validation import validate_config
from robert_agent.delivery.application import audit, effects, guards, reviewed_pr, tapd_publication, validation
from robert_agent.delivery.lock import task_publication_lock
from robert_agent.execution.stages import StageStopped, attempt_is_active
from robert_agent.foundation import tapd_identity
from robert_agent.foundation.commands import run_command
from robert_agent.foundation.contracts.delivery import ReviewPublicationMode
from robert_agent.foundation.timestamps import utc_timestamp
from robert_agent.persistence import transactions
from robert_agent.persistence.rounds import pre_pr_review as store
from robert_agent.security.redaction import redact_report
from robert_agent.work import tapd_policy
from robert_agent.work.application.admission import ordinary_dispatch_allowed
from robert_agent.work.queries import tapd_origin


_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_MAX_EFFECT_ATTEMPTS = 3


class TransientPublicationError(RuntimeError):
    """A remote command failed with a retryable transport or service error."""


class PublicationBaseChanged(StageStopped):
    """A fresh base observation requires the coordinator to refresh its proof."""


def enabled(plan):
    return plan.get("review_publication") == ReviewPublicationMode.PR_FIRST_V1


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _observed_times(remote=None):
    observed = store.now()
    created = utc_timestamp((remote or {}).get("created_at"))
    return {
        "confirmed_at": observed,
        "observed_at": observed,
        "source_at": created.isoformat() if created else None,
        "precision": "provider_reported" if created else "observation_only",
    }


def has_possible_remote_effect(reservation):
    # _before_effect persists the attempt before invoking a remote command.
    return bool(reservation) and any(reservation.get(key) for key in ("attempts", "initial_push", "pr"))


def reconcile_initial_retry(reservation, worktree_path, *, runner=None):
    """Observe the initial push and draft before reusing the exact review journal."""
    if not has_possible_remote_effect(reservation):
        return True
    if set(reservation.get("attempts", {})) - {"initial_push", "create_pr"}:
        return False
    if any(key in reservation for key in ("final_intent", "final_push", "report", "completion")):
        return False
    if not worktree_path:
        return False
    scope = {**reservation["authority"], "worktree_path": worktree_path}
    publication = Publication(None, None, None, None, check_active=None, config_path=None, runner=runner)
    publication.current = reservation
    try:
        head_repo, remote = publication._bind_remote(scope)
        if head_repo != reservation["head_repo"]:
            return False
        observed = publication._observe_branch(scope, remote)
        candidate = reservation["candidate_sha"]
        if observed not in (None, candidate) or (reservation.get("initial_push") and observed != candidate):
            return False
        number = publication._find_pull(scope)
        known = reservation.get("pr")
        if number is None:
            return known is None
        if observed != candidate or (known and number != known["number"]):
            return False
        pull = publication._pull(scope, number, expected_heads=(candidate,))
        return pull["draft"] is True and pull["title"] == reservation["title"] and pull["body"] == reservation["body"]
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        StageStopped,
        TransientPublicationError,
        subprocess.SubprocessError,
    ):
        return False


class Publication:
    def __init__(self, db_path, round_id, task_id, attempt_id, *, check_active, config_path, runner=None):
        self.db_path, self.round_id, self.task_id, self.attempt_id = db_path, round_id, task_id, attempt_id
        self.check_active = check_active
        self.runner = runner
        self.config_path = config_path
        self.current = None
        self.config = {}
        self.post_review_plan = {}
        self.post_review_config = {}

    def _run(self, command, **kwargs):
        kwargs.setdefault("timeout", 30)
        remote = command[0] == "gh" or command[:2] in (["git", "ls-remote"], ["git", "push"])
        try:
            response = run_command(command, runner=self.runner, **kwargs)
        except (subprocess.TimeoutExpired, ConnectionError) as exc:
            if not remote:
                raise
            raise TransientPublicationError("remote publication command timed out or disconnected") from exc
        except subprocess.CalledProcessError as exc:
            if remote and self._retryable_remote_error(exc.stderr):
                raise TransientPublicationError("remote publication service temporarily unavailable") from exc
            raise
        if (
            remote
            and getattr(response, "returncode", 0)
            and self._retryable_remote_error(getattr(response, "stderr", None))
        ):
            raise TransientPublicationError("remote publication service temporarily unavailable")
        return response

    @staticmethod
    def _retryable_remote_error(error):
        text = str(error or "").casefold()
        return bool(
            re.search(r"\b(?:http|returned error:)\s*(?:429|50[0234])\b", text)
            or any(
                term in text
                for term in (
                    "connection reset",
                    "connection timed out",
                    "i/o timeout",
                    "temporarily unavailable",
                    "tls handshake timeout",
                    "unexpected eof",
                    "remote end hung up unexpectedly",
                    "could not resolve host",
                )
            )
        )

    def _entry(self, conn):
        entry = store.session(conn, round_id=self.round_id)
        if (
            not entry
            or entry["task_id"] != self.task_id
            or not enabled(entry["request"]["plan"])
            or not attempt_is_active(conn, self.task_id, self.attempt_id)
        ):
            raise StageStopped("review publication owner changed")
        return entry

    def _update(self, **changes):
        self._save({**(self.current or {}), **changes})

    def _save(self, updated):
        self.check_active()
        with store.connect(self.db_path) as conn:
            transactions.begin(conn, immediate=True)
            entry = self._entry(conn)
            request = entry["request"]
            if request.get("review_publication") != self.current:
                raise StageStopped("review publication checkpoint changed")
            if updated is None:
                request.pop("review_publication")
            else:
                request = store.review_publication_request(request, updated)
            store.update(
                conn,
                self.round_id,
                request_json=json.dumps(request, sort_keys=True),
            )
        self.current = updated

    def discard_unstarted(self, manifest):
        """Retire a reservation that cannot have performed a remote write."""
        with self._locked():
            if self.current is None:
                return
            if (
                self.current.get("snapshot_id") != manifest["snapshot_id"]
                or self.current.get("candidate_sha") != manifest["head_sha"]
                or self.current.get("base_sha") != manifest["base_sha"]
                or has_possible_remote_effect(self.current)
            ):
                raise StageStopped("cannot replace a review publication reservation after a possible remote effect")
            self._save(None)

    @contextmanager
    def _locked(self):
        with task_publication_lock(self.db_path, self.task_id) as locked:
            if not locked:
                raise StageStopped("review publication lock is busy")
            self._load_active()
            yield

    def _load_active(self):
        self.check_active()
        with store.connect(self.db_path) as conn:
            entry = self._entry(conn)
        self.current = entry["request"].get("review_publication")
        self.post_review_plan = entry["request"]["plan"].get("post_review", {})

    def _authorize(self, *, expected=None):
        self.check_active()
        config = validate_config(self.config_path, skip_external=True)
        if not config.get("ok") or Path(config["db_path"]).resolve() != Path(self.db_path).resolve():
            raise StageStopped("current review publication configuration is unavailable")
        self.config = config
        with store.connect(self.db_path) as conn:
            entry = self._entry(conn)
            settings, rejected = validation.context(conn, self.task_id, self.attempt_id, allow_completed=False)
            if rejected or not settings["action_scope"] or entry["request"].get("review_publication") != self.current:
                raise StageStopped("review publication authority changed")
            scope = settings["action_scope"]
            repo = next((repo for repo in config["repos"] if repo["full_name"] == scope["repo"]), None)
            if (
                not repo
                or not repo.get("enabled", True)
                or not config.get("daemon", {}).get("enabled", True)
                or repo["github_account"].casefold() != scope["github_account"].casefold()
                or not ordinary_dispatch_allowed(conn, self.task_id, repo, config, publishing=True)
            ):
                raise StageStopped("current source request does not authorize review publication")
            self.post_review_config = (
                repo.get("routes", {}).get("new-pr", {}).get("pre_pr_review", {}).get("post_review", {})
            )
            ticket = tapd_origin(conn, scope["workstream_id"])
        if expected and any(scope.get(key) != value for key, value in expected.items()):
            raise StageStopped("review publication target changed")
        return scope, settings, ticket

    def _validate(self, normalized, head, base_sha, *, expected=None):
        types = [action["type"] for action in normalized["planned_github_actions"]]
        if types.count("open_pr") != 1 or types.count("push_existing_pr") != 1:
            raise StageStopped("managed draft publication requires one branch push and one pull request")
        scope, settings, ticket = self._authorize(expected=expected)
        actual = clean_head(scope["worktree_path"], scope["branch_name"])
        if actual != head:
            raise StageStopped("review publication requires the pinned clean commit")
        scope = {**scope, "result_head_sha": head, "worktree_status": "clean", "observed_base_sha": base_sha}
        checked = audit.audit_result({**normalized, "submission_head_sha": head}, **{**settings, "action_scope": scope})
        if not checked["ok"]:
            raise StageStopped("review publication failed the submission audit")
        if ticket and tapd_publication.check(
            normalized["planned_github_actions"], scope, ticket, self.config.get("tapd"), run_command=self._run
        ):
            raise StageStopped("review publication blocked by TAPD public content policy")
        return scope

    def _bind_remote(self, scope):
        remote = git(scope["worktree_path"], "remote", "get-url", "--push", "origin", runner=self._run)
        head_repo = github_repository(remote)
        if not head_repo or head_repo.split("/")[1] != scope["repo"].casefold().split("/")[1]:
            raise StageStopped("review publication push destination does not match the repository")
        resolved = {**scope, "head_owner": head_repo.split("/")[0], "output_type": "new_pr"}
        target = guards.push_target(resolved, self._run)
        if not target or not target["ok"]:
            raise StageStopped("review publication push destination could not be verified")
        return head_repo, target["read_remote"]

    def _observe_branch(self, scope, remote):
        branch = scope["branch_name"]
        reference = f"refs/heads/{branch}"
        lines = git(scope["worktree_path"], "ls-remote", "--heads", remote, reference, runner=self._run).splitlines()
        if not lines:
            return None
        fields = lines[0].split()
        if len(lines) != 1 or len(fields) != 2 or fields[1] != reference or not _OID.fullmatch(fields[0]):
            raise StageStopped("review publication remote branch response is ambiguous")
        return fields[0]

    def _check_base(self, scope, proof):
        if proof is None:
            return
        current = reviewed_pr.observe_base(scope, self._run)
        if current is not None and reviewed_pr.base_matches({**scope, "pre_pr_review": proof}, current, self._run):
            return
        if current is not None and current != proof["base_sha"]:
            raise PublicationBaseChanged("review publication base changed")
        raise StageStopped("review publication base changed")

    def _authorize_comment(self, stage):
        scope, settings, ticket = self._authorize(expected=self.current["authority"])
        violation = audit.managed_review_comment_violation(
            stage, self.current["pr"], scope, settings["allowed_github_actions"]
        )
        if violation:
            raise StageStopped(violation)
        return scope, ticket

    def _before_effect(self, effect, scope, *, base_proof=None, comment=False):
        self._authorize(expected=self.current["authority"])
        actor = client.read_json(["gh", "api", "user"], runner=self._run)
        if (
            not isinstance(actor, dict)
            or str(actor.get("login") or "").casefold() != scope["github_account"].casefold()
        ):
            raise StageStopped("review publication GitHub account does not match the registered publisher")
        self._check_base(scope, base_proof)
        attempts = self.current.get("attempts", {})
        count = attempts.get(effect, 0)
        overrides = self.current.get("retry_attempts", {})
        if count >= _MAX_EFFECT_ATTEMPTS:
            with store.connect(self.db_path) as conn:
                request = self._entry(conn)["request"]
            if request.get("retry_attempt_id") != self.attempt_id or overrides.get(effect) == self.attempt_id:
                raise StageStopped(f"review publication retry budget exhausted for {effect}")
            overrides = {**overrides, effect: self.attempt_id}
        # Reserve before the command. Every retry first observes the effect.
        self._update(attempts={**attempts, effect: count + 1}, retry_attempts=overrides)
        if comment:
            return self._authorize_comment(effect)
        return self._authorize(expected=self.current["authority"])

    def _push(self, effect, scope, head, previous, base_proof):
        head_repo, remote = self._bind_remote(scope)
        if head_repo != self.current["head_repo"]:
            raise StageStopped("review publication fork changed")
        observed = self._observe_branch(scope, remote)
        if observed != head:
            if observed != previous or self.current.get(effect):
                raise StageStopped("review publication remote head changed")
            reference = f"refs/heads/{scope['branch_name']}"
            if previous:
                git(scope["worktree_path"], "merge-base", "--is-ancestor", previous, head, runner=self._run)
            self._before_effect(effect, scope, base_proof=base_proof)
            git(
                scope["worktree_path"],
                "push",
                f"--force-with-lease={reference}:{previous or ''}",
                "origin",
                f"{head}:{reference}",
                runner=self._run,
            )
            if self._observe_branch(scope, remote) != head:
                raise StageStopped("review publication push could not be confirmed")
        if not self.current.get(effect):
            self._update(**{effect: {"head_sha": head, "branch": scope["branch_name"], **_observed_times()}})

    def _pull(self, scope, number, *, expected_heads, require_marker=True):
        repo = scope["repo"]
        value = client.read_json(["gh", "api", f"repos/{repo}/pulls/{number}"], runner=self._run)
        if not isinstance(value, dict):
            raise StageStopped("review pull request response is malformed")
        head, base = value.get("head") or {}, value.get("base") or {}
        body = value.get("body")
        if (
            value.get("number") != number
            or value.get("state") != "open"
            or value.get("merged")
            or value.get("html_url") != f"https://github.com/{repo}/pull/{number}"
            or str((value.get("user") or {}).get("login") or "").casefold() != scope["github_account"].casefold()
            or str((head.get("repo") or {}).get("full_name") or "").casefold() != self.current["head_repo"]
            or str((base.get("repo") or {}).get("full_name") or "").casefold() != repo.casefold()
            or head.get("ref") != scope["branch_name"]
            or base.get("ref") != scope["base_branch"]
            or head.get("sha") not in expected_heads
            or (body is not None and not isinstance(body, str))
            or (require_marker and self.current["marker"] not in (body or ""))
        ):
            raise StageStopped("registered review pull request identity or head changed")
        return {**value, "body": body or ""}

    def _find_pull(self, scope):
        repo, branch = scope["repo"], scope["branch_name"]
        rows = client.read_json(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "all",
                "--head",
                branch,
                "--limit",
                "100",
                "--json",
                "number",
            ],
            runner=self._run,
        )
        if (
            not isinstance(rows, list)
            or len(rows) > 1
            or any(not isinstance(row, dict) or type(row.get("number")) is not int for row in rows)
        ):
            raise StageStopped("could not uniquely reconcile the candidate pull request")
        return rows[0]["number"] if rows else None

    def preliminary(self, normalized, snapshot_id, head, base_sha, *, candidate_evidence, base_refresh=None):
        with self._locked():
            if self.current is None or not self.current.get("pr"):
                scope = self._validate(normalized, head, base_sha, expected=(self.current or {}).get("authority"))
                git(scope["worktree_path"], "merge-base", "--is-ancestor", base_sha, head, runner=self._run)
            else:
                scope, _, _ = self._authorize(expected=self.current["authority"])
            if self.current is None:
                action = next(action for action in normalized["planned_github_actions"] if action["type"] == "open_pr")
                head_repo, _ = self._bind_remote(scope)
                marker = f"<!-- robert-review-round: {self.round_id} {head} -->"
                self._update(
                    authority={
                        key: scope[key]
                        for key in ("repo", "github_account", "branch_name", "base_branch", "workstream_id")
                    },
                    authorization={"task_id": self.task_id, "attempt_id": self.attempt_id},
                    reserved_at=store.now(),
                    verification=normalized["verification"],
                    candidate_evidence=candidate_evidence,
                    snapshot_id=snapshot_id,
                    candidate_sha=head,
                    base_sha=base_sha,
                    **({"initial_base_refresh": base_refresh} if base_refresh else {}),
                    head_repo=head_repo,
                    title=action["title"],
                    body=action["body"] + "\n\n" + marker,
                    marker=marker,
                )
            if (
                self.current["candidate_sha"] != head
                or self.current["base_sha"] != base_sha
                or self.current["snapshot_id"] != snapshot_id
                or self.current["candidate_evidence"] != candidate_evidence
                or self.current["verification"] != normalized["verification"]
            ):
                raise StageStopped("initial review publication evidence changed after reservation")
            existing = self.current.get("pr")
            if existing:
                finished = self.current.get("final_intent", {})
                self._pull(
                    scope, existing["number"], expected_heads=(head, finished.get("head_sha")), require_marker=False
                )
                return existing
            if base_refresh and self.current.get("initial_base_refresh") != base_refresh:
                self._update(initial_base_refresh=base_refresh)
            base_proof = {"base_sha": base_sha, "head_sha": head}
            if refresh := self.current.get("initial_base_refresh"):
                base_proof.update(
                    base_sha=refresh["base_sha"],
                    reviewed_base_sha=base_sha,
                    round_id=self.round_id,
                    snapshot_id=snapshot_id,
                    candidate_sha=head,
                    base_refresh=refresh,
                )
            self._push("initial_push", scope, head, None, base_proof)
            number = self._find_pull(scope)
            if number is None:
                self._before_effect("create_pr", scope, base_proof=base_proof)
                head_repo, remote = self._bind_remote(scope)
                if head_repo != self.current["head_repo"] or self._observe_branch(scope, remote) != head:
                    raise StageStopped("candidate remote branch changed before pull request creation")
                args = [
                    "gh",
                    "pr",
                    "create",
                    "--repo",
                    scope["repo"],
                    "--head",
                    effects.head_for_pr_create(
                        scope["repo"], scope["branch_name"], self.current["head_repo"].split("/")[0]
                    ),
                    "--base",
                    scope["base_branch"],
                    "--title",
                    self.current["title"],
                    "--body",
                    self.current["body"],
                    "--draft",
                ]
                self._run(args, capture_output=True, text=True, check=True)
                number = self._find_pull(scope)
                if number is None:
                    raise StageStopped("draft pull request outcome could not be confirmed")
            pr = self._pull(scope, number, expected_heads=(head,))
            if not pr.get("draft") or _sha(pr["body"]) != _sha(self.current["body"]):
                raise StageStopped("candidate draft pull request body does not match the initial receipt")
            receipt = {
                "repo": scope["repo"],
                "number": number,
                "url": pr["html_url"],
                "branch": scope["branch_name"],
                "initial_head": head,
                "publisher": scope["github_account"],
                "workstream_id": scope["workstream_id"],
                **_observed_times(pr),
            }
            self._update(pr=receipt)
            return receipt

    def _comment(self, stage, head, body, *, base_proof=None):
        scope, ticket = self._authorize_comment(stage)
        # Bind round, stage, and the observed revision. A rebind does not
        # generate a new marker for the same public comment.
        marker = f"<!-- robert-review-comment: {self.round_id} {stage} {head} -->"
        redacted = redact_report(body)
        if not redacted["ok"] or "robert-review-comment:" in redacted["text"]:
            raise StageStopped("review comment did not pass public content checks")
        body = redacted["text"] + "\n\n" + marker
        stored = self.current.get(stage)
        digest = _sha(body)
        if stored:
            if stored["body_sha256"] != digest or stored["head_sha"] != head:
                raise StageStopped("registered review comment content changed")
            return stored
        if ticket and tapd_publication.check(
            [{"type": "comment", "body": body}], scope, ticket, self.config.get("tapd"), run_command=self._run
        ):
            raise StageStopped("review comment blocked by TAPD public content policy")
        bound = {"head_sha": head, "body_sha256": digest}
        intent_name = f"{stage}_intent"
        if self.current.get(intent_name) != bound:
            if self.current.get(intent_name):
                raise StageStopped("review comment differs from its registered intent")
            self._update(**{intent_name: bound})
        pr = self.current["pr"]
        endpoint = effects.issue_comment_endpoint(pr["url"])
        existing = effects.find_existing_comment(
            endpoint, marker, self._run, expected_body=body, publisher=scope["github_account"]
        )
        if not existing["ok"]:
            raise StageStopped("review comment outcome could not be reconciled")
        if existing["status"] == "published":
            external_id = existing["external_id"]
            response = existing["response"]["existing_comment"]
        else:
            self._before_effect(stage, scope, base_proof=base_proof, comment=True)
            self._pull(scope, pr["number"], expected_heads=(head,), require_marker=False)
            response = client.read_json(["gh", "api", endpoint, "-f", f"body={body}"], runner=self._run)
            if (
                not isinstance(response, dict)
                or response.get("body") != body
                or str((response.get("user") or {}).get("login") or "").casefold() != scope["github_account"].casefold()
                or not response.get("id")
            ):
                raise StageStopped("review comment write could not be confirmed")
            external_id = str(response["id"])
        if not external_id:
            raise StageStopped("review comment receipt has no external id")
        receipt = {**bound, "id": external_id, "target_url": pr["url"], **_observed_times(response)}
        self._update(**{stage: receipt})
        return receipt

    def report(self, reviewed_head, report_sha, report):
        with self._locked():
            if not self.current or "pr" not in self.current or self.current["candidate_sha"] != reviewed_head:
                raise StageStopped("review report has no matching initial publication")
            if _sha(report) != report_sha:
                raise StageStopped("review report changed before publication")
            scope, _, _ = self._authorize(expected=self.current["authority"])
            head = self.current.get("final_intent", {}).get("head_sha") if "report" in self.current else None
            self._pull(scope, self.current["pr"]["number"], expected_heads=(reviewed_head, head), require_marker=False)
            body = f"## 第一轮评审\n\n送审提交 `{reviewed_head}`\n\n{report}"
            return self._comment("report", reviewed_head, body)

    def waiting(self, reviewed_head, summary):
        with self._locked():
            scope, _, _ = self._authorize(expected=self.current["authority"])
            self._pull(scope, self.current["pr"]["number"], expected_heads=(reviewed_head,), require_marker=False)
            return self._comment("waiting", reviewed_head, summary)

    def blocked(self, reviewed_head, summary):
        with self._locked():
            scope, _, _ = self._authorize(expected=self.current["authority"])
            self._pull(scope, self.current["pr"]["number"], expected_heads=(reviewed_head,), require_marker=False)
            return self._comment("blocked", reviewed_head, summary)

    def check_deployment_locked(self, reviewed_head, settings):
        """Check the draft and current opt-in while the stage owns the launch lock."""
        self._load_active()
        if not self.current or "report" not in self.current or self.current["candidate_sha"] != reviewed_head:
            raise StageStopped("deployment validation requires a published draft and review report")
        scope, _, _ = self._authorize(expected=self.current["authority"])
        repo = next(repo for repo in self.config["repos"] if repo["full_name"] == scope["repo"])
        config = repo.get("routes", {}).get("new-pr", {}).get("pre_pr_review", {}).get("deployment_validation")
        worker = settings["worker"]
        current_worker = next(
            (profile for profile in self.config["workers"] if profile["name"] == worker["name"]), None
        )
        if (
            config != {"worker": worker["name"], "skill_path": settings["skill_path"]}
            or not current_worker
            or any(worker[key] != current_worker[key] for key in ("agent", "command_argv", "environment_allowlist"))
        ):
            raise StageStopped("current configuration does not authorize the registered deployment worker")
        self._pull(scope, self.current["pr"]["number"], expected_heads=(reviewed_head,), require_marker=False)
        self.check_active()

    def deployment_blocked(self, reviewed_head):
        with self._locked():
            scope, _, _ = self._authorize(expected=self.current["authority"])
            self._pull(scope, self.current["pr"]["number"], expected_heads=(reviewed_head,), require_marker=False)
            return self._comment(
                "deployment_blocked",
                reviewed_head,
                f"## Minikube 验证待处理\n\n送审提交 `{reviewed_head}` 对应的部署验证未通过。"
                "草稿及评审报告已保留。具体失败与恢复状态见 Robert 任务详情。",
            )

    def finish_locked(self, normalized, head, base_proof, *, report_sha, dispositions_sha, summary):
        """Complete publication effects while the coordinator owns the publication lock."""
        self._load_active()
        if not self.current or "report" not in self.current:
            raise StageStopped("final review publication requires the first-round report receipt")
        scope = self._validate(normalized, head, base_proof["base_sha"], expected=self.current["authority"])
        self._check_base(scope, base_proof)
        draft = next(action for action in normalized["planned_github_actions"] if action["type"] == "open_pr")
        intent = {
            "head_sha": head,
            "report_sha256": report_sha,
            "dispositions_sha256": dispositions_sha,
            "body_sha256": _sha(draft["body"]),
        }
        if self.current.get("final_intent") != intent:
            if self.current.get("final_intent"):
                raise StageStopped("final review publication evidence changed")
            self._update(final_intent=intent)
        pr = self.current["pr"]
        self._pull(scope, pr["number"], expected_heads=(pr["initial_head"], head), require_marker=False)
        self._push("final_push", scope, head, pr["initial_head"], base_proof)
        self._description(scope, pr["number"], head, draft["body"], base_proof)
        self._comment("completion", head, summary, base_proof=base_proof)
        self._pull(scope, pr["number"], expected_heads=(head,), require_marker=False)
        self._check_base(scope, base_proof)
        handoff = self._post_review(scope, head, base_proof)
        final = {
            "initial": self.current["pr"],
            **intent,
            "push": self.current["final_push"],
            "report": self.current["report"],
            "completion": self.current["completion"],
            "description": self.current["description"],
            **({"post_review": handoff} if handoff else {}),
        }
        if self.current.get("complete") != final:
            self._update(complete=final)
        return final

    def _description(self, scope, number, head, body, base_proof):
        if self.current.get("description"):
            return
        # The PR API can lag behind the branch just confirmed by ls-remote.
        # Only the registered draft SHA can defer completion. Never edit it.
        initial = self.current["pr"]["initial_head"]
        pr = self._pull(scope, number, expected_heads=(head, initial), require_marker=False)
        if pr["head"]["sha"] != head:
            raise TransientPublicationError("pull request still reports the initial head after final push")
        old = pr["body"]
        final_body = body + "\n\n" + self.current["marker"]
        # Respect edits by maintainers, including their changes to ordinary
        # metadata. The final report and dispositions still go to comments.
        outcome = "maintainer_edited"
        if old == final_body:
            outcome = "updated"
        elif old == self.current["body"]:
            self._before_effect("description", scope, base_proof=base_proof)
            pr = self._pull(scope, number, expected_heads=(head,), require_marker=False)
            if pr["body"] != old:
                raise StageStopped("pull request description changed before update")
            self._run(
                ["gh", "api", f"repos/{scope['repo']}/pulls/{number}", "--method", "PATCH", "-f", f"body={final_body}"],
                capture_output=True,
                text=True,
                check=True,
            )
            pr = self._pull(scope, number, expected_heads=(head,), require_marker=False)
            if pr["body"] != final_body:
                raise StageStopped("final pull request description could not be confirmed")
            outcome = "updated"
        self._update(description={"status": outcome, "body_sha256": _sha(pr["body"]), "confirmed_at": store.now()})

    def _handoff_enabled(self, effect):
        planned = self.post_review_plan.get(effect)
        return planned and planned == self.post_review_config.get(effect)

    def _post_review(self, scope, head, base_proof):
        receipts = self.current.get("post_review", {})
        for effect, perform in (("ready_for_review", self._mark_ready), ("tapd", self._transition_tapd)):
            if not self.post_review_plan.get(effect) or effect in receipts:
                continue
            receipt = perform(scope, head, base_proof) if self._handoff_enabled(effect) else self._handoff_skipped()
            receipts = {**receipts, effect: {**receipt, "head_sha": head, **_observed_times()}}
            self._update(post_review=receipts)
        return receipts

    @staticmethod
    def _handoff_skipped(reason="configuration_changed"):
        return {"status": "skipped", "reason": reason}

    def _handoff_pull(self, scope, head):
        pr = self._pull(scope, self.current["pr"]["number"], expected_heads=(head,), require_marker=False)
        if not isinstance(pr.get("draft"), bool):
            raise StageStopped("review handoff could not confirm the GitHub draft state")
        return pr

    def _mark_ready(self, scope, head, base_proof):
        if self._handoff_pull(scope, head)["draft"]:
            self._before_effect("ready_for_review", scope, base_proof=base_proof)
            if not self._handoff_enabled("ready_for_review"):
                return self._handoff_skipped()
            pr = self._handoff_pull(scope, head)
            if pr["draft"]:
                self._run(
                    ["gh", "pr", "ready", str(pr["number"]), "--repo", scope["repo"]],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                if self._handoff_pull(scope, head)["draft"]:
                    raise TransientPublicationError("GitHub Ready for review write not confirmed")
        return {"status": "confirmed"}

    def _tapd_target(self, scope, ticket):
        planned = self.post_review_plan["tapd"]
        if not ticket or ticket["repo"] != scope["repo"] or ticket["project_key"] != planned["project"]:
            return None
        parsed = tapd_identity.parse_ticket_url(ticket["url"])
        if not parsed:
            return None
        host, workspace, kind, external_id = parsed
        if (
            ticket["state"] != "open"
            or external_id != ticket["external_id"]
            or tapd_identity.project_key(host, workspace) != planned["project"]
            or kind not in planned
        ):
            return None
        return workspace, kind, external_id

    def _transition_tapd(self, scope, head, base_proof):
        _, _, ticket = self._authorize(expected=self.current["authority"])
        if not self._handoff_enabled("tapd"):
            return self._handoff_skipped()
        target = self._tapd_target(scope, ticket)
        if target is None:
            return self._handoff_skipped("source_out_of_scope")
        try:
            return self._write_tapd_status(scope, head, base_proof, target)
        except tapd_client.TapdError as exc:
            if exc.code == "not_found" and not self.current.get("attempts", {}).get("tapd_status"):
                return self._handoff_skipped("source_not_found")
            raise TransientPublicationError(f"TAPD post-review status could not be confirmed ({exc.code})") from exc

    def _write_tapd_status(self, scope, head, base_proof, target):
        settings = self.config["tapd"]
        plan = self.post_review_plan["tapd"]
        project = tapd_policy.project_for(settings, plan["project"])
        _, kind, _ = target
        rule = plan[kind]
        target_status = rule["to_status"]
        client = tapd_client.client_for(settings, self.config["data_dir"], runner=self.runner)
        item = client.get_item(*target)
        if item.archived:
            return self._handoff_skipped("source_ended")
        if tapd_policy.select_repository(item.labels, project["label_rules"])[:2] != ("selected", scope["repo"]):
            return self._handoff_skipped("source_repository_changed")
        if item.status == target_status:
            return {"status": "confirmed", "ticket_status": target_status}
        if item.status not in rule["from_statuses"] or item.status != self.current.get("tapd_status_from", item.status):
            return self._handoff_skipped("source_status_changed")
        if tapd_policy.is_ended(item.status, client.terminal_states(target[0], kind, item.workitem_type_id)):
            return self._handoff_skipped("source_ended")
        _, _, ticket = self._before_effect("tapd_status", scope, base_proof=base_proof)
        if not self._handoff_enabled("tapd"):
            return self._handoff_skipped()
        if self._tapd_target(scope, ticket) != target:
            return self._handoff_skipped("source_out_of_scope")
        if self._handoff_pull(scope, head)["draft"] and self.post_review_plan.get("ready_for_review"):
            return self._handoff_skipped("pull_request_is_draft")
        if "tapd_status_from" not in self.current:
            self._update(tapd_status_from=item.status)
        # TAPD has no conditional status write. Re-read just before writing, and
        # always reconcile an ambiguous response against the current status.
        current = client.get_item(*target)
        if current.archived or current.labels != item.labels or current.workitem_type_id != item.workitem_type_id:
            return self._handoff_skipped("source_changed")
        if current.status == target_status:
            return {"status": "confirmed", "ticket_status": target_status}
        if current.status != item.status:
            return self._handoff_skipped("source_status_changed")
        try:
            client.update_ticket_status(*target, status=target_status)
        except tapd_client.TapdError as exc:
            if not exc.effect_unknown or client.get_item(*target).status != target_status:
                raise
        else:
            if client.get_item(*target).status != target_status:
                raise TransientPublicationError("TAPD post-review status write not confirmed")
        return {"status": "confirmed", "ticket_status": target_status}
