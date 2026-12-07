"""Record-only research hooks for the chat, workflow, bot and OpenCode paths.

The routers call these builders at the points where something worth recording
already happens (a tool runs, a plan finishes, the bot answers). They are not
features: nothing here changes what a request does or returns, and every
function obeys three rules, because they all sit on request paths or inside
long-lived background tasks:

* **Never raise.** Each public function catches everything. A broken research
  module, a malformed payload or an ``emit`` that throws is logged at debug
  level (types only, never values) and the caller carries on.
* **Never block.** No awaits, no I/O beyond what ``events.emit`` itself does
  (a ``put_nowait``). Regex redaction runs on the writer thread (lead's R4),
  so the strings handed over here are only capped, never scanned.
* **Cost nothing when off.** Every builder starts with
  ``events.source_active(src)``; with research mode off, no consent or the
  source disabled, it returns before building anything.

``services.research.events`` / ``config`` / ``redact`` are imported lazily and
guarded: if they are missing or fail to import, every hook is inactive.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import OrderedDict
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, ContextManager, Iterable, Mapping

import structlog

log = structlog.get_logger()

UDA = "UserDirectAction"
TR = "ToolReaction"
TTE = "ToolTimedEvent"

CHAT_ACTOR = "ai:pegasus-chat"
BOT_ACTOR = "ai:pegasus-bot"

# Tool argument keys that carry file bodies. Always reduced to {len, sha256}
# whatever the capture flag says: a file body belongs in a code state (which
# has its own secret checks), not in a chat event.
_BODY_KEYS = frozenset({"content", "old_string", "new_string"})
_RESULT_MAX = 8 * 1024
_TAIL_MAX = 4 * 1024
_BOT_BODY_MAX = 2 * 1024 * 1024
_MAX_EDITS = 50

_EXIT_RE = re.compile(r"(?m)^exit code: (-?\d+)\s*$")


# --- lazy, guarded access to agent A's modules --------------------------------


def _events() -> Any | None:
    try:
        from services.research import events

        return events
    except Exception:  # noqa: BLE001 — missing or broken module = inactive
        return None


def _active(source: str) -> Any | None:
    """The events module when ``source`` is being recorded, else None."""
    ev = _events()
    if ev is None:
        return None
    try:
        return ev if ev.source_active(source) else None
    except Exception:  # noqa: BLE001
        return None


def _emit(ev: Any, event_type: str, **kw: Any) -> str | None:
    try:
        return ev.emit(event_type, **kw)
    except Exception as e:  # noqa: BLE001 — emit must never surface
        _failed(event_type, e)
        return None


def _failed(where: str, e: BaseException) -> None:
    try:
        log.debug("research_hook_failed", where=where, error_class=type(e).__name__)
    except Exception:  # noqa: BLE001
        pass


def _digest(s: str | bytes) -> dict[str, Any]:
    try:
        from services.research import redact

        return redact.digest(s)
    except Exception:  # noqa: BLE001 — same shape as redact.digest
        b = s.encode("utf-8", "surrogatepass") if isinstance(s, str) else bytes(s)
        return {"len": len(b), "sha256": hashlib.sha256(b).hexdigest()}


def _capture_text() -> bool:
    try:
        from services.research import config

        return bool(config.capture_text())
    except Exception:  # noqa: BLE001 — unknown → the conservative choice
        return False


def _content(s: Any) -> str | dict[str, Any] | None:
    """The catalogue's content rule: the text (redacted later, on the writer
    thread) when text capture is on, else ``{len, sha256}``."""
    if s is None:
        return None
    if not isinstance(s, str):
        s = str(s)
    return s if _capture_text() else _digest(s)


def _tail(s: str | None, limit: int = _TAIL_MAX) -> str:
    """The last ``limit`` bytes of ``s``, utf-8 safe."""
    if not s:
        return ""
    b = s.encode("utf-8", "replace")
    if len(b) <= limit:
        return s
    return b[-limit:].decode("utf-8", "ignore")


def _head(s: str | None, limit: int) -> str:
    if not s:
        return ""
    b = s.encode("utf-8", "replace")
    if len(b) <= limit:
        return s
    return b[:limit].decode("utf-8", "ignore")


def _ms_since(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def _project_of(abs_path: str) -> tuple[str, str] | None:
    try:
        from services.change_tracking.config import split_project_path

        return split_project_path(abs_path)
    except Exception:  # noqa: BLE001
        return None


# --- chat (builtin engine) ----------------------------------------------------


@dataclass
class ChatTurn:
    request_id: str
    conversation_id: str | None
    user_event_id: str | None
    provider: str | None
    model: str | None


# Set at the top of the chat turn. The broker drains the turn's generator in
# one task, so every ``_run_tool_gated`` of the turn sees the same value.
CHAT_TURN: ContextVar[ChatTurn | None] = ContextVar("studio_research_chat_turn", default=None)


def current_conversation_id() -> str | None:
    try:
        turn = CHAT_TURN.get()
        return turn.conversation_id if turn else None
    except Exception:  # noqa: BLE001
        return None


def ledger_kwargs() -> dict[str, Any]:
    """Extra keywords for ``window_safely`` in the chat tools: the turn's
    conversation_id, only while a research chat turn is active. Empty
    otherwise, so a research-off call is the v1 call exactly."""
    cid = current_conversation_id()
    return {"conversation_id": cid} if cid else {}


def chat_turn_begin(
    *,
    request_id: str,
    conversation_id: str | None,
    agent_id: str | None,
    provider: str | None,
    model: str | None,
    messages: Any,
    scope: Mapping[str, Any] | None = None,
) -> None:
    """Set ``CHAT_TURN`` and emit ``X-Chat.UserMessage`` for the turn's last
    user message (if it is one)."""
    try:
        ev = _active("chat")
        if ev is None:
            return
        user_event_id = None
        last = messages[-1] if isinstance(messages, list) and messages else None
        if isinstance(last, dict) and last.get("role") == "user" and isinstance(
            last.get("content"), str
        ):
            text = last["content"]
            payload: dict[str, Any] = {
                "engine": "builtin",
                "agent_id": agent_id,
                "provider": provider,
                "model": model,
                "content": _content(text),
                "n_history": len(messages) - 1,
            }
            if text.startswith("/"):
                payload["slash_command"] = text.split(None, 1)[0][1:64]
            if isinstance(scope, Mapping) and scope.get("type"):
                payload["scope_type"] = str(scope.get("type"))[:32]
            user_event_id = _emit(
                ev, "X-Chat.UserMessage", source="chat", initiator=UDA, actor="user",
                request_id=request_id, conversation_id=conversation_id, payload=payload,
            )
        CHAT_TURN.set(ChatTurn(
            request_id=request_id, conversation_id=conversation_id,
            user_event_id=user_event_id, provider=provider, model=model,
        ))
    except Exception as e:  # noqa: BLE001
        _failed("chat_turn_begin", e)


@dataclass
class ToolCallHandle:
    """What the later events of one tool call need from its ToolCall."""

    event_id: str | None
    name: str
    call_id: str
    request_id: str
    conversation_id: str | None
    project_id: str | None
    t_mark: float = field(default_factory=time.monotonic)


def _tool_paths(name: str, arguments: Mapping[str, Any]) -> list[str]:
    if name == "edit_blocks":
        edits = arguments.get("edits")
        if not isinstance(edits, list):
            return []
        return [
            e["path"] for e in edits
            if isinstance(e, dict) and isinstance(e.get("path"), str)
        ]
    p = arguments.get("path")
    return [p] if isinstance(p, str) else []


def _rel_paths(paths: Iterable[Any], root: str | None) -> tuple[list[str], str | None]:
    """Paths as ``<project>/<rel>`` when under the projects root (else as
    given; the writer's redaction maps ``$HOME`` to ``~``), plus the single
    project they all belong to, if there is one."""
    out: list[str] = []
    pids: set[str | None] = set()
    for p in list(paths)[:_MAX_EDITS]:
        if not isinstance(p, str) or not p.strip():
            continue
        s = p.strip()
        e = os.path.expanduser(s)
        full = e if os.path.isabs(e) else (os.path.join(root, e) if root else None)
        hit = _project_of(full) if full else None
        if hit:
            pid, rel = hit
            out.append(f"{pid}/{rel}" if rel else pid)
            pids.add(pid)
        else:
            out.append(s)
            pids.add(None)
    project = next(iter(pids)) if len(pids) == 1 else None
    return out, project


def _tool_args(arguments: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in arguments.items():
        if k == "_call_id":
            continue
        if k in _BODY_KEYS and isinstance(v, str):
            out[k] = _digest(v)
        elif k == "edits" and isinstance(v, list):
            out[k] = [
                {
                    ek: (_digest(evv) if ek in _BODY_KEYS and isinstance(evv, str) else evv)
                    for ek, evv in e.items()
                } if isinstance(e, dict) else e
                for e in v[:_MAX_EDITS]
            ]
        else:
            out[k] = v
    return out


def chat_tool_call(
    name: str,
    arguments: Mapping[str, Any],
    *,
    request_id: str,
    gated: bool,
    kind: str,
    root: str | None = None,
) -> ToolCallHandle | None:
    """``X-Chat.ToolCall``, before the approval gate. Returns the handle the
    rest of this call's events need, or None when chat is not recorded."""
    try:
        ev = _active("chat")
        if ev is None:
            return None
        turn = CHAT_TURN.get()
        conversation_id = turn.conversation_id if turn else None
        call_id = str(arguments.get("_call_id", ""))
        _, project_id = _rel_paths(_tool_paths(name, arguments), root)
        event_id = _emit(
            ev, "X-Chat.ToolCall", source="chat", initiator=TR, actor=CHAT_ACTOR,
            actor_source="explicit", project_id=project_id,
            parent_event_id=turn.user_event_id if turn else None,
            request_id=request_id, conversation_id=conversation_id,
            payload={
                "tool": name, "call_id": call_id, "gated": bool(gated),
                "kind": kind, "args": _tool_args(arguments),
            },
        )
        return ToolCallHandle(
            event_id=event_id, name=name, call_id=call_id, request_id=request_id,
            conversation_id=conversation_id, project_id=project_id,
        )
    except Exception as e:  # noqa: BLE001
        _failed("chat_tool_call", e)
        return None


def chat_approval(handle: ToolCallHandle | None, decision: str, kind: str) -> None:
    """``X-Chat.Approval`` once the approval gate resolved; also ``X-Chat.ToolDenied``
    when it did not approve."""
    if handle is None:
        return
    try:
        ev = _active("chat")
        if ev is None:
            return
        wait_ms = _ms_since(handle.t_mark)
        handle.t_mark = time.monotonic()  # the result's duration starts now
        _emit(
            ev, "X-Chat.Approval", source="chat",
            initiator=TTE if decision == "timeout" else UDA, actor="user",
            parent_event_id=handle.event_id, request_id=handle.request_id,
            conversation_id=handle.conversation_id, project_id=handle.project_id,
            payload={"call_id": handle.call_id, "decision": decision, "kind": kind,
                     "wait_ms": wait_ms},
        )
        if decision != "approve":
            _emit(
                ev, "X-Chat.ToolDenied", source="chat", initiator=TR, actor=CHAT_ACTOR,
                parent_event_id=handle.event_id, request_id=handle.request_id,
                conversation_id=handle.conversation_id, project_id=handle.project_id,
                payload={
                    "call_id": handle.call_id, "tool": handle.name,
                    "reason": "timeout" if decision == "timeout" else "denied",
                },
            )
    except Exception as e:  # noqa: BLE001
        _failed("chat_approval", e)


def _command_result(text: str) -> tuple[str, int | None, int, int]:
    """(ExecutionResult, exit code, stdout_len, stderr_len) from the text
    ``_execute_tool`` returns for ``run_command``."""
    if text.startswith("Error executing"):
        detail = text.split(":", 1)[1].strip() if ":" in text else ""
        # asyncio.wait_for's TimeoutError has an empty message.
        timed_out = not detail or "timed out" in detail.lower() or "timeout" in detail.lower()
        return ("Timeout" if timed_out else "Error"), None, 0, 0
    if text.startswith("Error:"):
        return "Error", None, 0, 0
    m = None
    for m in _EXIT_RE.finditer(text):
        pass
    code = int(m.group(1)) if m else None
    body = text[: m.start()] if m else text
    if m and body.endswith("\n"):
        body = body[:-1]  # the separator before "exit code:"
    out_len = err_len = 0
    if body.startswith("stdout:\n"):
        rest = body[len("stdout:\n"):]
        i = rest.find("\nstderr:\n")
        out_len = len(rest if i < 0 else rest[:i])
        if i >= 0:
            err_len = len(rest[i + len("\nstderr:\n"):])
    elif body.startswith("stderr:\n"):
        err_len = len(body[len("stderr:\n"):])
    return ("Success" if code == 0 else "Error"), code, out_len, err_len


def chat_tool_result(
    handle: ToolCallHandle | None,
    outcome: Any,
    *,
    arguments: Mapping[str, Any] | None = None,
    root: str | None = None,
) -> None:
    """``Run.Program`` (run_command only) then ``X-Chat.ToolResult``, both
    parented to the ToolCall."""
    if handle is None:
        return
    try:
        ev = _active("chat")
        if ev is None:
            return
        duration_ms = _ms_since(handle.t_mark)
        text = str(getattr(outcome, "text", outcome) or "")
        if handle.name == "run_command":
            result, code, out_len, err_len = _command_result(text)
            command = (arguments or {}).get("command")
            _emit(
                ev, "Run.Program", source="chat", initiator=TR, actor=CHAT_ACTOR,
                actor_source="explicit", parent_event_id=handle.event_id,
                request_id=handle.request_id, conversation_id=handle.conversation_id,
                execution_id=handle.call_id or None, execution_result=result,
                payload={
                    "X-ExecutionKind": "chat-command",
                    "command": _content(command) if command is not None else None,
                    "exit_code": code, "duration_ms": duration_ms,
                    "stdout_len": out_len, "stderr_len": err_len,
                },
            )
        applied, _ = _rel_paths(getattr(outcome, "applied_paths", None) or [], root)
        failed, _ = _rel_paths(getattr(outcome, "failed_paths", None) or [], root)
        ok = not failed and not text.startswith(("Error", "Unknown tool"))
        _emit(
            ev, "X-Chat.ToolResult", source="chat", initiator=TR, actor=CHAT_ACTOR,
            actor_source="explicit", parent_event_id=handle.event_id,
            request_id=handle.request_id, conversation_id=handle.conversation_id,
            project_id=handle.project_id,
            payload={
                "tool": handle.name, "call_id": handle.call_id, "ok": ok,
                "result": _content(_head(text, _RESULT_MAX)),
                "applied_paths": applied, "failed_paths": failed,
                "duration_ms": duration_ms,
            },
        )
    except Exception as e:  # noqa: BLE001
        _failed("chat_tool_result", e)


def chat_assistant_reply(
    *,
    request_id: str,
    content: str,
    message_id: Any,
    tools_used: list[str] | None,
    tool_calls: int,
    input_tokens: int,
    output_tokens: int,
    started: float,
    limit_reached: bool = False,
) -> None:
    """``X-Chat.AssistantReply``, parented to the turn's UserMessage.
    ``started`` is the turn's ``time.monotonic()`` start."""
    try:
        ev = _active("chat")
        if ev is None:
            return
        turn = CHAT_TURN.get()
        _emit(
            ev, "X-Chat.AssistantReply", source="chat", initiator=TR, actor=CHAT_ACTOR,
            parent_event_id=turn.user_event_id if turn else None,
            request_id=request_id,
            conversation_id=turn.conversation_id if turn else None,
            payload={
                "content": _content(content), "message_id": message_id,
                "tools_used": list(tools_used or [])[:200], "tool_calls": tool_calls,
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "duration_ms": _ms_since(started),
                "provider": turn.provider if turn else None,
                "model": turn.model if turn else None,
                "limit_reached": bool(limit_reached),
            },
        )
    except Exception as e:  # noqa: BLE001
        _failed("chat_assistant_reply", e)


def chat_feedback(row: Mapping[str, Any] | None, message_id: Any, value: Any) -> None:
    """``X-Chat.Feedback`` after a rating was stored."""
    try:
        ev = _active("chat")
        if ev is None:
            return
        row = row or {}
        _emit(
            ev, "X-Chat.Feedback", source="chat", initiator=UDA, actor="user",
            request_id=row.get("request_id"), conversation_id=row.get("conversation_id"),
            payload={"message_id": message_id, "value": value},
        )
    except Exception as e:  # noqa: BLE001
        _failed("chat_feedback", e)


def chat_stop(request_id: str, stopped: bool) -> None:
    try:
        ev = _active("chat")
        if ev is None:
            return
        _emit(
            ev, "X-Chat.Stop", source="chat", initiator=UDA, actor="user",
            request_id=request_id or None, payload={"stopped": bool(stopped)},
        )
    except Exception as e:  # noqa: BLE001
        _failed("chat_stop", e)


# --- OpenCode -----------------------------------------------------------------

_PLAIN_SEGMENT = re.compile(r"^[a-z][a-z_]{0,31}$")


def opencode_activity(method: str, path: str) -> None:
    """``X-Chat.OpenCodeActivity`` for a session POST. Method and route only:
    the payload is never read (CLAUDE.md), ids become ``{id}`` and the
    session id is kept only as a hash."""
    try:
        ev = _active("chat")
        if ev is None:
            return
        parts = [p for p in path.strip("/").split("/") if p][:8]
        session_hash = None
        route: list[str] = []
        for i, seg in enumerate(parts):
            if i == 1 and parts[0] == "session":
                session_hash = hashlib.sha256(seg.encode("utf-8", "replace")).hexdigest()[:16]
                route.append("{id}")
            elif _PLAIN_SEGMENT.match(seg):
                route.append(seg)
            else:
                route.append("{id}")
        _emit(
            ev, "X-Chat.OpenCodeActivity", source="chat", initiator=UDA, actor="user",
            payload={"method": method, "route": "/".join(route), "session_hash": session_hash},
        )
    except Exception as e:  # noqa: BLE001
        _failed("opencode_activity", e)


# --- workflows ----------------------------------------------------------------


def _exec_result(code: int | None, *, timed_out: bool = False) -> str:
    if timed_out:
        return "Timeout"
    return "Success" if code == 0 else "Error"


def workflow_generate(
    project_id: str | None,
    *,
    via: str,
    exit_code: int | None,
    output: str | None,
    started: float,
    n_args: int,
    timed_out: bool = False,
) -> None:
    try:
        ev = _active("workflows")
        if ev is None:
            return
        _emit(
            ev, "X-Workflow.Generate", source="workflows",
            initiator=UDA if via == "endpoint" else TR, actor="user",
            project_id=project_id,
            execution_result=_exec_result(exit_code, timed_out=timed_out),
            payload={
                "via": via, "exit_code": exit_code, "duration_ms": _ms_since(started),
                "n_args": n_args, "output_tail": _content(_tail(output)),
            },
        )
    except Exception as e:  # noqa: BLE001
        _failed("workflow_generate", e)


def workflow_compile(
    project_id: str | None,
    *,
    via: str,
    exit_code: int | None,
    output: str | None,
    site: str | None,
    output_site: str | None,
) -> None:
    """``Compile`` for a pegasus-plan: CompileResult Success|Error and, on an
    error, run_flow's plain-language classification as the message type."""
    try:
        ev = _active("workflows")
        if ev is None:
            return
        ok = exit_code == 0
        message_type = None
        if not ok:
            try:
                from services.run_flow import classify

                message_type = classify("plan", output or "")[0]
            except Exception:  # noqa: BLE001
                message_type = None
        _emit(
            ev, "Compile", source="workflows",
            initiator=UDA if via == "endpoint" else TR, actor="user",
            project_id=project_id,
            compile_result="Success" if ok else "Error",
            compile_message_type=message_type,
            payload={
                "via": via, "exit_code": exit_code, "site": site,
                "output_site": output_site, "output_tail": _content(_tail(output)),
            },
        )
    except Exception as e:  # noqa: BLE001
        _failed("workflow_compile", e)


def workflow_submit(
    project_id: str | None,
    result: Mapping[str, Any] | None,
    *,
    via: str,
    site: str | None,
    output_site: str | None,
    workflow_dir: str | None = None,
) -> None:
    try:
        ev = _active("workflows")
        if ev is None:
            return
        result = result or {}
        run_dir = str(result.get("run_dir") or "")
        if project_id is None and workflow_dir:
            hit = _project_of(workflow_dir)
            project_id = hit[0] if hit else None
        _emit(
            ev, "Submit", source="workflows",
            initiator=UDA if via in ("endpoint", "submit") else TR, actor="user",
            project_id=project_id,
            payload={
                "via": via, "status": result.get("status"),
                "run_id": os.path.basename(run_dir.rstrip("/")) or None,
                "site": site, "output_site": output_site,
            },
        )
    except Exception as e:  # noqa: BLE001
        _failed("workflow_submit", e)


@dataclass
class BuildHandle:
    project_id: str | None
    via: str
    push: bool
    started: float = field(default_factory=time.monotonic)
    error: bool = False


def _build_event(ev: Any, h: BuildHandle, status: str, duration_ms: int | None) -> None:
    _emit(
        ev, "X-Workflow.Build", source="workflows",
        initiator=UDA if h.via == "endpoint" else TR, actor="user",
        project_id=h.project_id,
        payload={"via": h.via, "status": status, "push": h.push, "duration_ms": duration_ms},
    )


def workflow_build_begin(project_id: str | None, *, via: str, push: bool) -> BuildHandle | None:
    try:
        ev = _active("workflows")
        if ev is None:
            return None
        h = BuildHandle(project_id=project_id, via=via, push=bool(push))
        _build_event(ev, h, "started", None)
        return h
    except Exception as e:  # noqa: BLE001
        _failed("workflow_build_begin", e)
        return None


def workflow_build_chunk(h: BuildHandle | None, chunk: Any) -> None:
    """Notice an error frame in the build's SSE stream. A substring test
    first, so ordinary log lines cost no JSON parse."""
    if h is None or h.error:
        return
    try:
        if isinstance(chunk, str) and '"error"' in chunk:
            for line in chunk.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    data = json.loads(line[5:].strip() or "null")
                    if isinstance(data, dict) and data.get("status") == "error":
                        h.error = True
    except Exception:  # noqa: BLE001 — a log line that is not JSON
        pass


def workflow_build_end(h: BuildHandle | None, status: str | None = None) -> None:
    if h is None:
        return
    try:
        ev = _active("workflows")
        if ev is None:
            return
        _build_event(ev, h, status or ("error" if h.error else "done"), _ms_since(h.started))
    except Exception as e:  # noqa: BLE001
        _failed("workflow_build_end", e)


def workflow_action(
    event_type: str,
    *,
    project_id: str | None = None,
    run_id: str | None = None,
    status: Any = None,
) -> None:
    """``X-Workflow.Cancel`` / ``X-Workflow.Delete`` / ``X-Project.Delete``."""
    try:
        ev = _active("workflows")
        if ev is None:
            return
        _emit(
            ev, event_type, source="workflows", initiator=UDA, actor="user",
            project_id=project_id,
            payload={"run_id": run_id, "status": status},
        )
    except Exception as e:  # noqa: BLE001
        _failed(event_type, e)


def workflow_error(op: str, error: BaseException, *, project_id: str | None = None) -> None:
    try:
        ev = _active("workflows")
        if ev is None:
            return
        _emit(
            ev, "X-Workflow.Error", source="workflows", initiator=TR,
            project_id=project_id,
            payload={"op": op, "error_class": type(error).__name__},
        )
    except Exception as e:  # noqa: BLE001
        _failed("workflow_error", e)


# Stage start times, so a finished build stage can report its duration.
# Bounded: a flow that dies between begin and finish leaves one entry behind.
_STAGE_T0: OrderedDict[tuple[str, str], float] = OrderedDict()
_STAGE_T0_MAX = 256


def workflow_run_stage(
    flow_id: str,
    project_id: str | None,
    stage: str,
    status: str,
    detail: str | None = None,
) -> None:
    """``X-Workflow.RunStage`` for a run-flow transition. ``stage="flow"``
    marks the flow itself (``started`` from the request, then its terminal
    state). A finished ``build`` stage also yields ``X-Workflow.Build``."""
    try:
        ev = _active("workflows")
        if ev is None:
            return
        key = (flow_id, stage)
        duration_ms = None
        if status == "running":
            _STAGE_T0[key] = time.monotonic()
            while len(_STAGE_T0) > _STAGE_T0_MAX:
                _STAGE_T0.popitem(last=False)
        else:
            t0 = _STAGE_T0.pop(key, None)
            duration_ms = _ms_since(t0) if t0 is not None else None
        _emit(
            ev, "X-Workflow.RunStage", source="workflows",
            initiator=UDA if (stage == "flow" and status == "started") else TR,
            actor="user", project_id=project_id,
            payload={"flow_id": flow_id, "stage": stage, "status": status,
                     "detail": _head(detail, 1024) if detail else detail},
        )
        if stage == "build" and status in ("done", "skipped", "failed"):
            _emit(
                ev, "X-Workflow.Build", source="workflows", initiator=TR, actor="user",
                project_id=project_id,
                payload={"via": "run_flow", "status": status, "push": False,
                         "duration_ms": duration_ms},
            )
    except Exception as e:  # noqa: BLE001
        _failed("workflow_run_stage", e)


def workflow_status_change(
    run_id: str, status: str, prev_status: str | None, failed_jobs: int, total_jobs: int
) -> None:
    try:
        ev = _active("workflows")
        if ev is None:
            return
        _emit(
            ev, "X-Workflow.StatusChange", source="workflows", initiator=TTE,
            payload={"run_id": run_id, "status": status, "prev_status": prev_status,
                     "failed_jobs": failed_jobs, "total_jobs": total_jobs},
        )
    except Exception as e:  # noqa: BLE001
        _failed("workflow_status_change", e)


def research_timing() -> bool:
    """``change_tracking.config.research_timing()``, False when it is missing
    (v1) or fails."""
    try:
        from services.change_tracking import config

        fn = getattr(config, "research_timing", None)
        return bool(fn()) if callable(fn) else False
    except Exception:  # noqa: BLE001
        return False


def generate_window(project_dir: str) -> ContextManager[Any]:
    """The run-flow generate stage's claim window (lead's R6): only under
    research timing, so research-off behaviour stays v1's exactly. Never
    raises; a nullcontext otherwise."""
    try:
        if not research_timing():
            return nullcontext()
        from services.change_tracking.ledger import window_safely

        try:
            return window_safely(
                [project_dir], actor="user", actor_source="explicit",
                operation="workflow:generate",
            )
        except TypeError:  # a ledger without the v2 keywords
            return window_safely([project_dir], actor="user", actor_source="explicit")
    except Exception as e:  # noqa: BLE001
        _failed("generate_window", e)
        return nullcontext()


# --- PegasusAI Bot proxy --------------------------------------------------------


@dataclass
class BotHandle:
    event_id: str | None
    request_id: str | None
    started: float = field(default_factory=time.monotonic)


def _json_body(body: bytes | None) -> dict[str, Any] | None:
    if not body or len(body) > _BOT_BODY_MAX:
        return None
    try:
        data = json.loads(body)
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def _str_or_none(v: Any, limit: int = 256) -> str | None:
    if v is None:
        return None
    return str(v)[:limit]


def bot_request(top: str, body: bytes | None) -> BotHandle | None:
    """``X-Bot.Request`` (search) or ``X-Bot.Feedback`` (feedback), before the
    request is forwarded. ``user``, ``notebook_context`` and ``outputs`` are
    never copied: the payload is built from an allow-list. A body that is not
    JSON or over 2 MiB still yields a minimal event."""
    try:
        ev = _active("bot")
        if ev is None:
            return None
        data = _json_body(body) or {}
        request_id = _str_or_none(data.get("request_id"), 128)
        if top == "feedback":
            ts_ms = data.get("ts_ms")
            client_ts = ts_ms / 1000.0 if isinstance(ts_ms, (int, float)) and ts_ms > 0 else None
            _emit(
                ev, "X-Bot.Feedback", source="bot", initiator=UDA, actor="user",
                request_id=request_id, client_ts=client_ts,
                payload={
                    "cell_id": _str_or_none(data.get("cell_id"), 128),
                    "value": data.get("value") if isinstance(data.get("value"), (int, float, str, bool)) else None,
                    "label": _str_or_none(data.get("label")),
                    "problem_label": _str_or_none(data.get("problem_label")),
                    "latency_ms": data.get("latency_ms") if isinstance(data.get("latency_ms"), (int, float)) else None,
                    "feedback_source": _str_or_none(data.get("feedback_source"), 64),
                },
            )
            return None
        outputs = data.get("outputs")
        try:
            outputs_len = len(outputs) if isinstance(outputs, (list, str, dict)) else 0
        except Exception:  # noqa: BLE001
            outputs_len = 0
        code = data.get("source")
        event_id = _emit(
            ev, "X-Bot.Request", source="bot", initiator=UDA, actor="user",
            request_id=request_id,
            payload={
                "cell_id": _str_or_none(data.get("cell_id"), 128),
                "cell_type": _str_or_none(data.get("cell_type"), 32),
                "problem_index": data.get("problem_index") if isinstance(data.get("problem_index"), (int, str)) else None,
                "problem_label": _str_or_none(data.get("problem_label")),
                "code": _content(code) if isinstance(code, str) else None,
                "outputs_len": outputs_len,
                "has_notebook_context": bool(data.get("notebook_context")),
                "parsed": bool(data),
            },
        )
        return BotHandle(event_id=event_id, request_id=request_id)
    except Exception as e:  # noqa: BLE001
        _failed("bot_request", e)
        return None


def bot_response(h: BotHandle | None, http_status: int, content: bytes | None) -> None:
    """``X-Bot.Response`` once the upstream answered (or failed: 502)."""
    if h is None:
        return
    try:
        ev = _active("bot")
        if ev is None:
            return
        data = _json_body(content) or {}
        model = _str_or_none(data.get("model"), 128)
        response = data.get("response")
        _emit(
            ev, "X-Bot.Response", source="bot", initiator=TR, actor=BOT_ACTOR,
            parent_event_id=h.event_id, request_id=h.request_id,
            payload={
                "http_status": http_status,
                "status": _str_or_none(data.get("status"), 64),
                "status_code": data.get("status_code") if isinstance(data.get("status_code"), int) else None,
                "provider": _str_or_none(data.get("provider"), 64),
                "model": model,
                "latency_ms": _ms_since(h.started),
                "response": _content(response if isinstance(response, str) else (
                    json.dumps(response) if response is not None else None
                )),
            },
        )
    except Exception as e:  # noqa: BLE001
        _failed("bot_response", e)
