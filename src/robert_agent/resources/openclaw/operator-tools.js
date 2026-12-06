import { sendWeComDispatchDraft } from "./wecom.js";

const tools = {
  robert_tasks: {
    label: "查询 Robert 任务",
    description: "Use when the user asks about Robert tasks, progress, failures, or work on a PR. Query by task ID, PR reference such as owner/repo!42, or title. For a board summary, query running, waiting_for_user, and failed as needed.",
    parameters: {
      type: "object", additionalProperties: false,
      properties: {
        repo: { type: "string", maxLength: 256, description: "Exact configured owner/repo." },
        query: { type: "string", maxLength: 256 },
        state: { type: "string", enum: ["detected", "authorized", "classified", "queued", "running", "waiting_for_user", "completed", "failed", "canceled", "ignored"] },
        limit: { type: "integer", minimum: 1, maximum: 15 },
        offset: { type: "integer", minimum: 0, maximum: 10000 },
      },
    },
  },
  robert_inbox: {
    label: "查询 Robert 待办",
    description: "Read Robert's pending questions and operator notices. Tell the user to select an option on the original card or quote the question to respond.",
    parameters: { type: "object", properties: {}, additionalProperties: false },
  },
  robert_prepare_task: {
    label: "准备 Robert 派单",
    description: "Prepare a Robert dispatch draft when the user asks to start work. For a PR review, retain the PR URL and use its repository. On human confirmation Robert creates an Issue for the work and delivers the result there. The tool can only create or show a draft and report status. Pass request_id alone to check an existing dispatch or show its pending confirmation again.",
    parameters: {
      type: "object", additionalProperties: false,
      properties: {
        repo: { type: "string", maxLength: 256, description: "Exact configured owner/repo." },
        request: { type: "string", maxLength: 20000, description: "The user's request, including any relevant PR URL." },
        request_id: { type: "string", pattern: "^dispatch-[a-f0-9]{32}$" },
      },
    },
  },
};

function wecomIdentity(ctx) {
  const delivery = ctx.deliveryContext;
  if (ctx.messageChannel !== "wecom" || delivery?.channel !== "wecom"
      || typeof delivery.to !== "string" || !/^wecom:[^:\s]+$/.test(delivery.to)
      || typeof delivery.accountId !== "string" || !delivery.accountId
      || (ctx.agentAccountId && ctx.agentAccountId !== delivery.accountId)
      || typeof ctx.requesterSenderId !== "string" || !ctx.requesterSenderId) return;
  return {
    protocol: "robert.message.v1", provider: "openclaw", channel: "wecom",
    account: delivery.accountId, conversation: delivery.to, sender_id: ctx.requesterSenderId,
    thread: String(delivery.threadId ?? ""),
  };
}

function toolResult(details, text = details.ok ? JSON.stringify(details) : details.safe_error) {
  return { details, content: [{ type: "text", text }] };
}

export function registerOperatorTools(api, runConfigured) {
  if (api.pluginConfig?.operatorTools !== true || typeof api.registerTool !== "function") return;
  const run = (command, identity, args = {}) =>
    runConfigured(["messages", command, "--output", "json"], { ...args, ...identity }, true);
  const handlers = {
    robert_tasks: (identity, { repo, query, state, limit, offset }) =>
      run("tasks", identity, { repo, query, state, limit, offset }).then(result => toolResult(result)),
    robert_inbox: (identity) => run("inbox", identity).then((result) => {
      if (!result.ok) return toolResult(result);
      const messages = result.messages.slice(0, 8);
      return toolResult({ ok: true, messages, total: result.messages.length });
    }),
    async robert_prepare_task(identity, { repo, request, request_id }) {
      const draft = await run("dispatch", identity, request_id
        ? { action: "status", request_id }
        : { action: "new", repo, body: request });
      if (!draft.ok || draft.status !== "draft") return toolResult(draft);
      const { text, ...delivery } = await sendWeComDispatchDraft(api, identity, draft);
      return toolResult(
        { ok: true, status: draft.status, request_id: draft.request_id, ...delivery },
        delivery.text_sent ? "已发送 Robert 派单草稿 " + draft.request_id + "，请用户在企微确认。" : text,
      );
    },
  };
  for (const [name, definition] of Object.entries(tools)) {
    api.registerTool((ctx) => {
      const identity = wecomIdentity(ctx);
      if (!identity) return null;
      return { name, ...definition, execute: (_callId, args) => handlers[name](identity, args ?? {}) };
    }, { names: [name], optional: true });
  }
}
