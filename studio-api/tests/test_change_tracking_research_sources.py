"""Record-only research hooks in the routers/services (plan §1.2, §2.11,
owner B): chat, workflows/run_flow, notification engine, bot proxy and
OpenCode activity. Each must emit the catalogue's events and never break the
request path, even when ``events.emit`` itself raises."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

pytest.importorskip("services.research.events")
pytest.importorskip("services.research.sources")

from tests.research_support import (  # noqa: E402
    AWS_KEY,
    EMAIL,
    RAW_USER,
    SK_ANT,
    chat_turn,
    no_command_approval,
    of_type,
    payload,
    research_home,  # noqa: F401  (fixture)
    research_on,  # noqa: F401  (fixture)
    reset_research,
    rows,
    scripted_dispatch,
    set_research_env,
    tool_call,
    wait_for,
    wait_rows,
)
from tests.test_change_tracking_integration import (  # noqa: E402,F401
    api_write,
    rows_for,
    settle,
    tracking,
)


@pytest.fixture
def rapp(tracking, monkeypatch):
    set_research_env(monkeypatch, tracking.home)
    reset_research()
    yield tracking
    reset_research()


def _grant(c) -> None:
    from services.research import events

    from tests.research_support import SAME_ORIGIN

    assert c.post("/api/research/consent", json={"action": "grant"},
                  headers=SAME_ORIGIN).status_code == 200
    wait_for(events.active, timeout=5)


def _one(evs, etype, **match):
    got = [e for e in of_type(evs, etype) if all(e.get(k) == v for k, v in match.items())]
    assert len(got) == 1, (etype, match, got)
    return got[0]


def _by_call(evs, etype, call_id):
    return [e for e in of_type(evs, etype) if payload(e).get("call_id") == call_id]


# --------------------------------------------------------------------------- chat


def test_chat_turn_events_and_parent_chain(rapp, monkeypatch):
    import routers.chat as chat

    monkeypatch.setattr(chat, "_CMD_TIMEOUT", 0.5)
    content = f"print('hi')  # {EMAIL}\n"
    monkeypatch.setattr(chat, "_openai_dispatch", scripted_dispatch([
        {"tool_calls": [
            tool_call("call_w", "write_file", path="workflows/lab1/a.py", content=content),
            tool_call("call_ok", "run_command", command="true"),
            tool_call("call_fail", "run_command", command="exit 3"),
            tool_call("call_slow", "run_command", command="sleep 5"),
        ]},
        {"content": f"Done. Mail {EMAIL} if needed."},
    ]))
    with rapp.client(STUDIO_CHANGE_TRACKING="0") as c:
        _grant(c)
        no_command_approval(c)
        chat_turn(c, f"use key {AWS_KEY} and {SK_ANT} please",
                  request_id="req-src-1", conversation_id="conv-src-1")
        evs = wait_rows(lambda rs: rs if of_type(rs, "X-Chat.AssistantReply") else None)

    um = _one(evs, "X-Chat.UserMessage")
    assert (um["request_id"], um["conversation_id"]) == ("req-src-1", "conv-src-1")
    assert um["actor"] == "user" and um["initiator"] == "UserDirectAction"
    assert um["source"] == "chat"
    up = payload(um)
    assert up["engine"] == "builtin"
    assert AWS_KEY not in json.dumps(up) and SK_ANT not in json.dumps(up)

    calls = of_type(evs, "X-Chat.ToolCall")
    assert {payload(e)["call_id"] for e in calls} == {"call_w", "call_ok", "call_fail", "call_slow"}
    for e in calls:
        assert e["parent_event_id"] == um["event_id"]
        assert e["actor"] == "ai:pegasus-chat" and e["initiator"] == "ToolReaction"
        assert e["request_id"] == "req-src-1" and e["conversation_id"] == "conv-src-1"
    w_call = _by_call(evs, "X-Chat.ToolCall", "call_w")[0]
    assert payload(w_call)["tool"] == "write_file"
    # Tool file bodies are always reduced to {len, sha256}.
    args = payload(w_call)["args"]
    assert isinstance(args["content"], dict) and set(args["content"]) == {"len", "sha256"}
    assert EMAIL not in json.dumps(evs)

    for cid in ("call_w", "call_ok", "call_fail", "call_slow"):
        res = _by_call(evs, "X-Chat.ToolResult", cid)
        assert len(res) == 1, cid
        call = _by_call(evs, "X-Chat.ToolCall", cid)[0]
        assert res[0]["parent_event_id"] == call["event_id"]
        assert call["seq"] < res[0]["seq"]

    runs = {e["execution_id"]: e for e in of_type(evs, "Run.Program")}
    assert set(runs) == {"call_ok", "call_fail", "call_slow"}
    assert runs["call_ok"]["execution_result"] == "Success"
    assert runs["call_fail"]["execution_result"] == "Error"
    assert runs["call_slow"]["execution_result"] in ("Timeout", "Error")
    assert payload(runs["call_ok"])["X-ExecutionKind"] == "chat-command"
    assert payload(runs["call_ok"])["exit_code"] == 0
    assert payload(runs["call_fail"])["exit_code"] == 3
    for cid, ev in runs.items():
        assert ev["parent_event_id"] == _by_call(evs, "X-Chat.ToolCall", cid)[0]["event_id"]

    reply = _one(evs, "X-Chat.AssistantReply")
    assert reply["parent_event_id"] == um["event_id"]
    assert reply["request_id"] == "req-src-1"
    rp = payload(reply)
    assert set(rp.get("tools_used", [])) >= {"write_file", "run_command"}
    assert EMAIL not in json.dumps(rp)


def test_chat_denied_command(rapp, monkeypatch):
    import routers.chat as chat
    from services import chat_permissions

    async def deny(*_a, **_k):
        return "deny"

    monkeypatch.setattr(chat_permissions, "await_decision", deny)
    monkeypatch.setattr(chat, "_openai_dispatch", scripted_dispatch([
        {"tool_calls": [tool_call("call_rm", "run_command", command="rm -rf workflows")]},
        {"content": "Okay, not running it."},
    ]))
    with rapp.client(STUDIO_CHANGE_TRACKING="0") as c:
        _grant(c)
        chat_turn(c, "clean up", request_id="req-deny", conversation_id="conv-deny")
        evs = wait_rows(lambda rs: rs if of_type(rs, "X-Chat.AssistantReply") else None)

    call = _by_call(evs, "X-Chat.ToolCall", "call_rm")[0]
    appr = _by_call(evs, "X-Chat.Approval", "call_rm")
    assert len(appr) == 1 and payload(appr[0])["decision"] == "deny"
    assert appr[0]["parent_event_id"] == call["event_id"]
    denied = _by_call(evs, "X-Chat.ToolDenied", "call_rm")
    assert len(denied) == 1 and denied[0]["parent_event_id"] == call["event_id"]
    assert not of_type(evs, "Run.Program")


def test_chat_feedback_event(rapp, monkeypatch):
    import routers.chat as chat

    monkeypatch.setattr(chat, "_openai_dispatch", scripted_dispatch([{"content": "hello"}]))
    with rapp.client(STUDIO_CHANGE_TRACKING="0") as c:
        _grant(c)
        chat_turn(c, "hi", request_id="req-fb", conversation_id="conv-fb")
        msgs = c.get("/api/chat/history", params={"conversation_id": "conv-fb"}).json()["messages"]
        mid = next(m["id"] for m in msgs if m["role"] == "assistant")
        assert c.post("/api/chat/feedback", json={"message_id": mid, "value": 1}).status_code == 200
        fb = wait_rows(lambda rs: of_type(rs, "X-Chat.Feedback"))[0]
    assert fb["request_id"] == "req-fb"
    assert payload(fb)["value"] == 1
    assert fb["initiator"] == "UserDirectAction"


def test_conversation_id_reaches_the_file_events(rapp, monkeypatch):
    import routers.chat as chat

    monkeypatch.setattr(chat, "_openai_dispatch", scripted_dispatch([
        {"tool_calls": [tool_call("call_w2", "write_file", path="workflows/lab1/b.py",
                                  content="x = 1\n")]},
        {"content": "written"},
    ]))
    with rapp.client() as c:  # tracking on
        _grant(c)
        api_write(c, "lab1", "seed.txt", "seed\n")
        settle(c, "lab1", lambda: rows_for(c, "lab1", "seed.txt"), flush_after=10.0)
        chat_turn(c, "write b", request_id="req-conv", conversation_id="conv-xyz")
        settle(c, "lab1", lambda: rows_for(c, "lab1", "b.py"))
        ev = wait_rows(lambda rs: [e for e in of_type(rs, "File.Create") if e["path"] == "b.py"])[0]
    assert ev["actor"] == "ai:pegasus-chat"
    assert ev["request_id"] == "req-conv"
    assert ev["conversation_id"] == "conv-xyz"


# --------------------------------------------------------------------------- workflows


def _run_flow(project_dir: str):
    import services.run_flow as rf

    async def scenario():
        manager = rf.RunFlowManager()
        flow = manager.start(
            project_id="proj", project_dir=project_dir,
            generator_file=f"{project_dir}/workflow_generator.py",
            has_container_def=False, generator_args=[], site="condorpool",
            output_site="local",
        )
        await asyncio.wait_for(flow._task, timeout=60)
        return flow

    return asyncio.run(scenario())


def _record_windows(monkeypatch) -> list[dict]:
    from services.change_tracking.ledger import ledger

    seen: list[dict] = []
    real = ledger._open

    def spy(paths, **kw):
        seen.append({"paths": paths, **kw})
        return real(paths, **kw)

    monkeypatch.setattr(ledger, "_open", spy)
    return seen


def test_run_flow_events_and_generate_window(research_on, tmp_path, monkeypatch):
    seen = _record_windows(monkeypatch)
    project = tmp_path / "proj"
    project.mkdir()
    (project / "workflow_generator.py").write_text(
        "with open('workflow.yml', 'w') as fh:\n"
        "    fh.write('pegasus: \"5.0\"\\njobs: []\\n')\n")
    _run_flow(str(project))
    evs = rows()

    stages = of_type(evs, "X-Workflow.RunStage")
    assert stages and all(e["project_id"] == "proj" for e in stages)
    assert "generate" in {payload(e).get("stage") for e in stages}
    gen = [e for e in of_type(evs, "X-Workflow.Generate") if payload(e).get("via") == "run_flow"]
    assert len(gen) == 1
    assert gen[0]["execution_result"] == "Success" and gen[0]["initiator"] == "ToolReaction"
    for e in of_type(evs, "Compile"):
        assert e["compile_result"] in ("Success", "Error")
        assert e["compile_message_type"] or e["compile_result"] == "Success"

    # R6: the generate window exists in research timing.
    windows = [w for w in seen if w.get("operation") == "workflow:generate"]
    assert windows, seen
    assert windows[0]["actor"] == "user" and windows[0]["actor_source"] == "explicit"


def test_run_flow_generate_window_absent_with_research_off(research_home, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    reset_research()
    seen = _record_windows(monkeypatch)
    project = tmp_path / "proj"
    project.mkdir()
    (project / "workflow_generator.py").write_text("print('no workflow')\n")
    _run_flow(str(project))
    assert not [w for w in seen if w.get("operation") == "workflow:generate"]


def test_generate_endpoint_and_cancel(rapp, monkeypatch, tmp_path):
    import routers.workflows as wf
    from services import workflow_submitter as ws

    proj_dir = rapp.home / "workflows" / "quickstart"
    proj_dir.mkdir(parents=True)
    (proj_dir / "workflow_generator.py").write_text("# gen\n")

    async def _projects(ws=None):
        return [{"project_id": "quickstart", "project_dir": str(proj_dir),
                 "has_generator": True, "generator_file": "workflow_generator.py"}]

    async def fake_exec(*cmd, **kw):
        class P:
            returncode = 1

            async def communicate(self):
                return (b"", f"Traceback: {EMAIL}\nValueError: bad".encode())

        return P()

    monkeypatch.setattr(wf, "discover_projects_async", _projects)
    monkeypatch.setattr(wf.asyncio, "create_subprocess_exec", fake_exec)

    async def _fake_cancel(d):
        return {"status": "cancelled", "output": "Removed 3 jobs"}

    monkeypatch.setattr(ws, "cancel_workflow", _fake_cancel)

    with rapp.client(STUDIO_CHANGE_TRACKING="0") as c:
        _grant(c)
        c.post("/api/workflows/projects/quickstart/generate", json={"args": []})
        import main

        run_dir = str(rapp.home / "workflows" / "quickstart" / "run0001")
        (rapp.home / "workflows" / "quickstart" / "run0001").mkdir()
        (rapp.home / "workflows" / "quickstart" / "run0001" / "braindump.yml").write_text(
            "pegasus_wf_name: quickstart\nwf_uuid: cancel-uuid-r\n")
        c.portal.call(lambda: main.db.upsert_workflow_run(
            run_id="cancel-uuid-r", name="quickstart", run_dir=run_dir, status="running"))
        assert c.post("/api/workflows/cancel-uuid-r/cancel").status_code == 200
        evs = wait_rows(lambda rs: rs if of_type(rs, "X-Workflow.Cancel") else None)

    gen = [e for e in of_type(evs, "X-Workflow.Generate") if payload(e).get("via") == "endpoint"]
    assert len(gen) == 1
    assert gen[0]["project_id"] == "quickstart"
    assert gen[0]["execution_result"] == "Error"
    assert gen[0]["initiator"] == "UserDirectAction"
    assert payload(gen[0])["exit_code"] == 1
    assert EMAIL not in json.dumps(gen[0])
    cancel = of_type(evs, "X-Workflow.Cancel")[0]
    assert payload(cancel)["run_id"] == "cancel-uuid-r"


def test_status_change_from_notification_engine(research_on, monkeypatch):
    from services import notification_engine as ne

    eng = ne.NotificationEngine()

    async def no_notify(**_k):
        return None

    monkeypatch.setattr(eng, "notify", no_notify)
    asyncio.run(eng._diff("run-42", "diamond", ne._RunState("running", 0, 10), "failed", 2, 10))
    asyncio.run(eng._diff("run-42", "diamond", ne._RunState("failed", 2, 10), "failed", 2, 10))
    evs = of_type(rows(), "X-Workflow.StatusChange")
    assert len(evs) == 1  # only on a change
    p = payload(evs[0])
    assert (p["run_id"], p["status"], p["prev_status"]) == ("run-42", "failed", "running")
    assert (p["failed_jobs"], p["total_jobs"]) == (2, 10)
    assert evs[0]["initiator"] == "ToolTimedEvent"


# --------------------------------------------------------------------------- bot / opencode


def _mock_bot(monkeypatch, handler):
    import routers.pegasus_bot as pb

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real(*args, **kwargs)

    monkeypatch.setattr(pb.httpx, "AsyncClient", factory)


def _bot_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/search"):
        return httpx.Response(200, json={
            "status": "success", "status_code": 200,
            "response": f"Try this. Questions? {EMAIL}",
            "provider": "openai", "model": "gpt-4o-mini"})
    return httpx.Response(200, json={"ok": True})


def test_bot_events(rapp, monkeypatch):
    monkeypatch.setenv("PEGASUS_BOT_SERVER_URL", "http://server.ai-bot:8000")
    _mock_bot(monkeypatch, _bot_handler)
    with rapp.client(STUDIO_CHANGE_TRACKING="0") as c:
        _grant(c)
        r = c.post("/api/pegasus-bot/search", json={
            "request_id": "bot-req-1", "user": RAW_USER, "cell_id": "cell-3",
            "cell_type": "code", "source": f"key = '{SK_ANT}'\nprint(key)",
            "outputs": [{"text": f"{RAW_USER} output"}], "problem_index": 2,
            "problem_label": "Problem 2", "notebook_context": f"all cells by {RAW_USER}",
        })
        assert r.status_code == 200
        r = c.post("/api/pegasus-bot/feedback", json={
            "request_id": "bot-req-1", "cell_id": "cell-3", "value": 1, "label": "helpful",
            "problem_label": "Problem 2", "latency_ms": 900, "ts_ms": 1_765_000_000_000,
            "feedback_source": "toolbar"})
        assert r.status_code == 200
        evs = wait_rows(lambda rs: rs if of_type(rs, "X-Bot.Feedback") else None)

    req = _one(evs, "X-Bot.Request")
    assert req["request_id"] == "bot-req-1"
    assert req["actor"] == "user" and req["initiator"] == "UserDirectAction"
    rp = payload(req)
    for dropped in ("user", "notebook_context", "outputs"):
        assert dropped not in rp, dropped
    assert rp["cell_id"] == "cell-3" and rp["problem_label"] == "Problem 2"
    assert rp["has_notebook_context"] is True

    resp = _one(evs, "X-Bot.Response")
    assert resp["parent_event_id"] == req["event_id"]
    assert resp["actor"] == "ai:pegasus-bot" and resp["initiator"] == "ToolReaction"
    sp = payload(resp)
    assert (sp["provider"], sp["model"], sp["http_status"]) == ("openai", "gpt-4o-mini", 200)

    fb = _one(evs, "X-Bot.Feedback")
    assert fb["request_id"] == "bot-req-1"
    assert fb["client_ts_ms"] == 1_765_000_000_000
    assert payload(fb)["value"] == 1 and payload(fb)["label"] == "helpful"

    flat = json.dumps(evs)
    for needle in (RAW_USER, SK_ANT, EMAIL):
        assert needle not in flat, needle


def test_opencode_activity_carries_no_payload(research_on):
    import routers.opencode as oc

    oc._end_activity(oc._begin_activity("POST", "session/ses_abc123XYZ/prompt_async"))
    oc._end_activity(oc._begin_activity("GET", "session/ses_abc123XYZ/message"))
    evs = of_type(rows(), "X-Chat.OpenCodeActivity")
    assert len(evs) == 1
    p = payload(evs[0])
    assert set(p) <= {"method", "route", "session_hash"}
    assert p["method"] == "POST"
    assert "ses_abc123XYZ" not in json.dumps(evs[0])


# --------------------------------------------------------------------------- robustness


def test_every_hook_survives_emit_raising(rapp, monkeypatch):
    import routers.chat as chat
    import routers.opencode as oc
    from services import notification_engine as ne
    from services.research import events, sources

    def boom(*_a, **_k):
        raise RuntimeError("emit exploded")

    monkeypatch.setattr(events, "emit", boom)
    if hasattr(sources, "emit"):
        monkeypatch.setattr(sources, "emit", boom)
    if hasattr(sources, "events"):
        monkeypatch.setattr(sources.events, "emit", boom)
    monkeypatch.setattr(events, "source_active", lambda *_a, **_k: True)
    monkeypatch.setattr(events, "active", lambda *_a, **_k: True)

    monkeypatch.setattr(chat, "_openai_dispatch", scripted_dispatch([
        {"tool_calls": [tool_call("call_x", "run_command", command="true")]},
        {"content": "still fine"},
    ]))
    monkeypatch.setenv("PEGASUS_BOT_SERVER_URL", "http://server.ai-bot:8000")
    _mock_bot(monkeypatch, _bot_handler)

    with rapp.client(STUDIO_CHANGE_TRACKING="0") as c:
        no_command_approval(c)
        text = chat_turn(c, "hi", request_id="req-boom", conversation_id="conv-boom")
        assert "still fine" in text
        assert c.post("/api/pegasus-bot/search", json={"request_id": "r", "source": "x"}
                      ).status_code == 200
        assert c.post("/api/pegasus-bot/feedback", json={"request_id": "r", "value": 1}
                      ).status_code == 200
        oc._end_activity(oc._begin_activity("POST", "session/s1/prompt_async"))

    eng = ne.NotificationEngine()

    async def no_notify(**_k):
        return None

    eng.notify = no_notify  # type: ignore[method-assign]
    asyncio.run(eng._diff("run-1", "x", ne._RunState("running", 0, 1), "failed", 1, 1))
    time.sleep(0)  # nothing raised
