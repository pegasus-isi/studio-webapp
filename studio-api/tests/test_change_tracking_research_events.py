"""events.py: the append-only research event store (plan §1.1, §2.5)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time

import pytest

pytest.importorskip("services.research.events")

from services.research import config, events, identity  # noqa: E402

from tests.research_support import (  # noqa: E402
    AWS_KEY,
    EMAIL,
    RAW_USER,
    of_type,
    payload,
    research_home,  # noqa: F401  (fixture)
    research_on,  # noqa: F401  (fixture)
    reset_research,
    rows,
    wait_for,
    wait_rows,
)

EVENT_COLUMNS = {
    "seq", "event_id", "schema_version", "study_id", "participant_id", "session_id",
    "event_type", "ts_ms", "emitted_ms", "client_ts_ms", "source", "initiator", "actor",
    "actor_source", "project_id", "path", "dest_path", "code_state_id", "tree_sha",
    "parent_event_id", "request_id", "conversation_id", "execution_id", "edit_type",
    "execution_result", "compile_result", "compile_message_type", "payload",
}


def _mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _db_bytes() -> bytes:
    data = b""
    for suffix in ("", "-wal", "-shm"):
        p = config.events_db_path() + suffix
        if os.path.exists(p):
            data += open(p, "rb").read()
    return data


def _rw() -> sqlite3.Connection:
    return sqlite3.connect(config.events_db_path(), timeout=5)


# --------------------------------------------------------------------------- schema


def test_db_layout_schema_and_permissions(research_on):
    assert events.emit("X-Test.Marker", source="system") is not None
    events.wait_written(5)

    db = config.events_db_path()
    assert db == os.path.join(config.research_root(), "events.db")
    assert _mode(config.research_root()) == 0o700
    assert _mode(db) == 0o600
    for suffix in ("-wal", "-shm"):
        if os.path.exists(db + suffix):
            assert _mode(db + suffix) & 0o077 == 0, suffix

    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        assert meta["schema_version"] == str(events.SCHEMA_VERSION) == "1"
        assert {"created_ms", "db_uuid", "study_id"} <= set(meta)
        cols = {r[1] for r in con.execute("PRAGMA table_info(events)")}
        assert EVENT_COLUMNS <= cols
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"meta", "events", "deletions"} <= tables
        triggers = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert {"events_no_update", "events_no_delete"} <= triggers
    finally:
        con.close()


def test_events_table_is_append_only(research_on):
    events.emit("X-Test.Marker", source="system")
    events.wait_written(5)
    con = _rw()
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute("UPDATE events SET event_type = 'X-Tampered'")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute("DELETE FROM events")
        con.rollback()
    finally:
        con.close()
    assert of_type(rows(), "X-Test.Marker")
    assert not of_type(rows(), "X-Tampered")


# --------------------------------------------------------------------------- emit


def test_row_shape(research_on):
    eid = events.emit(
        "File.Edit", source="files", ts=1_700_000_000.123, client_ts=1_700_000_000.5,
        initiator="UserDirectAction", actor="user", actor_source="explicit",
        project_id="lab1", path="main.py", code_state_id="a" * 40, tree_sha="b" * 40,
        edit_type="GenericEdit", payload={"n_fs_events": 2},
    )
    assert isinstance(eid, str) and len(eid) == 32
    ev = wait_rows(lambda rs: [r for r in rs if r["event_id"] == eid])[0]
    assert ev["event_type"] == "File.Edit"
    assert ev["ts_ms"] == 1_700_000_000_123
    assert ev["client_ts_ms"] == 1_700_000_000_500
    assert abs(ev["emitted_ms"] - time.time() * 1000) < 60_000
    assert ev["participant_id"] == identity.participant_id()
    assert ev["session_id"] == identity.session_id() == events.session_id()
    assert ev["study_id"] == config.study_id() == "default"
    assert ev["schema_version"] == events.SCHEMA_VERSION
    assert (ev["project_id"], ev["path"], ev["edit_type"]) == ("lab1", "main.py", "GenericEdit")
    assert ev["source"] == "files"
    assert payload(ev) == {"n_fs_events": 2}


def test_path_and_dest_path_get_the_identifier_rewrite(research_on):
    """A file named after the participant must not reach events.db (and so
    the export's CodeStateSection) raw: same <user> rewrite as payload text,
    case-insensitive; ordinary names untouched."""
    eid = events.emit(
        "File.Rename", source="files", project_id="lab1",
        path=f"{RAW_USER}-notes.py", dest_path=f"docs/{RAW_USER.upper()}/notes.py",
    )
    plain = events.emit("File.Edit", source="files", project_id="lab1", path="src/main.py")

    def both(rs):
        got = [r for r in rs if r["event_id"] in (eid, plain)]
        return got if len(got) == 2 else []

    evs = wait_rows(both)
    by = {e["event_id"]: e for e in evs}
    assert by[eid]["path"] == "<user>-notes.py"
    assert by[eid]["dest_path"] == "docs/<user>/notes.py"
    assert by[plain]["path"] == "src/main.py" and by[plain]["dest_path"] is None
    con = sqlite3.connect(config.events_db_path())
    try:
        dump = "\n".join(str(r) for r in con.execute("SELECT path, dest_path FROM events"))
    finally:
        con.close()
    assert RAW_USER not in dump.lower()


def test_caller_supplied_event_id_and_parent(research_on):
    parent = events.new_event_id()
    assert len(parent) == 32
    assert events.emit("X-Test.Parent", source="system", event_id=parent) == parent
    child = events.emit("X-Test.Child", source="system", parent_event_id=parent)
    evs = rows()
    assert of_type(evs, "X-Test.Child")[0]["parent_event_id"] == parent
    assert of_type(evs, "X-Test.Child")[0]["event_id"] == child


def test_ids_are_sanitised(research_on):
    ok = "req-1_a.b:c"
    bad = "has space/../and\nnewline"
    events.emit("X-Test.Ids", source="system", request_id=ok, conversation_id=bad,
                execution_id="x" * 300)
    ev = of_type(rows(), "X-Test.Ids")[0]
    assert ev["request_id"] == ok
    assert ev["conversation_id"].startswith("h_") and len(ev["conversation_id"]) == 18
    assert len(ev["execution_id"]) <= 128


def test_payload_is_redacted_before_it_reaches_disk(research_on):
    events.emit("X-Test.Redact", source="system", payload={
        "api_key": AWS_KEY,
        "note": f"mail {EMAIL} from {RAW_USER} at {research_on}/workflows/x",
    })
    ev = of_type(rows(), "X-Test.Redact")[0]
    p = payload(ev)
    assert "api_key" not in p
    assert EMAIL not in p["note"] and RAW_USER not in p["note"]
    assert str(research_on) not in p["note"]
    # Raw text existed only in memory: not in the db, not in the WAL.
    blob = _db_bytes()
    for needle in (EMAIL, AWS_KEY, RAW_USER):
        assert needle.encode() not in blob, needle


def test_oversized_payload_is_replaced(research_on):
    big = {f"f{i}": "z" * 60_000 for i in range(8)}  # ~480 KB > 256 KiB
    events.emit("X-Test.Big", source="system", payload=big)
    p = payload(of_type(rows(), "X-Test.Big")[0])
    assert p.get("_truncated") is True
    assert isinstance(p.get("len"), int) and p["len"] > config.max_payload_bytes()


def test_emit_never_raises(research_on):
    loop: dict = {}
    loop["loop"] = loop
    for bad in ({"o": object()}, {"s": {1, 2}}, {"b": b"\xff"}, loop, {1: 2}):
        events.emit("X-Test.Weird", source="system", payload=bad)
    events.emit("X-Test.Weird", source="system", ts="not-a-number")  # type: ignore[arg-type]
    events.emit("X-Test.Weird", source="system", payload="not-a-mapping")  # type: ignore[arg-type]
    events.wait_written(5)
    for ev in of_type(rows(), "X-Test.Weird"):
        json.dumps(payload(ev))

    events.stop()
    assert events.emit("X-Test.AfterStop", source="system") is None
    assert events.wait_written(1) in (True, False)


def test_seq_is_strictly_increasing_and_matches_emit_order(research_on):
    for i in range(60):
        events.emit("X-Test.Seq", source="system", payload={"i": i})
    evs = rows()
    seqs = [e["seq"] for e in evs]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert [payload(e)["i"] for e in of_type(evs, "X-Test.Seq")] == list(range(60))


def test_iter_events_filters(research_on):
    t0 = int(time.time() * 1000)
    events.emit("X-Test.A", source="system", project_id="lab1", ts=t0 / 1000)
    events.emit("X-Test.B", source="system", project_id="lab2", ts=(t0 + 5000) / 1000)
    events.emit("X-Test.A", source="system", project_id="lab2", ts=(t0 + 10000) / 1000)
    events.wait_written(5)

    assert len(list(events.iter_events(event_types=["X-Test.A"]))) == 2
    assert [e["event_type"] for e in events.iter_events(project_id="lab2")] == \
        ["X-Test.B", "X-Test.A"]
    assert len(list(events.iter_events(event_types=["X-Test.A", "X-Test.B"], limit=2))) == 2
    assert [e["project_id"] for e in events.iter_events(
        event_types=["X-Test.A", "X-Test.B"], since_ms=t0 + 1, until_ms=t0 + 6000)] == ["lab2"]
    first = next(iter(events.iter_events(event_types=["X-Test.A"])))
    after = list(events.iter_events(event_types=["X-Test.A"], after_seq=first["seq"]))
    assert [e["project_id"] for e in after] == ["lab2"]
    me = identity.participant_id()
    assert all(e["participant_id"] == me for e in events.iter_events(participant_id=me))
    assert list(events.iter_events(participant_id="p_nobody")) == []


def test_iter_events_works_with_the_writer_stopped(research_on):
    events.emit("X-Test.Persist", source="system")
    events.wait_written(5)
    db = config.events_db_path()
    events.stop()
    got = list(events.iter_events(event_types=["X-Test.Persist"], db_path=db))
    assert len(got) == 1


def test_sources_gate_emission(research_home, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_SOURCES", "files,bot")
    reset_research()
    events.start()
    try:
        wait_for(events.active, timeout=5)
        assert events.source_active("files") and events.source_active("bot")
        assert not events.source_active("chat")
        assert events.source_active("system")
        assert not events.source_active("editor")  # off unless its own flag
        assert events.emit("X-Chat.UserMessage", source="chat") is None
        assert events.emit("X-Bot.Request", source="bot") is not None
        monkeypatch.setenv("STUDIO_RESEARCH_EDITOR_EVENTS", "1")
        assert config.source_enabled("editor")
    finally:
        events.stop()


def test_active_transitions(research_home):
    """Research mode alone turns the log on: active once the writer runs,
    inactive again once it stops."""
    assert events.active() is False  # writer not started
    assert events.emit("X-Test.NotStarted", source="system") is None
    events.start()
    try:
        assert wait_for(events.active, timeout=5, msg="active after start")
        assert events.emit("X-Test.Started", source="system") is not None
        assert events.wait_written(5)
        assert of_type(rows(), "X-Test.Started")
        assert of_type(rows(), "X-Test.NotStarted") == []
    finally:
        events.stop()
    assert events.active() is False


def test_research_mode_turned_off_no_rows(research_home, monkeypatch):
    events.start()
    try:
        wait_for(events.active, timeout=5)
        monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
        assert events.active() is False
        assert events.emit("X-Test.ModeOff", source="system") is None
        events.wait_written(2)
        assert of_type(rows(), "X-Test.ModeOff") == []
    finally:
        events.stop()


def test_research_off_creates_nothing(research_home, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    reset_research()
    events.start()
    try:
        assert events.active() is False
        assert events.emit("X-Test.Off", source="system") is None
    finally:
        events.stop()
    assert not (research_home / ".studio" / "research").exists()


# --------------------------------------------------------------------------- queue


def test_queue_full_drops_counts_and_marks(research_home, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_QUEUE_MAX", "2")
    reset_research()
    events.start()
    try:
        wait_for(events.active, timeout=5)
        t0 = time.monotonic()
        accepted = sum(1 for i in range(20000)
                       if events.emit("X-Test.Flood", source="system", payload={"i": i}))
        assert time.monotonic() - t0 < 10  # never blocks
        events.wait_written(10)
        st = events.stats()
        assert st["dropped_full"] > 0
        assert accepted < 20000
        # Once the queue recovers the writer records the loss itself.
        events.emit("X-Test.Recovered", source="system")
        marks = wait_rows(lambda rs: of_type(rs, "X-Research.Dropped"), timeout=10)
        p = payload(marks[0])
        assert p["reason"] == "queue_full" and p["count"] > 0
        assert marks[0]["initiator"] == "ToolTimedEvent"
        assert len(of_type(rows(), "X-Test.Flood")) == accepted
    finally:
        events.stop()


# --------------------------------------------------------------------------- session


def test_session_start_and_end(research_on):
    evs = rows()
    starts = of_type(evs, "Session.Start")
    assert len(starts) == 1
    p = payload(starts[0])
    for key in ("studio_version", "research_schema", "sources", "quiet_s", "grace_s",
                "capture_text"):
        assert key in p, key
    assert starts[0]["session_id"] == identity.session_id()
    db = config.events_db_path()
    events.stop()
    ends = list(events.iter_events(event_types=["Session.End"], db_path=db))
    assert len(ends) == 1 and ends[0]["session_id"] == identity.session_id()


def test_start_starts_the_session(research_home):
    events.start()
    try:
        types = [e["event_type"] for e in wait_rows(
            lambda rs: rs if of_type(rs, "Session.Start") else None)]
        assert "Session.Start" in types
        assert not any(t.startswith("X-Research.Consent") for t in types)
    finally:
        events.stop()


# --------------------------------------------------------------------------- deletion


def _insert_foreign(n: int, marker: str) -> None:
    """Rows of another participant (INSERT is allowed; only UPDATE/DELETE abort)."""
    con = _rw()
    try:
        for i in range(n):
            con.execute(
                "INSERT INTO events (event_id, schema_version, study_id, participant_id, "
                "session_id, event_type, ts_ms, emitted_ms, source, payload) "
                "VALUES (?, 1, 'default', 'p_00000000000other', 'sess', 'X-Test.Foreign', "
                "?, ?, 'system', ?)",
                (f"foreign{i:025d}", 1, 1, json.dumps({"m": marker})),
            )
        con.commit()
    finally:
        con.close()


def test_delete_participant(research_on):
    me = identity.participant_id()
    marker = "ownmarker" + "q" * 24
    for i in range(30):
        events.emit("X-Test.Own", source="system", payload={"m": marker, "i": i})
    events.wait_written(5)
    db = config.events_db_path()
    events.stop()
    _insert_foreign(3, "foreignmarker")

    n = events.delete_participant(me, reason="test", db_path=db)
    assert n >= 30
    left = list(events.iter_events(db_path=db))
    assert left and all(e["participant_id"] == "p_00000000000other" for e in left)

    dels = events.deletions(db_path=db)
    assert len(dels) == 1
    d = dels[0]
    assert d["participant_id"] == me and d["events_deleted"] == n and d["reason"] == "test"
    assert d["event_type"] == "X-Research.DataDeleted"
    # The marker is not an event: events holds only the foreign rows.
    assert not any(e["event_type"] == "X-Research.DataDeleted" for e in left)

    # Trigger restored.
    con = _rw()
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute("DELETE FROM events")
    finally:
        con.close()

    # VACUUM + checkpoint: the deleted bytes are gone from disk.
    assert marker.encode() not in _db_bytes()
    assert b"foreignmarker" in _db_bytes()


def test_delete_all(research_on):
    events.emit("X-Test.Any", source="system")
    events.wait_written(5)
    db = config.events_db_path()
    events.stop()
    _insert_foreign(2, "x")
    n = events.delete_all(reason="retention", db_path=db)
    assert n >= 3
    assert list(events.iter_events(db_path=db)) == []
    dels = events.deletions(db_path=db)
    assert dels[-1]["participant_id"] == "*" and dels[-1]["reason"] == "retention"
