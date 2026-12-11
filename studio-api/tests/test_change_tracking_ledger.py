"""Claim ledger + attribution policy (services/change_tracking/ledger.py) and
the chat tool hook that feeds it (routers/chat.py `_change_claim`)."""

from __future__ import annotations

import asyncio
import os
import time
import types

import httpx
import pytest

from services.change_tracking import ledger as L


class _Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def time(self) -> float:
        return self.t


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A workspace whose projects root is <tmp>/workflows, tracking on, a
    controllable clock and an empty ledger."""
    home = tmp_path / "home"
    (home / "workflows" / "proj" / "sub").mkdir(parents=True)
    (home / "workflows" / "other").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("STUDIO_WORKSPACE_DIR", str(home))
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.delenv("STUDIO_CHANGE_TRACKING_CLAIM_GRACE_S", raising=False)
    monkeypatch.delenv("STUDIO_CHANGE_TRACKING_BOT_WINDOW_S", raising=False)
    clock = _Clock()
    monkeypatch.setattr(L, "time", types.SimpleNamespace(time=clock.time))
    # No live terminals unless a test adds them.
    from services import terminal_sessions

    monkeypatch.setattr(terminal_sessions, "_sessions", {})
    L.ledger.clear()
    yield types.SimpleNamespace(
        root=os.path.realpath(home / "workflows"), home=str(home), clock=clock
    )
    L.ledger.clear()


def _p(ws, *parts: str) -> str:
    return os.path.join(ws.root, *parts)


# --- claim scopes and time windows -------------------------------------------


def test_point_claim_valid_pre_and_post(ws):
    t = ws.clock.t
    L.ledger.claim([_p(ws, "proj", "a.txt")], actor="user")
    att = L.Attribution("user", "explicit", None)
    assert L.ledger.match("proj", "a.txt", t) == att
    assert L.ledger.match("proj", "a.txt", t - L.PRE_S) == att
    assert L.ledger.match("proj", "a.txt", t + L.post_s()) == att
    assert L.ledger.match("proj", "a.txt", t - L.PRE_S - 0.01) is None
    assert L.ledger.match("proj", "a.txt", t + L.post_s() + 0.01) is None


def test_hook_claim_looks_further_back(ws):
    t = ws.clock.t
    L.ledger.claim([_p(ws, "proj", "nb.ipynb")], actor="user", actor_source="hook")
    assert L.ledger.match("proj", "nb.ipynb", t - 4.9).actor_source == "hook"
    assert L.ledger.match("proj", "nb.ipynb", t - 5.1) is None


def test_grace_env_is_read(ws, monkeypatch):
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_CLAIM_GRACE_S", "20")
    t = ws.clock.t
    L.ledger.claim([_p(ws, "proj", "a.txt")], actor="user")
    assert L.ledger.match("proj", "a.txt", t + 19) is not None


def test_directory_claim_covers_subtree_not_siblings(ws):
    t = ws.clock.t
    L.ledger.claim([_p(ws, "proj", "sub")], actor="user")
    assert L.ledger.match("proj", "sub/x/y.txt", t) is not None
    assert L.ledger.match("proj", "sub", t) is not None
    assert L.ledger.match("proj", "subway.txt", t) is None
    assert L.ledger.match("other", "sub/x", t) is None


def test_paths_outside_projects_and_relative_paths_are_ignored(ws):
    t = ws.clock.t
    L.ledger.claim(
        [os.path.join(ws.home, "data", "x.csv"), "proj/a.txt", ""], actor="user"
    )
    assert L.ledger.match("proj", "a.txt", t) is None
    assert L.ledger._claims == []


def test_claim_on_projects_root_or_ancestor_covers_every_project(ws):
    t = ws.clock.t
    L.ledger.claim([ws.home], actor="user")
    m = L.ledger.match("other", "anything.py", t)
    assert m is not None and m.actor == "user"
    assert L.ledger._claims[0].project_id is None


def test_symlinked_path_is_normalized(ws, tmp_path):
    link = tmp_path / "link"
    os.symlink(_p(ws, "proj"), link)
    L.ledger.claim([str(link / "f.txt")], actor="user")
    assert L.ledger.match("proj", "f.txt", ws.clock.t) is not None


def test_window_covers_open_duration_then_grace(ws):
    start = ws.clock.t
    with L.ledger.window([_p(ws, "proj")], actor="user"):
        assert L.ledger.has_open_window("proj")
        assert not L.ledger.has_open_window("other")
        ws.clock.t += 400  # a long clone
        assert L.ledger.match("proj", "deep/file", ws.clock.t).actor == "user"
    end = ws.clock.t
    assert not L.ledger.has_open_window("proj")
    assert L.ledger.match("proj", "deep/file", start - L.PRE_S) is not None
    assert L.ledger.match("proj", "deep/file", end + L.post_s()) is not None
    assert L.ledger.match("proj", "deep/file", end + L.post_s() + 0.1) is None


def test_all_projects_window(ws):
    with L.ledger.window(None, actor="ai:pegasus-chat", session_id="r1", all_projects=True):
        assert L.ledger.has_open_window("whatever")
        assert L.ledger.match("other", "x", ws.clock.t) == L.Attribution(
            "ai:pegasus-chat", "explicit", "r1"
        )


def test_window_closes_on_exception(ws):
    with pytest.raises(RuntimeError):
        with L.ledger.window([_p(ws, "proj")], actor="user"):
            raise RuntimeError("boom")
    assert not L.ledger.has_open_window("proj")


def test_specific_beats_broad_and_ties_go_to_most_recent(ws):
    t = ws.clock.t
    L.ledger.claim([_p(ws, "proj", "a.txt")], actor="user")
    ws.clock.t += 1
    with L.ledger.window(None, actor="ai:pegasus-chat", all_projects=True):
        # The broad window is newer but less specific.
        assert L.ledger.match("proj", "a.txt", t + 1).actor == "user"
        ws.clock.t += 1
        L.ledger.claim([_p(ws, "proj", "a.txt")], actor="ai:x")
        assert L.ledger.match("proj", "a.txt", t + 2).actor == "ai:x"


def test_prune_drops_old_claims_and_activity(ws):
    L.ledger.claim([_p(ws, "proj", "a")], actor="user")
    L.ledger.record_bot_search()
    L.ledger.prune(ws.clock.t + L.RETAIN_S - 1)
    assert len(L.ledger._claims) == 1
    L.ledger.prune(ws.clock.t + L.RETAIN_S + L.activity_window_s() + 1)
    assert L.ledger._claims == []
    assert L.ledger._activity == {}


def test_disabled_is_a_noop(ws, monkeypatch):
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "0")
    L.ledger.claim([_p(ws, "proj", "a")], actor="user")
    with L.ledger.window([_p(ws, "proj")], actor="user"):
        assert not L.ledger.has_open_window("proj")
    L.ledger.record_bot_search()
    assert L.ledger._claims == [] and L.ledger._activity == {}


def test_safe_helpers_never_raise(ws, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("tracker broken")

    monkeypatch.setattr(L, "_scopes", boom)
    L.claim_safely([_p(ws, "proj", "a")], actor="user")
    with L.window_safely([_p(ws, "proj")], actor="user"):
        pass
    # Missing actor: a caller bug, still never an exception on the request path.
    with L.window_safely([_p(ws, "proj")]):
        pass
    # The body's own exception still propagates.
    monkeypatch.setattr(L, "_scopes", lambda paths: [("proj", "")])
    with pytest.raises(ValueError):
        with L.window_safely([_p(ws, "proj")], actor="user"):
            raise ValueError("body")


# --- activity --------------------------------------------------------------


def test_recent_activity_window(ws):
    t = ws.clock.t
    L.ledger.record_activity("ai:opencode")
    assert L.ledger.recent_activity("ai:opencode", t + 119)
    assert not L.ledger.recent_activity("ai:opencode", t + 121)
    assert not L.ledger.recent_activity("ai:opencode", t - 5)  # before it
    assert not L.ledger.recent_activity("ai:other", t)


def test_activity_span_covers_its_duration(ws):
    t = ws.clock.t
    tok = L.ledger.begin_activity("ai:opencode")
    ws.clock.t += 600
    assert L.ledger.recent_activity("ai:opencode", t + 500)
    L.ledger.end_activity(tok)
    assert L.ledger.recent_activity("ai:opencode", t + 600 + 119)
    assert not L.ledger.recent_activity("ai:opencode", t + 600 + 121)


# --- attribute(): the precedence -----------------------------------------------


def _tool_terminal(monkeypatch, sessions):
    from services import terminal_sessions

    fake = {}
    for sid, typ, created, attached in sessions:
        fake[sid] = types.SimpleNamespace(
            id=sid, type=typ, label=typ, created=created, closed=False,
            attached=attached,
        )
    monkeypatch.setattr(terminal_sessions, "_sessions", fake)
    monkeypatch.setattr(terminal_sessions, "meta", lambda s: {
        "id": s.id, "type": s.type, "label": s.label, "created": s.created,
        "attached": s.attached,
    })


def test_attribute_explicit_specific_wins_over_everything(ws):
    t = ws.clock.t
    L.ledger.record_bot_search()
    L.ledger.claim([_p(ws, "proj", "nb.ipynb")], actor="user", actor_source="hook")
    L.ledger.claim([_p(ws, "proj", "nb.ipynb")], actor="ai:pegasus-chat", session_id="r")
    assert L.attribute("proj", "nb.ipynb", t) == L.Attribution("ai:pegasus-chat", "explicit", "r")


def test_attribute_bot_beats_hook_for_notebooks_only(ws):
    t = ws.clock.t
    L.ledger.record_bot_search()
    ws.clock.t += 30
    L.ledger.claim([_p(ws, "proj", "nb.ipynb"), _p(ws, "proj", "a.py")],
                   actor="user", actor_source="hook")
    assert L.attribute("proj", "nb.ipynb", t + 30) == L.Attribution("ai:pegasus-bot", "inferred")
    assert L.attribute("proj", "a.py", t + 30) == L.Attribution("user", "hook")


def test_attribute_bot_window_expires(ws):
    t = ws.clock.t
    L.ledger.record_bot_search()
    assert L.attribute("proj", "nb.ipynb", t + 121) == L.UNKNOWN


def test_attribute_hook_beats_broad_window(ws):
    t = ws.clock.t
    with L.ledger.window(None, actor="ai:pegasus-chat", all_projects=True):
        L.ledger.claim([_p(ws, "proj", "a.py")], actor="user", actor_source="hook")
        assert L.attribute("proj", "a.py", t).actor_source == "hook"
        assert L.attribute("proj", "b.py", t).actor == "ai:pegasus-chat"


def test_attribute_bot_beats_broad_window_for_notebook(ws):
    t = ws.clock.t
    L.ledger.record_bot_search()
    with L.ledger.window(None, actor="ai:pegasus-chat", all_projects=True):
        assert L.attribute("proj", "x.ipynb", t).actor == "ai:pegasus-bot"


def test_attribute_broad_window_beats_opencode_and_terminals(ws, monkeypatch):
    t = ws.clock.t
    _tool_terminal(monkeypatch, [("t1", "tool:claude", int(t) - 10, 1)])
    L.ledger.record_activity("ai:opencode")
    with L.ledger.window([_p(ws, "proj")], actor="user"):
        assert L.attribute("proj", "a.py", t) == L.Attribution("user", "explicit")


def test_attribute_opencode_beats_terminals(ws, monkeypatch):
    t = ws.clock.t
    _tool_terminal(monkeypatch, [("t1", "tool:claude", int(t) - 10, 1)])
    L.ledger.record_activity("ai:opencode")
    assert L.attribute("proj", "a.py", t + 10) == L.Attribution("ai:opencode", "inferred")


def test_attribute_ai_terminal_beats_bash(ws, monkeypatch):
    t = ws.clock.t
    _tool_terminal(monkeypatch, [
        ("b1", "bash", int(t) - 100, 1),
        ("t1", "tool:codex", int(t) - 50, 0),
    ])
    assert L.attribute("proj", "a.py", t) == L.Attribution("ai:codex", "inferred", "t1")


def test_attribute_bash_terminal_is_user_inferred(ws, monkeypatch):
    t = ws.clock.t
    _tool_terminal(monkeypatch, [
        ("b1", "bash", int(t) - 100, 0),
        ("b2", "bash", int(t) - 200, 1),  # attached wins over more recent
    ])
    assert L.attribute("proj", "a.py", t) == L.Attribution("user", "inferred", "b2")


def test_attribute_ignores_closed_and_later_terminals(ws, monkeypatch):
    from services import terminal_sessions

    t = ws.clock.t
    _tool_terminal(monkeypatch, [
        ("b1", "bash", int(t) - 100, 1),
        ("t9", "tool:claude", int(t) + 60, 1),  # opened after the change
    ])
    terminal_sessions._sessions["b1"].closed = True
    assert L.attribute("proj", "a.py", t) == L.UNKNOWN


def test_attribute_terminal_failure_is_skipped(ws, monkeypatch):
    from services import terminal_sessions

    def boom():
        raise RuntimeError("dict changed size during iteration")

    monkeypatch.setattr(terminal_sessions, "list_sessions", boom)
    assert L.attribute("proj", "a.py", ws.clock.t) == L.UNKNOWN


def test_attribute_unknown_and_never_raises(ws, monkeypatch):
    assert L.attribute("proj", "a.py", ws.clock.t) == L.UNKNOWN

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(L.ledger, "match", boom)
    assert L.attribute("proj", "a.py", ws.clock.t) == L.UNKNOWN


# --- chat `_change_claim` --------------------------------------------------------


@pytest.fixture
def chat_ws(ws, monkeypatch):
    from routers import chat

    monkeypatch.setattr(chat, "WORKSPACE_ROOT", ws.home)
    return chat


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "create_directory"])
def test_change_claim_path_tools(chat_ws, ws, tool):
    with chat_ws._change_claim(tool, {"path": "workflows/proj/a.py"}, "req-1"):
        assert L.attribute("proj", "a.py", ws.clock.t) == L.Attribution(
            "ai:pegasus-chat", "explicit", "req-1"
        )
        # Path-specific: a sibling is not claimed.
        assert L.attribute("proj", "b.py", ws.clock.t) == L.UNKNOWN


def test_change_claim_absolute_path(chat_ws, ws):
    with chat_ws._change_claim("write_file", {"path": _p(ws, "other", "x")}, "r"):
        assert L.attribute("other", "x", ws.clock.t).actor == "ai:pegasus-chat"


def test_change_claim_edit_blocks_claims_every_path(chat_ws, ws):
    args = {"edits": [
        {"path": "workflows/proj/a.py", "old": "x", "new": "y"},
        {"path": _p(ws, "other", "b.py"), "old": "x", "new": "y"},
        {"bogus": 1},
        "not-a-dict",
    ]}
    with chat_ws._change_claim("edit_blocks", args, "r2"):
        assert L.attribute("proj", "a.py", ws.clock.t).session_id == "r2"
        assert L.attribute("other", "b.py", ws.clock.t).session_id == "r2"


def test_change_claim_run_command_is_all_projects(chat_ws, ws):
    with chat_ws._change_claim("run_command", {"command": "mv a b"}, "r3"):
        assert L.ledger.has_open_window("other")
        att = L.attribute("proj", "anything", ws.clock.t)
        assert att == L.Attribution("ai:pegasus-chat", "explicit", "r3")
    assert not L.ledger.has_open_window("other")


@pytest.mark.parametrize("name,args", [
    ("read_file", {"path": "workflows/proj/a.py"}),
    ("list_workflow_projects", {}),
    ("write_file", {}),
    ("write_file", {"path": 42}),
    ("edit_blocks", {"edits": "nope"}),
])
def test_change_claim_no_claim(chat_ws, ws, name, args):
    with chat_ws._change_claim(name, args, "r"):
        pass
    assert L.ledger._claims == []


def test_change_claim_never_raises(chat_ws, monkeypatch):
    monkeypatch.setattr(chat_ws, "_tool_paths", lambda *a: (_ for _ in ()).throw(RuntimeError()))
    with chat_ws._change_claim("write_file", {"path": "x"}, "r"):
        pass


def test_run_tool_gated_claims_during_execution(chat_ws, ws, monkeypatch):
    """The claim is open exactly while the tool runs, under the turn's id."""
    seen = {}

    async def fake_exec(name, args, scope=None):
        seen["att"] = L.attribute("proj", "new.py", ws.clock.t)
        return "ok"

    monkeypatch.setattr(chat_ws, "_execute_tool", fake_exec)

    async def go():
        return [ev async for ev in chat_ws._run_tool_gated(
            "write_file",
            {"_call_id": "c1", "path": "workflows/proj/new.py", "content": "x"},
            request_id="turn-7",
            require_approval=False,
        )]

    events = asyncio.run(go())
    assert events[-1]["_final_result"].text == "ok"
    # The call id rides along, so each tool call's writes are their own commit.
    assert seen["att"] == L.Attribution("ai:pegasus-chat", "explicit", "turn-7",
                                        tool_call_id="c1")
    assert not any(c.end is None for c in L.ledger._claims)


# --- inference signals recorded by the proxies -----------------------------------


@pytest.fixture
def tracking_on(monkeypatch):
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    L.ledger.clear()
    yield
    L.ledger.clear()


def _mock(monkeypatch, module, handler):
    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real(*args, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)


@pytest.mark.parametrize("path,status,recorded", [
    ("search", 200, True),
    ("search", 500, False),
    ("feedback", 200, False),
])
def test_bot_search_is_recorded_only_on_success(
    client, monkeypatch, tracking_on, path, status, recorded
):
    import routers.pegasus_bot as pb

    _mock(monkeypatch, pb, lambda req: httpx.Response(status, json={}))
    res = client.post(f"/api/pegasus-bot/{path}", json={})
    assert res.status_code == status
    assert L.ledger.recent_bot_search(time.time()) is recorded


@pytest.mark.parametrize("method,path,recorded", [
    ("POST", "session/abc/message", True),
    ("POST", "session", False),
    ("GET", "session/abc/message", False),
    ("POST", "config", False),
])
def test_opencode_session_post_records_activity(
    client, monkeypatch, tracking_on, method, path, recorded
):
    import routers.opencode as oc

    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "pw")
    monkeypatch.delenv("STUDIO_OPENCODE_PORT", raising=False)
    class _Unread(httpx.AsyncByteStream):
        # The proxy streams the reply (aiter_raw), so the mock's body must be
        # an unread async stream, as in tests/test_opencode_proxy.py.
        async def __aiter__(self):
            yield b"{}"

    _mock(monkeypatch, oc, lambda req: httpx.Response(200, stream=_Unread()))
    res = client.request(method, f"/api/opencode/{path}", content=b"{}")
    assert res.status_code == 200 and res.content == b"{}"
    assert L.ledger.recent_activity("ai:opencode", time.time()) is recorded
    # The span is closed once the reply has been relayed.
    assert all(s.end is not None for q in L.ledger._activity.values() for s in q)


def test_opencode_span_closed_when_send_fails_unexpectedly(monkeypatch, tracking_on):
    """An exception other than httpx's own (a cancelled request) must not
    leave the activity span open, crediting every unclaimed change to the
    agent until MAX_ACTIVITY_OPEN_S."""
    import routers.opencode as oc
    from fastapi.testclient import TestClient

    import main

    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "pw")
    monkeypatch.delenv("STUDIO_OPENCODE_PORT", raising=False)

    def boom(req):
        raise RuntimeError("not an httpx error")

    _mock(monkeypatch, oc, boom)
    with TestClient(main.app, raise_server_exceptions=False) as c:
        res = c.post("/api/opencode/session/abc/prompt_async", content=b"{}")
    assert res.status_code == 500
    spans = [s for q in L.ledger._activity.values() for s in q]
    assert spans and all(s.end is not None for s in spans)


def test_claims_are_bucketed_by_project(ws):
    t = ws.clock.t
    L.ledger.claim([_p(ws, "proj", "a.py")], actor="user")
    L.ledger.claim([_p(ws, "other", "a.py")], actor="ai:pegasus-chat", session_id="r")
    with L.ledger.window(None, actor="ai:x", all_projects=True):
        assert set(L.ledger._buckets) == {"proj", "other", None}
        assert L.ledger.match("proj", "a.py", t) == L.Attribution("user", "explicit")
        assert L.ledger.match("other", "a.py", t).actor == "ai:pegasus-chat"
        # Another project sees only the all-projects bucket.
        assert L.ledger.match("third", "a.py", t).actor == "ai:x"
        assert L.ledger.has_open_window("third")
    # Pruning drops emptied buckets.
    L.ledger.prune(t + 100_000)
    assert L.ledger._buckets == {}


def test_attribute_uses_a_terminal_snapshot_when_given(ws, monkeypatch):
    """Off the loop the worker passes a snapshot taken on the loop; the live
    session dict is then not read at all."""
    from services import terminal_sessions

    t = ws.clock.t

    def boom():
        raise AssertionError("live sessions read off-loop")

    monkeypatch.setattr(terminal_sessions, "list_sessions", boom)
    snap = [("bash", {"id": "b1", "type": "bash", "created": t - 10, "attached": 1})]
    assert L.attribute("proj", "a.py", t, terminals=snap) == \
        L.Attribution("user", "inferred", "b1")
    later = [("bash", {"id": "b2", "type": "bash", "created": t + 60, "attached": 1})]
    assert L.attribute("proj", "a.py", t, terminals=later) == L.UNKNOWN


@pytest.mark.parametrize("body,expected", [
    ({"request_id": "bot-req-1", "source": "x"}, "bot-req-1"),
    ({"source": "x"}, None),
    ({"request_id": 7}, None),
    ({"request_id": "r" * 201}, None),
])
def test_bot_search_keeps_the_request_id(client, monkeypatch, tracking_on, body, expected):
    """The relayed toolbar request id is kept on the bot's activity, so a
    notebook change credited to the bot joins to the bot server's record."""
    import routers.pegasus_bot as pb

    _mock(monkeypatch, pb, lambda req: httpx.Response(200, json={}))
    assert client.post("/api/pegasus-bot/search", json=body).status_code == 200
    span = L.ledger.match_activity(L.BOT_ACTOR, time.time())
    assert span is not None and span.session_id == expected


def test_bot_attribution_names_the_latest_request(ws):
    t = ws.clock.t
    L.ledger.record_bot_search(request_id="older")
    ws.clock.t += 10
    L.ledger.record_bot_search(request_id="newer")
    att = L.attribute("proj", "analysis.ipynb", t + 11)
    assert att == L.Attribution(L.BOT_ACTOR, "inferred", "newer")
    # Not a notebook: the bot is not credited.
    assert L.attribute("proj", "a.py", t + 11).actor == "unknown"


def test_claims_carry_tool_call_and_restore_source(ws):
    t = ws.clock.t
    with L.ledger.window([_p(ws, "proj", "a.py")], actor="ai:pegasus-chat",
                         session_id="turn-1", tool_call_id="call_9"):
        pass
    L.ledger.claim([_p(ws, "proj", "b.py")], actor="user",
                   operation="restore", restore_source="f" * 40)
    a = L.attribute("proj", "a.py", t)
    b = L.attribute("proj", "b.py", t)
    assert (a.session_id, a.tool_call_id, a.operation) == ("turn-1", "call_9", None)
    assert (b.operation, b.restore_source, b.tool_call_id) == ("restore", "f" * 40, None)
