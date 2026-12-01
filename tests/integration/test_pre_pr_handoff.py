from dataclasses import replace
from pathlib import Path
import subprocess
from unittest.mock import patch

import yaml

from robert_agent.adapters.tapd.client import TapdError
from robert_agent.execution.stages import StageStopped
from robert_agent.persistence.rounds import pre_pr_review as store
from tests.support import database
from tests.support.pre_pr_publication import PrePRPublicationFixture
from tests.support.tapd import FakeClient, STORY


HANDOFF = {
    "ready_for_review": True,
    "tapd": {"project": "tapd.example/100", "story": {"from_statuses": ["status_17"], "to_status": "status_10"}},
}


class PostReviewHandoffTests(PrePRPublicationFixture):
    def publication(self, driver):
        with database.connect(self.db) as conn:
            return store.session(conn, round_id=driver.round_id)["request"]["review_publication"]

    def test_repaired_commit_becomes_ready_after_the_processing_report(self):
        driver, remote = self.setup_publication(post_review={"ready_for_review": True})
        self.with_finding = True

        self.assertTrue(driver.run()["ok"])
        self.assertEqual(remote.events[-4:], ["push", "description", "completion", "ready"])
        self.assertFalse(remote.pr["draft"])
        self.assertEqual(
            self.publication(driver)["complete"]["post_review"]["ready_for_review"]["head_sha"], remote.head
        )

    def test_waiting_for_a_decision_leaves_the_pr_in_draft(self):
        driver, remote = self.setup_publication(post_review={"ready_for_review": True})
        self.with_finding = self.needs_decision = True

        self.assertTrue(driver.run()["ok"])
        self.assertTrue(remote.pr["draft"])
        self.assertNotIn("ready", remote.events)

    def test_changed_head_prevents_the_ready_write(self):
        driver, remote = self.setup_publication(post_review={"ready_for_review": True})
        complete = remote.completed

        def change_head(args, result, *, effect=None):
            response = complete(args, result, effect=effect)
            if effect == "completion":
                remote.pr["head"]["sha"] = "a" * 40
            return response

        remote.completed = change_head
        with self.assertRaisesRegex(StageStopped, "identity or head changed"):
            driver.run()
        self.assertTrue(remote.pr["draft"])
        self.assertNotIn("ready", remote.events)

    def test_tapd_retry_reuses_the_ready_receipt_and_does_not_repeat_a_confirmed_write(self):
        driver, remote = self.setup_publication(tapd=True, post_review=HANDOFF)
        client = FakeClient()
        attempts = []

        def update(workspace, kind, ticket, *, status):
            self.assertEqual((workspace, kind, ticket, status), ("100", "story", STORY, "status_10"))
            self.assertFalse(remote.pr["draft"])
            attempts.append(ticket)
            if len(attempts) == 2:
                client.status[ticket] = status
            raise TapdError("timeout", effect_unknown=True)

        wait = driver.stopping.wait
        with (
            patch("robert_agent.adapters.tapd.client.client_for", return_value=client),
            patch.object(client, "update_ticket_status", side_effect=update, create=True),
            patch.object(driver.stopping, "wait", side_effect=lambda seconds: False if seconds == 5 else wait(seconds)),
        ):
            self.assertTrue(driver.run()["ok"])

        self.assertEqual(attempts, [STORY, STORY])
        self.assertEqual(remote.events.count("ready"), 1)
        self.assertEqual(remote.events.count("completion"), 1)
        self.assertEqual(self.launches["reviewer-prompt.md"], 1)
        receipt = self.publication(driver)["complete"]["post_review"]["tapd"]
        self.assertEqual((receipt["status"], receipt["ticket_status"]), ("confirmed", "status_10"))
        with database.connect(self.db) as conn:
            status = store.task_status(conn, driver.task_id)
        self.assertEqual(status["pr_delivery"]["post_review"]["tapd"], receipt)

    def test_already_advanced_tapd_status_is_preserved(self):
        driver, remote = self.setup_publication(tapd=True, post_review=HANDOFF)
        client = FakeClient()
        client.status[STORY] = "status_9"

        with (
            patch("robert_agent.adapters.tapd.client.client_for", return_value=client),
            patch.object(client, "update_ticket_status", create=True) as update,
        ):
            self.assertTrue(driver.run()["ok"])

        update.assert_not_called()
        self.assertFalse(remote.pr["draft"])
        self.assertEqual(client.status[STORY], "status_9")
        self.assertEqual(self.publication(driver)["complete"]["post_review"]["tapd"]["reason"], "source_status_changed")

    def test_github_timeout_after_ready_is_reconciled_without_another_write(self):
        driver, remote = self.setup_publication(post_review={"ready_for_review": True})
        complete = remote.completed

        def drop_acknowledgement(args, result, *, effect=None):
            response = complete(args, result, effect=effect)
            if effect == "ready":
                raise subprocess.TimeoutExpired(args, 30)
            return response

        remote.completed = drop_acknowledgement
        wait = driver.stopping.wait
        with patch.object(
            driver.stopping, "wait", side_effect=lambda seconds: False if seconds == 5 else wait(seconds)
        ):
            self.assertTrue(driver.run()["ok"])
        self.assertEqual(remote.events.count("ready"), 1)

    def test_tapd_handoff_skips_when_story_workflow_changes_before_write(self):
        driver, _ = self.setup_publication(tapd=True, post_review=HANDOFF)
        client = FakeClient()
        original = client.get_item("100", "story", STORY)
        changed = replace(original, workitem_type_id="1120001234000000002")
        client.terminal_states = lambda _workspace, _kind, workitem_type_id: (
            {original.status: "done"} if workitem_type_id == changed.workitem_type_id else {"status_3": "done"}
        )
        observations = iter((original, changed))

        def get_item(_workspace, _kind, ticket):
            return replace(next(observations, changed), status=client.status[ticket])

        def set_status(_workspace, _kind, ticket, *, status):
            client.status[ticket] = status

        with (
            patch("robert_agent.adapters.tapd.client.client_for", return_value=client),
            patch.object(client, "get_item", side_effect=get_item),
            patch.object(client, "update_ticket_status", side_effect=set_status, create=True) as update,
        ):
            self.assertTrue(driver.run()["ok"])

        update.assert_not_called()
        self.assertEqual(self.publication(driver)["complete"]["post_review"]["tapd"]["reason"], "source_changed")

    def test_revoked_opt_in_is_skipped_before_status_writes(self):
        driver, remote = self.setup_publication(post_review={"ready_for_review": True})
        launch = driver.launcher

        def revoke(**kwargs):
            result = launch(**kwargs)
            if Path(kwargs["prompt_path"]).name == "reviewer-prompt.md":
                config = yaml.safe_load(self.config_path.read_text())
                del config["repos"][0]["routes"]["new-pr"]["pre_pr_review"]["post_review"]
                self.config_path.write_text(yaml.safe_dump(config))
            return result

        driver.launcher = revoke
        self.assertTrue(driver.run()["ok"])
        self.assertTrue(remote.pr["draft"])
