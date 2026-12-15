"""The change log: every tracked file change sent to the Bot Server's
/file_changes (research_db.file_changes), off unless STUDIO_CHANGE_LOG_MONGO=1.

A fake Bot Server (httpx.MockTransport) stands in for the real one and
upserts on (commit_sha, rel_path) the way MongoDB does, so "no duplicates" is
checked against both what was stored and what was posted.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

_STUDIO_API = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _STUDIO_API not in sys.path:
    sys.path.insert(0, _STUDIO_API)

from tests.test_change_tracking_worker import run_tracker, until, ws  # noqa: E402,F401

TOKEN = "test-shared-token"


class FakeBotServer:
    """Upserts like the real route; can be taken down and brought back."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], dict[str, Any]] = {}
        self.posted: list[dict[str, Any]] = []
        self.requests = 0
        self.down: str | None = None  # None | "refuse" | "503" | "ack_lost"
        self.tokens: list[str | None] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        self.tokens.append(request.headers.get("X-File-Changes-Token"))
        assert request.url.path == "/file_changes"
        if self.down == "refuse":
            raise httpx.ConnectError("connection refused", request=request)
        if self.down == "503":
            return httpx.Response(503, json={"detail": "mongo down"})
        records = json.loads(request.content)["records"]
        for r in records:
            self.posted.append(r)
            self.store[(r["commit_sha"], r["rel_path"])] = r
        if self.down == "ack_lost":
            # Stored, but the acknowledgement never makes it back.
            return httpx.Response(500, json={"detail": "lost"})
        return httpx.Response(200, json={"status": "successful", "status_code": 200,
                                         "stored": len(records)})

    def records(self, **match: Any) -> list[dict[str, Any]]:
        return [r for r in self.store.values()
                if all(r.get(k) == v for k, v in match.items())]


@pytest.fixture
def server(monkeypatch):
    from services.change_tracking import change_log

    fake = FakeBotServer()
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(fake.handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(change_log.httpx, "AsyncClient", factory)
    monkeypatch.setenv("PEGASUS_BOT_SERVER_URL", "http://bot.test")
    monkeypatch.setenv(change_log.TOKEN_ENV, TOKEN)
    monkeypatch.setenv("JUPYTERHUB_USER", "alice")
    monkeypatch.setenv("STUDIO_CHANGE_LOG_RETRY_MIN_S", "0.05")
    monkeypatch.setenv("STUDIO_CHANGE_LOG_RETRY_MAX_S", "0.2")
    return fake


@pytest.fixture
def log_on(monkeypatch, server):
    monkeypatch.setenv("STUDIO_CHANGE_LOG_MONGO", "1")
    return server


async def _git_rows(pid: str) -> list[dict]:
    from services.change_tracking import store

    return await store.commit_rows(pid)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


# --- flag off ------------------------------------------------------------------


def test_flag_off_makes_no_network_calls(ws, monkeypatch, server):
    """Without STUDIO_CHANGE_LOG_MONGO=1, tracking runs as before and no HTTP
    client is ever created."""
    from services.change_tracking import change_log
    from services.change_tracking.ledger import ledger

    monkeypatch.delenv("STUDIO_CHANGE_LOG_MONGO", raising=False)

    def no_client(*a, **k):
        raise AssertionError("the change log made an HTTP client with its flag off")

    monkeypatch.setattr(change_log.httpx, "AsyncClient", no_client)

    async def body(tracker, db):
        assert tracker.change_log is None
        proj = ws / "proj"
        with ledger.window([str(proj)], actor="user"):
            _write(proj / "a.txt", "one\n")
        await tracker.flush("proj")
        assert len(await _git_rows("proj")) == 1  # tracking itself still works
        assert await db.get_change_log_cursor("proj") is None

    run_tracker(ws, body)
    assert server.requests == 0


# --- one record per change type and actor ---------------------------------------


def test_records_per_change_type_and_actor(ws, log_on):
    from routers import history
    from services.change_tracking import store
    from services.change_tracking.ledger import ledger

    server = log_on

    async def body(tracker, db):
        proj = ws / "proj"
        # user: create, modify, rename, delete
        with ledger.window([str(proj)], actor="user"):
            _write(proj / "a.txt", "one\n")
            _write(proj / "gone.txt", "bye\n")
        await tracker.flush("proj")
        first = await store.head("proj")
        with ledger.window([str(proj)], actor="user"):
            _write(proj / "a.txt", "one\ntwo\n")
        await tracker.flush("proj")
        with ledger.window([str(proj)], actor="user"):
            os.rename(proj / "a.txt", proj / "b.txt")
            os.unlink(proj / "gone.txt")
        await tracker.flush("proj")

        # chat: a tool call writes a file inside a chat turn
        with ledger.window([str(proj / "chat.py")], actor="ai:pegasus-chat",
                           session_id="turn-1", tool_call_id="call_A"):
            _write(proj / "chat.py", "print('from chat')\n")
        await tracker.flush("proj")

        # bot toolbar: a search, then the notebook save that lands its cell
        ledger.record_bot_search(request_id="bot-req-9")
        _write(proj / "nb.ipynb", '{"cells": []}\n')
        await tracker.flush("proj")

        # History restore of b.txt's first version (as a.txt then)
        _write(proj / "a.txt", "scribble\n")
        await tracker.flush("proj")
        await history.restore_path("proj", "a.txt", first)
        await tracker.flush("proj")

        rows = await _git_rows("proj")
        await until(lambda: len(server.store) == len(rows), msg="all rows sent")
        return first, rows

    first, rows = run_tracker(ws, body)
    recs = server.records()
    assert len(recs) == len(rows)
    assert {r["change_type"] for r in recs} == {"create", "modify", "rename", "delete"}

    renamed = server.records(change_type="rename")
    assert [(r["old_path"], r["path"]) for r in renamed] == [
        (str(ws / "proj" / "a.txt"), str(ws / "proj" / "b.txt"))
    ]
    assert renamed[0]["rel_path"] == "b.txt"
    assert renamed[0]["diff"].startswith("diff --git a/a.txt b/b.txt")

    for r in recs:
        assert r["user"] == "alice"
        assert r["studio_user_id"] == "alice"
        assert r["project_id"] == "proj"
        assert isinstance(r["ts"], int) and r["ts"] > 1_600_000_000_000
        assert r["schema_version"] == 2
        # Absolute in this container; the project-relative path is the key
        assert r["path"] == os.path.join(str(ws), "proj", r["rel_path"])
        assert r["diff_truncated"] is False

    chat = server.records(rel_path="chat.py")
    assert len(chat) == 1
    assert chat[0]["actor"] == "ai:pegasus-chat"
    assert chat[0]["actor_source"] == "explicit"
    assert chat[0]["request_id"] == "turn-1"
    assert chat[0]["tool_call_id"] == "call_A"
    assert "+print('from chat')" in chat[0]["diff"]

    bot = server.records(rel_path="nb.ipynb")
    assert len(bot) == 1
    assert (bot[0]["actor"], bot[0]["actor_source"]) == ("ai:pegasus-bot", "inferred")
    assert bot[0]["request_id"] == "bot-req-9"
    assert bot[0]["tool_call_id"] is None

    user = server.records(rel_path="b.txt")
    assert user[0]["actor"] == "user" and user[0]["request_id"] is None

    restores = server.records(operation="restore")
    assert len(restores) == 1
    assert restores[0]["rel_path"] == "a.txt"
    assert restores[0]["restore_source_commit"] == first
    assert restores[0]["actor"] == "user"
    assert "+one" in restores[0]["diff"]
    # Plain edits carry no restore fields
    assert all(r["restore_source_commit"] is None for r in recs if r["operation"] is None)
    assert set(server.tokens) == {TOKEN}


def test_baseline_commits_are_not_sent(ws, log_on):
    """A project that existed before tracking started gets a baseline commit;
    that snapshot is not a change and is skipped, later edits are sent."""
    from services.change_tracking import store

    server = log_on
    _write(ws / "old" / "existing.txt", "already here\n")

    async def body(tracker, db):
        await until(lambda: store.head("old"), msg="baseline")
        _write(ws / "old" / "new.txt", "new\n")
        await tracker.flush("old")
        await until(lambda: server.store, msg="sent")
        await until(lambda: tracker.change_log.idle, msg="idle")

    run_tracker(ws, body)
    assert {r["rel_path"] for r in server.records()} == {"new.txt"}


# --- secrets -------------------------------------------------------------------


def test_secrets_are_masked_before_sending(ws, log_on):
    from services.change_tracking.ledger import ledger

    server = log_on
    key = "sk-ant-api03-" + "Z" * 40
    github = "ghp_" + "q" * 36

    async def body(tracker, db):
        proj = ws / "proj"
        with ledger.window([str(proj)], actor="user"):
            _write(proj / "run.py", f"KEY = '{key}'\npassword = hunter2hunter2\n"
                                    f"url = 'https://bob:pw123456@h.example/x'\n")
            _write(proj / "clean.py", "x = 1\n")
            _write(proj / "notes.md", f"token {github}\n")
        await tracker.flush("proj")
        await until(lambda: len(server.store) == 3, msg="sent")

    run_tracker(ws, body)
    run = server.records(rel_path="run.py")[0]
    assert run["redacted"] is True
    assert key not in run["diff"] and "hunter2hunter2" not in run["diff"]
    assert "pw123456" not in run["diff"]
    assert "[REDACTED:anthropic_key]" in run["diff"]
    assert server.records(rel_path="clean.py")[0]["redacted"] is False
    assert github not in server.records(rel_path="notes.md")[0]["diff"]
    assert not any(key in str(r) or github in str(r) for r in server.posted)


def test_diff_is_capped(ws, log_on, monkeypatch):
    from services.change_tracking.ledger import ledger

    server = log_on
    monkeypatch.setenv("STUDIO_CHANGE_LOG_MAX_DIFF_BYTES", "256")

    async def body(tracker, db):
        with ledger.window([str(ws / "proj")], actor="user"):
            _write(ws / "proj" / "big.txt", "line\n" * 1000)
        await tracker.flush("proj")
        await until(lambda: server.store, msg="sent")

    run_tracker(ws, body)
    rec = server.records(rel_path="big.txt")[0]
    assert rec["diff_truncated"] is True
    assert len(rec["diff"].encode()) <= 256
    assert rec["bytes"] == 5000


# --- reliability ---------------------------------------------------------------


@pytest.mark.parametrize("failure", ["refuse", "503"])
def test_server_down_then_backfill_without_gaps_or_duplicates(ws, log_on, failure):
    """Commits made while the server is unreachable are all sent once it is
    back, each exactly once; a restart afterwards sends nothing again."""
    from services.change_tracking.ledger import ledger

    server = log_on
    server.down = failure

    async def edits(tracker, n: int, start: int = 0) -> None:
        for i in range(start, start + n):
            with ledger.window([str(ws / "p1")], actor="user"):
                _write(ws / "p1" / f"f{i % 3}.txt", f"v{i}\n")
            await tracker.flush("p1")
        with ledger.window([str(ws / "p2")], actor="user"):
            _write(ws / "p2" / "other.txt", f"x{start}\n")
        await tracker.flush("p2")

    async def body(tracker, db):
        await edits(tracker, 6)
        await until(lambda: server.requests >= 3, msg="retrying")
        assert server.store == {}
        assert await db.get_change_log_cursor("p1") is None
        # Committing still works while the log is failing
        assert len(await _git_rows("p1")) == 6

        server.down = None
        expected = len(await _git_rows("p1")) + len(await _git_rows("p2"))
        await until(lambda: len(server.store) == expected, msg="backfilled")
        await until(lambda: tracker.change_log.idle, msg="idle")
        return expected

    expected = run_tracker(ws, body)
    assert len(server.posted) == expected  # each record posted once

    # Restart: the cursor is current, so the startup sweep sends nothing.
    posted = len(server.posted)

    async def again(tracker, db):
        await asyncio.sleep(0.3)
        await until(lambda: tracker.change_log.idle, msg="idle")
        await edits(tracker, 1, start=100)
        await until(lambda: len(server.posted) == posted + 2, msg="new edits sent")
        await asyncio.sleep(0.2)

    run_tracker(ws, again)
    assert len(server.posted) == posted + 2
    keys = [(r["commit_sha"], r["rel_path"]) for r in server.posted]
    assert len(keys) == len(set(keys))


def test_lost_acknowledgement_is_resent_and_deduplicated(ws, log_on):
    """The server stored a batch but the 2xx never arrived: the sender
    resends it, and the upsert keeps one copy."""
    from services.change_tracking.ledger import ledger

    server = log_on
    server.down = "ack_lost"

    async def body(tracker, db):
        with ledger.window([str(ws / "proj")], actor="user"):
            _write(ws / "proj" / "a.txt", "a\n")
        await tracker.flush("proj")
        await until(lambda: len(server.posted) >= 2, msg="resent")
        server.down = None
        await until(lambda: tracker.change_log.idle and server.down is None
                    and len(server.posted) >= 3, msg="acked")
        await until(lambda: tracker.change_log.idle, msg="idle")

    run_tracker(ws, body)
    assert len(server.store) == 1
    assert len(server.posted) >= 3  # the same record, resent


def test_commits_made_with_the_flag_off_are_backfilled(ws, monkeypatch, server):
    """Turning the log on later sends the history recorded before it."""
    from services.change_tracking.ledger import ledger

    monkeypatch.delenv("STUDIO_CHANGE_LOG_MONGO", raising=False)

    async def before(tracker, db):
        for i in range(3):
            with ledger.window([str(ws / "proj")], actor="user"):
                _write(ws / "proj" / "a.txt", f"{i}\n")
            await tracker.flush("proj")
        return len(await _git_rows("proj"))

    n = run_tracker(ws, before)
    assert server.requests == 0

    monkeypatch.setenv("STUDIO_CHANGE_LOG_MONGO", "1")

    async def after(tracker, db):
        await until(lambda: len(server.store) == n, msg="backfilled")

    run_tracker(ws, after)
    assert [r["change_type"] for r in sorted(server.records(), key=lambda r: r["ts"])][0] == "create"


def test_purge_drops_the_cursor(ws, log_on):
    from services.change_tracking import store
    from services.change_tracking.ledger import ledger

    server = log_on

    async def body(tracker, db):
        with ledger.window([str(ws / "proj")], actor="user"):
            _write(ws / "proj" / "a.txt", "a\n")
        await tracker.flush("proj")
        await until(lambda: db.get_change_log_cursor("proj"), msg="cursor")
        await tracker.purge("proj")
        assert await db.get_change_log_cursor("proj") is None
        assert not store.repo_exists("proj")

    run_tracker(ws, body)
    # Purges are not sent: the record already there stays, nothing new came.
    assert len(server.store) == 1


def test_big_commit_goes_in_several_batches(ws, log_on, monkeypatch):
    from services.change_tracking import change_log
    from services.change_tracking.ledger import ledger

    server = log_on
    monkeypatch.setattr(change_log, "BATCH_RECORDS", 4)

    async def body(tracker, db):
        with ledger.window([str(ws / "proj")], actor="user"):
            for i in range(10):
                _write(ws / "proj" / f"f{i}.txt", f"{i}\n")
        await tracker.flush("proj")
        await until(lambda: len(server.store) == 10, msg="sent")
        await until(lambda: db.get_change_log_cursor("proj"), msg="cursor")

    run_tracker(ws, body)
    assert server.requests == 3


def test_project_rename_moves_records_instead_of_copying_them(ws, log_on):
    """After a rename the history is resent under the new id with new absolute
    paths; the server keys on rel_path, so each record moves."""
    from services.change_tracking.ledger import ledger

    server = log_on

    async def body(tracker, db):
        with ledger.window([str(ws / "proj")], actor="user"):
            _write(ws / "proj" / "a.txt", "a\n")
        await tracker.flush("proj")
        await until(lambda: db.get_change_log_cursor("proj"), msg="cursor")
        assert [r["path"] for r in server.records()] == [str(ws / "proj" / "a.txt")]

        with ledger.window([str(ws / "proj"), str(ws / "proj2")], actor="user"):
            os.rename(ws / "proj", ws / "proj2")
            tracker.notify_project_renamed("proj", "proj2")
        await tracker.flush("proj2")
        await until(lambda: server.records(project_id="proj2"), msg="resent")
        await until(lambda: tracker.change_log.idle, msg="idle")

    run_tracker(ws, body)
    recs = server.records()
    assert len(recs) == 1
    assert recs[0]["project_id"] == "proj2"
    assert recs[0]["path"] == str(ws / "proj2" / "a.txt")
    assert recs[0]["rel_path"] == "a.txt"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"JUPYTERHUB_USER": "hub", "STUDIO_USER": "studio", "USER": "login"}, "hub"),
        ({"STUDIO_USER": "studio", "USER": "login"}, "studio"),
        ({"USER": "login"}, "login"),
    ],
)
def test_user_follows_the_toolbar_client(monkeypatch, env, expected):
    """Same order as jupyter_server_config.py's pegasusBotUserId, for both
    fields: without JupyterHub, ``user`` is no longer "unknown"."""
    from services.change_tracking import change_log

    for name in ("JUPYTERHUB_USER", "STUDIO_USER", "USER"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert change_log.studio_user_id() == expected
    assert change_log.user() == expected


def test_user_falls_back_to_the_login_name(monkeypatch):
    from services import bot_user
    from services.change_tracking import change_log

    for name in ("JUPYTERHUB_USER", "STUDIO_USER", "USER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bot_user.getpass, "getuser", lambda: "uid-user")
    assert change_log.studio_user_id() == "uid-user"
    assert change_log.user() == "uid-user"

    def no_passwd_entry():
        raise KeyError("getpwuid(): uid not found")

    monkeypatch.setattr(bot_user.getpass, "getuser", no_passwd_entry)
    assert change_log.studio_user_id() is None
    # The server requires a non-empty user
    assert change_log.user() == "unknown"
