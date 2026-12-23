"""API endpoints for Wichy server mode"""

from __future__ import annotations

import json
import logging
import functools
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Optional

from flask import Blueprint, Response, jsonify, request

from wichy.console import user_console

if TYPE_CHECKING:
    from wichy.wichy_server.chat_session import ChatSession

from wichy.helpers.interaction_provider import get_interaction_provider
from wichy.helpers.verification_provider import get_verification_provider
from wichy.tools import get_tool_definitions, kill_registry
from wichy.tools.base import BaseTool
from wichy.tools.execution import (
    ExecutionScope,
    is_direct_exposed,
    scope_context,
)
from wichy.tools.task.base import (
    get_task_agent,
    get_task_agent_history_entry,
    list_task_agents,
    list_task_agent_history_entries,
)
from wichy.context.handler import read_jsonl_entries
from wichy.event_log import get_agent_event_store, get_event_store
from wichy.event_log.store import EventStore
from wichy.wichy_server.input_queue import TrackedInputQueue
from wichy.wichy_server.interaction_provider import ServerInteractionProvider
from wichy.wichy_server.tool_results_store import get_tool_results_store
from wichy.wichy_server.verification_provider import ServerVerificationProvider

logger = logging.getLogger(__name__)

# Host-private fields that must never arrive through untrusted HTTP tool
# arguments. Checked after tool authorization so an unknown/unauthorized name
# cannot be distinguished from a reserved-argument attempt.
_RESERVED_TOOL_ARGUMENTS = (
    "_verification_granted",
    "_model_str",
    "_agent_id",
    "_tool_call_id",
    "_registry_record",
    "_hook_request_stop",
    "_can_query_results",
)

_input_queue: Optional[TrackedInputQueue] = None


def set_input_queue(q: TrackedInputQueue | None) -> None:
    """Set the currently active context handler for the web editor to manipulate."""
    global _input_queue
    if q is not None and not isinstance(q, TrackedInputQueue):
        raise TypeError("input queue must be a TrackedInputQueue or None")
    _input_queue = q


def get_input_queue() -> TrackedInputQueue | None:
    return _input_queue


_active_session: Optional["ChatSession"] = None


def set_active_session(session: Optional["ChatSession"]):
    """Set the currently active ChatSession so API routes can reach it."""
    global _active_session
    _active_session = session


def get_active_session() -> Optional["ChatSession"]:
    return _active_session


def _get_active_root_agent():
    """Return the active session's root agent, or None."""
    session = get_active_session()
    if session is None or session.root_agent is None:
        return None
    return session.root_agent


def require_active_root_agent(func):
    """Decorator: return 503 if no active session with a root agent."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        if _get_active_root_agent() is None:
            return jsonify({"error": "no active root agent"}), 503
        return func(*args, **kwargs)

    return wrapper


def _require_input_queue() -> TrackedInputQueue | tuple[Response, int]:
    """Return the active tracked input queue or a readiness error response."""
    session = get_active_session()
    if session is None:
        return jsonify({"error": "no active session"}), 503
    thread = getattr(session, "_thread", None)
    if thread is None or not thread.is_alive():
        return jsonify({"error": "session run thread is not alive"}), 503
    q = get_input_queue()
    if q is None:
        return (
            jsonify({"error": "Server input not available: no active input queue"}),
            503,
        )
    return q


def register_routes(bp: Blueprint):
    """Register all API routes on the given blueprint."""

    @bp.route("/messages", methods=["GET"])
    def get_responses():
        msgs = user_console.get_messages()
        return jsonify(msgs)

    @bp.route("/messages", methods=["POST"])
    def post_new_message() -> Response | tuple[Response, int]:
        q = _require_input_queue()
        if not isinstance(q, TrackedInputQueue):
            return q
        data = request.get_json(silent=True) or {}
        message_id = q.put(data.get("line", ""))
        return jsonify({"status": "ok", "id": message_id})

    @bp.route("/messages/pending", methods=["GET"])
    def get_pending_messages() -> Response | tuple[Response, int]:
        q = _require_input_queue()
        if not isinstance(q, TrackedInputQueue):
            return q
        return jsonify(
            {
                "messages": [
                    {"id": message.id, "line": message.line, "position": position}
                    for position, message in enumerate(q.snapshot())
                ]
            }
        )

    @bp.route("/messages/pending/<message_id>", methods=["PUT"])
    def put_pending_message(message_id: str) -> Response | tuple[Response, int]:
        q = _require_input_queue()
        if not isinstance(q, TrackedInputQueue):
            return q
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "request body must be a JSON object"}), 400
        if "line" not in data:
            return jsonify({"error": "line is required"}), 400
        line = data["line"]
        if not isinstance(line, str):
            return jsonify({"error": "line must be a string"}), 400
        if not line.strip():
            return (
                jsonify({"error": "line must contain non-whitespace characters"}),
                400,
            )
        position = q.edit(message_id, line)
        if position is None:
            return jsonify({"error": "message not found or no longer pending"}), 404
        return jsonify(
            {
                "status": "ok",
                "message": {"id": message_id, "line": line, "position": position},
            }
        )

    @bp.route("/messages/pending/<message_id>", methods=["DELETE"])
    def delete_pending_message(message_id: str) -> Response | tuple[Response, int]:
        q = _require_input_queue()
        if not isinstance(q, TrackedInputQueue):
            return q
        if not q.delete(message_id):
            return jsonify({"error": "message not found or no longer pending"}), 404
        return jsonify({"status": "ok"})

    @bp.route("/messages/history", methods=["GET"])
    def get_message_history():
        raw_since = request.args.get("since_id", "")
        raw_limit = request.args.get("limit", "")
        try:
            since_id = int(raw_since) if raw_since else 0
            limit = int(raw_limit) if raw_limit else 100
        except ValueError:
            return jsonify({"error": "invalid since_id or limit"}), 400
        limit = min(limit, 1000)
        msgs, last_id, has_more, overflowed = user_console.read_since(since_id, limit)
        return jsonify(
            {
                "messages": msgs,
                "last_id": last_id,
                "has_more": has_more,
                "overflowed": overflowed,
            }
        )

    @bp.route("/steer", methods=["POST"])
    def steer():
        session = get_active_session()
        if session is None:
            return jsonify({"error": "no active session"}), 503
        data = request.get_json(silent=True) or {}
        role = data.get("role", "user")
        content = data.get("content", "")
        session.root_agent.steer(role=role, content=content)
        return jsonify({"status": "ok"})

    @bp.route("/verifications", methods=["GET"])
    def get_pending():
        vp = get_verification_provider()
        if not isinstance(vp, ServerVerificationProvider):
            return jsonify({"error": "not configured"}), 503
        return jsonify(
            [
                {"id": p.id, "label": p.label, "message": p.message, "args": p.args}
                for p in vp.list_pending()
            ]
        )

    @bp.route("/verifications/<vid>", methods=["POST"])
    def post_single(vid):
        vp = get_verification_provider()
        if not isinstance(vp, ServerVerificationProvider):
            return jsonify({"error": "not configured"}), 503

        data = request.get_json(silent=True) or {}
        approved = bool(data.get("approved", False))
        reason = str(data.get("reason", ""))

        if not vp.respond(vid, approved, reason):
            return jsonify({"error": "not found or already resolved"}), 404

        return jsonify({"status": "ok"})

    @bp.route("/questions", methods=["GET"])
    def get_pending_questions():
        provider = get_interaction_provider()
        if not isinstance(provider, ServerInteractionProvider):
            return jsonify({"error": "not configured"}), 503

        pending = provider.list_pending()
        return jsonify(
            [
                {
                    "id": p.id,
                    "timestamp": p.timestamp,
                    "metadata": p.metadata,
                    "questions": [q.model_dump(mode="json") for q in p.questions],
                }
                for p in pending
            ]
        )

    @bp.route("/questions/<qid>", methods=["POST"])
    def post_question_answers(qid):
        provider = get_interaction_provider()
        if not isinstance(provider, ServerInteractionProvider):
            return jsonify({"error": "not configured"}), 503

        data = request.get_json(silent=True) or {}
        answers = data.get("answers")
        if not isinstance(answers, dict):
            return jsonify({"error": "answers dict required"}), 400

        if not provider.respond(qid, answers):
            return jsonify({"error": "not found or already answered"}), 404

        return jsonify({"status": "ok"})

    @bp.route("/root/context", methods=["GET"])
    @require_active_root_agent
    def get_root_context():
        session = get_active_session()
        ctx = session.root_agent.context
        return jsonify(
            {
                "filename": ctx.path.name,
                "entries": ctx.get_entries(),
            }
        )

    @bp.route("/events", methods=["GET"])
    @require_active_root_agent
    def get_events():
        session = get_active_session()
        session_id = session.root_agent.context.session_id
        store = get_event_store(session_id)
        since_id = int(request.args.get("since_id", 0))
        limit = min(int(request.args.get("limit", 100)), 1000)
        events, last_id, has_more = _read_store_events(store, since_id, limit)
        return jsonify(
            {
                "session_id": session_id,
                "events": events,
                "last_id": last_id,
                "has_more": has_more,
            }
        )

    @bp.route("/events/clear", methods=["POST"])
    @require_active_root_agent
    def clear_events():
        session = get_active_session()
        session_id = session.root_agent.context.session_id
        store = get_event_store(session_id)
        backup = store._rotate()
        return jsonify({"status": "ok", "backup": backup.name if backup else None})

    @bp.route("/root/stop", methods=["POST"])
    def stop_root_turn():
        root_agent = _get_active_root_agent()
        if root_agent is None:
            return jsonify({"error": "no active root agent"}), 503
        root_agent.request_stop()
        return jsonify({"status": "ok"})

    @bp.route("/root/status", methods=["GET"])
    @require_active_root_agent
    def get_root_status():
        session = get_active_session()
        ra = session.root_agent
        return jsonify(
            {
                "model": ra.model_str,
                "name": ra.name,
                "display_name": ra.display_name,
                "message_count": len(ra.context),
                "current_prompt_tokens": ra.current_prompt_tokens,
                "auto_compact_threshold": ra.auto_compact_threshold,
            }
        )

    @bp.route("/slashcommands", methods=["GET"])
    def get_slash_commands():
        session = get_active_session()
        if session is None or session.cmd_checker is None:
            return jsonify({"error": "no active session"}), 503

        commands = session.cmd_checker.list_commands()
        return jsonify({"commands": commands})

    @bp.route("/sub-agents", methods=["GET"])
    def get_sub_agents():
        agents = [agent.status() for agent in list_task_agents()]
        include_history = request.args.get("include_history", "false").lower() in (
            "1",
            "true",
            "yes",
        )
        if include_history:
            agents.extend(
                entry.status_dict() for entry in list_task_agent_history_entries()
            )
        return jsonify({"agents": agents})

    @bp.route("/sub-agents/<agent_id>", methods=["GET"])
    def get_sub_agent_status(agent_id: str):
        agent = get_task_agent(agent_id)
        if agent is None:
            return jsonify({"error": "agent not found"}), 404
        return jsonify(agent.status())

    @bp.route("/sub-agents/<agent_id>/events", methods=["GET"])
    @require_active_root_agent
    def get_sub_agent_events(agent_id: str):
        session = get_active_session()
        agent = get_task_agent(agent_id)
        if agent is not None:
            session_id = agent.context.session_id
        else:
            # Fall back to the current root session; custom frontends may poll
            # agents that are no longer in the in-memory registries. The
            # decorator above guarantees the session and its root agent.
            assert session is not None and session.root_agent is not None
            session_id = session.root_agent.context.session_id

        store = get_agent_event_store(session_id, agent_id)
        since_id = int(request.args.get("since_id", 0))
        limit = min(int(request.args.get("limit", 100)), 1000)
        events, last_id, has_more = _read_store_events(store, since_id, limit)
        return jsonify(
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "events": events,
                "last_id": last_id,
                "has_more": has_more,
            }
        )

    @bp.route("/sub-agents/<agent_id>/events/clear", methods=["POST"])
    @require_active_root_agent
    def clear_sub_agent_events(agent_id: str):
        session = get_active_session()
        assert session is not None and session.root_agent is not None
        store = get_agent_event_store(session.root_agent.context.session_id, agent_id)
        backup = store._rotate()
        return jsonify({"status": "ok", "backup": backup.name if backup else None})

    @bp.route("/sub-agents/<agent_id>/steer", methods=["POST"])
    def steer_sub_agent(agent_id: str):
        agent = get_task_agent(agent_id)
        if agent is None:
            return jsonify({"error": "agent not found"}), 404

        data = request.get_json(silent=True) or {}
        role = data.get("role", "user")
        content = data.get("content", "")
        if role != "user":
            return (
                jsonify({"error": "only the 'user' role is allowed for steering"}),
                400,
            )
        if not isinstance(content, str) or content.strip() == "":
            return jsonify({"error": "content cannot be empty"}), 400

        agent.steer(role=role, content=content)
        return jsonify({"status": "ok"})

    @bp.route("/sub-agents/<agent_id>/stop", methods=["POST"])
    def stop_sub_agent(agent_id: str):
        agent = get_task_agent(agent_id)
        if agent is None:
            return jsonify({"error": "agent not found"}), 404

        agent.request_stop()
        return jsonify({"status": "ok"})

    @bp.route("/sub-agents/<agent_id>/context", methods=["GET"])
    def get_sub_agent_context(agent_id: str):
        agent = get_task_agent(agent_id)
        if agent is not None:
            ctx = agent.context
            return jsonify(
                {
                    "filename": ctx.path.name,
                    "entries": ctx.get_entries(),
                }
            )

        # Fallback to historical agent metadata and read context from disk.
        entry = get_task_agent_history_entry(agent_id)
        if entry is None:
            return jsonify({"error": "agent not found"}), 404

        if not entry.context_file.exists():
            return (
                jsonify(
                    {
                        "error": "agent context file not found",
                        "filename": entry.context_file.name,
                    }
                ),
                500,
            )

        return jsonify(
            {
                "filename": entry.context_file.name,
                "entries": read_jsonl_entries(entry.context_file),
            }
        )

    # -----------------------------------------------------------------------
    # Tool-call kill registry (process-global; NOT session-gated)
    # -----------------------------------------------------------------------
    # These routes read the registry directly, so they work in both server and
    # REPL-companion mode (where no ChatSession is registered). Hence no
    # require_active_root_agent guard.

    @bp.route("/tool-calls", methods=["GET"])
    def get_tool_calls():
        return jsonify(
            {
                "tool_calls": kill_registry.list_in_flight(),
                "killed": kill_registry.list_killed_ids(),
            }
        )

    @bp.route("/tool-calls/<tool_call_id>/kill", methods=["POST"])
    def kill_tool_call(tool_call_id: str):
        if not kill_registry.call_exists(tool_call_id):
            return jsonify({"error": "unknown tool call id"}), 404

        data = request.get_json(silent=True) or {}
        reason = data.get("reason")
        if reason is not None and not isinstance(reason, str):
            return jsonify({"error": "reason must be a string"}), 400
        # A blank reason carries no information; normalize to None so
        # the registry record, the API response, and the LLM-facing
        # kill notice (which omits empty reasons) all agree.
        if isinstance(reason, str) and reason.strip() == "":
            reason = None

        killed = kill_registry.request_kill(tool_call_id, reason)
        if killed:
            return jsonify({"status": "ok", "killed": True, "reason": reason})

        # The call finished between the call_exists check and now (or was
        # killed earlier and already unregistered): race-tolerant no-op,
        # not an error -- the user's intent is already satisfied.
        return jsonify(
            {"status": "ok", "killed": False, "note": "call already finished"}
        )

    # -----------------------------------------------------------------------
    # Tools API
    # -----------------------------------------------------------------------

    def _root_scope(root_agent: Any) -> ExecutionScope:
        scope: ExecutionScope = root_agent._execution_scope(root_agent.tools)
        return replace(scope, server_execution=True)

    def _find_tool_by_name(tools: list[BaseTool], name: str) -> BaseTool | None:
        for tool in tools:
            if tool.name == name:
                return tool
        return None

    @bp.route("/tools", methods=["GET"])
    @require_active_root_agent
    def get_tools():
        root_agent = _get_active_root_agent()
        scope = _root_scope(root_agent)
        schemas = {
            definition["function"]["name"]: definition
            for definition in get_tool_definitions(root_agent.tools, scope)
        }
        tools = []
        for tool in root_agent.tools:
            schema = schemas.get(tool.name)
            if schema is None:
                continue
            tools.append(
                {
                    "name": tool.name,
                    "description": tool.description,
                    "description_long": schema["function"]["description"],
                    "schema": schema,
                }
            )
        return jsonify({"tools": tools})

    @bp.route("/tools/execute", methods=["POST"])
    @require_active_root_agent
    def execute_tool():
        root_agent = _get_active_root_agent()
        data = request.get_json(silent=True) or {}
        name = data.get("name")
        arguments = data.get("arguments", {})
        raw_verified = data.get("verified", False)

        if not isinstance(name, str) or name == "":
            return jsonify({"error": "tool name is required"}), 400
        if not isinstance(arguments, dict):
            return jsonify({"error": "arguments must be an object"}), 400

        scope = _root_scope(root_agent)
        tool = _find_tool_by_name(root_agent.tools, name)
        if tool is None or not is_direct_exposed(tool, scope):
            # An ONLY tool is script-only. It is rejected with the same shape as
            # an unknown name, before verification, so its existence is not
            # disclosed to a direct API caller.
            return jsonify({"error": "tool not found"}), 404

        # Reserved-input rejection happens after authorization so it cannot
        # change unknown/unauthorized-name non-disclosure.
        for reserved in _RESERVED_TOOL_ARGUMENTS:
            if reserved in arguments:
                return (
                    jsonify(
                        {"error": f"reserved argument {reserved!r} is not allowed"}
                    ),
                    400,
                )

        # Only the JSON boolean true authorizes the approved direct call.
        # Missing defaults to False; every present non-bool is a 400.
        if type(raw_verified) is not bool:
            return jsonify({"error": "verified must be a boolean"}), 400
        verified = raw_verified

        # The "verified" flag is a cooperative signal, not authentication: a
        # hostile caller can set it. Sufficient for a trusted frontend that
        # takes responsibility for approval.
        if _tool_requires_verification(tool) and not verified:
            return (
                jsonify(
                    {
                        "error": "tool requires verification; set verified=true to proceed"
                    }
                ),
                403,
            )

        try:
            # Install the root's explicit server-execution scope: it carries
            # the construction-time provider snapshot and restricts nested
            # script tables to YES, so ONLY stays unreachable.
            with scope_context(scope):
                if verified:
                    # The grant is bound to this direct call's own kill record
                    # only; nested calls, workers, and child threads are not
                    # granted. No process-global setting is mutated.
                    result = tool.validate_and_execute(
                        **arguments, _verification_granted=True
                    )
                else:
                    result = tool.validate_and_execute(**arguments)
        except Exception:
            logger.exception("Tool execution failed")
            return jsonify({"error": "tool execution failed"}), 500

        store = get_tool_results_store()
        record_id = store.add(
            tool_name=tool.name,
            arguments=arguments,
            result=result,
            verified=verified,
        )

        return jsonify(
            {
                "status": "ok",
                "id": record_id,
                "tool": tool.name,
                "result": result,
            }
        )

    @bp.route("/tools/inject", methods=["POST"])
    @require_active_root_agent
    def inject_tool_result():
        root_agent = _get_active_root_agent()
        data = request.get_json(silent=True) or {}
        record_id = data.get("id")
        if not isinstance(record_id, str) or record_id == "":
            return jsonify({"error": "id is required"}), 400

        store = get_tool_results_store()
        record = store.get(record_id)
        if record is None:
            return jsonify({"error": "result not found"}), 404

        content = (
            "[SYNTHETIC — Manual API tool execution]\n"
            f"Tool: {record.tool_name}\n"
            f"Arguments: {json.dumps(record.arguments)}\n"
            f"Result:\n{record.result}"
        )
        root_agent.steer(role="user", content=content)
        return jsonify({"status": "ok"})

    @bp.route("/tools/results", methods=["GET"])
    @require_active_root_agent
    def list_tool_results():
        store = get_tool_results_store()
        records = store.list_all()
        return jsonify(
            {
                "results": [
                    {
                        "id": r.id,
                        "tool": r.tool_name,
                        "arguments": r.arguments,
                        "result": r.result,
                        "verified": r.verified,
                        "created_at": r.created_at,
                    }
                    for r in records
                ]
            }
        )

    @bp.route("/tools/results/<record_id>", methods=["DELETE"])
    @require_active_root_agent
    def delete_tool_result(record_id: str):
        store = get_tool_results_store()
        deleted = store.delete(record_id)
        if not deleted:
            return jsonify({"error": "result not found"}), 404

        return jsonify({"status": "ok"})

    @bp.route("/tools/results", methods=["DELETE"])
    @require_active_root_agent
    def clear_tool_results():
        if request.args.get("confirm") != "true":
            return jsonify({"error": "confirm=true is required"}), 400

        store = get_tool_results_store()
        count = store.delete_all()
        return jsonify({"status": "ok", "deleted": count})

    # Diagnostics: which hook files loaded and why any failed to load.
    @bp.route("/hooks/status", methods=["GET"])
    def hooks_status():
        from wichy.hooks.loader import hook_loader

        errors = [
            {
                "path": str(path),
                "error_type": type(err).__name__,
                "error_message": str(err),
            }
            for path, err in hook_loader.get_load_errors().items()
        ]
        return jsonify(
            {
                "loaded": hook_loader.is_loaded(),
                "loaded_paths": [str(p) for p in hook_loader.get_loaded_paths()],
                "errors": errors,
            }
        )

    def _tool_requires_verification(tool: BaseTool) -> bool:
        """Return True if the tool is marked as needing API-side verification.

        BaseTool defaults needs_verification_in_api to True. Each tool class
        must explicitly opt out by setting it to False if it is safe to execute
        via the external API without additional confirmation. This keeps the
        default behavior safe for unknown or dynamically loaded tools (e.g.
        MCP servers).
        """
        return bool(getattr(tool, "needs_verification_in_api", True))


def _read_store_events(store: EventStore, since_id: int, limit: int):
    """Read events from a store with pagination.

    Returns:
        Tuple of (events, last_id, has_more).
    """
    events: list[dict] = []
    last_id = 0
    has_more = False
    if not store.path.exists():
        return events, last_id, has_more

    try:
        lines = store.path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return events, last_id, has_more

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        entry_id = entry.get("id", 0)
        if entry_id <= since_id:
            continue
        if len(events) >= limit:
            has_more = True
            break
        events.append(entry)
        last_id = max(last_id, entry_id)

    return events, last_id, has_more
