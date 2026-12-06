"""Authenticated local chat ingress; lifecycle remains owned by work commands."""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re

from robert_agent.persistence import database, errors, records, transactions
from robert_agent.persistence.queries import notifications, work_item_events
from robert_agent.persistence.stores import notifications as notification_store

from robert_agent.delivery import messages
from robert_agent.delivery.lock import task_publication_lock
from robert_agent.foundation.contracts.work import TaskLifecycle
from robert_agent.readmodels import tasks as task_views
from robert_agent.security.redaction import redact_text
from robert_agent.work import messaging
from robert_agent.work.messaging_identity import authenticate
from robert_agent.work.application import commands
from robert_agent.work.errors import WorkItemConflictError, WorkItemValidationError, WorkItemNotFoundError
from robert_agent.work.inputs import CommandContext, MAX_REPLY, validate_text


@contextmanager
def _connection(config, *, write=False):
    mode = "rw" if write else "ro"
    uri = Path(config["db_path"]).expanduser().resolve().as_uri() + "?mode=" + mode
    try:
        with closing(database.connect(uri, uri=True)) as conn:
            yield conn
    except errors.Error as exc:
        raise WorkItemValidationError("Messaging storage is unavailable; inspect Robert locally.") from exc


def inbox(config, request):
    authenticate(config, request)
    with _connection(config) as conn:
        rows = notifications.find_inbox(
            conn, messaging_repo_ids=messages.allowed_repo_ids(conn, config), messaging_settings=config["messaging"]
        )
        entries = [messages.envelope(conn, row[0], config=config) for row in rows]
    return {
        "ok": True,
        "messages": [entry for entry in entries if entry],
        **(
            {
                "dispatch_help": "/robert-inbox new <owner/repo> <request>",
                "dispatch_repos": config["messaging"]["repos"],
            }
            if config["messaging"].get("dispatch_enabled")
            else {}
        ),
    }


def list_tasks(config, request):
    authenticate(config, request)
    repo = validate_text(request.get("repo", ""), "repo", 256)
    query = validate_text(request.get("query", ""), "query", 256)
    state = validate_text(request.get("state", ""), "state", 40)
    if state and state not in {item.value for item in TaskLifecycle}:
        raise WorkItemValidationError("Invalid task state.")
    limit = request.get("limit", 8)
    offset = request.get("offset", 0)
    if type(limit) is not int or not 1 <= limit <= 15 or type(offset) is not int or not 0 <= offset <= 10000:
        raise WorkItemValidationError("Task query requires limit 1..15 and offset 0..10000.")
    with _connection(config) as conn:
        transactions.begin(conn)
        result = task_views.list_tasks_from_connection(
            conn,
            repo=repo,
            repo_ids=messages.allowed_repo_ids(conn, config),
            query=query,
            states=(state,) if state else (),
            latest=not query,
            limit=limit,
            offset=offset,
        )
    fields = (
        "task_id",
        "public_ref",
        "repo",
        "title",
        "lifecycle",
        "route_id",
        "source_url",
        "phase",
        "waiting_reason",
        "attention_reason",
        "updated_at",
    )
    return {
        "ok": True,
        "items": [{key: item[key] for key in fields} for item in result["items"]],
        "has_more": result["has_more"],
        "next_offset": offset + limit if result["has_more"] else None,
    }


def respond(config, request, *, idempotency_key=None):
    identity = authenticate(config, request)
    notification_id = validate_text(request.get("notification_id"), "notification_id", 256, required=True)
    version = request.get("version")
    if type(version) is not int or version < 0:
        raise WorkItemValidationError("version must be a nonnegative integer")
    action = request.get("action")
    custom = action == "custom_reply"
    if custom:
        action = "reply"
    choice = request.get("choice")
    if choice is not None and (custom or action != "reply" or type(choice) is not int):
        raise WorkItemValidationError("Invalid reply option.")
    if action not in {"reply", "approve", "retry", "retry_publish", "cancel", "ack"}:
        raise WorkItemValidationError("Unsupported messaging action.")
    body = validate_text(request.get("body", ""), "body", MAX_REPLY)
    safe = redact_text(body)
    if not safe["ok"]:
        raise WorkItemValidationError("Response contains sensitive text; use local controls.")
    body = safe["text"]
    request_key = (
        "message:"
        + hashlib.sha256(
            json.dumps(
                [notification_id, version, identity, action, body] + ([choice] if choice is not None else []),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
    )
    if idempotency_key is not None:
        request_key = idempotency_key
    with _connection(config) as conn:
        row = records.first(notifications.find_local_response(conn, notification_id))
        if not row:
            raise WorkItemNotFoundError("Message not found.")
        metadata = json.loads(row[1] or "{}")
        repo_id, repository_scoped = messaging.notification_scope(conn, row[0], metadata)
        allowed = messages.allowed_repo_ids(conn, config)
        if repository_scoped and repo_id not in allowed:
            raise WorkItemNotFoundError("Message not found.")
        displayed = messages.envelope(conn, notification_id, config=config, include_closed=True)
        if not displayed or action not in displayed["actions"]:
            raise WorkItemValidationError("This message does not authorize that action.")
        if custom:
            current = messages.envelope(conn, notification_id, config=config)
            if not current or current["version"] != version:
                raise WorkItemConflictError("This question changed. Use /robert-inbox to read the current question.")
            return {
                "ok": True,
                "status": "awaiting_custom_reply",
                "message": (
                    "可以引用这条消息，直接回复你自己的答案。\n"
                    if metadata.get("attention_event_id") and config["messaging"].get("contextual_replies")
                    else "请将下面命令中的 <你的答案> 替换为你自己的答复。\n"
                )
                + f"/robert-respond {notification_id} {version} reply <你的答案>",
            }
    if action == "reply" and not metadata.get("attention_event_id"):
        return _reply_to_supervisor(config, notification_id, version, identity, request_key, body, choice)
    if action != "ack":
        context = CommandContext(
            "operator", identity, allowed, frozenset(worker["name"] for worker in config["workers"])
        )
        result = commands.execute_command(
            config["db_path"],
            metadata["work_item_id"],
            context=context,
            command=action,
            expected_version=version,
            expected_event_id=metadata["attention_event_id"],
            idempotency_key=request_key,
            body=body,
            choice=choice,
        )
        # The command event itself is the atomic receipt; crash/replay reuses it.
        return {
            "ok": True,
            "status": "accepted",
            "notification_id": notification_id,
            "task_id": result.get("task_id"),
            "version": result["item"]["version"],
        }
    # Acknowledgement only records receipt; it never resolves an incident or task.
    with _connection(config, write=True) as conn, conn:
        transactions.begin_immediate(conn)
        row = records.first(notifications.find_metadata_json_by_notification_id(conn, notification_id))
        if not row:
            raise WorkItemNotFoundError("Message not found.")
        metadata = json.loads(row[0] or "{}")
        previous = metadata.get("operator_response")
        if previous and previous["request_key"] != request_key:
            raise WorkItemConflictError("Message already acknowledged.")
        if not previous:
            metadata["operator_response"] = {
                "request_key": request_key,
                "actor_identity": identity,
                "action": action,
                "body": body,
                "created_at": commands.utc_now(),
            }
            notification_store.set_metadata_json_by_notification_id(
                conn, json.dumps(metadata, ensure_ascii=False), notification_id
            )
    return {"ok": True, "status": "acknowledged", "notification_id": notification_id}


def _reply_to_supervisor(config, notification_id, version, identity, request_key, body, choice):
    from robert_agent.supervision import decisions

    with _connection(config, write=True) as conn, conn:
        transactions.begin_immediate(conn)
        displayed = messages.envelope(conn, notification_id, config=config, include_closed=True)
        if (
            not displayed
            or displayed["type"] != "supervision_question"
            or "reply" not in displayed["actions"]
            or displayed["version"] != version
        ):
            raise WorkItemConflictError("This supervisor question changed. Use /robert-inbox.")
        row = records.first(notifications.find_local_response(conn, notification_id))
        metadata = json.loads(row[1] or "{}")
        previous = metadata.get("operator_response")
        if previous and previous["request_key"] == request_key:
            return previous["result"]
        if choice is not None:
            options = displayed.get("choices", [])
            if body.strip() or not 1 <= choice <= len(options):
                raise WorkItemValidationError("The selected option is unavailable.")
            body = options[choice - 1]["label"]
        body = validate_text(body, "body", MAX_REPLY, required=True)
        now = commands.utc_now()
        root_id = metadata["workstream_id"]
        if decisions.snapshot(conn, root_id, config, now) is None:
            raise WorkItemConflictError("This supervisor question is no longer available.")
        try:
            decisions.reply(conn, config, root_id, notification_id, body, now)
        except ValueError as exc:
            raise WorkItemConflictError(str(exc)) from exc
        result = {"ok": True, "status": "accepted", "notification_id": notification_id, "task_id": None}
        metadata["operator_response"] = {
            "request_key": request_key,
            "actor_identity": identity,
            "action": "reply",
            "body": body,
            "created_at": now,
            "result": result,
        }
        notification_store.set_metadata_json_by_notification_id(
            conn, json.dumps(metadata, ensure_ascii=False), notification_id
        )
    return result


def _chat_reply_body(request):
    body = validate_text(request.get("body"), "body", MAX_REPLY, required=True)
    safe = redact_text(body)
    if not safe["ok"]:
        raise WorkItemValidationError("Response contains sensitive text; use local controls.")
    return safe["text"]


def reply(config, request):
    """Resolve dedicated-chat text, then reuse the versioned reply command."""
    if not config["messaging"].get("contextual_replies"):
        return {"ok": True, "status": "ignored"}
    try:
        identity = authenticate(config, request)
    except WorkItemValidationError:
        # The global OpenClaw dispatch hook must leave unrelated chats alone.
        return {"ok": True, "status": "ignored"}
    message_id = validate_text(request.get("message_id"), "message_id", 256, required=True)
    quote_body = validate_text(request.get("quote_body", ""), "quote_body", 20000)
    quote_message_id = validate_text(request.get("quote_message_id", ""), "quote_message_id", 256)
    id_only = bool(quote_message_id and not quote_body and request.get("ignore_unmatched_quote") is True)
    body = None if id_only else _chat_reply_body(request)
    quoted = request.get("quoted", False)
    if type(quoted) is not bool:
        raise WorkItemValidationError("quoted must be a boolean")
    key = (
        "chat-reply:"
        + hashlib.sha256(
            json.dumps([identity, request["conversation"], request["thread"], message_id]).encode()
        ).hexdigest()
    )
    with task_publication_lock(config["db_path"], key) as acquired:
        if not acquired:
            raise WorkItemConflictError("This reply is being processed. Resend it after completion.")
        with _connection(config) as conn:
            allowed = messages.allowed_repo_ids(conn, config)
            receipt = records.first(work_item_events.find_chat_reply_receipt(conn, key, identity, allowed))
            if receipt:
                if receipt[0] != (body if body is not None else _chat_reply_body(request)):
                    raise WorkItemConflictError("This incoming message already contains a different reply.")
                result = json.loads(receipt[1])["command_result"]
                return {
                    "ok": True,
                    "status": "accepted",
                    "notification_id": receipt[2],
                    "task_id": result.get("task_id"),
                    "version": result["item"]["version"],
                }
            commands_in_quote = re.findall(r"/robert-respond\s+(\S+)\s+(\d+)\s+reply\b", quote_body)
            delivery_ids = re.findall(r"(?:^|\n)Delivery:\s*(\S+)", quote_body)
            ids = {identifier for identifier, _ in commands_in_quote}
            ids.update(value.rsplit(":", 1)[0] for value in delivery_ids)
            if len(ids) > 1:
                raise WorkItemValidationError("The quote contains multiple Robert questions. Quote one message.")
            if (quoted or quote_body or quote_message_id) and not ids and not quote_message_id:
                raise WorkItemValidationError("The quoted question cannot be identified. Use /robert-inbox.")
            selected = notifications.find_chat_question(
                conn,
                messaging_repo_ids=allowed,
                messaging_settings=config["messaging"],
                notification_id=next(iter(ids), None),
                message_id=(quote_message_id or None) if not ids else None,
            )
            if not selected:
                if id_only:
                    return {"ok": True, "status": "ignored"}
                if quoted or quote_body or quote_message_id:
                    raise WorkItemValidationError("The quoted question is unavailable. Use /robert-inbox.")
                return {"ok": True, "status": "no_question"}
            if len(selected) != 1:
                raise WorkItemValidationError("The quote matches multiple questions. Use /robert-inbox.")
            notification_id, raw, status = selected[0]
            delivery = json.loads(raw)["delivery"]
            if ids and quote_message_id and delivery.get("message_id") and quote_message_id != delivery["message_id"]:
                raise WorkItemValidationError("The quote identifiers do not match. Use /robert-inbox.")
            if any(value != delivery["delivery_id"] for value in delivery_ids):
                raise WorkItemConflictError("The quoted delivery changed. Use /robert-inbox.")
            version = delivery.get("version")
            if type(version) is not int or any(int(value) != version for _, value in commands_in_quote):
                raise WorkItemConflictError("The quoted question version changed. Use /robert-inbox.")
            envelope = messages.envelope(conn, notification_id, config=config)
            if status == "resolved" or not envelope:
                raise WorkItemConflictError("The quoted question was already handled. Use /robert-inbox.")
            if "reply" not in envelope["actions"]:
                raise WorkItemValidationError("This question does not accept a text reply. Use /robert-inbox.")
        return respond(
            config,
            {
                **request,
                "notification_id": notification_id,
                "version": version,
                "action": "reply",
                "body": body if body is not None else _chat_reply_body(request),
            },
            idempotency_key=key,
        )
