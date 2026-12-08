"""The research event store: ``~/.studio/research/events.db``.

One daemon thread owns the only writing sqlite3 connection and is fed by a
bounded ``queue.Queue``. ``emit()`` — called from request handlers, the
change-tracking worker and the chat loop — therefore never blocks and never
raises: on the caller's thread it only caps strings, drops secret-named keys,
sanitises ids and ``put_nowait``s (lead's ruling R4). The regex redaction
(``redact.payload``) runs on the writer thread just before the INSERT, so raw
text exists only in memory, never on disk.

``events`` is append-only: BEFORE UPDATE / BEFORE DELETE triggers abort. The
only deletion path is ``delete_participant`` / ``delete_all`` (the CLI), which
drops and re-creates the delete trigger inside one transaction and records a
marker in ``deletions`` (not in ``events``).

Nothing is written unless research mode is on AND consent is granted; the
writer re-checks consent before every batch, so a withdrawal drops what was
still queued (counted as ``dropped_consent``).

This is a different store from change tracking's ``file_changes`` table on
purpose: that one is a cache of the shadow repos, rebuilt from git and
rewritten by rename/purge; this one is the research record, with its own
consent gate, lifecycle and deletion rules.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import sqlite3
import sys
import threading
import time
import uuid
from typing import Any, Final, Iterable, Iterator, Mapping

import structlog

from . import config, consent, identity, redact

log = structlog.get_logger()

SCHEMA_VERSION: Final[int] = 1
INITIATORS: Final = (
    "UserDirectAction", "UserIndirectAction", "ToolReaction", "ToolTimedEvent", "X-Unknown",
)
SOURCES: Final = frozenset(
    {"files", "chat", "workflows", "notebook", "bot", "editor", "terminal", "system"}
)

_EVENT_TYPE_RE = re.compile(r"^(?:X-)?[A-Z][A-Za-z0-9]*(?:\.[A-Za-z0-9]+)*$")
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_BATCH = 256
_SHORT = 512  # cap for enum-ish columns

_DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  seq                  INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id             TEXT    NOT NULL UNIQUE,
  schema_version       INTEGER NOT NULL,
  study_id             TEXT    NOT NULL,
  participant_id       TEXT    NOT NULL,
  session_id           TEXT    NOT NULL,
  event_type           TEXT    NOT NULL,
  ts_ms                INTEGER NOT NULL,
  emitted_ms           INTEGER NOT NULL,
  client_ts_ms         INTEGER,
  source               TEXT    NOT NULL,
  initiator            TEXT,
  actor                TEXT,
  actor_source         TEXT,
  project_id           TEXT,
  path                 TEXT,
  dest_path            TEXT,
  code_state_id        TEXT,
  tree_sha             TEXT,
  parent_event_id      TEXT,
  request_id           TEXT,
  conversation_id      TEXT,
  execution_id         TEXT,
  edit_type            TEXT,
  execution_result     TEXT,
  compile_result       TEXT,
  compile_message_type TEXT,
  payload              TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ev_subject_ts ON events (participant_id, ts_ms, seq);
CREATE INDEX IF NOT EXISTS ev_project_ts ON events (project_id, ts_ms) WHERE project_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ev_type       ON events (event_type, ts_ms);
CREATE INDEX IF NOT EXISTS ev_request    ON events (request_id) WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ev_codestate  ON events (code_state_id) WHERE code_state_id IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TABLE IF NOT EXISTS deletions (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  event_type     TEXT    NOT NULL DEFAULT 'X-Research.DataDeleted',
  deleted_at_ms  INTEGER NOT NULL,
  participant_id TEXT    NOT NULL,
  events_deleted INTEGER NOT NULL,
  min_seq INTEGER, max_seq INTEGER,
  reason         TEXT    NOT NULL
);
"""

_NO_DELETE_TRIGGER = (
    "CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events "
    "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END"
)

_COLUMNS: Final = (
    "event_id", "schema_version", "study_id", "participant_id", "session_id", "event_type",
    "ts_ms", "emitted_ms", "client_ts_ms", "source", "initiator", "actor", "actor_source",
    "project_id", "path", "dest_path", "code_state_id", "tree_sha", "parent_event_id",
    "request_id", "conversation_id", "execution_id", "edit_type", "execution_result",
    "compile_result", "compile_message_type", "payload",
)
_INSERT = (
    f"INSERT INTO events ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _COLUMNS)})"
)

_STOP = object()


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.queue: queue.Queue[Any] | None = None
        self.thread: threading.Thread | None = None
        self.enqueued = 0
        self.processed = 0
        self.session_started = False
        self.stats = {"queued": 0, "written": 0, "dropped_full": 0,
                      "dropped_consent": 0, "dropped_error": 0}
        #: Drops not yet reported by an X-Research.Dropped row, by reason.
        self.unreported = {"queue_full": 0, "db_error": 0}


_state = _State()


def _count(key: str, n: int = 1) -> None:
    with _state.lock:
        _state.stats[key] = _state.stats.get(key, 0) + n


# --- lifecycle -------------------------------------------------------------------


def start() -> None:
    """Lifespan hook. No-op (and no file created) unless research mode."""
    try:
        if not config.research_mode():
            return
        with _state.lock:
            if _state.thread is not None and _state.thread.is_alive():
                return
            config.ensure_root()
            _state.queue = queue.Queue(maxsize=max(1, config.queue_max()))
            _state.enqueued = _state.processed = 0
            _state.session_started = False
            t = threading.Thread(target=_writer_main, args=(_state.queue,),
                                 name="research-events-writer", daemon=True)
            _state.thread = t
            t.start()
        try:
            # The Jupyter recorder reads this file when there is no internal
            # secret to derive the token from.
            config.ingest_token()
        except Exception:  # noqa: BLE001
            log.warning("research_ingest_token_failed", exc_info=True)
        log.info("research_events_started", consent=consent.granted())
        if consent.granted():
            _session_start()
    except Exception:  # noqa: BLE001 — never fail the app's startup
        log.warning("research_events_start_failed", exc_info=True)


def stop(timeout: float = 2.0) -> None:
    """Emit Session.End, drain, join (bounded). Never raises."""
    try:
        with _state.lock:
            t, q = _state.thread, _state.queue
        if t is None or q is None:
            return
        if _state.session_started:
            emit("Session.End", source="system", payload=_session_payload())
        try:
            q.put(_STOP, timeout=timeout)
        except queue.Full:
            pass
        t.join(timeout)
        with _state.lock:
            if _state.thread is t:
                _state.thread = None
                _state.queue = None
            _state.session_started = False
            _state.cond.notify_all()
        log.info("research_events_stopped", **stats())
    except Exception:  # noqa: BLE001
        log.warning("research_events_stop_failed", exc_info=True)


def _session_payload() -> dict[str, Any]:
    main = sys.modules.get("main")
    try:
        from services.change_tracking import config as ct_config

        quiet = ct_config.quiet_s()
    except Exception:  # noqa: BLE001
        quiet = config.quiet_s()
    return {
        "studio_version": str(getattr(main, "__version__", "unknown")),
        "research_schema": SCHEMA_VERSION,
        "sources": sorted(s for s in SOURCES if config.source_enabled(s)),
        "quiet_s": quiet,
        "grace_s": config.attribution_grace_s(),
        "capture_text": config.capture_text(),
    }


def _session_start() -> None:
    with _state.lock:
        if _state.session_started:
            return
        _state.session_started = True
    if emit("Session.Start", source="system", payload=_session_payload()) is None:
        with _state.lock:
            _state.session_started = False


def on_consent_granted(rec: Any) -> None:
    """consent.grant() calls this after recording the grant."""
    emit("X-Research.ConsentGranted", source="system", initiator="UserDirectAction",
         payload={"protocol_version": getattr(rec, "protocol_version", None)})
    _session_start()


def _running() -> bool:
    t = _state.thread
    return t is not None and t.is_alive()


def active() -> bool:
    """Writer running, research mode on, consent granted. Cheap, thread-safe."""
    try:
        return config.research_mode() and _running() and consent.granted()
    except Exception:  # noqa: BLE001
        return False


def source_active(source: str) -> bool:
    try:
        return active() and config.source_enabled(source)
    except Exception:  # noqa: BLE001
        return False


def new_event_id() -> str:
    return uuid.uuid4().hex


def session_id() -> str:
    return identity.session_id()


# --- emit (caller's thread: cheap work only) ---------------------------------------


def _sanitise_id(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value)
    if not s:
        return None
    if _ID_RE.fullmatch(s):
        return s
    return "h_" + hashlib.sha256(s.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _short(value: Any, n: int = _SHORT) -> str | None:
    if value is None:
        return None
    return redact.cap(str(value), n)


def _ms(ts: float | None) -> int | None:
    if ts is None:
        return None
    try:
        v = float(ts)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")) or v < 0:
        return None
    return int(round(v * 1000))


def _prepare(obj: Any, mx: int, depth: int = 0) -> Any:
    """Cheap structural pass: caps, key drops, JSON-safety. No text regexes."""
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else str(obj)
    if isinstance(obj, str):
        return redact.cap(obj, mx)
    if depth >= redact.MAX_DEPTH:
        return "[depth limit]"
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key = k if isinstance(k, str) else str(k)
            if redact.is_secret_key(key):
                continue
            out[key[: redact.MAX_KEY_LEN]] = _prepare(v, mx, depth + 1)
        return out
    if isinstance(obj, (list, tuple, set, frozenset)):
        items = list(obj)
        res = [_prepare(v, mx, depth + 1) for v in items[: redact.MAX_LIST]]
        if len(items) > redact.MAX_LIST:
            res.append(f"[{len(items) - redact.MAX_LIST} more items]")
        return res
    if isinstance(obj, (bytes, bytearray)):
        return redact.digest(bytes(obj))
    return redact.cap(str(obj), mx)


def emit(
    event_type: str,
    *,
    source: str,
    ts: float | None = None,
    client_ts: float | None = None,
    event_id: str | None = None,
    initiator: str | None = None,
    actor: str | None = None,
    actor_source: str | None = None,
    project_id: str | None = None,
    path: str | None = None,
    dest_path: str | None = None,
    code_state_id: str | None = None,
    tree_sha: str | None = None,
    parent_event_id: str | None = None,
    request_id: str | None = None,
    conversation_id: str | None = None,
    execution_id: str | None = None,
    edit_type: str | None = None,
    execution_result: str | None = None,
    compile_result: str | None = None,
    compile_message_type: str | None = None,
    payload: Mapping[str, Any] | None = None,
) -> str | None:
    """Queue one event; its event_id, or None when inactive, the source is
    disabled, the event is invalid or it was dropped. Never blocks, never
    raises."""
    try:
        if not source_active(source):
            return None
        q = _state.queue
        if q is None:
            return None
        if not isinstance(event_type, str) or len(event_type) > 128 \
                or not _EVENT_TYPE_RE.fullmatch(event_type):
            log.warning("research_event_invalid", reason="event_type")
            return None
        if event_id is not None and not _EVENT_ID_RE.fullmatch(str(event_id)):
            log.warning("research_event_invalid", reason="event_id")
            return None
        eid = str(event_id) if event_id is not None else new_event_id()
        now = time.time()
        ts_ms = _ms(ts)
        mx = config.max_field_bytes()
        rec = {
            "event_id": eid,
            "event_type": event_type,
            "source": source,
            "ts_ms": ts_ms if ts_ms is not None else int(round(now * 1000)),
            "emitted_ms": int(round(now * 1000)),
            "client_ts_ms": _ms(client_ts),
            "initiator": initiator if initiator in INITIATORS or (
                isinstance(initiator, str) and initiator.startswith("X-")
                and len(initiator) <= 64) else None,
            "actor": _short(actor, 128),
            "actor_source": _short(actor_source, 32),
            "project_id": _short(project_id, 256),
            "path": _short(path, 4096),
            "dest_path": _short(dest_path, 4096),
            "code_state_id": _sanitise_id(code_state_id),
            "tree_sha": _sanitise_id(tree_sha),
            "parent_event_id": _sanitise_id(parent_event_id),
            "request_id": _sanitise_id(request_id),
            "conversation_id": _sanitise_id(conversation_id),
            "execution_id": _sanitise_id(execution_id),
            "edit_type": _short(edit_type, 64),
            "execution_result": _short(execution_result, 64),
            "compile_result": _short(compile_result, 64),
            "compile_message_type": _short(compile_message_type, _SHORT),
            "payload": _prepare(dict(payload), mx) if payload else {},
        }
        try:
            q.put_nowait(rec)
        except queue.Full:
            _count("dropped_full")
            with _state.lock:
                _state.unreported["queue_full"] += 1
            return None
        with _state.lock:
            _state.enqueued += 1
            _state.stats["queued"] += 1
        return eid
    except Exception:  # noqa: BLE001
        _count("dropped_error")
        try:
            log.warning("research_emit_failed", event_type=str(event_type)[:64], exc_info=True)
        except Exception:  # noqa: BLE001
            pass
        return None


def stats() -> dict[str, int]:
    with _state.lock:
        return dict(_state.stats)


def wait_written(timeout: float = 5.0) -> bool:
    """True once everything queued so far has been handled (written or
    dropped) and committed."""
    deadline = time.monotonic() + timeout
    with _state.cond:
        target = _state.enqueued
        while _state.processed < target:
            if not _running():
                return _state.queue is None or _state.queue.empty()
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            _state.cond.wait(min(left, 0.1))
    return True


# --- writer thread ---------------------------------------------------------------


def _open_db(path: str) -> sqlite3.Connection:
    config.ensure_root()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None, check_same_thread=False)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA secure_delete=ON")
        conn.executescript(_DDL)
        rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        if "schema_version" not in rows:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                [("schema_version", str(SCHEMA_VERSION)),
                 ("created_ms", str(int(time.time() * 1000))),
                 ("db_uuid", uuid.uuid4().hex),
                 ("study_id", config.study_id())],
            )
            conn.execute("COMMIT")
        elif int(rows.get("schema_version") or 0) > SCHEMA_VERSION:
            conn.close()
            raise _SchemaNewer(rows.get("schema_version"))
    except BaseException:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        raise
    for suffix in ("-wal", "-shm"):
        try:
            os.chmod(path + suffix, 0o600)
        except OSError:
            pass
    return conn


class _SchemaNewer(Exception):
    pass


def _finalise(rec: dict[str, Any], pid: str, sid: str, study: str) -> tuple[Any, ...]:
    """Redact and serialise one queued record (writer thread)."""
    body = redact.payload(rec.get("payload") or {})
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text.encode("utf-8", "surrogatepass")) > config.max_payload_bytes():
        text = json.dumps({"_truncated": True, "len": len(text)})
    cmt = rec.get("compile_message_type")
    values = dict(rec)
    values.update(
        schema_version=SCHEMA_VERSION,
        study_id=study,
        participant_id=pid,
        session_id=sid,
        compile_message_type=redact.text(cmt) if cmt else cmt,
        payload=text,
    )
    # A file or folder named after the participant ("alice_notes.py") would
    # otherwise reach the export verbatim as CodeStateSection. Same rewrite
    # the export applies to code-state file names, so the two still match.
    for col in ("path", "dest_path"):
        p = values.get(col)
        if isinstance(p, str) and p:
            values[col] = redact.path(p)
    return tuple(values.get(c) for c in _COLUMNS)


def _dropped_rows(pid: str, sid: str, study: str) -> list[tuple[Any, ...]]:
    with _state.lock:
        pending = {k: v for k, v in _state.unreported.items() if v}
        for k in pending:
            _state.unreported[k] = 0
    rows = []
    now = int(time.time() * 1000)
    for reason, n in pending.items():
        rec = {"event_id": new_event_id(), "event_type": "X-Research.Dropped",
               "source": "system", "ts_ms": now, "emitted_ms": now,
               "initiator": "ToolTimedEvent",
               "payload": {"count": n, "reason": reason}}
        rows.append(_finalise(rec, pid, sid, study))
    return rows


def _writer_main(q: queue.Queue[Any]) -> None:
    conn: sqlite3.Connection | None = None
    conn_path: str | None = None
    refused = False
    stop = False
    while not stop:
        item = q.get()
        batch: list[Any] = [item]
        while len(batch) < _BATCH:
            try:
                batch.append(q.get_nowait())
            except queue.Empty:
                break
        records = []
        for it in batch:
            if it is _STOP:
                stop = True
            else:
                records.append(it)
        try:
            if records:
                if not consent.granted():
                    _count("dropped_consent", len(records))
                else:
                    path = config.events_db_path()
                    if conn is None or conn_path != path:
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:  # noqa: BLE001
                                pass
                        conn = None
                        refused = False
                        try:
                            conn = _open_db(path)
                            conn_path = path
                        except _SchemaNewer:
                            refused = True
                            conn_path = path
                            log.warning("research_schema_newer")
                    if refused or conn is None:
                        _count("dropped_error", len(records))
                    else:
                        pid, sid, study = (identity.participant_id(), identity.session_id(),
                                           config.study_id())
                        rows = [_finalise(r, pid, sid, study) for r in records]
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.executemany(_INSERT, rows)
                            extra = _dropped_rows(pid, sid, study)
                            if extra:
                                conn.executemany(_INSERT, extra)
                            conn.execute("COMMIT")
                            _count("written", len(rows) + len(extra))
                        except sqlite3.Error:
                            try:
                                conn.execute("ROLLBACK")
                            except sqlite3.Error:
                                pass
                            _count("dropped_error", len(rows))
                            with _state.lock:
                                _state.unreported["db_error"] += len(rows)
                            log.warning("research_write_failed", rows=len(rows), exc_info=True)
                            try:
                                conn.close()
                            except Exception:  # noqa: BLE001
                                pass
                            conn = None
        except Exception:  # noqa: BLE001 — the writer must outlive any bad batch
            _count("dropped_error", len(records))
            log.warning("research_writer_failed", exc_info=True)
        finally:
            with _state.cond:
                _state.processed += len(records)
                _state.cond.notify_all()
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# --- reading / deletion (any thread; the CLI too) ---------------------------------------


def _ro_connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def iter_events(
    *,
    participant_id: str | None = None,
    project_id: str | None = None,
    event_types: Iterable[str] | None = None,
    since_ms: int | None = None,
    until_ms: int | None = None,
    after_seq: int | None = None,
    limit: int | None = None,
    db_path: str | None = None,
) -> Iterator[dict[str, Any]]:
    path = db_path or config.events_db_path()
    if not os.path.isfile(path):
        return
    where: list[str] = []
    args: list[Any] = []
    if participant_id is not None:
        where.append("participant_id = ?")
        args.append(participant_id)
    if project_id is not None:
        where.append("project_id = ?")
        args.append(project_id)
    types = list(event_types) if event_types is not None else None
    if types is not None:
        if not types:
            return
        where.append(f"event_type IN ({', '.join('?' for _ in types)})")
        args.extend(types)
    if since_ms is not None:
        where.append("ts_ms >= ?")
        args.append(int(since_ms))
    if until_ms is not None:
        where.append("ts_ms < ?")
        args.append(int(until_ms))
    if after_seq is not None:
        where.append("seq > ?")
        args.append(int(after_seq))
    sql = "SELECT * FROM events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY seq"
    if limit is not None:
        sql += " LIMIT ?"
        args.append(max(0, int(limit)))
    conn = _ro_connect(path)
    try:
        for row in conn.execute(sql, args):
            d = dict(row)
            try:
                d["payload"] = json.loads(d.get("payload") or "{}")
            except ValueError:
                d["payload"] = {}
            yield d
    finally:
        conn.close()


def _delete(where: str, args: list[Any], label: str, reason: str, db_path: str | None) -> int:
    path = db_path or config.events_db_path()
    if not os.path.isfile(path):
        return 0
    conn = sqlite3.connect(path, timeout=10.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            lo, hi, n = conn.execute(
                f"SELECT MIN(seq), MAX(seq), COUNT(*) FROM events {where}", args
            ).fetchone()
            conn.execute("DROP TRIGGER IF EXISTS events_no_delete")
            conn.execute(f"DELETE FROM events {where}", args)
            conn.execute(
                "INSERT INTO deletions (deleted_at_ms, participant_id, events_deleted,"
                " min_seq, max_seq, reason) VALUES (?, ?, ?, ?, ?, ?)",
                (int(time.time() * 1000), label, int(n or 0), lo, hi, str(reason)[:64]),
            )
            conn.execute(_NO_DELETE_TRIGGER)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        # Deleted bytes must leave the main file and the WAL too.
        try:
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            log.warning("research_delete_vacuum_failed", exc_info=True)
        log.info("research_events_deleted", events=int(n or 0), reason=str(reason)[:64])
        return int(n or 0)
    finally:
        conn.close()


def delete_participant(participant_id: str, *, reason: str, db_path: str | None = None) -> int:
    if not participant_id or participant_id == "*":
        raise ValueError("participant_id required (use delete_all for everyone)")
    return _delete("WHERE participant_id = ?", [participant_id], participant_id, reason, db_path)


def delete_all(*, reason: str, db_path: str | None = None) -> int:
    return _delete("", [], "*", reason, db_path)


def deletions(db_path: str | None = None) -> list[dict[str, Any]]:
    path = db_path or config.events_db_path()
    if not os.path.isfile(path):
        return []
    conn = _ro_connect(path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM deletions ORDER BY id")]
    finally:
        conn.close()


def _reset_for_tests() -> None:
    """Stop the writer (without Session.End) and clear every global."""
    with _state.lock:
        t, q = _state.thread, _state.queue
    if t is not None and q is not None:
        try:
            q.put(_STOP, timeout=1.0)
        except queue.Full:
            pass
        t.join(2.0)
    # In place: other modules may hold a reference to this object.
    _state.__init__()
    consent._reset_for_tests()
    identity._reset_for_tests()
