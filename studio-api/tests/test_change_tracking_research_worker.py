"""Research timing in the commit worker (plan §4, rulings R1-R3): snapshot
at seal, attribution grace, no folding, per-path observed timestamps, secret
screening, and the File.* / Baseline events the worker emits.

Each test runs a private ChangeTracker (like test_change_tracking_worker's
``run_tracker``) with research mode on and the research writer started, so
``research_timing()`` is on. Hints are injected with ``_on_hints`` right
after each write as well as arriving from the real watcher: a late or
duplicate watcher event only adds a hint for a path that is already
pending, so the assertions hold either way.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import pytest

pytest.importorskip("services.research.events")

from services.research import events  # noqa: E402

from tests.research_support import (  # noqa: E402
    PEM,
    PEM_BODY_LINE,
    FILE_EVENT_TYPES,
    of_type,
    payload,
    research_home,  # noqa: F401  (fixture)
    reset_research,
    rows,
    wait_for,
)


@pytest.fixture
def rws(research_home, monkeypatch):
    """Research home with tracking on and the v1 test knobs, minus the
    explicit quiet (research quiet is under test). Yields the workflows dir."""
    from services import terminal_sessions
    from services.change_tracking.ledger import ledger

    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.delenv("STUDIO_CHANGE_TRACKING_QUIET_S", raising=False)
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_MAX_WAIT_S", "5")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_POLL_S", "3600")
    monkeypatch.setenv("STUDIO_RESEARCH_ATTRIBUTION_GRACE_S", "0.8")
    monkeypatch.setattr(terminal_sessions, "_sessions", {})
    monkeypatch.setattr(terminal_sessions, "list_sessions", lambda: [])
    ledger.clear()
    yield research_home / "workflows"
    ledger.clear()


def run_research(ws: Path, body: Callable[[Any, Any], Awaitable[Any]], *,
                 research: bool = True) -> Any:
    from db import Database
    from services.change_tracking.worker import ChangeTracker

    async def go():
        events.start()  # a no-op with STUDIO_RESEARCH_MODE=0
        if research:
            await until(events.active, msg="research active")
        db = Database(db_path=str(ws.parent / "studio.db"))
        await db.connect()
        tracker = ChangeTracker()
        await tracker.start(db)
        try:
            await until(lambda: not tracker._watcher_starting, msg="watcher up")
            return await body(tracker, db)
        finally:
            await tracker.stop()
            await db.close()
            events.stop()

    return asyncio.run(go())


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
        await asyncio.sleep(0.05)


def put(tracker, ws: Path, pid: str, rel: str, data: str, kind: str = "modify") -> float:
    path = ws / pid / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    ts = time.time()
    tracker._on_hints([(pid, rel, ts, kind)])
    return ts


async def versions(pid: str, rel: str) -> list[str | None]:
    """Content of ``rel`` at each commit, oldest first, consecutive repeats
    collapsed (None = absent)."""
    from services.change_tracking import store

    if not await store.head(pid):
        return []
    shas = (await store.git(pid, "rev-list", "--reverse", "HEAD")).decode().split()
    out: list[str | None] = []
    for sha in shas:
        raw = await store.show_file(pid, sha, rel)
        v = raw.decode() if raw is not None else None
        if not out or out[-1] != v:
            out.append(v)
    return out


async def commit_count(pid: str) -> int:
    from services.change_tracking import store

    if not await store.head(pid):
        return 0
    return int((await store.git(pid, "rev-list", "--count", "HEAD")).decode())


async def tree(pid: str) -> set[str]:
    from services.change_tracking import store

    out = (await store.git(pid, "ls-tree", "-r", "-z", "--name-only", "HEAD")).decode()
    return {p for p in out.split("\0") if p}


async def message(pid: str, rev: str = "HEAD") -> str:
    from services.change_tracking import store

    return (await store.git(pid, "log", "-1", "--format=%B", rev)).decode()


def seed(ws: Path, pid: str = "p", files: dict[str, str] | None = None) -> Path:
    p = ws / pid
    p.mkdir(parents=True, exist_ok=True)
    for rel, data in (files or {"README.md": "seed\n"}).items():
        (p / rel).parent.mkdir(parents=True, exist_ok=True)
        (p / rel).write_text(data)
    return p


# --------------------------------------------------------------------------- timing config


def test_quiet_defaults_follow_research_timing(research_home, monkeypatch):
    from services.change_tracking import config

    monkeypatch.delenv("STUDIO_CHANGE_TRACKING_QUIET_S", raising=False)
    # Mode on but the writer not running yet: v1 timing (R2).
    assert config.research_timing() is False
    assert config.quiet_s() == 1.5
    events.start()
    try:
        wait_for(events.active, timeout=5)
        assert config.research_timing() is True
        assert config.quiet_s() == 0.25
        monkeypatch.setenv("STUDIO_RESEARCH_QUIET_S", "0.4")
        assert config.quiet_s() == 0.4
        # An explicit tracker quiet still wins.
        monkeypatch.setenv("STUDIO_CHANGE_TRACKING_QUIET_S", "60")
        assert config.quiet_s() == 60.0
        monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
        assert config.research_timing() is False
    finally:
        events.stop()


def test_research_batches_are_not_folded():
    from services.change_tracking.worker import ChangeTracker, _Sealed

    t = ChangeTracker()
    a, b = _Sealed("p", 1.0), _Sealed("p", 2.0)
    a.research = True
    b.research = True
    t._high.extend([("batch", a), ("batch", b)])
    assert t._next_job() == ("batch", a)
    assert t._next_job() == ("batch", b)  # its own pass, in seal order


# --------------------------------------------------------------------------- per-save code states


def test_each_save_is_its_own_code_state_with_exact_bytes(rws):
    seed(rws)

    async def body(tracker, db):
        await tracker.flush("p")
        put(tracker, rws, "p", "f.txt", "v1\n", "create")
        await asyncio.sleep(0.5)
        put(tracker, rws, "p", "f.txt", "v2\n")
        await asyncio.sleep(0.5)
        # The disk moves on again before the first save's commit (grace
        # 0.8 s from its last event): its code state must still be v1.
        put(tracker, rws, "p", "f.txt", "v3\n")
        await until(lambda: tracker.wait_idle(10), msg="idle")
        await until(lambda: versions("p", "f.txt"), msg="committed")
        await tracker.flush("p")
        return await versions("p", "f.txt"), await message("p")

    got, last_msg = run_research(rws, body)
    assert got == [None, "v1\n", "v2\n", "v3\n"]
    assert "Studio-Observed-Ms:" in last_msg

    files = [e for e in rows(event_types=FILE_EVENT_TYPES) if e["path"] == "f.txt"]
    assert [e["event_type"] for e in files] == ["File.Create", "File.Edit", "File.Edit"]
    assert len({e["code_state_id"] for e in files}) == 3
    ts = [e["ts_ms"] for e in files]
    assert ts == sorted(ts) and ts[1] - ts[0] >= 300 and ts[2] - ts[1] >= 300
    for e in files:
        p = payload(e)
        assert p["captured"] is True and p["observed"] is True
        assert p["n_fs_events"] >= 1 and e["edit_type"] in (None, "GenericEdit")
        assert e["tree_sha"] and len(e["code_state_id"]) == 40
    assert all(e["edit_type"] == "GenericEdit" for e in files if e["event_type"] == "File.Edit")


def test_busy_sibling_does_not_merge_two_saves_of_a_path(rws):
    seed(rws)

    async def body(tracker, db):
        await tracker.flush("p")
        put(tracker, rws, "p", "a.txt", "a1\n", "create")
        # A sibling written every 0.1 s keeps the batch from ever going quiet.
        for i in range(7):
            await asyncio.sleep(0.1)
            put(tracker, rws, "p", "log.txt", f"tick {i}\n")
        put(tracker, rws, "p", "a.txt", "a2\n")
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        return await versions("p", "a.txt")

    assert run_research(rws, body) == [None, "a1\n", "a2\n"]


def test_truncate_then_write_is_one_edit(rws):
    seed(rws, files={"f.txt": "original content\n"})

    async def body(tracker, db):
        await tracker.flush("p")
        before = await commit_count("p")
        f = rws / "p" / "f.txt"
        with open(f, "w") as fh:  # truncate event ...
            fh.flush()
            tracker._on_hints([("p", "f.txt", time.time(), "modify")])
            await asyncio.sleep(0.1)  # ... and the write, inside the quiet window
            fh.write("new content\n")
        tracker._on_hints([("p", "f.txt", time.time(), "modify")])
        await asyncio.sleep(0.4)
        await until(lambda: tracker.wait_idle(10))
        await tracker.flush("p")
        return before, await commit_count("p"), await versions("p", "f.txt")

    before, after, got = run_research(rws, body)
    assert "" not in got
    assert got[-2:] == ["original content\n", "new content\n"]
    assert after == before + 1
    edits = [e for e in of_type(rows(), "File.Edit") if e["path"] == "f.txt"]
    assert len(edits) == 1


# --------------------------------------------------------------------------- attribution grace


@pytest.mark.parametrize("grace,expected", [("1.5", ("user", "hook")), ("0", ("unknown", "none"))])
def test_late_hook_claim_is_seen_only_within_the_grace(rws, monkeypatch, grace, expected):
    from services.change_tracking.ledger import claim_safely

    monkeypatch.setenv("STUDIO_RESEARCH_ATTRIBUTION_GRACE_S", grace)
    seed(rws)

    async def body(tracker, db):
        await tracker.flush("p")
        put(tracker, rws, "p", "nb.ipynb", '{"cells": []}\n', "create")
        # The Jupyter post-save hook's claim lands ~1 s after the save.
        await asyncio.sleep(1.0)
        claim_safely([str(rws / "p" / "nb.ipynb")], actor="user", actor_source="hook")
        await asyncio.sleep(1.0)
        await tracker.flush("p")

    run_research(rws, body)
    ev = [e for e in of_type(rows(), "File.Create") if e["path"] == "nb.ipynb"]
    assert len(ev) == 1
    assert (ev[0]["actor"], ev[0]["actor_source"]) == expected
    want_initiator = "UserDirectAction" if expected[0] == "user" else "X-Unknown"
    assert ev[0]["initiator"] == want_initiator


def test_flush_bypasses_the_grace_and_stop_releases_it(rws, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_ATTRIBUTION_GRACE_S", "30")
    seed(rws)

    async def body(tracker, db):
        await tracker.flush("p")
        put(tracker, rws, "p", "x.txt", "flushed\n", "create")
        await asyncio.sleep(0.5)  # sealed, waiting out a 30 s grace
        t0 = time.monotonic()
        await tracker.flush("p")
        assert time.monotonic() - t0 < 10
        assert "x.txt" in await tree("p")

        put(tracker, rws, "p", "y.txt", "at stop\n", "create")
        await asyncio.sleep(0.5)
        # Returning stops the tracker: the graced batch must be committed.

    run_research(rws, body)

    async def after():
        return await tree("p")

    assert "y.txt" in asyncio.run(after())


def test_graced_batches_follow_project_rename_and_purge(rws, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_ATTRIBUTION_GRACE_S", "30")
    seed(rws)
    seed(rws, "q")

    async def body(tracker, db):
        await tracker.flush("p")
        await tracker.flush("q")
        put(tracker, rws, "p", "x.txt", "x\n", "create")
        put(tracker, rws, "q", "y.txt", "y\n", "create")
        await until(lambda: tracker._graced.get("p") and tracker._graced.get("q"),
                    msg="both sealed into grace")
        tracker._on_renamed("p", "p2")
        assert not tracker._graced.get("p")
        assert tracker._graced.get("p2")
        await tracker.purge("q")
        assert not tracker._graced.get("q")

    run_research(rws, body)


# --------------------------------------------------------------------------- claim windows (R3)


def test_project_window_is_one_commit_with_per_file_timestamps(rws):
    from services.change_tracking.ledger import window_safely

    seed(rws)

    async def body(tracker, db):
        await tracker.flush("p")
        before = await commit_count("p")
        with window_safely([str(rws / "p")], actor="user", actor_source="explicit",
                           operation="workflow:generate"):
            put(tracker, rws, "p", "g1.txt", "one\n", "create")
            await asyncio.sleep(0.6)
            put(tracker, rws, "p", "g2.txt", "two\n", "create")
            await asyncio.sleep(0.4)
        await asyncio.sleep(0.4)
        await until(lambda: tracker.wait_idle(10))
        await tracker.flush("p")
        return before, await commit_count("p")

    before, after = run_research(rws, body)
    assert after == before + 1
    evs = {e["path"]: e for e in of_type(rows(), "File.Create") if e["path"] in ("g1.txt", "g2.txt")}
    assert set(evs) == {"g1.txt", "g2.txt"}
    assert evs["g1.txt"]["code_state_id"] == evs["g2.txt"]["code_state_id"]
    assert evs["g2.txt"]["ts_ms"] - evs["g1.txt"]["ts_ms"] >= 400
    assert all(e["actor"] == "user" for e in evs.values())


def test_all_projects_window_does_not_hold_the_batch(rws):
    from services.change_tracking.ledger import window_safely

    seed(rws)

    async def body(tracker, db):
        await tracker.flush("p")
        before = await commit_count("p")
        with window_safely(None, actor="ai:pegasus-chat", actor_source="explicit",
                           session_id="req-run-1", conversation_id="conv-1",
                           all_projects=True):
            put(tracker, rws, "p", "r1.txt", "one\n", "create")
            await asyncio.sleep(0.6)
            put(tracker, rws, "p", "r2.txt", "two\n", "create")
            await asyncio.sleep(0.2)
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        return before, await commit_count("p")

    before, after = run_research(rws, body)
    assert after == before + 2
    evs = {e["path"]: e for e in of_type(rows(), "File.Create") if e["path"] in ("r1.txt", "r2.txt")}
    assert evs["r1.txt"]["code_state_id"] != evs["r2.txt"]["code_state_id"]
    for e in evs.values():
        assert e["actor"] == "ai:pegasus-chat"
        assert e["initiator"] == "ToolReaction"
        assert e["request_id"] == "req-run-1"
        assert e["conversation_id"] == "conv-1"


# --------------------------------------------------------------------------- secrets


def test_secret_content_and_research_globs_are_not_staged(rws):
    seed(rws)

    async def body(tracker, db):
        await tracker.flush("p")
        put(tracker, rws, "p", "creds.py", f"KEY = '''{PEM}'''\n", "create")
        put(tracker, rws, "p", "client_secret_web.json", '{"installed": {}}\n', "create")
        put(tracker, rws, "p", "svc.keytab", "binary-ish\n", "create")
        put(tracker, rws, "p", "ok.py", "print('fine')\n", "create")
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        return await tree("p")

    paths = run_research(rws, body)
    assert "ok.py" in paths
    assert not {"creds.py", "client_secret_web.json", "svc.keytab"} & paths

    evs = rows()
    red = [e for e in of_type(evs, "X-Research.Redacted") if e["path"] == "creds.py"]
    assert red and payload(red[0]).get("reason") == "secret-content"
    assert red[0]["project_id"] == "p"
    assert not [e for e in of_type(evs, *FILE_EVENT_TYPES)
                if e["path"] in ("creds.py", "client_secret_web.json", "svc.keytab")]
    import json as _json

    assert PEM_BODY_LINE not in _json.dumps(evs)


def test_research_screening_is_off_without_research_timing(rws, monkeypatch):
    """Research mode off = v1: the research globs and content check do not
    apply (research-off history must stay byte-identical to v1)."""
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    seed(rws)

    async def body(tracker, db):
        await tracker.flush("p")
        put(tracker, rws, "p", "client_secret_web.json", '{"installed": {}}\n', "create")
        put(tracker, rws, "p", "creds.py", f"KEY = '''{PEM}'''\n", "create")
        await asyncio.sleep(1.8)
        await tracker.flush("p")
        return await tree("p"), await message("p")

    paths, msg = run_research(rws, body, research=False)
    assert {"client_secret_web.json", "creds.py"} <= paths
    assert "Studio-Observed-Ms" not in msg


# --------------------------------------------------------------------------- event mapping


def test_baseline_rename_restore_events(rws):
    from services.change_tracking import store
    from services.change_tracking.ledger import window_safely

    seed(rws, files={"a.txt": "alpha line\n" * 20, "b.txt": "beta\n", "sub/c.txt": "c\n"})

    async def body(tracker, db):
        await tracker.flush("p")
        base = await store.head("p")
        (rws / "p" / "a.txt").rename(rws / "p" / "renamed.txt")
        tracker._on_hints([("p", "a.txt", time.time(), "delete"),
                           ("p", "renamed.txt", time.time(), "create")])
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        put(tracker, rws, "p", "b.txt", "beta v2\n")
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        with window_safely([str(rws / "p" / "b.txt")], actor="user", actor_source="explicit",
                           operation="restore", detail=base):
            put(tracker, rws, "p", "b.txt", "beta\n")
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        return base

    base = run_research(rws, body)
    evs = rows()

    baselines = [e for e in of_type(evs, "X-CodeState.Baseline") if e["project_id"] == "p"]
    assert len(baselines) == 1
    assert baselines[0]["code_state_id"] == base
    assert payload(baselines[0])["files"] == 3
    # Baseline files are not File.Create events.
    assert not [e for e in of_type(evs, "File.Create") if e["path"] in ("a.txt", "sub/c.txt")]

    ren = [e for e in of_type(evs, "File.Rename") if e["project_id"] == "p"]
    assert len(ren) == 1
    assert (ren[0]["path"], ren[0]["dest_path"]) == ("a.txt", "renamed.txt")
    assert ren[0]["initiator"] == "X-Unknown"

    edits = [e for e in of_type(evs, "File.Edit") if e["path"] == "b.txt"]
    assert [e["edit_type"] for e in edits] == ["GenericEdit", "X-Restore"]
    assert payload(edits[1])["restore_source_commit"] == base
    assert edits[1]["actor"] == "user"


def test_capture_budget_falls_back_to_disk_staging(rws, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_CAPTURE_MAX_BYTES", "8")
    seed(rws)
    big = "0123456789" * 20

    async def body(tracker, db):
        await tracker.flush("p")
        put(tracker, rws, "p", "big.txt", big, "create")
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        return await versions("p", "big.txt")

    assert run_research(rws, body)[-1] == big
    ev = [e for e in of_type(rows(), "File.Create") if e["path"] == "big.txt"]
    assert len(ev) == 1 and payload(ev[0])["captured"] is False


def test_no_research_events_with_research_mode_off(rws, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    seed(rws)

    async def body(tracker, db):
        await tracker.flush("p")
        put(tracker, rws, "p", "z.txt", "z\n", "create")
        await asyncio.sleep(1.8)
        await tracker.flush("p")
        return await tree("p")

    assert "z.txt" in run_research(rws, body, research=False)
    reset_research()
    import os

    from services.research import config

    assert not os.path.exists(config.events_db_path())
