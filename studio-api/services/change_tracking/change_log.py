"""Send every recorded file change to the research database, via the Bot Server.

Off unless ``STUDIO_CHANGE_LOG_MONGO=1`` (and change tracking itself is on).
When on, each file change in a project's shadow repo becomes one record —
who made it, which chat turn / tool call / toolbar request caused it, and a
capped, secret-masked diff — POSTed to the Bot Server's ``/file_changes``,
which upserts it into ``research_db.file_changes`` beside the chat records.
Studio holds no MongoDB client or credentials; the Bot Server owns the write.

Delivery is cursor-based, not queue-based. The shadow repo already holds
every commit with its attribution in trailers, so the sender never keeps a
record of its own: per project, ``change_log_cursor`` in studio.db holds the
last commit the server acknowledged, and a send is "every commit after the
cursor, rebuilt from git". A commit only marks its project dirty. So:

* nothing is lost to a crash, a restart or an outage — the cursor did not
  move, and the next pass resends from it;
* nothing is duplicated — the server upserts on (commit_sha, rel_path), so a
  resend of an acknowledged-but-not-yet-recorded batch replaces itself;
* nothing blocks a save or a commit — the commit path only adds a project id
  to a set; HTTP happens in this module's own task, with backoff.

All projects are swept on start and again after the server comes back from a
failure. Baseline commits (a project's first snapshot) are skipped, as are
project renames and purges: those are history housekeeping, not edits. After
a rename the project's cursor is dropped, so its history is resent under the
new id and the upsert moves the existing records to it. That is why the key is
the project-relative ``rel_path``: ``path`` is the absolute path, which a
rename changes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import re
from datetime import datetime
from typing import Any

import httpx
import structlog

from services import bot_user

from . import config, store
from .redact import redact

log = structlog.get_logger()

ENV_FLAG = "STUDIO_CHANGE_LOG_MONGO"
TOKEN_ENV = "STUDIO_CHANGE_LOG_TOKEN"
TOKEN_HEADER = "X-File-Changes-Token"
#: 2: ``path`` and ``old_path`` are absolute; ``rel_path`` is the project-relative
#: path (the server's key, with ``commit_sha``).
SCHEMA_VERSION = 2

#: Same default as routers/pegasus_bot.py: the cluster-internal Bot Server.
DEFAULT_BOT_URL = "http://server.ai-bot:8000"

#: Actors whose session id is a Bot Server request id (the join key into
#: research_db.chat / research_db.cellbutton).
CHAT_ACTOR = "ai:pegasus-chat"
BOT_ACTOR = "ai:pegasus-bot"

#: Records per POST, and a soft cap on the diff bytes in one POST. A commit
#: bigger than a batch goes in several; its cursor moves after the last.
BATCH_RECORDS = 100
BATCH_DIFF_BYTES = 2 * 1024 * 1024

#: The server's field limits (pegasus_ai_bot_server/schemas/file_changes.py).
_MAX_ID = 200
_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


def enabled() -> bool:
    return os.environ.get(ENV_FLAG, "") == "1" and config.enabled()


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def max_diff_bytes() -> int:
    """Cap on one file's diff in a record (the rest is cut, diff_truncated)."""
    return int(_env_float("STUDIO_CHANGE_LOG_MAX_DIFF_BYTES", 64 * 1024))


def retry_min_s() -> float:
    return _env_float("STUDIO_CHANGE_LOG_RETRY_MIN_S", 1.0)


def retry_max_s() -> float:
    return _env_float("STUDIO_CHANGE_LOG_RETRY_MAX_S", 300.0)


def http_timeout_s() -> float:
    return _env_float("STUDIO_CHANGE_LOG_TIMEOUT_S", 30.0)


def endpoint() -> str:
    base = os.environ.get("PEGASUS_BOT_SERVER_URL") or DEFAULT_BOT_URL
    return base.rstrip("/") + "/file_changes"


def user() -> str:
    """The value routers/chat.py sends to the Bot Server as ``user``, so the
    records join research_db.chat on it."""
    return bot_user.bot_user()


def studio_user_id() -> str | None:
    """The Studio user, resolved the way docker/jupyter/jupyter_server_config.py
    resolves the id it gives the cell-toolbar client (``pegasusBotUserId``), so
    the records also join research_db.cellbutton. The same value as ``user``
    unless there is no user at all (None here, "unknown" there)."""
    return bot_user.studio_user()


def absolute_path(project_id: str, rel_path: str | None) -> str | None:
    """Where the file is in this container: the project folder plus the
    project-relative path git recorded."""
    if rel_path is None:
        return None
    return os.path.join(store.project_dir(project_id), rel_path)


def _text(value: str | None, limit: int | None = _MAX_ID) -> str | None:
    """JSON-safe (git paths may hold undecodable bytes as surrogates), capped."""
    if value is None:
        return None
    value = value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return value[:limit] if limit else value


def _ts_ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


class SendFailed(Exception):
    """The server did not acknowledge a batch; retry later from the cursor."""


class ChangeLog:
    def __init__(self) -> None:
        self._db: Any = None
        self._task: asyncio.Task | None = None
        self._wake: asyncio.Event | None = None
        self._dirty: set[str] = set()
        self._client: httpx.AsyncClient | None = None
        self._failing = False
        self._busy = False
        self._delay = 0.0
        #: Batches acknowledged by the server, since start (tests, debugging).
        self.sent_batches = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def idle(self) -> bool:
        return not self._dirty and not self._busy

    # --- lifecycle -------------------------------------------------------------

    async def start(self, db: Any) -> None:
        if self.running:
            return
        self._db = db
        self._wake = asyncio.Event()
        self._client = httpx.AsyncClient(timeout=http_timeout_s())
        if not os.environ.get(TOKEN_ENV):
            # Sent anyway: the server refuses it, the cursor stays put, and
            # everything goes out once the token is configured.
            log.warning("change_log_no_token", env=TOKEN_ENV)
        self._task = asyncio.create_task(self._run(), name="change-log-sender")
        self.sweep()
        log.info("change_log_started", endpoint=endpoint())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()
        self._dirty.clear()

    # --- called by the tracker (on the loop; never raises, never waits) --------

    def notify(self, project_id: str) -> None:
        """New commits in ``project_id``: send them when the sender gets to it."""
        if self._wake is None:
            return
        self._dirty.add(project_id)
        self._wake.set()

    def sweep(self) -> None:
        """Mark every project with history dirty (start, reconnect)."""
        try:
            for pid in store.list_repos():
                self.notify(pid)
        except Exception:  # noqa: BLE001 — the next sweep tries again
            log.warning("change_log_sweep_failed", exc_info=True)

    async def forget(self, project_id: str) -> None:
        """Drop a project's cursor: its next send starts from its first commit
        (a purge, a rename). Awaited by the tracker's job; never raises."""
        self._dirty.discard(project_id)
        if self._db is None:
            return
        try:
            await self._db.delete_change_log_cursor(project_id)
        except Exception:  # noqa: BLE001
            log.warning("change_log_cursor_delete_failed", project_id=project_id,
                        exc_info=True)

    async def wait_idle(self, timeout: float = 30.0) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not self.idle:
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return True

    # --- the sender task ---------------------------------------------------------

    async def _run(self) -> None:
        assert self._wake is not None
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self._dirty:
                pid = min(self._dirty)
                self._dirty.discard(pid)
                self._busy = True
                try:
                    await self.send_project(pid)
                except asyncio.CancelledError:
                    raise
                except SendFailed as e:
                    self._dirty.add(pid)
                    await self._backoff(str(e))
                    continue
                except Exception:  # noqa: BLE001 — a git problem in one project
                    # Not retried in a loop (it would likely fail the same
                    # way); the next sweep or commit tries again.
                    log.warning("change_log_project_failed", project_id=pid, exc_info=True)
                finally:
                    self._busy = False
                if self._failing:
                    self._failing = False
                    self._delay = 0.0
                    log.info("change_log_reconnected")
                    # Anything committed while the server was away, in any
                    # project, goes out now.
                    self.sweep()

    async def _backoff(self, reason: str) -> None:
        if not self._failing:
            self._failing = True
            log.warning("change_log_send_failed", reason=reason)
        else:
            log.debug("change_log_send_failed", reason=reason)
        self._delay = min(retry_max_s(), max(retry_min_s(), self._delay * 2))
        # Jitter: many pods restarting with one Bot Server must not retry in step.
        await asyncio.sleep(self._delay * random.uniform(0.8, 1.2))

    async def send_project(self, pid: str) -> int:
        """Send every commit of ``pid`` after its cursor; returns the number
        of records sent. Raises SendFailed when the server is unavailable."""
        if self._db is None or not config.valid_project_id(pid):
            return 0
        if not store.repo_exists(pid) or not await store.head(pid):
            return 0
        cursor = await self._db.get_change_log_cursor(pid)
        if cursor and not await store.is_ancestor(pid, cursor):
            # Purged and recreated, or rewritten: the server upserts, so
            # starting over is safe.
            log.info("change_log_cursor_reset", project_id=pid, cursor=cursor[:12])
            cursor = None
        commits = await store.commits_after(pid, cursor)
        sent = 0
        batch: list[dict[str, Any]] = []
        batch_bytes = 0
        last: str | None = None  # newest commit whose records are all in `batch`

        async def flush() -> None:
            nonlocal batch, batch_bytes, sent
            if batch:
                await self._post(batch)
                sent += len(batch)
            if last:
                await self._db.set_change_log_cursor(pid, last)
            batch, batch_bytes = [], 0

        for info in commits:
            records = [] if info.get("baseline") else await self._records(pid, info)
            size = sum(len(r.get("diff") or "") for r in records)
            if batch and (len(batch) + len(records) > BATCH_RECORDS
                          or batch_bytes + size > BATCH_DIFF_BYTES):
                await flush()
            if len(records) > BATCH_RECORDS:
                # One big commit: several POSTs, cursor after the last.
                for i in range(0, len(records), BATCH_RECORDS):
                    await self._post(records[i:i + BATCH_RECORDS])
                    sent += len(records[i:i + BATCH_RECORDS])
                last = info["sha"]
                await self._db.set_change_log_cursor(pid, last)
                continue
            batch.extend(records)
            batch_bytes += size
            last = info["sha"]
        await flush()
        if sent:
            log.info("change_log_sent", project_id=pid, records=sent)
        return sent

    async def _records(self, pid: str, info: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cap = max_diff_bytes()
        for row in info["rows"]:
            actor = row["actor"]
            session = row.get("session_id")
            diff: str | None
            try:
                diff, truncated = await store.file_diff(
                    pid, info["sha"], row["path"], row.get("old_path"), max_bytes=cap,
                )
            except store.GitError:
                log.debug("change_log_diff_failed", project_id=pid, path=row["path"])
                diff, truncated = None, False
            redacted = False
            if diff:
                diff = _text(diff, None)
                diff, redacted = redact(diff)
            restore_source = row.get("restore_source")
            operation = "restore" if row.get("operation") == "restore" else None
            out.append({
                "project_id": pid,
                "commit_sha": info["sha"],
                "ts": _ts_ms(row["ts"]),
                "change_type": row["change_type"],
                "path": _text(absolute_path(pid, row["path"]), 4096),
                "rel_path": _text(row["path"], 4096),
                "old_path": _text(absolute_path(pid, row.get("old_path")), 4096),
                "actor": _text(actor) or "unknown",
                "actor_source": row["actor_source"],
                "bytes": row.get("bytes"),
                "user": _text(user()),
                "studio_user_id": _text(studio_user_id()),
                "request_id": _text(session) if actor in (CHAT_ACTOR, BOT_ACTOR) else None,
                "tool_call_id": _text(row.get("tool_call_id")) if actor == CHAT_ACTOR else None,
                "operation": operation,
                "restore_source_commit": (
                    restore_source
                    if operation and restore_source and _SHA_RE.match(restore_source)
                    else None
                ),
                "diff": diff,
                "diff_truncated": bool(truncated),
                "redacted": redacted,
                "schema_version": SCHEMA_VERSION,
            })
        return out

    async def _post(self, records: list[dict[str, Any]]) -> None:
        if self._client is None:
            raise SendFailed("stopped")
        headers = {}
        token = os.environ.get(TOKEN_ENV)
        if token:
            headers[TOKEN_HEADER] = token
        try:
            resp = await self._client.post(endpoint(), json={"records": records},
                                           headers=headers)
        except httpx.HTTPError as e:
            raise SendFailed(f"{type(e).__name__}: {e}") from e
        if not 200 <= resp.status_code < 300:
            # Every refusal is retried, a 4xx included: a 401 is a token not
            # configured yet, a 422 a server older than this sender. Dropping
            # the batch would lose it; waiting loses nothing.
            raise SendFailed(f"HTTP {resp.status_code}: {resp.text[:200]}")
        self.sent_batches += 1
