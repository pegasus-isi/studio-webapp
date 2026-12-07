"""Smoke tests for the research store and research timing (build agent A).

The full research suite lives in test_change_tracking_research_*.py (agent
D). These cover the core contracts the rest builds on: emit → row with
redaction, the append-only triggers, per-save code states, the research-off
quiet window, and the attribution grace for a late hook claim.

The watcher is replaced by a stub and hints are fed by hand, so timing does
not depend on the platform's file-event latency (FSEvents batches on macOS).
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import pytest

_STUDIO_API = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _STUDIO_API not in sys.path:
    sys.path.insert(0, _STUDIO_API)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = Path(os.path.realpath(tmp_path)) / "alice-rawname"
    (h / "workflows").mkdir(parents=True)
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "STUDIO_INTERNAL_SECRET", "STUDIO_CHANGE_TRACKING_QUIET_S",
                "STUDY_PARTICIPANT_ID", "STUDIO_RESEARCH_SOURCES"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("STUDIO_WORKSPACE_DIR", str(h))
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_POLL_S", "3600")
    monkeypatch.setenv("JUPYTERHUB_USER", "alice-rawname")
    from services import terminal_sessions
    from services.change_tracking.ledger import ledger
    from services.research import events

    monkeypatch.setattr(terminal_sessions, "_sessions", {})
    ledger.clear()
    events._reset_for_tests()
    yield h
    events._reset_for_tests()
    ledger.clear()


@pytest.fixture
def research(home, monkeypatch):
    """Research mode on, consent granted, writer running."""
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "1")
    monkeypatch.setenv("STUDY_SALT", "fixed-salt")
    from services.research import consent, events

    events.start()
    consent.grant()
    assert events.active()
    return home


class _StubWatcher:
    """Stands in for ProjectWatcher: hints are fed by the test."""

    def __init__(self, root, loop, on_hints, on_lost) -> None:  # noqa: ANN001
        self.on_hints = on_hints

    def start(self) -> bool:
        return True

    def alive(self) -> bool:
        return True

    def stop(self, timeout: float | None = None) -> None:
        return None


async def until(cond: Callable[[], Any], timeout: float = 15.0, msg: str = "") -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = cond()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s: {msg} (last={value!r})")
        await asyncio.sleep(0.02)


def run_tracker(home: Path, body: Callable[[Any, Any], Awaitable[Any]], monkeypatch) -> Any:
    from db import Database
    from services.change_tracking import worker

    monkeypatch.setattr(worker, "ProjectWatcher", _StubWatcher)

    async def go():
        db = Database(db_path=str(home / "studio.db"))
        await db.connect()
        tracker = worker.ChangeTracker()
        await tracker.start(db)
        try:
            return await body(tracker, db)
        finally:
            await tracker.stop()
            await db.close()

    return asyncio.run(go())


async def _commits(pid: str) -> list[dict]:
    from services.change_tracking import store

    return [c for c in reversed(await store.log(pid, limit=100)) if not c["baseline"]]


# --- events store ------------------------------------------------------------------


def test_emit_round_trip_redacts(research):
    from services.research import config, events

    eid = events.emit(
        "X-Chat.UserMessage", source="chat", request_id="req-1", actor="user",
        payload={"content": f"mail alice@example.com key AKIAIOSFODNN7EXAMPLE "
                            f"at {research}/workflows/x by alice-rawname",
                 "api_key": "sk-should-vanish", "input_tokens": 12},
    )
    assert eid
    assert events.wait_written(5)
    rows = [r for r in events.iter_events() if r["event_id"] == eid]
    assert len(rows) == 1
    row = rows[0]
    assert row["participant_id"].startswith("p_") and "alice" not in row["participant_id"]
    assert row["request_id"] == "req-1"
    p = row["payload"]
    assert "api_key" not in p and p["input_tokens"] == 12
    text = p["content"]
    for leak in ("alice@example.com", "AKIA", "alice-rawname", str(research)):
        assert leak not in text
    assert "~/workflows/x" in text and "<user>" in text
    db = config.events_db_path()
    assert os.stat(db).st_mode & 0o777 == 0o600
    assert os.stat(config.research_root()).st_mode & 0o777 == 0o700
    raw = Path(db).read_bytes() + (Path(db + "-wal").read_bytes()
                                   if os.path.exists(db + "-wal") else b"")
    assert b"alice-rawname" not in raw and b"alice@example.com" not in raw


def test_triggers_abort_update_and_delete(research):
    from services.research import config, events

    events.emit("X-Test.Ping", source="system")
    assert events.wait_written(5)
    conn = sqlite3.connect(config.events_db_path(), isolation_level=None)
    try:
        for sql in ("UPDATE events SET event_type = 'x'", "DELETE FROM events"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                conn.execute(sql)
    finally:
        conn.close()
    n = len(list(events.iter_events()))
    pid = next(events.iter_events())["participant_id"]
    assert events.delete_participant(pid, reason="test") == n
    assert list(events.iter_events()) == []
    assert events.deletions()[-1]["events_deleted"] == n
    events.emit("X-Test.Ping", source="system")
    assert events.wait_written(5)
    conn = sqlite3.connect(config.events_db_path(), isolation_level=None)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("DELETE FROM events")  # trigger restored
    finally:
        conn.close()


# --- research-off quiet window --------------------------------------------------------


def test_research_off_quiet_is_v1(home, monkeypatch):
    from services.change_tracking import config

    monkeypatch.delenv("STUDIO_RESEARCH_MODE", raising=False)
    assert config.research_timing() is False
    assert config.quiet_s() == 1.5
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "")  # compose passes empty strings
    assert config.quiet_s() == 1.5
    assert not config.is_ignored("lab/token.json")
    assert not (home / ".studio" / "research").exists()


def test_research_quiet_and_explicit_override(research, monkeypatch):
    from services.change_tracking import config

    assert config.quiet_s() == 0.25
    assert config.is_ignored("lab/token.json")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_QUIET_S", "60")
    assert config.quiet_s() == 60


def test_empty_study_salt_is_unset(home, monkeypatch):
    from services.research import identity

    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "1")
    monkeypatch.setenv("STUDY_SALT", "")
    monkeypatch.setenv("STUDY_PARTICIPANT_ID", "")
    a = identity.participant_id()
    salt_file = home / ".studio" / "research" / "salt"
    assert salt_file.exists() and salt_file.stat().st_mode & 0o777 == 0o600
    assert a == identity.participant_id() and a.startswith("p_")


# --- per-save code states ---------------------------------------------------------------


def test_two_saves_300ms_apart_are_two_commits(research, monkeypatch):
    from services.change_tracking import store
    from services.research import events

    monkeypatch.setenv("STUDIO_RESEARCH_ATTRIBUTION_GRACE_S", "0.3")
    proj = research / "workflows" / "lab"
    proj.mkdir()
    f = proj / "main.py"

    async def body(tracker, db):
        t0 = time.time()
        f.write_bytes(b"print(1)\n")
        tracker._on_hints([("lab", "main.py", time.time(), "change")])
        # The tick seals after the 0.25 s quiet window and snapshots.
        await until(lambda: _snapshotted(tracker), msg="first batch sealed")
        await asyncio.sleep(max(0.0, t0 + 0.3 - time.time()))
        f.write_bytes(b"print(2)\n")
        tracker._on_hints([("lab", "main.py", time.time(), "change")])
        await until(lambda: _snapshotted(tracker), msg="second batch sealed")
        # The disk moves on before either commit: the snapshots must win.
        f.write_bytes(b"print(3)\n")
        commits = await until(_two_commits, msg="two commits")
        contents = [await store.show_file("lab", c["sha"], "main.py") for c in commits[:2]]
        return commits, contents

    def _snapshotted(tracker) -> bool:
        # Sealed, and its snapshot (read in a thread right after the seal)
        # has been taken — or the batch already went on to its commit.
        if "lab" in tracker._pending:
            return False
        graced = tracker._graced.get("lab")
        task = graced[-1].capture_task if graced else None
        return task is None or task.done()

    async def _two_commits():
        c = await _commits("lab")
        return c if len(c) >= 2 else None

    commits, contents = run_tracker(research, body, monkeypatch)
    assert contents == [b"print(1)\n", b"print(2)\n"]
    assert [c["files"][0]["change_type"] for c in commits[:2]] == ["create", "modify"]
    assert events.wait_written(5)
    file_events = [e for e in events.iter_events() if e["event_type"].startswith("File.")]
    assert [e["event_type"] for e in file_events][:2] == ["File.Create", "File.Edit"]
    assert all(e["payload"]["captured"] for e in file_events[:2])
    assert file_events[0]["code_state_id"] == commits[0]["sha"]


def test_hook_claim_one_second_late_is_attributed(research, monkeypatch):
    from services.change_tracking.ledger import ledger

    monkeypatch.setenv("STUDIO_RESEARCH_ATTRIBUTION_GRACE_S", "1.5")
    proj = research / "workflows" / "lab"
    proj.mkdir()
    nb = proj / "a.ipynb"

    async def body(tracker, db):
        nb.write_text("{}\n")
        tracker._on_hints([("lab", "a.ipynb", time.time(), "change")])
        await asyncio.sleep(1.0)
        # Sealed at 0.25 s, still waiting out the grace when the claim lands.
        assert "lab" not in tracker._pending and tracker._graced.get("lab")
        ledger.claim([str(nb)], actor="user", actor_source="hook")
        return await until(lambda: _commits("lab"), msg="commit")

    commits = run_tracker(research, body, monkeypatch)
    assert (commits[0]["actor"], commits[0]["actor_source"]) == ("user", "hook")
