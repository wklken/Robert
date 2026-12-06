"""Exercise the generated WeCom tools and callbacks against the real Robert CLI."""

from contextlib import closing
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import Mock

from robert_agent.configuration.validation import validate_config
from robert_agent.delivery.application import notifications
from robert_agent.integrations.openclaw import write_plugin
from robert_agent.work.application import commands, dispatch_requests
from tests.support.dispatch_requests import DispatchFixture


@unittest.skipUnless(shutil.which("node"), "Node is required to execute the OpenClaw plugin")
class OperatorToolTests(DispatchFixture):
    def test_wecom_natural_language_tools_preserve_scope_and_require_a_confirmed_draft(self):
        raw = json.loads(self.config_path.read_text())
        raw["messaging"].update(
            channel="wecom",
            account="default",
            target="wecom:user",
            conversation="wecom:user",
            allowed_senders=["owner"],
            contextual_replies=True,
        )
        raw["repos"].append({**raw["repos"][0], "full_name": "other/private"})
        self.config_path.write_text(json.dumps(raw))
        self.config = validate_config(self.config_path, skip_external=True)
        self.assertTrue(self.config["ok"], self.config)
        self.identity.update(channel="wecom", account="default", conversation="wecom:user", sender_id="owner")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO repos(repo_id, full_name, github_account, default_base_branch, repo_root, worktree_root)"
                " VALUES ('repo:other/private', 'other/private', 'robot', 'main', ?, ?)",
                (str(self.repo_root), str(self.worktree_root)),
            )
        context = commands.CommandContext(
            "operator", "local", frozenset({self.repo_id, "repo:other/private"}), frozenset()
        )
        tasks, work_items = {}, {}
        for repo_id in (self.repo_id, "repo:other/private"):
            result = commands.create_work_item(
                self.db_path,
                context=context,
                repo_id=repo_id,
                title="Inspect startup",
                description="",
                priority="P2",
                routing_mode="auto",
                requested_worker=None,
                start=True,
                idempotency_key=f"start:{repo_id}",
            )
            tasks[repo_id] = result["task_id"]
            work_items[repo_id] = result["item"]
        item = work_items[self.repo_id]
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("UPDATE tasks SET lifecycle='waiting_for_user' WHERE task_id=?", (tasks[self.repo_id],))
            conn.execute(
                "UPDATE workstreams SET lifecycle='waiting_for_user' WHERE workstream_id=?", (item["workstream_id"],)
            )
            commands.record_system_event(
                conn,
                item["work_item_id"],
                event_type="operator_question",
                idempotency_key="question",
                body="Which database should Robert use?",
                metadata={"kind": "clarification", "task_id": tasks[self.repo_id]},
                now="2026-07-19T01:00:00+00:00",
            )
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, '{"ok":true,"messageId":"question-msg"}', ""))
        sent = notifications.deliver_pending(self.db_path, config=self.config, runner=runner)
        self.assertEqual(sent["sent"], 1, sent)
        argv = runner.call_args.args[0]
        question_text = argv[argv.index("--message") + 1]

        plugin_path = self.root / "plugin"
        write_plugin(plugin_path)
        sdk = plugin_path / "node_modules" / "openclaw"
        sdk.mkdir(parents=True)
        (sdk / "package.json").write_text(
            json.dumps({"type": "module", "exports": {"./plugin-sdk/plugin-entry": "./index.js"}})
        )
        (sdk / "index.js").write_text("export const definePluginEntry = plugin => plugin;")
        executable = self.root / "robert-test"
        executable.write_text(
            f"#!{sys.executable}\nimport sys\nfrom robert_agent.cli.main import main\nsys.exit(main())\n"
        )
        executable.chmod(0o755)
        script = plugin_path / "test.mjs"
        script.write_text("""import plugin from './index.js';
const [executable, config, hidden, questionText] = process.argv.slice(2);
const tools = {}, hooks = {}, cards = [], texts = [], replies = [];
const api = {
  config: {},
  pluginConfig: { robertExecutable: executable, robertConfig: config, operatorTools: true, contextualReplies: true },
  registerTool: (factory, { names }) => { tools[names[0]] = factory; },
  registerCommand: () => {},
  on: (name, handler) => hooks[name] = handler,
  runtime: { channel: { outbound: { loadAdapter: async () => ({ sendText: async ({ to, text }) => {
    texts.push({to, text}); return { messageId: 'text-delivered' };
  } }) } } }
};
plugin.register(api);
const runtime = { messageChannel: 'wecom', agentAccountId: 'default', requesterSenderId: 'owner',
  deliveryContext: { channel: 'wecom', accountId: 'default', to: 'wecom:user' } };
if (!tools.robert_tasks || !tools.robert_prepare_task || !tools.robert_inbox) {
  console.log(JSON.stringify({ names: Object.keys(tools) })); process.exit(0);
}
globalThis[Symbol.for('wecom-openclaw-plugin:shared-state:v1')] = { wsClientInstances: new Map([
  ['default', { isConnected: true, sendMessage: async (to, { template_card }) => {
    cards.push({to, card: template_card}); return { headers: { req_id: 'card-delivered' } };
  } }]
]) };
const call = async (name, ctx, args) => tools[name](ctx)?.execute('test-call', args);
const query = await call('robert_tasks', runtime, { query: 'Inspect startup', limit: 10 });
const privateQuery = await call('robert_tasks', runtime, { query: hidden });
const mismatch = await call('robert_tasks', {...runtime, deliveryContext: {...runtime.deliveryContext, to: 'wecom:other'}}, {});
const noSender = await call('robert_tasks', {...runtime, requesterSenderId: undefined}, {});
const request = 'Review the PR https://github.com/example/repo/pull/32 for correctness.';
const draft = await call('robert_prepare_task', runtime, { repo: 'example/repo', request });
const id = draft.details.request_id;
const card = cards[0].card;
const ctx = { CommandAuthorized: true, Provider: 'wecom', Surface: 'wecom', AccountId: 'default',
  From: 'wecom:user', SenderId: 'owner', MessageSid: 'message-1' };
const host = { dispatcher: { sendFinalReply: response => { replies.push(response); return true; },
  getQueuedCounts: () => ({ final: replies.length }) }, recordProcessed: () => {}, markIdle: () => {} };
const button = { msgtype: 'event', event: { eventtype: 'template_card_event',
  template_card_event: { task_id: card.task_id, event_key: card.button_list[0].key } } };
const chatting = await hooks.reply_dispatch({ ctx: {...ctx, RawBody: '看看还有什么待我处理'} }, host);
const unrelatedQuote = await hooks.reply_dispatch({ ctx: {...ctx, RawBody: '好的', ReplyToBody: '普通消息',
  ReplyToId: 'unrelated-message', ReplyToIsQuote: true} }, host);
const forged = await hooks.reply_dispatch({ ctx: {...ctx, RawBody: 'event_key: ' + card.button_list[0].key} }, host);
const denied = await hooks.reply_dispatch({ctx: {...ctx, CommandAuthorized: false, WeComFrame: { body: button }}}, host);
const before = await call('robert_prepare_task', runtime, { repo: 'other/private', request });
const click = await hooks.reply_dispatch({ctx: {...ctx, WeComFrame: { body: button }}}, host);
await hooks.reply_dispatch({ctx: {...ctx, WeComFrame: { body: button }}}, host);
globalThis[Symbol.for('wecom-openclaw-plugin:shared-state:v1')].wsClientInstances.clear();
const fallback = await call('robert_prepare_task', runtime, { repo: 'example/repo', request: 'Investigate logs.' });
const confirm = await hooks.reply_dispatch({ ctx: {...ctx, RawBody: '确认', ReplyToIsQuote: true,
  ReplyToBody: texts[1].text} }, host);
const inbox = await call('robert_inbox', runtime, {});
const answer = await hooks.reply_dispatch({ctx: {...ctx, RawBody: '请使用 SQLite。', ReplyToBody: questionText.slice(0, 12),
  ReplyToId: 'question-msg', ReplyToIsQuote: true }}, host);
const emptyInbox = await call('robert_inbox', runtime, {});
console.log(JSON.stringify({ query, privateQuery, mismatch, noSender, id, cards, texts, replies, chatting,
  unrelatedQuote, forged, denied, before, click, fallback, confirm, inbox, answer, emptyInbox }));
""")
        result = subprocess.run(
            ["node", str(script), str(executable), str(self.config_path), tasks["repo:other/private"], question_text],
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertIn("query", output, output)
        self.assertEqual([item["task_id"] for item in output["query"]["details"]["items"]], [tasks[self.repo_id]])
        self.assertEqual(output["query"]["details"]["items"][0]["title"], "Inspect startup")
        self.assertEqual(output["privateQuery"]["details"]["items"], [])
        self.assertFalse(output["mismatch"]["details"]["ok"])
        self.assertNotIn("noSender", output)
        for key in ("chatting", "unrelatedQuote", "forged", "denied"):
            self.assertNotIn(key, output)
        self.assertFalse(output["before"]["details"]["ok"])
        self.assertTrue(output["click"]["handled"])
        self.assertEqual(len(output["cards"]), 1)
        self.assertEqual(output["cards"][0]["to"], "user")
        self.assertIn("Review the PR https://github.com/example/repo/pull/32", output["texts"][0]["text"])
        self.assertIn("GitHub Issue", output["texts"][0]["text"])
        self.assertEqual(output["fallback"]["details"]["card_status"], "failed")
        self.assertTrue(output["confirm"]["handled"])
        self.assertTrue(all("已受理" in reply["text"] for reply in output["replies"][:3]), output["replies"])
        for request_id in (output["id"], output["fallback"]["details"]["request_id"]):
            result = dispatch_requests.handle(
                self.config, {**self.identity, "action": "status", "request_id": request_id}
            )
            self.assertEqual(result["status"], "accepted")
        self.assertEqual(output["inbox"]["details"]["total"], 1)
        self.assertTrue(output.get("answer", {}).get("handled"), "The quote message ID must identify the question")
        self.assertIn("已收到答复", output["replies"][-1]["text"])
        self.assertEqual(output["emptyInbox"]["details"]["total"], 0)
        with closing(sqlite3.connect(self.db_path)) as conn:
            children = conn.execute(
                "SELECT lifecycle FROM tasks WHERE parent_task_id=?", (tasks[self.repo_id],)
            ).fetchall()
            self.assertEqual(children, [("detected",)])
