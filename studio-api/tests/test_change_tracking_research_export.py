"""ProgSnap2 export (plan §2.13, owner C), driven through the frozen CLI:
``python -m services.research export --out DIR …``.

A small real session is recorded first (private tracker in research mode,
as in the worker tests), plus a few chat/bot events emitted directly, then
exported and read back as CSV.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

pytest.importorskip("services.research.events")
pytest.importorskip("services.research.export")

from services.research import events  # noqa: E402

from tests.research_support import (  # noqa: E402
    EMAIL,
    FILE_EVENT_TYPES,
    FIXTURES,
    MAIN_TABLE_COLUMNS,
    RAW_USER,
    assert_no_leaks,
    metadata,
    ordered,
    read_csv,
    research_home,  # noqa: F401  (fixture)
    run_cli,
)
from tests.test_change_tracking_research_worker import (  # noqa: E402
    put,
    run_research,
    rws,  # noqa: F401  (fixture)
    seed,
)

TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}$")
UTIL_V1 = f"def helper():\n    # maintainer: {EMAIL}\n    return 2\n"


def _record_session(ws: Path) -> dict:
    """lab1: baseline (main.py) → user util.py → AI ai.py, with chat and bot
    events around the AI write. Returns ids the tests need."""
    from services.change_tracking import store
    from services.change_tracking.ledger import claim_safely, window_safely

    seed(ws, "lab1", {"main.py": "print('main')\n"})
    out: dict = {}

    async def body(tracker, db):
        await tracker.flush("lab1")
        claim_safely([str(ws / "lab1" / "util.py")], actor="user", actor_source="explicit")
        put(tracker, ws, "lab1", "util.py", UTIL_V1, "create")
        await asyncio.sleep(0.4)
        await tracker.flush("lab1")

        um = events.emit("X-Chat.UserMessage", source="chat", actor="user",
                         initiator="UserDirectAction", request_id="req-exp-1",
                         conversation_id="conv-exp-1",
                         payload={"engine": "builtin", "content": "please add ai.py"})
        tc = events.emit("X-Chat.ToolCall", source="chat", actor="ai:pegasus-chat",
                         initiator="ToolReaction", request_id="req-exp-1",
                         conversation_id="conv-exp-1", parent_event_id=um,
                         payload={"tool": "write_file", "call_id": "call_1"})
        with window_safely([str(ws / "lab1" / "ai.py")], actor="ai:pegasus-chat",
                           actor_source="explicit", session_id="req-exp-1",
                           conversation_id="conv-exp-1"):
            put(tracker, ws, "lab1", "ai.py", "x = 1\ny = 2\n", "create")
        events.emit("X-Chat.ToolResult", source="chat", actor="ai:pegasus-chat",
                    initiator="ToolReaction", request_id="req-exp-1",
                    conversation_id="conv-exp-1", parent_event_id=tc,
                    payload={"tool": "write_file", "call_id": "call_1", "ok": True})
        events.emit("X-Bot.Request", source="bot", actor="user", initiator="UserDirectAction",
                    request_id="bot-req-1", payload={"cell_id": "cell-3"})
        await asyncio.sleep(0.4)
        await tracker.flush("lab1")
        out["head"] = await store.head("lab1")
        out["user_message"] = um

    run_research(ws, body)
    return out


@pytest.fixture
def session(rws, monkeypatch):
    monkeypatch.setenv("STUDY_EXPORT_KEY", "export-key-one")
    info = _record_session(rws)
    info["ws"] = rws
    return info


def _export(tmp_path: Path, name: str, *args: str, env: dict | None = None,
            expect: int | None = 0) -> tuple[Path, subprocess.CompletedProcess]:
    out = tmp_path / name
    r = run_cli("export", "--out", str(out), *args, env=env)
    if expect is not None:
        assert r.returncode == expect, (r.returncode, r.stdout, r.stderr)
    return out, r


# --------------------------------------------------------------------------- layout


def test_layout_headers_and_metadata(session, tmp_path):
    out, _ = _export(tmp_path, "ds")
    for f in ("README.txt", "DatasetMetadata.csv", "MainTable.csv", "X-Export.json"):
        assert (out / f).is_file(), f
    assert (out / "CodeStates" / "empty").is_dir()
    assert not (out / "LinkTables" / "X-BotRequest.csv").exists()  # no --bot-jsonl

    header, table = read_csv(out / "MainTable.csv")
    assert header == MAIN_TABLE_COLUMNS
    assert table

    meta = metadata(out)
    assert meta["Version"] == "6"
    assert meta["IsEventOrderingConsistent"].lower() == "true"
    assert meta["EventOrderScope"] == "Restricted"
    assert meta["EventOrderScopeColumns"] == "SubjectID"
    assert meta["CodeStateRepresentation"] == "Directory"
    assert meta["X-StudyID"] == "default"
    assert "X-ResearchSchemaVersion" in meta and "X-ExportedAt" in meta

    readme = (out / "README.txt").read_text()
    assert "PLACEHOLDER" in readme
    for col in header:
        if col.startswith("X-"):
            assert col in readme, col
    json.loads((out / "X-Export.json").read_text())

    subjects = {r["SubjectID"] for r in table}
    assert len(subjects) == 1 and next(iter(subjects)).startswith("s_")
    for r in table:
        assert r["EventID"] and r["EventType"]
        assert TS_RE.match(r["ServerTimestamp"]), r["ServerTimestamp"]
        assert r["ServerTimezone"] == "+0000"
        assert "Studio" in r["ToolInstances"]
        if r["ProjectID"]:
            assert r["ProjectID"].startswith("proj_") and "lab1" not in r["ProjectID"]
        assert r["X-StudyID"] == "default"
        json.loads(r["X-Payload"] or "{}")

    orders = [int(r["Order"]) for r in table]
    assert len(set(orders)) == len(orders)
    by_order = sorted(table, key=lambda r: int(r["Order"]))
    stamps = [r["ServerTimestamp"] for r in by_order]
    assert stamps == sorted(stamps)

    types = {r["EventType"] for r in table}
    assert {"Session.Start", "X-CodeState.Baseline", "File.Create", "X-Chat.UserMessage",
            "X-Chat.ToolCall", "X-Chat.ToolResult"} <= types

    ai = next(r for r in table if r["EventType"] == "File.Create" and r["CodeStateSection"] == "ai.py")
    assert ai["X-Actor"] == "ai:pegasus-chat" and ai["EventInitiator"] == "ToolReaction"
    assert ai["X-RequestID"].startswith("req_") and ai["X-ConversationID"].startswith("conv_")
    um = next(r for r in table if r["EventType"] == "X-Chat.UserMessage")
    assert um["X-RequestID"] == ai["X-RequestID"]
    tcall = next(r for r in table if r["EventType"] == "X-Chat.ToolCall")
    assert tcall["ParentEventID"] == um["EventID"]
    util = next(r for r in table if r["EventType"] == "File.Create" and r["CodeStateSection"] == "util.py")
    assert util["X-Actor"] == "user" and util["EventInitiator"] == "UserDirectAction"
    assert_no_leaks(out, extra=["req-exp-1", "conv-exp-1"])


def test_code_state_ids(session, tmp_path):
    out, _ = _export(tmp_path, "ds")
    _, table = read_csv(out / "MainTable.csv")
    rows_ = ordered(table)
    ids_seen: set[str] = set()
    last: dict[str, str] = {}
    for r in rows_:
        csid = r["CodeStateID"]
        assert csid, r
        if r["EventType"] in FILE_EVENT_TYPES or r["EventType"] == "X-CodeState.Baseline":
            m = re.match(r"^([0-9a-f]{2})/([0-9a-f]{40})$", csid)
            assert m and m.group(2).startswith(m.group(1)), csid
            assert (out / "CodeStates" / csid).is_dir(), csid
            ids_seen.add(csid)
        elif r["ProjectID"]:
            assert csid == last.get(r["ProjectID"], "empty"), r
        else:
            assert csid == "empty", r
        if r["ProjectID"] and csid != "empty":
            last[r["ProjectID"]] = csid

    # Deduplicated by tree: one directory per distinct state, plus empty.
    dirs = {f"{p.parent.name}/{p.name}" for p in (out / "CodeStates").glob("??/*") if p.is_dir()}
    assert dirs == ids_seen

    util = next(r for r in table if r["EventType"] == "File.Create" and r["CodeStateSection"] == "util.py")
    state = out / "CodeStates" / util["CodeStateID"]
    text = (state / "util.py").read_text()
    assert EMAIL not in text
    assert text.count("\n") == UTIL_V1.count("\n")  # redaction keeps line numbers
    assert (state / "main.py").read_text() == "print('main')\n"
    assert not (state / "ai.py").exists()  # the AI write came later

    # Non-file chat rows after the AI write inherit its state.
    ai = next(r for r in table if r["EventType"] == "File.Create" and r["CodeStateSection"] == "ai.py")
    assert (out / "CodeStates" / ai["CodeStateID"] / "ai.py").read_text() == "x = 1\ny = 2\n"


def test_pseudonyms_are_stable_per_key(session, tmp_path):
    a, _ = _export(tmp_path, "a")
    b, _ = _export(tmp_path, "b")
    c, _ = _export(tmp_path, "c", env={"STUDY_EXPORT_KEY": "export-key-two"})
    cols = ("SubjectID", "ProjectID", "X-RequestID", "X-ConversationID")

    def proj(out):
        _, t = read_csv(out / "MainTable.csv")
        return {r["EventID"]: tuple(r[k] for k in cols) for r in t}

    pa, pb, pc = proj(a), proj(b), proj(c)
    assert pa == pb
    assert pa != pc
    assert {v[0] for v in pa.values()} != {v[0] for v in pc.values()}
    # The key itself is never written into the dataset.
    for out in (a, b, c):
        for p in out.rglob("*"):
            if p.is_file():
                assert b"export-key-" not in p.read_bytes(), p


def test_out_dir_refused_unless_force(session, tmp_path):
    out, _ = _export(tmp_path, "ds")
    _, r = _export(tmp_path, "ds", expect=None)
    assert r.returncode != 0
    _, r = _export(tmp_path, "ds", "--force", expect=0)


def test_crafted_tree_cannot_escape_and_symlinks_are_skipped(session, tmp_path):
    from services.change_tracking import store

    async def craft() -> tuple[str, str]:
        evil = (await store.git("lab1", "hash-object", "-w", "--stdin",
                                stdin=b"escaped!\n")).decode().strip()
        link = (await store.git("lab1", "hash-object", "-w", "--stdin",
                                stdin=b"/etc/passwd")).decode().strip()
        ok = (await store.git("lab1", "hash-object", "-w", "--stdin",
                              stdin=b"fine\n")).decode().strip()
        inner = None
        try:
            inner = (await store.git("lab1", "mktree", stdin=(
                f"100644 blob {evil}\tevil.txt\n").encode())).decode().strip()
            entries = (f"040000 tree {inner}\t..\n"
                       f"120000 blob {link}\tlink\n100644 blob {ok}\tok.txt\n")
            tree = (await store.git("lab1", "mktree", stdin=entries.encode())).decode().strip()
        except Exception:
            # This git refuses a '..' entry outright: still test the symlink.
            entries = f"120000 blob {link}\tlink\n100644 blob {ok}\tok.txt\n"
            tree = (await store.git("lab1", "mktree", stdin=entries.encode())).decode().strip()
        head = await store.head("lab1")
        commit = (await store.git("lab1", "commit-tree", tree, "-p", head, stdin=b"crafted\n",
                                  env={"GIT_AUTHOR_NAME": "x", "GIT_AUTHOR_EMAIL": "x@x.invalid",
                                       "GIT_COMMITTER_NAME": "x",
                                       "GIT_COMMITTER_EMAIL": "x@x.invalid"})).decode().strip()
        return commit, tree

    commit, tree = asyncio.run(craft())
    events.start()
    try:
        assert events.emit("File.Create", source="files", actor="unknown", actor_source="none",
                           initiator="X-Unknown", project_id="lab1", path="ok.txt",
                           code_state_id=commit, tree_sha=tree, payload={})
        events.wait_written(5)
    finally:
        events.stop()

    (tmp_path / "nest").mkdir()
    out, r = _export(tmp_path / "nest", "ds", expect=None)
    assert r.returncode in (0, 3), r.stderr
    assert list(tmp_path.rglob("evil.txt")) == []
    assert not [p for p in out.rglob("*") if p.is_symlink()]
    state = out / "CodeStates" / tree[:2] / tree
    assert (state / "ok.txt").read_text() == "fine\n"
    assert not (state / "link").exists()


# --------------------------------------------------------------------------- bot join


def _bot_tables(out: Path):
    lh, link = read_csv(out / "LinkTables" / "X-BotRequest.csv")
    rh, rounds = read_csv(out / "Resources" / "X-BotRounds.csv")
    return lh, link, rh, rounds


@pytest.mark.parametrize("fixture,prefix", [
    ("bot_export.jsonl", ""),          # _database field
    ("bot_export_shape.jsonl", ""),    # shape inference
])
def test_bot_join(session, tmp_path, fixture, prefix):
    out, _ = _export(tmp_path, "ds", "--bot-jsonl", prefix + str(FIXTURES / fixture),
                     "--bot-tz", "+0200")
    lh, link, rh, rounds = _bot_tables(out)
    assert lh[:2] == ["X-RequestID", "X-ConversationID"]
    for h in (lh, rh):
        assert not {"user", "User", "prompt", "source", "outputs"} & set(h), h
    _, table = read_csv(out / "MainTable.csv")
    main_reqs = {r["X-RequestID"] for r in table if r["X-RequestID"]}

    assert len(link) == 2  # the chat turn and the cell button; the foreign one is gone
    for row in link:
        assert row["X-RequestID"] in main_reqs
    chat = next(r for r in link if "chat" in r["X-BotCollections"])
    assert chat["X-Rounds"] == "3"
    assert chat["X-FirstInvoked"].startswith("2026-12-07T10:00:00")  # 12:00 at +0200 → UTC
    assert chat["X-LastResponse"].startswith("2026-12-07T10:00:10")
    assert chat["X-InputTokens"] == "600" and chat["X-OutputTokens"] == "60"
    assert json.loads(chat["X-ToolCallNames"]) is not None
    cell = next(r for r in link if r is not chat)
    assert "cellbutton" in cell["X-BotCollections"] and "feedback" in cell["X-BotCollections"]
    assert cell["X-FeedbackValue"] == "1" and cell["X-FeedbackLabel"] == "helpful"

    # One row per chat round and cell-button doc; feedback docs are not
    # rounds, their value/label live in the link table.
    assert len(rounds) == 4
    assert {r["X-BotCollection"] for r in rounds} == {"chat", "cellbutton"}
    chat_rounds = sorted((r for r in rounds if r["X-BotCollection"] == "chat"),
                         key=lambda r: int(r["X-Round"]))
    assert [r["X-Round"] for r in chat_rounds] == ["1", "2", "3"]
    assert [r["X-InvokedTimestamp"][11:19] for r in chat_rounds] == \
        ["10:00:00", "10:00:05", "10:00:09"]
    assert all(r["X-BotDocID"] and "65f0" not in r["X-BotDocID"] for r in rounds)

    blob = "\n".join(p.read_text(errors="replace") for p in out.rglob("*.csv"))
    for needle in ("req-foreign-77", "foreign-model-x", "bob-otheruser", "secret body",
                   "print(os.environ", "explain this cell"):
        assert needle not in blob, needle
    assert_no_leaks(out)


def test_bot_join_with_collection_prefix(session, tmp_path):
    chat_only = tmp_path / "chat_only.jsonl"
    lines = [json.loads(x) for x in (FIXTURES / "bot_export_shape.jsonl").read_text().splitlines()]
    chat_only.write_text("".join(json.dumps(d) + "\n" for d in lines[:4]))
    out, _ = _export(tmp_path, "ds", "--bot-jsonl", f"chat={chat_only}")
    _, link, _, rounds = _bot_tables(out)
    assert len(link) == 1 and link[0]["X-Rounds"] == "3"
    assert len(rounds) == 3


def test_no_text_hashes_bot_responses(session, tmp_path):
    out, _ = _export(tmp_path, "ds", "--bot-jsonl", str(FIXTURES / "bot_export.jsonl"), "--no-text")
    _, _, _, rounds = _bot_tables(out)
    for r in rounds:
        if r["X-Response"]:
            d = json.loads(r["X-Response"])
            assert set(d) == {"len", "sha256"}


# --------------------------------------------------------------------------- leak scan


def test_leak_scan_fails_the_export(rws, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDY_EXPORT_KEY", "k")
    seed(rws, "lab9", {"notes.py": "x = 0\n"})

    async def body(tracker, db):
        await tracker.flush("lab9")
        put(tracker, rws, "lab9", "notes.py", f"# written by {RAW_USER}\nx = 1\n")
        await asyncio.sleep(0.4)
        await tracker.flush("lab9")

    run_research(rws, body)
    clean, _ = _export(tmp_path, "clean", expect=0)
    assert_no_leaks(clean)
    _, r = _export(tmp_path, "leaky", "--no-redact-code", expect=None)
    assert r.returncode == 3, (r.stdout, r.stderr)
    _, r = _export(tmp_path, "allowed", "--no-redact-code", "--allow-leaks", expect=None)
    assert r.returncode == 0, r.stderr


def test_usage_errors_exit_2(research_home, tmp_path):
    r = run_cli("export")
    assert r.returncode == 2
    r = run_cli("export", "--out", str(tmp_path / "x"), "--bot-tz", "Not/AZone")
    assert r.returncode != 0
