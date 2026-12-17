"""Feature-usage and chat-friction counters (#729)."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from services import usage_telemetry as ut


@pytest.fixture
def db(tmp_path):
    from db import Database

    d = Database(str(tmp_path / "c.db"))
    asyncio.run(d.connect())
    yield d
    asyncio.run(d.close())


def _rows(path):
    con = sqlite3.connect(path)
    try:
        return [
            (m, json.loads(labels), n)
            for m, labels, n in con.execute("SELECT metric, labels, n FROM usage_counts")
        ]
    finally:
        con.close()


# --- what the browser may count ----------------------------------------------


@pytest.mark.parametrize("metric,labels,ok", [
    ("studio.feature.uses", {"feature": "notebooks", "action": "opened"}, True),
    ("studio.feature.uses", {"feature": "dag_viewer", "action": "opened"}, True),
    ("studio.feature.uses", {"feature": "examples", "action": "opened"}, True),
    ("studio.feature.uses", {"feature": "examples", "action": "added"}, False),
    ("studio.chat.friction", {"event": "turn_error", "kind": "ProviderAuthError"}, True),
    ("studio.chat.friction", {"event": "resend", "kind": "none"}, True),
    # Counted server-side; the browser must not be able to inflate them.
    ("studio.feature.uses", {"feature": "image_build", "action": "succeeded"}, False),
    ("studio.chat.friction", {"event": "stopped", "kind": "none"}, False),
    ("studio.workflows.run_button", {"outcome": "succeeded", "stage": "none"}, False),
    ("studio.feature.uses", {"feature": "notebooks"}, False),
    ("studio.feature.uses", {"feature": "notebooks", "action": "opened", "x": "y"}, False),
    ("made.up", {}, False),
])
def test_client_events_are_allowlisted(metric, labels, ok):
    assert ut.client_event_ok(metric, labels) is ok


def test_usage_endpoint_counts_an_allowed_event(client, tmp_db):
    r = client.post("/api/usage/event", json={
        "metric": "studio.chat.friction",
        "labels": {"event": "turn_error", "kind": "APIError"},
    })
    assert r.status_code == 204
    assert _rows(tmp_db) == [
        ("studio.chat.friction", {"event": "turn_error", "kind": "APIError"}, 1),
    ]


def test_usage_endpoint_refuses_anything_else(client, tmp_db):
    r = client.post("/api/usage/event", json={
        "metric": "studio.chat.friction",
        "labels": {"event": "stopped", "kind": "none"},
    })
    assert r.status_code == 400
    assert _rows(tmp_db) == []


# --- chat friction from the proxied path ---------------------------------------


def test_chat_turn_reads_only_the_path(db, monkeypatch):
    monkeypatch.setattr(ut, "_db", db)

    async def go():
        ut.chat_turn("session/ses_1/prompt_async", "POST")
        ut.chat_turn("session/ses_1/prompt_async", "POST")
        ut.chat_turn("session/ses_2/prompt_async", "POST")
        ut.chat_turn("session/ses_2/abort", "POST")
        ut.chat_turn("session/ses_3/message", "GET")  # reading, not sending
        ut.chat_turn("event", "GET")
        ut.chat_turn("session/ses_4/permissions/p1", "POST")
        await asyncio.gather(*list(ut._pending))
        return await db.chat_session_sizes(), await db.usage_counts()

    sizes, counts = asyncio.run(go())
    assert sizes == {"1": 1, "2-5": 1}
    assert counts == [{
        "metric": "studio.chat.friction",
        "labels": {"event": "stopped", "kind": "none"},
        "n": 1,
    }]


def test_session_sizes_bucket_and_always_name_every_bucket(db):
    async def go():
        for _ in range(7):
            await db.bump_chat_session("long")
        for _ in range(3):
            await db.bump_chat_session("mid")
        await db.bump_chat_session("once")
        await db.bump_chat_session("once-again")
        return await db.chat_session_sizes()

    sizes = asyncio.run(go())
    assert sizes == {"1": 2, "2-5": 1, "6+": 1}
    assert ut.session_points({"1": 2}) == [
        ({"user_messages": "1"}, 2),
        ({"user_messages": "2-5"}, 0),
        ({"user_messages": "6+"}, 0),
    ]


def test_collect_sends_sessions_and_counters(db, tmp_path, monkeypatch):
    from services import workflow_scanner as ws

    monkeypatch.setattr(ws, "project_roots", lambda: [str(tmp_path)])

    async def go():
        await db.bump_chat_session("s")
        await ut.count(db, "studio.feature.uses", feature="examples", action="added")
        await ut.count(db, "studio.chat.friction", event="resend", kind="none")
        return {m["name"] for m in await ut.collect(db, now_ns=1)}

    names = asyncio.run(go())
    assert {"studio.chat.sessions", "studio.feature.uses", "studio.chat.friction"} <= names


# --- server-side call sites ----------------------------------------------------


def _capture(monkeypatch):
    calls = []
    monkeypatch.setattr(ut, "feature", lambda name, action: calls.append((name, action)))
    return calls


def test_image_build_counts_start_and_outcome(monkeypatch):
    from services import image_builder

    calls = _capture(monkeypatch)

    async def fake(**kwargs):
        yield 'data: {"phase": "build"}\n\n'
        yield 'data: {"status": "error", "image": "x.sif", "error": "boom"}\n\n'

    monkeypatch.setattr(image_builder, "_stream_build", fake)

    async def go():
        return [c async for c in image_builder.stream_build(project_id="p")]

    assert len(asyncio.run(go())) == 2
    assert calls == [("image_build", "started"), ("image_build", "failed")]


def test_image_build_abandoned_midway_is_interrupted(monkeypatch):
    from services import image_builder

    calls = _capture(monkeypatch)

    async def fake(**kwargs):
        yield 'data: {"phase": "build"}\n\n'
        yield 'data: {"status": "success", "image": "x.sif", "pushed": false}\n\n'

    monkeypatch.setattr(image_builder, "_stream_build", fake)

    async def go():
        gen = image_builder.stream_build(project_id="p")
        await gen.__anext__()
        await gen.aclose()

    asyncio.run(go())
    assert calls == [("image_build", "started"), ("image_build", "interrupted")]


def test_opening_a_terminal_counts_its_kind(client, monkeypatch):
    from services import terminal_sessions as ts

    calls = _capture(monkeypatch)
    monkeypatch.setattr(ts, "create", lambda **kw: object())
    monkeypatch.setattr(ts, "meta", lambda s: {"id": "t1"})
    assert client.post("/api/terminals", json={"type": "bash"}).status_code == 200
    assert calls == [("terminal", "bash")]


def test_annex_shutdown_counts_only_on_success(client, monkeypatch):
    import routers.provisioning as prov

    calls = []
    monkeypatch.setattr(prov, "_count_feature", lambda n, a: calls.append((n, a)))
    monkeypatch.setattr(prov.site_config, "deployment", lambda: "hosted")

    async def ok():
        return {"ok": True}

    async def fail():
        return {"ok": False, "error": "no"}

    monkeypatch.setattr(prov.annex, "shutdown", fail)
    assert client.post("/api/provisioning/annex/shutdown").status_code == 502
    monkeypatch.setattr(prov.annex, "shutdown", ok)
    assert client.post("/api/provisioning/annex/shutdown").status_code == 200
    assert calls == [("annex", "shutdown")]
