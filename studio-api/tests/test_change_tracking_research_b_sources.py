"""Agent B's research hooks: chat, bot proxy, workflows, Jupyter recorder.

``services.research.events`` (agent A) is replaced by a recording fake in
``sys.modules`` and on the package, so these run with or without A's module
present. The broader suite (``test_change_tracking_research_sources.py``)
covers the same hooks against the real event store.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from services.research import sources

_REAL_ASYNC_CLIENT = httpx.AsyncClient

REPO = Path(__file__).resolve().parents[2]
JUPYTER_DIR = REPO / "docker" / "jupyter"


class FakeEvents(types.ModuleType):
    """Records ``emit`` calls; ``source_active`` is on for ``sources_on``."""

    def __init__(self) -> None:
        super().__init__("services.research.events")
        self.calls: list[dict[str, Any]] = []
        self.sources_on = {"chat", "workflows", "bot", "notebook", "files"}
        self.raise_on_emit = False
        self.raise_on_active = False

    def source_active(self, source: str) -> bool:
        if self.raise_on_active:
            raise RuntimeError("broken")
        return source in self.sources_on

    def active(self) -> bool:
        return bool(self.sources_on)

    def new_event_id(self) -> str:
        return uuid.uuid4().hex

    def emit(self, event_type: str, **kw: Any) -> str | None:
        if self.raise_on_emit:
            raise RuntimeError("emit exploded")
        eid = uuid.uuid4().hex
        self.calls.append({"type": event_type, "event_id": eid, **kw})
        return eid

    def of(self, event_type: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["type"] == event_type]

    def one(self, event_type: str) -> dict[str, Any]:
        found = self.of(event_type)
        assert len(found) == 1, (event_type, [c["type"] for c in self.calls])
        return found[0]


@pytest.fixture
def rec(monkeypatch):
    import services.research as pkg

    fake = FakeEvents()
    cfg = types.ModuleType("services.research.config")
    cfg.capture_text = lambda: True  # type: ignore[attr-defined]
    for name, mod in (("events", fake), ("config", cfg)):
        monkeypatch.setitem(sys.modules, f"services.research.{name}", mod)
        monkeypatch.setattr(pkg, name, mod, raising=False)
    return fake


@pytest.fixture
def windows(monkeypatch):
    """Capture every ledger.window_safely call (keywords included)."""
    from contextlib import nullcontext

    import services.change_tracking.ledger as ledger_mod

    seen: list[dict[str, Any]] = []

    def fake_window(paths=None, **kw):
        seen.append({"paths": paths, **kw})
        return nullcontext()

    monkeypatch.setattr(ledger_mod, "window_safely", fake_window)
    return seen


# --- chat -----------------------------------------------------------------------


def _run_gated(chat, name, args, *, request_id="rid1", conversation_id="conv1",
               messages=None, require_approval=False, decision=None):
    async def go():
        sources.chat_turn_begin(
            request_id=request_id, conversation_id=conversation_id,
            agent_id="general", provider="openai", model="gpt-x",
            messages=messages or [{"role": "user", "content": "please run it"}],
        )
        agen = chat._run_tool_gated(
            name, dict(args), request_id=request_id, require_approval=require_approval,
        )
        out = []
        if decision is None:
            async for ev in agen:
                out.append(ev)
            return out

        from services import chat_permissions as cp

        async def consume():
            async for ev in agen:
                out.append(ev)

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.02)
        cp.resolve(request_id, args["_call_id"], decision)
        await task
        return out

    return asyncio.run(go())


def test_chat_run_command_parent_chain(rec, windows, monkeypatch):
    from routers import chat

    async def fake_execute(name, args, scope=None):
        return "stdout:\nhello\nstderr:\nwarn\nexit code: 0"

    monkeypatch.setattr(chat, "_execute_tool", fake_execute)
    events = _run_gated(chat, "run_command", {"command": "echo hello", "_call_id": "c1"})

    # The SSE stream the client sees is untouched.
    assert [next(iter(e)) for e in events] == ["tool_call", "tool_result", "_final_result"]

    user = rec.one("X-Chat.UserMessage")
    call = rec.one("X-Chat.ToolCall")
    run = rec.one("Run.Program")
    result = rec.one("X-Chat.ToolResult")
    assert [c["type"] for c in rec.calls] == [
        "X-Chat.UserMessage", "X-Chat.ToolCall", "Run.Program", "X-Chat.ToolResult",
    ]
    assert user["request_id"] == "rid1" and user["conversation_id"] == "conv1"
    assert user["payload"]["content"] == "please run it"
    assert call["parent_event_id"] == user["event_id"]
    assert call["conversation_id"] == "conv1"
    assert call["actor"] == "ai:pegasus-chat" and call["initiator"] == "ToolReaction"
    assert call["payload"]["tool"] == "run_command" and call["payload"]["call_id"] == "c1"
    assert run["parent_event_id"] == call["event_id"]
    assert run["execution_id"] == "c1" and run["execution_result"] == "Success"
    assert run["payload"]["exit_code"] == 0
    assert run["payload"]["X-ExecutionKind"] == "chat-command"
    assert run["payload"]["stdout_len"] == len("hello")
    assert run["payload"]["stderr_len"] == len("warn")
    assert result["parent_event_id"] == call["event_id"] and result["payload"]["ok"] is True

    # The run_command window carries the turn's conversation id to the ledger.
    assert windows and windows[0]["conversation_id"] == "conv1"
    assert windows[0]["all_projects"] is True


def test_chat_write_file_body_is_digest_only(rec, windows, monkeypatch, tmp_path):
    from routers import chat

    async def fake_execute(name, args, scope=None):
        return chat.ToolOutcome(text="Wrote 11 bytes", applied_paths=["workflows/lab1/a.py"])

    monkeypatch.setattr(chat, "_execute_tool", fake_execute)
    _run_gated(chat, "write_file", {
        "path": "workflows/lab1/a.py", "content": "SECRET BODY", "_call_id": "c2",
    })
    call = rec.one("X-Chat.ToolCall")
    body = call["payload"]["args"]["content"]
    assert isinstance(body, dict) and set(body) >= {"len", "sha256"}
    assert "SECRET BODY" not in json.dumps(rec.calls)
    assert not rec.of("Run.Program")
    assert windows[0]["conversation_id"] == "conv1"


def test_chat_edit_blocks_bodies_are_digest_only(rec, windows, monkeypatch):
    from routers import chat

    async def fake_execute(name, args, scope=None):
        return chat.ToolOutcome(text="applied 1")

    monkeypatch.setattr(chat, "_execute_tool", fake_execute)
    _run_gated(chat, "edit_blocks", {
        "edits": [{"path": "x.py", "old_string": "OLD-TEXT", "new_string": "NEW-TEXT"}],
        "_call_id": "c3",
    })
    dumped = json.dumps(rec.calls)
    assert "OLD-TEXT" not in dumped and "NEW-TEXT" not in dumped


def test_chat_run_program_results():
    assert sources._command_result("exit code: 1")[:2] == ("Error", 1)
    assert sources._command_result("stdout:\nx\nexit code: 0")[:2] == ("Success", 0)
    # asyncio.wait_for's TimeoutError has an empty message.
    assert sources._command_result("Error executing run_command: ")[0] == "Timeout"
    assert sources._command_result("Error executing run_command: boom")[0] == "Error"
    assert sources._command_result("Error: path is protected")[0] == "Error"


def test_chat_denied_records_approval_and_denial(rec, windows, monkeypatch):
    from routers import chat

    async def fake_execute(name, args, scope=None):
        raise AssertionError("must not run")

    monkeypatch.setattr(chat, "_execute_tool", fake_execute)
    _run_gated(chat, "run_command", {"command": "rm -rf /", "_call_id": "c4"},
               require_approval=True, decision="deny")
    call = rec.one("X-Chat.ToolCall")
    approval = rec.one("X-Chat.Approval")
    denied = rec.one("X-Chat.ToolDenied")
    assert call["payload"]["gated"] is True
    assert approval["payload"]["decision"] == "deny"
    assert approval["parent_event_id"] == denied["parent_event_id"] == call["event_id"]
    assert not rec.of("Run.Program") and not rec.of("X-Chat.ToolResult")


def test_chat_research_off_is_v1(rec, windows, monkeypatch):
    from routers import chat

    rec.sources_on = set()

    async def fake_execute(name, args, scope=None):
        return "exit code: 0"

    monkeypatch.setattr(chat, "_execute_tool", fake_execute)
    _run_gated(chat, "run_command", {"command": "true", "_call_id": "c5"})
    assert rec.calls == []
    # No research keywords reach the ledger: exactly the v1 call.
    assert "conversation_id" not in windows[0]


def test_chat_hooks_survive_emit_raising(rec, windows, monkeypatch):
    from routers import chat

    rec.raise_on_emit = True

    async def fake_execute(name, args, scope=None):
        return "exit code: 0"

    monkeypatch.setattr(chat, "_execute_tool", fake_execute)
    events = _run_gated(chat, "run_command", {"command": "true", "_call_id": "c6"})
    assert [next(iter(e)) for e in events] == ["tool_call", "tool_result", "_final_result"]

    rec.raise_on_emit = False
    rec.raise_on_active = True
    events = _run_gated(chat, "run_command", {"command": "true", "_call_id": "c7"})
    assert [next(iter(e)) for e in events] == ["tool_call", "tool_result", "_final_result"]


def test_hooks_inactive_when_events_module_is_missing(monkeypatch):
    import services.research as pkg

    monkeypatch.setitem(sys.modules, "services.research.events", None)  # import → error
    monkeypatch.delattr(pkg, "events", raising=False)
    assert sources._active("chat") is None
    assert sources.chat_tool_call("run_command", {"_call_id": "x"}, request_id="r",
                                  gated=False, kind="command") is None
    assert sources.ledger_kwargs() == {}


# --- bot proxy -------------------------------------------------------------------


class _FakeRequest:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.headers = {"content-type": "application/json"}

    async def body(self) -> bytes:
        return self._body


def _proxy(monkeypatch, path: str, payload: dict, handler):
    import httpx

    import routers.pegasus_bot as pb

    transport = httpx.MockTransport(handler)

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(pb.httpx, "AsyncClient", factory)
    body = json.dumps(payload).encode()
    return asyncio.run(pb.proxy(path, _FakeRequest(body))), body


_SEARCH = {
    "request_id": "req-42", "user": "alice-rawname", "cell_id": "cell-1",
    "cell_type": "code", "source": "print(1)", "outputs": [{"text": "OUTPUT-TEXT"}],
    "problem_index": 2, "problem_label": "P2",
    "notebook_context": "NOTEBOOK-CONTEXT-TEXT",
}


def test_bot_proxy_request_response_without_user(rec, monkeypatch):
    import httpx

    forwarded = {}

    def handler(request: httpx.Request) -> httpx.Response:
        forwarded["body"] = request.content
        return httpx.Response(200, json={
            "status": "ok", "status_code": 200, "response": "try this",
            "provider": "openai", "model": "m1",
        })

    res, body = _proxy(monkeypatch, "search", _SEARCH, handler)
    assert res.status_code == 200
    assert forwarded["body"] == body  # forwarded untouched
    req = rec.one("X-Bot.Request")
    resp = rec.one("X-Bot.Response")
    assert req["request_id"] == "req-42" and req["actor"] == "user"
    assert "user" not in req["payload"] and "notebook_context" not in req["payload"]
    assert "outputs" not in req["payload"]
    assert req["payload"]["has_notebook_context"] is True
    assert req["payload"]["outputs_len"] == 1
    assert req["payload"]["code"] == "print(1)"
    dumped = json.dumps(rec.calls)
    for leaked in ("alice-rawname", "NOTEBOOK-CONTEXT-TEXT", "OUTPUT-TEXT"):
        assert leaked not in dumped
    assert resp["parent_event_id"] == req["event_id"]
    assert resp["actor"] == "ai:pegasus-bot"
    assert resp["payload"]["http_status"] == 200 and resp["payload"]["model"] == "m1"
    assert resp["payload"]["response"] == "try this"


def test_bot_proxy_feedback(rec, monkeypatch):
    import httpx

    res, _ = _proxy(monkeypatch, "feedback", {
        "request_id": "req-42", "user": "alice-rawname", "cell_id": "cell-1",
        "value": 1, "label": "useful", "problem_label": "P2", "latency_ms": 900,
        "ts_ms": 1_700_000_000_000, "feedback_source": "toolbar",
    }, lambda r: httpx.Response(200, json={}))
    assert res.status_code == 200
    fb = rec.one("X-Bot.Feedback")
    assert fb["request_id"] == "req-42" and fb["client_ts"] == 1_700_000_000.0
    assert fb["payload"]["value"] == 1 and "user" not in fb["payload"]
    assert not rec.of("X-Bot.Response")


def test_bot_proxy_survives_emit_raising(rec, monkeypatch):
    import httpx

    rec.raise_on_emit = True
    res, _ = _proxy(monkeypatch, "search", _SEARCH,
                    lambda r: httpx.Response(200, json={"response": "x"}))
    assert res.status_code == 200 and json.loads(res.body)["response"] == "x"

    def down(r):
        raise httpx.ConnectError("nope")

    res, _ = _proxy(monkeypatch, "search", _SEARCH, down)
    assert res.status_code == 502


# --- workflows ---------------------------------------------------------------------


def _plan_flow(monkeypatch, tmp_path, code: int, output: str):
    import services.run_flow as rf
    import services.workflow_submitter as ws

    async def fake_plan_capture(flow, argv, *, project_dir, mode=None):
        return code, output

    monkeypatch.setattr(rf, "_plan_capture", fake_plan_capture)
    monkeypatch.setattr(ws, "_find_workflow_file", lambda d: str(tmp_path / "wf.yml"))
    flow = rf.RunFlow(flow_id="f1", project_id="lab1",
                      stages=[rf.Stage(key="plan", label="Checking the plan")])
    ok = asyncio.run(rf._run_plan(flow, project_dir=str(tmp_path), site="condorpool",
                                  output_site="local"))
    return rf, ok


def test_workflow_compile_error_carries_classification(rec, monkeypatch, tmp_path):
    out = "ERROR: something broke in the planner"
    rf, ok = _plan_flow(monkeypatch, tmp_path, 1, out)
    assert ok is False
    comp = rec.one("Compile")
    assert comp["project_id"] == "lab1"
    assert comp["compile_result"] == "Error"
    assert comp["compile_message_type"] == rf.classify("plan", out)[0]
    assert comp["payload"]["via"] == "run_flow" and comp["payload"]["exit_code"] == 1
    stages = [(c["payload"]["stage"], c["payload"]["status"]) for c in rec.of("X-Workflow.RunStage")]
    assert stages == [("plan", "running"), ("plan", "failed")]


def test_workflow_compile_success(rec, monkeypatch, tmp_path):
    _, ok = _plan_flow(monkeypatch, tmp_path, 0, "planned ok")
    assert ok is True
    comp = rec.one("Compile")
    assert comp["compile_result"] == "Success" and comp["compile_message_type"] is None


def test_run_flow_generate_window_only_under_research_timing(rec, windows, monkeypatch, tmp_path):
    import services.change_tracking.config as ct_config
    import services.run_flow as rf

    async def fake_capture(cmd, cwd, timeout=300, env=None):
        return 0, "generated"

    async def fake_env():
        return {}

    import services.workflow_secrets as wsec

    monkeypatch.setattr(rf, "_capture", fake_capture)
    monkeypatch.setattr(wsec, "subprocess_env", fake_env)

    def run():
        flow = rf.RunFlow(flow_id="f2", project_id="lab1",
                          stages=[rf.Stage(key="generate", label="g")])
        return asyncio.run(rf._run_generate(flow, project_dir=str(tmp_path),
                                            generator_file="gen.py", args=["-a"]))

    monkeypatch.setattr(ct_config, "research_timing", lambda: False, raising=False)
    assert run() is True
    assert windows == []  # research off: v1, no window
    gen = rec.one("X-Workflow.Generate")
    assert gen["execution_result"] == "Success" and gen["payload"]["via"] == "run_flow"

    monkeypatch.setattr(ct_config, "research_timing", lambda: True, raising=False)
    assert run() is True
    assert windows == [{"paths": [str(tmp_path)], "actor": "user",
                        "actor_source": "explicit", "operation": "workflow:generate"}]


def test_workflow_hooks_survive_emit_raising(rec):
    rec.raise_on_emit = True
    sources.workflow_compile("p", via="endpoint", exit_code=1, output="x", site="s",
                             output_site="o")
    sources.workflow_generate("p", via="endpoint", exit_code=0, output="x", started=0.0,
                              n_args=0)
    sources.workflow_submit("p", {"status": "submitted"}, via="endpoint", site="s",
                            output_site="o")
    h = sources.workflow_build_begin("p", via="endpoint", push=False)
    sources.workflow_build_chunk(h, 'data: {"status": "error"}\n\n')
    sources.workflow_build_end(h)
    sources.workflow_run_stage("f", "p", "plan", "running")
    sources.workflow_status_change("r", "failed", "running", 1, 2)
    sources.opencode_activity("POST", "session/ses_X1/prompt_async")
    sources.chat_feedback({"request_id": "r"}, 1, 1)


def test_status_change_and_opencode_payloads(rec):
    sources.workflow_status_change("run1", "failed", "running", 2, 5)
    sc = rec.one("X-Workflow.StatusChange")
    assert sc["initiator"] == "ToolTimedEvent"
    assert sc["payload"] == {"run_id": "run1", "status": "failed", "prev_status": "running",
                             "failed_jobs": 2, "total_jobs": 5}
    sources.opencode_activity("POST", "/session/ses_4fA9xyz/message")
    oc = rec.one("X-Chat.OpenCodeActivity")
    assert oc["payload"]["route"] == "session/{id}/message"
    assert "ses_4fA9xyz" not in json.dumps(oc)


# --- Jupyter execution recorder ---------------------------------------------------


def _load_jupyter_module():
    spec = importlib.util.spec_from_file_location(
        "studio_jupyter_research_test", JUPYTER_DIR / "studio_jupyter_research.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_execution_recorder_pairs_request_and_reply():
    mod = _load_jupyter_module()
    r = mod.ExecutionRecorder()
    r.on_execute_request(
        kernel_id="k1", header={"msg_id": "m-1", "session": "s1"},
        content={"code": "1/0"}, metadata={"cellId": "cell-9"}, now_ms=1000,
    )
    assert r.on_execute_reply(kernel_id="k1", parent_header={"msg_id": "other"},
                              content={"status": "ok"}, now_ms=1100) is None
    rec = r.on_execute_reply(
        kernel_id="k1", parent_header={"msg_id": "m-1"},
        content={"status": "error", "execution_count": 3, "ename": "ZeroDivisionError",
                 "evalue": "division by zero"},
        now_ms=1500,
    )
    assert rec == {
        "type": "Run.Program", "kind": "notebook-cell", "ts_ms": 1500, "started_ms": 1000,
        "msg_id": "m-1", "kernel_id": "k1", "session": "s1", "cell_id": "cell-9",
        "execution_count": 3, "status": "error", "notebook_path": None, "code": "1/0",
        "ename": "ZeroDivisionError", "evalue": "division by zero",
    }
    assert len(r) == 0  # paired entries are dropped


def test_execution_recorder_is_bounded_and_expires():
    mod = _load_jupyter_module()
    r = mod.ExecutionRecorder(max_entries=3, ttl_ms=1000)
    for i in range(5):
        r.on_execute_request(kernel_id="k", header={"msg_id": f"m{i}"}, content={},
                             metadata={}, now_ms=100 + i)
    assert len(r) == 3
    r.on_execute_request(kernel_id="k", header={"msg_id": "late"}, content={},
                         metadata={}, now_ms=5000)
    assert len(r) == 1  # the others expired


def test_connection_class_observes_and_delegates(monkeypatch):
    mod = _load_jupyter_module()
    posted: list[dict] = []
    monkeypatch.setattr(mod._POSTER, "submit", posted.append)

    class Session:
        def unpack(self, b):
            return json.loads(b)

        def feed_identities(self, msg_list):
            i = msg_list.index(b"<IDS|MSG>")
            return msg_list[:i], msg_list[i + 1:]

    class Base:
        def __init__(self):
            self.kernel_id = "k1"
            self.subprotocol = ""
            self.session = Session()
            self.seen = []

        def handle_incoming_message(self, m):
            self.seen.append(("in", m))

        def handle_outgoing_message(self, stream, m):
            self.seen.append(("out", stream))

    conn = mod.make_connection_class(Base)()
    req = json.dumps({"channel": "shell", "header": {"msg_id": "m9", "msg_type": "execute_request"},
                      "parent_header": {}, "metadata": {"cellId": "c"},
                      "content": {"code": "x = 1"}})
    conn.handle_incoming_message(req)
    conn.handle_incoming_message("not json at all, execute_request")  # observer swallows
    pack = lambda d: json.dumps(d).encode()  # noqa: E731
    reply = [b"id", b"<IDS|MSG>", b"sig",
             pack({"msg_id": "r9", "msg_type": "execute_reply"}),
             pack({"msg_id": "m9"}), pack({}), pack({"status": "ok", "execution_count": 1})]
    conn.handle_outgoing_message("iopub", reply)  # wrong channel: ignored
    conn.handle_outgoing_message("shell", reply)
    assert [k for k, _ in conn.seen] == ["in", "in", "out", "out"]
    assert len(posted) == 1
    assert posted[0]["msg_id"] == "m9" and posted[0]["status"] == "ok"
    assert posted[0]["code"] == "x = 1" and posted[0]["cell_id"] == "c"


class _Bag:
    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        child = _Bag()
        object.__setattr__(self, name, child)
        return child


def _exec_config() -> _Bag:
    cfg = _Bag()
    path = JUPYTER_DIR / "jupyter_server_config.py"
    glb = {"get_config": lambda: cfg, "__name__": "jupyter_server_config", "__file__": str(path)}
    exec(compile(path.read_text(), str(path), "exec"), glb)
    return cfg


def _fake_jupyter_server(monkeypatch):
    class ZMQChannelsWebsocketConnection:
        def handle_incoming_message(self, m):
            pass

        def handle_outgoing_message(self, s, m):
            pass

    names = ["jupyter_server", "jupyter_server.services", "jupyter_server.services.kernels",
             "jupyter_server.services.kernels.connection",
             "jupyter_server.services.kernels.connection.channels"]
    for n in names:
        monkeypatch.setitem(sys.modules, n, types.ModuleType(n))
    sys.modules[names[-1]].ZMQChannelsWebsocketConnection = ZMQChannelsWebsocketConnection
    return ZMQChannelsWebsocketConnection


def test_jupyter_config_gating(monkeypatch):
    base = _fake_jupyter_server(monkeypatch)
    monkeypatch.delenv("JUPYTER_GATEWAY_URL", raising=False)
    monkeypatch.delenv("STUDIO_RESEARCH_SOURCES", raising=False)

    monkeypatch.delenv("STUDIO_RESEARCH_MODE", raising=False)
    assert "kernel_websocket_connection_class" not in _exec_config().ServerApp.__dict__

    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "1")
    cls = _exec_config().ServerApp.__dict__.get("kernel_websocket_connection_class")
    assert isinstance(cls, type) and issubclass(cls, base)

    monkeypatch.setenv("STUDIO_RESEARCH_SOURCES", "files,chat")
    assert "kernel_websocket_connection_class" not in _exec_config().ServerApp.__dict__

    monkeypatch.delenv("STUDIO_RESEARCH_SOURCES")
    monkeypatch.setenv("JUPYTER_GATEWAY_URL", "http://gw")
    assert "kernel_websocket_connection_class" not in _exec_config().ServerApp.__dict__


def test_jupyter_module_imports_nothing_from_studio_api():
    import re

    text = (JUPYTER_DIR / "studio_jupyter_research.py").read_text()
    pattern = re.compile(
        r"^\s*(from|import)\s+(services|routers|workspace|main|db|security)\b", re.M)
    assert not pattern.search(text)
