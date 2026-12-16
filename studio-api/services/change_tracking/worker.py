"""ChangeTracker: debounce watcher hints, attribute them, commit, index.

Pipeline::

    watcher thread ──hints──▶ per-project pending batch (debounce)
                                   │ quiet 1.5 s / max 10 s (deferred while a
                                   │ claim window is open, at most 120 s)
                                   ▼ SEAL: attribution resolved now, per path
                          high-priority queue ──▶ single commit worker
    reconcile (startup, safety net, polling mode, overflow) ──▶ low queue ─┘

One worker for every project: shadow-repo writes are serialised, so a lock
file seen while the worker is idle is always stale, and a burst across many
projects cannot fork-bomb git.

Attribution is resolved when a batch is sealed, from each path's event time —
not when the commit runs, which may be much later behind a slow reconcile.
Paths git reports that no event announced (missed events, reconcile) are
attributed at commit time from the file's mtime; claims outlive their window
long enough for that to still match.

A commit pass always asks git what changed (never trusts the hint list), and
splits the result into one commit per (actor, actor_source, session, tool
call, restore) so the history never credits the AI with the user's edit or
vice versa, and each chat tool call and each restore is its own commit.

Every failure is logged and swallowed: change tracking is a recorder, and a
broken recorder must never break a save.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import structlog

from . import change_log, config, store
from .watcher import Hint, ProjectWatcher

log = structlog.get_logger()

#: A claim window (clone, generate, run_command) holds a project's batch
#: open so the whole operation lands in one commit — but never longer than
#: this, so a stuck or very long command still gets checkpoints.
WINDOW_MAX_DEFER_S = 120.0
#: Late events for a renamed project's old id are ignored this long.
TOMBSTONE_S = 30.0
LIVENESS_S = 30.0
SAFETY_RECONCILE_S = 600.0
GC_INTERVAL_S = 3600.0
#: Beyond this many distinct paths a pending batch stops recording them
#: individually (memory bound for e.g. untarring a dataset); unlisted paths are
#: attributed at commit time instead.
MAX_PENDING_PATHS = 50_000
#: Batches up to this many paths are attributed inline when sealed; bigger
#: ones in a thread (a ledger match per path), so an untarred dataset does not
#: hold the event loop — and every request — for the length of the loop.
INLINE_ATTRIBUTION = 500
#: Shutdown budget: supervisord's stopwaitsecs defaults to 10 s, and the
#: rest of the lifespan teardown needs its share. Flush, then a bounded
#: watcher join (ProjectWatcher.stop): well under 4 s in total.
STOP_FLUSH_S = 2.5
WATCHER_JOIN_S = 1.0


@dataclass(frozen=True)
class _Attr:
    """Fallback attribution if the ledger is unavailable."""
    actor: str = "unknown"
    actor_source: str = "none"
    session_id: str | None = None
    tool_call_id: str | None = None
    operation: str | None = None
    restore_source: str | None = None


_UNKNOWN = _Attr()

#: (actor, actor_source, session_id, tool_call_id, operation, restore_source):
#: one commit per distinct key.
_GroupKey = tuple[str, str, "str | None", "str | None", "str | None", "str | None"]


def _ledger():
    # Imported lazily: the ledger is a sibling module that may be swapped or
    # reloaded in tests, and its import failing must not stop the tracker.
    from . import ledger as _ledger_mod
    return _ledger_mod


def _iso(ts: float) -> str:
    # Whole seconds: the git commit date has second resolution, and rows
    # rebuilt from git must be identical to rows written live.
    return datetime.fromtimestamp(int(ts), timezone.utc).isoformat()


def _ancestors(rel: str):
    """rel, its parent dirs, and finally "" (the project itself)."""
    while rel:
        yield rel
        rel = rel.rpartition("/")[0]
    yield ""


@dataclass
class _Pending:
    first_mono: float
    last_mono: float
    first_ts: float
    paths: dict[str, float] = field(default_factory=dict)
    overflow: bool = False


@dataclass
class _Sealed:
    project_id: str
    first_ts: float
    #: rel → (attribution, event ts)
    attrs: dict[str, tuple[Any, float]] = field(default_factory=dict)
    #: flush(): commit everything on disk now, including paths whose batch
    #: has not sealed yet.
    force: bool = False
    #: Attribution of a big batch still running in a thread (started at seal
    #: time, so it sees the claims as they were then); each resolves to more
    #: ``attrs``. resolve() folds them in before the commit reads attrs.
    tasks: list[asyncio.Future] = field(default_factory=list)

    def merge_attrs(self, attrs: dict[str, tuple[Any, float]]) -> None:
        for rel, (attr, ts) in attrs.items():
            if rel not in self.attrs or self.attrs[rel][1] <= ts:
                self.attrs[rel] = (attr, ts)

    def merge(self, other: _Sealed) -> None:
        self.merge_attrs(other.attrs)
        self.tasks.extend(other.tasks)
        self.first_ts = min(self.first_ts, other.first_ts)
        self.force = self.force or other.force

    async def resolve(self) -> None:
        while self.tasks:
            task = self.tasks.pop(0)
            try:
                self.merge_attrs(await task)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — those paths fall back to commit-time attribution
                log.warning("change_tracking_attribution_failed",
                            project_id=self.project_id, exc_info=True)


@dataclass
class _Filtered:
    """_filter_candidates' result."""
    paths: list[str] = field(default_factory=list)
    #: rel → bytes, regular files only (scales the staging timeout)
    sizes: dict[str, int] = field(default_factory=dict)
    #: left for a later pass by the per-pass byte budget
    skipped_files: int = 0
    skipped_bytes: int = 0


class ChangeTracker:
    def __init__(self) -> None:
        self._reset()

    def _reset(self) -> None:
        self._running = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._db: Any = None
        self._root = ""
        self._watcher: ProjectWatcher | None = None
        self._polling = False
        self._tasks: list[asyncio.Task] = []
        self._wake: asyncio.Event | None = None
        self._pending: dict[str, _Pending] = {}
        #: ("batch", _Sealed) | ("move", (old, new))
        self._high: deque[tuple[str, Any]] = deque()
        #: ("rebuild", None) | ("reconcile", pid)
        self._low: deque[tuple[str, Any]] = deque()
        self._low_set: set[str] = set()
        self._busy = False
        #: Projects the job now running touches, for a per-project flush.
        self._current_pids: frozenset[str] = frozenset()
        #: Projects whose latest commit pass failed or was cut short by the
        #: byte cap: what is on disk is not all in history yet. `flush`
        #: reports False for them.
        self._incomplete: set[str] = set()
        self._preexisting: set[str] = set()
        self._tombstones: dict[str, float] = {}
        self._clean_index: set[str] = set()
        self._last_gc: dict[str, float] = {}
        self._started_mono = time.monotonic()
        #: The watcher's start() is still walking the tree (in its thread):
        #: not started yet is not dead, so no polling fallback meanwhile.
        self._watcher_starting = False
        self._attr_tasks: set[asyncio.Future] = set()
        #: A first baseline cut short by the per-pass byte cap: its live
        #: batch's attributions wait here for the pass that completes it.
        self._carry: dict[str, _Sealed] = {}
        self._capped_logged: set[str] = set()
        self._symlink_warned: set[str] = set()
        #: Environment prefixes (conda prefix, venv) per project, as
        #: project-relative dirs: found by name in hints and candidate lists,
        #: re-checked on disk once per commit pass. See config.env_prefix_of.
        self._envs: dict[str, set[str]] = {}
        #: The research-database sender; None unless STUDIO_CHANGE_LOG_MONGO=1.
        self._change_log: change_log.ChangeLog | None = None

    @property
    def running(self) -> bool:
        return self._running

    @property
    def polling(self) -> bool:
        return self._polling

    @property
    def change_log(self) -> change_log.ChangeLog | None:
        return self._change_log

    # --- lifecycle ---------------------------------------------------------

    async def start(self, db: Any) -> None:
        if not config.enabled() or self._running:
            return
        self._reset()
        try:
            self._loop = asyncio.get_running_loop()
            self._db = db
            self._wake = asyncio.Event()
            self._root = config.projects_root()
            os.makedirs(self._root, exist_ok=True)
            store.ensure_history_root()
            try:
                # The Jupyter save hook reads this file when there is no
                # STUDIO_INTERNAL_SECRET to derive the token from, and only
                # the claim endpoint would otherwise create it — which the
                # hook never calls without a token. Without this, saves were
                # never claimed on a gate-off deployment.
                config.claim_token()
            except Exception:  # noqa: BLE001 — costs hook attribution only
                log.warning("change_tracking_claim_token_failed", exc_info=True)
            for pid in store.list_repos():
                store.remove_stale_lock(pid)
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(config.repo_path(pid), "index.studio-group"))
            self._preexisting = set(self._project_dirs())
            self._watcher = ProjectWatcher(self._root, self._loop, self._on_hints, self._on_lost)
            self._polling = False
            self._running = True
            now = time.monotonic()
            self._next_liveness = now + LIVENESS_S
            self._next_poll = now + config.poll_s()
            self._next_safety = now + SAFETY_RECONCILE_S
            self._tasks = [
                asyncio.create_task(self._worker(), name="change-tracking-worker"),
                asyncio.create_task(self._ticker(), name="change-tracking-ticker"),
            ]
            self._low.append(("rebuild", None))
            self._enqueue_reconcile_all()
            await self._start_change_log(db)
            # Last: start() walks the whole tree to add inotify watches,
            # which on a big workspace takes long enough to hold up the
            # app's startup if awaited here.
            self._start_watcher(self._watcher)
            log.info(
                "change_tracking_started",
                root=self._root,
                history=config.history_root(),
                projects=len(self._preexisting),
            )
        except Exception:  # noqa: BLE001 — never fail the app's startup
            log.warning("change_tracking_start_failed", exc_info=True)
            await self._teardown()

    async def _start_change_log(self, db: Any) -> None:
        """Start the research-database sender when its flag is set. Flag off
        (the default): nothing is created, so nothing is ever sent."""
        if not change_log.enabled():
            return
        try:
            sender = change_log.ChangeLog()
            await sender.start(db)
            self._change_log = sender
        except Exception:  # noqa: BLE001 — never costs the tracker itself
            log.warning("change_log_start_failed", exc_info=True)

    def _notify_change_log(self, pid: str) -> None:
        if self._change_log is not None:
            self._change_log.notify(pid)

    async def _forget_change_log(self, pid: str) -> None:
        if self._change_log is not None:
            await self._change_log.forget(pid)

    def _start_watcher(self, watcher: ProjectWatcher) -> None:
        """Start the observer in a daemon thread; the result comes back to
        the loop via _on_watcher_started. A daemon thread rather than
        to_thread: the walk cannot be interrupted, and an executor thread
        still walking would hold up the interpreter's exit after stop()."""
        loop = self._loop
        assert loop is not None
        self._watcher_starting = True

        def run() -> None:
            try:
                ok = watcher.start()
            except Exception:  # noqa: BLE001
                log.warning("change_tracking_watcher_start_failed", exc_info=True)
                ok = False
            with contextlib.suppress(RuntimeError):  # loop closed: shutting down
                loop.call_soon_threadsafe(self._on_watcher_started, watcher, ok)

        threading.Thread(target=run, name="change-tracking-watch-start", daemon=True).start()

    def _on_watcher_started(self, watcher: ProjectWatcher, ok: bool) -> None:
        if watcher is not self._watcher or not self._running:
            return  # stopped (and restarted) meanwhile; stop() handled it
        self._watcher_starting = False
        self._next_liveness = time.monotonic() + LIVENESS_S
        if not ok:
            self._polling = True
            return
        # Changes made while the watches were being added announced
        # nothing; the startup reconcile may have run before them. Queued
        # reconciles are deduplicated, so on a fast start this is free.
        self._enqueue_reconcile_all()

    async def stop(self) -> None:
        if not self._running:
            return
        # Best effort: commit what is already pending so a restart does not
        # lose its attribution. Bounded — shutdown must not hang on git.
        try:
            self._seal_all()
            await asyncio.wait_for(self._drained(high_only=True), timeout=STOP_FLUSH_S)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            log.info("change_tracking_stop_flush_incomplete")
        await self._teardown()
        log.info("change_tracking_stopped")

    async def _teardown(self) -> None:
        self._running = False
        sender, self._change_log = self._change_log, None
        if sender is not None:
            # Whatever it had not sent yet goes out from the cursor next start.
            with contextlib.suppress(Exception):
                await sender.stop()
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            # Also covers a start() still walking the tree: it sees the stop
            # flag when it finishes and stops the observer it built.
            with contextlib.suppress(Exception):
                await asyncio.to_thread(watcher.stop, WATCHER_JOIN_S)
        for task in [*self._tasks, *self._attr_tasks]:
            task.cancel()
        for task in [*self._tasks, *self._attr_tasks]:
            with contextlib.suppress(BaseException):
                await task
        self._reset()

    # --- public API ----------------------------------------------------------

    def notify_project_renamed(self, old_id: str, new_id: str) -> None:
        """A project folder was renamed by Studio. Sync, thread-safe, never raises."""
        try:
            if not self._running or self._loop is None:
                return
            if not (config.valid_project_id(old_id) and config.valid_project_id(new_id)):
                return
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is self._loop:
                self._on_renamed(old_id, new_id)
            else:
                self._loop.call_soon_threadsafe(self._on_renamed, old_id, new_id)
        except Exception:  # noqa: BLE001
            log.warning("change_tracking_rename_notify_failed", old=old_id, new=new_id,
                        exc_info=True)

    async def flush(self, project_id: str | None = None, timeout: float = 30.0) -> bool:
        """Commit everything now: seal pending batches (attributing them
        now), run a full commit pass for the project(s), wait for that work
        to finish. Never raises.

        Returns True only if the commit pass completed: False when tracking
        is not running, the wait timed out, or a pass failed or was cut short
        by the byte cap. A caller about
        to overwrite files (a restore) must treat False as "the current state
        may not be in history" and stop.

        With a ``project_id`` it waits only for that project's jobs (and
        whatever is queued ahead of them in the high-priority queue), not for
        every other project's low-priority reconciles — after startup or a
        safety sweep those can take longer than any sensible timeout.
        """
        if not self._running or self._loop is None:
            return False
        try:
            if asyncio.get_running_loop() is not self._loop:
                fut = asyncio.run_coroutine_threadsafe(
                    self.flush(project_id, timeout), self._loop
                )
                return bool(
                    await asyncio.wait_for(asyncio.wrap_future(fut), timeout + 1)
                )
            if project_id is not None:
                pids = [project_id]
            else:
                pids = sorted(set(self._pending) | set(self._project_dirs())
                              | set(store.list_repos()))
            for pid in pids:
                if not config.valid_project_id(pid):
                    continue
                sealed = self._seal(pid, force=True)
                if sealed is None:
                    self._push_high(("batch", _Sealed(pid, time.time(), force=True)))
            if project_id is not None:
                await asyncio.wait_for(self._project_drained(project_id), timeout)
            else:
                await asyncio.wait_for(self._drained(high_only=False), timeout)
            short = sorted(set(pids) & self._incomplete)
            if short:
                log.warning("change_tracking_flush_incomplete", project_ids=short)
                return False
            return True
        except asyncio.TimeoutError:
            log.warning("change_tracking_flush_timeout", project_id=project_id)
        except Exception:  # noqa: BLE001
            log.warning("change_tracking_flush_failed", project_id=project_id, exc_info=True)
        return False

    async def wait_idle(self, timeout: float = 30.0) -> bool:
        """Wait until nothing is pending, queued or running. False on timeout."""
        if not self._running:
            return True
        try:
            await asyncio.wait_for(self._drained(high_only=False, pending=True), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def purge(self, project_id: str, *, db: Any = None,
                    timeout: float = 120.0) -> dict[str, Any]:
        """Delete a project's shadow repo and index rows.

        Runs as a worker job, so it cannot interleave with a commit for the
        project (a commit finishing after the delete would recreate the repo
        with half its history, or leave rows pointing at commits that no
        longer exist). Pending and queued work for the project is dropped
        first: edits made before the purge are part of what is purged.
        Callable from another loop (like flush). ``db`` is used when tracking
        is not running. Returns {"repo": had a repo, "rows": rows deleted};
        raises on failure.
        """
        if not config.valid_project_id(project_id):
            raise ValueError(f"invalid project id {project_id!r}")
        if not self._running or self._loop is None:
            return await self._purge_now(project_id, db)
        if asyncio.get_running_loop() is not self._loop:
            fut = asyncio.run_coroutine_threadsafe(
                self.purge(project_id, db=db, timeout=timeout), self._loop
            )
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout + 1)
        self._forget(project_id)
        done: asyncio.Future = self._loop.create_future()
        # Ahead of everything else queued: it only waits for the job in
        # flight, if any.
        self._high.appendleft(("purge", (project_id, done)))
        self._kick()
        return await asyncio.wait_for(asyncio.shield(done), timeout)

    def _forget(self, pid: str) -> None:
        """Drop every bit of in-memory state about a project's history."""
        self._pending.pop(pid, None)
        self._carry.pop(pid, None)
        self._high = deque(
            j for j in self._high if not (j[0] == "batch" and j[1].project_id == pid)
        )
        self._low = deque(j for j in self._low if j != ("reconcile", pid))
        self._low_set.discard(pid)
        self._clean_index.discard(pid)
        self._last_gc.pop(pid, None)
        self._capped_logged.discard(pid)
        self._envs.pop(pid, None)
        # If the folder is still there, the next change starts a new history
        # with a baseline of what is on disk, not "everything was created".
        if os.path.isdir(os.path.join(self._root, pid)):
            self._preexisting.add(pid)

    async def _purge_now(self, pid: str, db: Any = None) -> dict[str, Any]:
        had_repo = store.repo_exists(pid)
        if had_repo:
            await store.delete_repo(pid)
        db = self._db if self._db is not None else db
        rows = 0
        if db is not None:
            rows = await db.delete_file_changes(pid)
        # Purges are not sent; the records already sent stay. A new history
        # under the same name starts its sends from its own first commit.
        await self._forget_change_log(pid)
        log.info("change_tracking_purged", project_id=pid, repo=had_repo, rows=rows)
        return {"repo": had_repo, "rows": rows}

    async def _purge_job(self, pid: str, done: asyncio.Future) -> None:
        try:
            # Again on the worker: a hint or a seal may have arrived for it
            # while the job in flight finished.
            self._forget(pid)
            result = await self._purge_now(pid)
        except asyncio.CancelledError:
            if not done.done():
                done.cancel()
            raise
        except Exception as e:  # noqa: BLE001 — reported to the caller
            if not done.done():
                done.set_exception(e)
            return
        if not done.done():
            done.set_result(result)

    async def reconcile(self, project_id: str | None = None) -> None:
        if not self._running:
            return
        if project_id is None:
            self._enqueue_reconcile_all()
        elif config.valid_project_id(project_id):
            self._enqueue_reconcile(project_id)

    # --- hints / debounce (loop thread) ---------------------------------------

    def _tombstoned(self, pid: str) -> bool:
        until = self._tombstones.get(pid)
        if until is None:
            return False
        if time.monotonic() >= until:
            del self._tombstones[pid]
            return False
        return True

    def _on_hints(self, hints: list[Hint]) -> None:
        if not self._running:
            return
        mono = time.monotonic()
        for pid, rel, ts, _kind in hints:
            if self._tombstoned(pid):
                continue
            # String work only: this runs for every event of a
            # `micromamba create` too.
            prefix = config.env_prefix_of(rel)
            if prefix is not None:
                self._envs.setdefault(pid, set()).add(prefix)
            if config.under_prefix(rel, self._envs.get(pid, ())):
                continue
            p = self._pending.get(pid)
            if p is None:
                p = self._pending[pid] = _Pending(mono, mono, ts)
            p.last_mono = mono
            if rel in p.paths or len(p.paths) < MAX_PENDING_PATHS:
                p.paths[rel] = ts
            else:
                p.overflow = True

    def _on_lost(self) -> None:
        log.warning("change_tracking_events_lost")
        self._enqueue_reconcile_all()

    def _on_renamed(self, old: str, new: str) -> None:
        self._tombstones[old] = time.monotonic() + TOMBSTONE_S
        self._tombstones.pop(new, None)
        if old in self._preexisting:
            self._preexisting.add(new)
        envs = self._envs.pop(old, None)
        if envs:
            self._envs.setdefault(new, set()).update(envs)
        # Re-key, don't drop: the old id's pending edits are edits of the
        # project now called `new`.
        c = self._carry.pop(old, None)
        if c is not None:
            c.project_id = new
            if new in self._carry:
                self._carry[new].merge(c)
            else:
                self._carry[new] = c
        p = self._pending.pop(old, None)
        if p is not None:
            q = self._pending.get(new)
            if q is None:
                self._pending[new] = p
            else:
                q.first_mono = min(q.first_mono, p.first_mono)
                q.first_ts = min(q.first_ts, p.first_ts)
                q.paths.update(p.paths)
                q.overflow = q.overflow or p.overflow
        for kind, payload in self._high:
            if kind == "batch" and payload.project_id == old:
                payload.project_id = new
        self._low = deque(j for j in self._low if j != ("reconcile", old))
        self._low_set.discard(old)
        self._clean_index.discard(old)
        self._clean_index.discard(new)
        # Ahead of everything: a re-keyed batch for `new` must find the
        # moved repo, not create a fresh one.
        self._high.appendleft(("move", (old, new)))
        self._kick()

    def _window_open(self, pid: str) -> bool:
        try:
            return bool(_ledger().ledger.has_open_window(pid))
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _terminals() -> Any:
        """Terminal sessions snapshot for off-loop attribution (on the loop)."""
        try:
            return _ledger().terminal_snapshot()
        except Exception:  # noqa: BLE001
            return None

    def _attribute(self, pid: str, rel: str, ts: float, terminals: Any = None) -> Any:
        """Thread-safe when ``terminals`` (a snapshot from _terminals()) is given."""
        try:
            return _ledger().attribute(pid, rel, ts, terminals=terminals)
        except Exception:  # noqa: BLE001
            log.warning("change_tracking_attribution_failed", project_id=pid, exc_info=True)
            return _UNKNOWN

    def _attribute_many(
        self, pid: str, paths: dict[str, float], terminals: Any
    ) -> dict[str, tuple[Any, float]]:
        return {rel: (self._attribute(pid, rel, ts, terminals), ts) for rel, ts in paths.items()}

    def _attribute_into(self, sealed: _Sealed, pid: str, paths: dict[str, float]) -> None:
        """Attribute ``paths`` into ``sealed`` now: inline for a small batch,
        else started in a thread (sealed.resolve() collects it)."""
        if not paths:
            return
        terminals = self._terminals()
        if len(paths) <= INLINE_ATTRIBUTION:
            sealed.merge_attrs(self._attribute_many(pid, paths, terminals))
            return
        task = asyncio.ensure_future(
            asyncio.to_thread(self._attribute_many, pid, paths, terminals)
        )
        self._attr_tasks.add(task)
        task.add_done_callback(self._attr_tasks.discard)
        sealed.tasks.append(task)

    def _seal(self, pid: str, *, force: bool = False) -> _Sealed | None:
        p = self._pending.pop(pid, None)
        if p is None:
            return None
        sealed = _Sealed(pid, p.first_ts, force=force)
        self._attribute_into(sealed, pid, p.paths)
        self._push_high(("batch", sealed))
        return sealed

    def _seal_all(self) -> None:
        for pid in list(self._pending):
            self._seal(pid)

    def _tick(self) -> None:
        mono = time.monotonic()
        quiet, max_wait = config.quiet_s(), config.max_wait_s()
        for pid, p in list(self._pending.items()):
            if mono - p.last_mono < quiet and mono - p.first_mono < max_wait:
                continue
            if mono - p.first_mono < WINDOW_MAX_DEFER_S and self._window_open(pid):
                continue
            self._seal(pid)
        if mono >= self._next_liveness:
            self._next_liveness = mono + LIVENESS_S
            if (
                not self._polling
                and not self._watcher_starting
                and (self._watcher is None or not self._watcher.alive())
            ):
                self._polling = True
                log.warning("change_tracking_polling_fallback", reason="watcher_dead")
        if self._polling and mono >= self._next_poll:
            self._next_poll = mono + config.poll_s()
            self._enqueue_reconcile_all()
        if mono >= self._next_safety:
            self._next_safety = mono + SAFETY_RECONCILE_S
            self._enqueue_reconcile_all()

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(max(0.02, min(0.25, config.quiet_s() / 4)))
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                log.warning("change_tracking_tick_failed", exc_info=True)

    # --- queue -----------------------------------------------------------------

    def _kick(self) -> None:
        if self._wake is not None:
            self._wake.set()

    def _push_high(self, job: tuple[str, Any]) -> None:
        self._high.append(job)
        self._kick()

    def _enqueue_reconcile(self, pid: str) -> None:
        if pid in self._low_set:
            return
        self._low_set.add(pid)
        self._low.append(("reconcile", pid))
        self._kick()

    def _project_dirs(self) -> list[str]:
        try:
            entries = list(os.scandir(self._root or config.projects_root()))
        except OSError:
            return []
        return sorted(
            e.name for e in entries
            if config.valid_project_id(e.name) and e.is_dir(follow_symlinks=False)
        )

    def _enqueue_reconcile_all(self) -> None:
        for pid in sorted(set(self._project_dirs()) | set(store.list_repos())):
            self._enqueue_reconcile(pid)

    def _next_job(self) -> tuple[str, Any] | None:
        if self._high:
            kind, payload = self._high.popleft()
            if kind == "batch":
                # Fold every other queued batch for this project into this
                # one: a single commit pass covers them all anyway, and this
                # way it has all their seal-time attributions.
                keep: deque[tuple[str, Any]] = deque()
                for job in self._high:
                    if job[0] == "batch" and job[1].project_id == payload.project_id:
                        payload.merge(job[1])
                    else:
                        keep.append(job)
                self._high = keep
            return kind, payload
        if self._low:
            kind, payload = self._low.popleft()
            if kind == "reconcile":
                self._low_set.discard(payload)
            return kind, payload
        return None

    @staticmethod
    def _job_pids(kind: str, payload: Any) -> frozenset[str]:
        if kind == "batch":
            return frozenset((payload.project_id,))
        if kind == "reconcile":
            return frozenset((payload,))
        if kind == "move":
            return frozenset(payload)
        if kind == "purge":
            return frozenset((payload[0],))
        return frozenset()

    async def _project_drained(self, pid: str) -> None:
        """Until no job for ``pid`` is queued or running.

        Other projects' low-priority reconciles are not waited for: after
        startup or a safety sweep there is one per project, and a restore
        should not sit behind all of them. This project's own reconcile (the
        next share of a pass the byte cap cut short) is moved to the front
        of the low queue instead, so it runs as soon as high work allows.
        """
        job = ("reconcile", pid)
        while True:
            if pid in self._low_set and self._low and self._low[0] != job:
                self._low = deque([job, *(j for j in self._low if j != job)])
            busy = (
                pid in self._current_pids
                or pid in self._low_set
                or any(pid in self._job_pids(k, p) for k, p in self._high)
            )
            if not busy:
                return
            await asyncio.sleep(0.02)

    async def _drained(self, *, high_only: bool, pending: bool = False) -> None:
        while True:
            empty = not self._high and not self._busy
            if not high_only:
                empty = empty and not self._low
            if pending:
                empty = empty and not self._pending
            if empty:
                return
            await asyncio.sleep(0.02)

    async def _worker(self) -> None:
        assert self._wake is not None
        # This task is the only writer of the shadow repos, so only its git
        # calls may clear a lock a killed git left behind (see store.OWNS_LOCKS).
        store.OWNS_LOCKS.set(True)
        while True:
            self._wake.clear()
            job = self._next_job()
            if job is None:
                await self._wake.wait()
                continue
            self._busy = True
            kind, payload = job
            self._current_pids = self._job_pids(kind, payload)
            try:
                if kind == "batch":
                    await self._commit_project(payload.project_id, payload)
                elif kind == "reconcile":
                    await self._commit_project(payload, None)
                elif kind == "move":
                    await self._move(*payload)
                elif kind == "rebuild":
                    await self._rebuild_index()
                elif kind == "purge":
                    await self._purge_job(*payload)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.warning("change_tracking_job_failed", kind=kind, exc_info=True)
            finally:
                self._busy = False
                self._current_pids = frozenset()
            # Let request handlers run between jobs on a busy tracker.
            await asyncio.sleep(0)

    # --- jobs ------------------------------------------------------------------

    async def _move(self, old: str, new: str) -> None:
        try:
            if store.repo_exists(old) and store.repo_exists(new) and self._db is not None:
                # The repo at `new` (a deleted project of the same name) is
                # archived by move_repo; its index rows would otherwise mix
                # with the moved project's.
                await self._db.delete_file_changes(new)
            moved = await store.move_repo(old, new)
            if moved and self._db is not None:
                await self._db.rename_file_changes_project(old, new)
            if moved:
                # Resend the moved history under its new id; the server's
                # upsert moves the records already there.
                await self._forget_change_log(old)
                await self._forget_change_log(new)
                self._notify_change_log(new)
            log.info("change_tracking_project_renamed", old=old, new=new, moved=moved)
        except Exception:  # noqa: BLE001
            log.warning("change_tracking_rename_failed", old=old, new=new, exc_info=True)
        await self._commit_project(new, None)

    async def _rebuild_index(self) -> None:
        """The DB index is a cache of the shadow repos: refill it from the
        commit trailers when it is behind (DB deleted or restored, crash
        between commit and insert)."""
        if self._db is None:
            return
        for pid in store.list_repos():
            try:
                in_git = await store.count_commits(pid)
                in_db = await self._db.count_file_change_commits(pid)
                if in_db >= in_git:
                    continue
                rows = await store.commit_rows(pid)
                added = await self._db.add_file_changes(rows)
                log.info("change_tracking_index_rebuilt", project_id=pid,
                         commits=in_git, had=in_db, rows_added=added)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.warning("change_tracking_index_rebuild_failed", project_id=pid,
                            exc_info=True)

    def _excluded(self, pid: str, sealed: _Sealed | None) -> set[str] | None:
        """Paths whose batch is still open (not sealed): left out of this
        pass so an in-progress operation lands in its own commit. A forced
        pass (flush) seals and takes them instead. None = nothing excluded."""
        if sealed is not None and sealed.force:
            more = self._pending.pop(pid, None)
            if more is not None:
                self._attribute_into(sealed, pid, more.paths)
            return None
        p = self._pending.get(pid)
        if p is None:
            return None
        if p.overflow:
            return {""}
        return set(p.paths)

    @staticmethod
    def _filter_candidates(
        work: str,
        cands: list[str],
        excluded: set[str] | None,
        first: set[str] | None = None,
        budget: int | None = None,
        envs: frozenset[str] | None = None,
    ) -> _Filtered:
        """What of git's candidate list gets staged. Runs in a thread: one
        lstat per path.

        ``budget``: most bytes of file content to take this pass (see
        config.max_project_bytes); files beyond it are counted, not taken.
        ``first``: paths to take before the rest (the live batch's), so the
        edit someone just made is never the one the budget pushes out.
        ``envs``: environment prefixes; nothing under them is taken (git
        already skipped their untracked files; this drops tracked ones).
        """
        cap = config.max_file_bytes()
        res = _Filtered()
        if first:
            cands = sorted(cands, key=lambda r: r not in first)
        used = 0
        for rel in cands:
            if not rel or rel.endswith("/"):
                # "dir/" = an untracked nested repository: never a gitlink.
                continue
            if config.is_ignored(rel):
                continue
            if envs and config.under_prefix(rel, envs):
                continue
            if excluded and any(a in excluded for a in _ancestors(rel)):
                continue
            try:
                st = os.lstat(os.path.join(work, rel))
            except (FileNotFoundError, NotADirectoryError):
                res.paths.append(rel)  # deleted
                continue
            except OSError:
                continue
            mode = st.st_mode
            if stat.S_ISLNK(mode) or stat.S_ISDIR(mode):
                # A directory here is a tracked file replaced by a folder:
                # update-index --remove drops the stale entry.
                res.paths.append(rel)
            elif stat.S_ISREG(mode):
                if st.st_size > cap:
                    continue
                # `used and`: always take at least one file, so a budget
                # set below the file cap cannot stall a project forever.
                if budget is not None and used and used + st.st_size > budget:
                    res.skipped_files += 1
                    res.skipped_bytes += st.st_size
                    continue
                used += st.st_size
                res.paths.append(rel)
                res.sizes[rel] = st.st_size
            # fifos, sockets, devices: not content
        return res

    async def _candidates(
        self,
        pid: str,
        work: str,
        excluded: set[str] | None,
        first: set[str] | None = None,
    ) -> _Filtered:
        # A copy: hints may add to the cached set while this runs.
        known = set(self._envs.get(pid, ()))
        envs = await asyncio.to_thread(self._live_envs, work, known)
        cands = await store.list_candidates(pid, work, envs)
        # A prefix nobody announced (made while tracking was off, or in
        # polling mode): its marker shows up in git's list. Found once; the
        # next pass excludes it from the walk.
        for rel in cands:
            prefix = config.env_prefix_of(rel)
            if prefix is not None and not config.under_prefix(prefix, envs):
                envs.add(prefix)
        # Found by hints meanwhile: kept, checked on the next pass.
        envs |= self._envs.get(pid, set()) - known
        if envs:
            self._envs[pid] = envs
        else:
            self._envs.pop(pid, None)
        return await asyncio.to_thread(
            self._filter_candidates, work, cands,
            set(excluded) if excluded else None, first, config.max_project_bytes(),
            frozenset(envs),
        )

    @staticmethod
    def _live_envs(work: str, known: set[str]) -> set[str]:
        """The known prefixes that still hold their marker (one or two stats
        each): a deleted env, or a folder that only had a stray marker
        removed, is an ordinary folder again."""
        return {
            d for d in known
            if config.is_env_prefix(os.path.join(work, *d.split("/")))
        }

    def _note_capped(self, pid: str, res: _Filtered) -> None:
        """The byte budget left files for later: say so (once per project
        per run, with counts) and queue the pass that takes the next share."""
        if not res.skipped_files:
            return
        self._incomplete.add(pid)
        if pid not in self._capped_logged:
            self._capped_logged.add(pid)
            log.warning("change_tracking_project_bytes_capped", project_id=pid,
                        staged_files=len(res.sizes), skipped_files=res.skipped_files,
                        skipped_bytes=res.skipped_bytes, cap=config.max_project_bytes())
        else:
            log.debug("change_tracking_project_bytes_capped", project_id=pid,
                      skipped_files=res.skipped_files, skipped_bytes=res.skipped_bytes)
        self._enqueue_reconcile(pid)

    async def _commit_project(self, pid: str, sealed: _Sealed | None) -> None:
        if not config.valid_project_id(pid) or self._tombstoned(pid):
            return
        work = os.path.join(self._root, pid)
        self._incomplete.discard(pid)
        try:
            await self._commit_project_inner(pid, work, sealed)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._clean_index.discard(pid)
            self._incomplete.add(pid)
            log.warning("change_tracking_commit_failed", project_id=pid, error=str(e),
                        exc_info=not isinstance(e, store.GitError))

    async def _commit_project_inner(self, pid: str, work: str, sealed: _Sealed | None) -> None:
        carried = self._carry.pop(pid, None)
        if carried is not None:
            if sealed is None:
                sealed = carried
            else:
                sealed.merge(carried)
        if os.path.islink(work):
            # The folder was replaced by a symlink (to data elsewhere, a
            # shared checkout...). Not a project we record — and certainly
            # not one whose every file was just deleted, which is what the
            # missing-folder path below would commit.
            if pid not in self._symlink_warned:
                self._symlink_warned.add(pid)
                log.warning("change_tracking_project_symlinked", project_id=pid, path=work)
            return
        self._symlink_warned.discard(pid)
        dir_exists = os.path.isdir(work)
        has_repo = store.repo_exists(pid)
        if not dir_exists:
            if not has_repo or not await store.head(pid):
                # Never create a repo for a folder that isn't there.
                return
            if sealed is not None:
                await sealed.resolve()
            # The whole project is gone: record the deletions.
            await store.git(pid, "read-tree", "--empty")
            self._clean_index.discard(pid)
            changes = await store.staged_changes(pid, None)
            if changes:
                await self._commit_changes(pid, None, changes, sealed)
            return

        await store.ensure_repo(pid)
        if pid not in self._clean_index:
            await store.reset_index(pid, work)
            self._clean_index.add(pid)
        excluded = self._excluded(pid, sealed)
        if sealed is not None:
            await sealed.resolve()
        hinted = set(sealed.attrs) if sealed else set()

        # head(), not "a repo dir exists": ensure_repo has just created one,
        # and a first pass that failed after `git init` (timeout, full disk)
        # left a repo with no commits — that project still needs a baseline.
        if pid in self._preexisting and not await store.head(pid):
            # First sight of a project that existed before tracking started:
            # record its current state as a baseline (not indexed as
            # changes — nobody "created" those files just now), minus the
            # paths a live event is about, which get a normal commit below.
            base_ex = (excluded or set()) | hinted
            res = await self._candidates(pid, work, base_ex or None)
            await store.stage(pid, work, res.paths, res.sizes)
            if res.skipped_files:
                # Over the byte budget: the staged share stays in the index
                # and the next pass adds the next one; the baseline commit
                # waits for the pass that has it all, and the live batch's
                # attributions wait with it.
                if sealed is not None and sealed.attrs:
                    sealed.force = False
                    self._carry[pid] = sealed
                self._note_capped(pid, res)
                return
            changes = await store.staged_changes(pid, work)
            tree = await store.tree_for(pid, changes, whole_index=True, work_tree=work)
            msg = store.commit_message(pid, changes, "unknown", "none", None, baseline=True)
            sha = await store.write_commit(pid, tree, None, msg, "unknown", time.time())
            log.info("change_tracking_baseline", project_id=pid, commit=sha, files=len(changes))

        res = await self._candidates(pid, work, excluded, hinted)
        if res.paths:
            try:
                await store.stage(pid, work, res.paths, res.sizes)
            except store.GitError:
                # Something changed shape between listing and staging (a
                # file became a folder...): list again and retry once.
                await store.reset_index(pid, work)
                res = await self._candidates(pid, work, excluded, hinted)
                await store.stage(pid, work, res.paths, res.sizes)
        changes = await store.staged_changes(pid, work)
        if changes:
            await self._commit_changes(pid, work, changes, sealed)
        self._note_capped(pid, res)

    def _lookup(self, sealed: _Sealed | None, rel: str) -> tuple[Any, float] | None:
        if sealed is None or not sealed.attrs:
            return None
        for a in _ancestors(rel):
            hit = sealed.attrs.get(a)
            if hit is not None:
                return hit
        return None

    def _group_changes(
        self,
        pid: str,
        work: str | None,
        changes: list[store.Change],
        sealed: _Sealed | None,
        terminals: Any,
    ) -> dict[_GroupKey, list[tuple[store.Change, float]]]:
        """Attribute each change and group by (actor, source, session, tool
        call, operation, restore source). Runs in a thread: an lstat and a
        ledger match per path."""
        now = time.time()
        groups: dict[_GroupKey, list[tuple[store.Change, float]]] = {}
        for c in sorted(changes, key=lambda c: c.path):
            # A rename is attributed by its destination only: the source's
            # hint may be an earlier edit of the old name (events can lag a
            # flush), while the destination's ctime marks the move itself.
            hit = self._lookup(sealed, c.path)
            if hit is not None:
                attr, ts = hit
            else:
                ts = now
                if c.status != "D" and work:
                    # ctime too: a rename (mv) keeps the mtime of the last
                    # write, which may predate the claim window of the mv.
                    with contextlib.suppress(OSError):
                        st = os.lstat(os.path.join(work, c.path))
                        ts = min(now, max(st.st_mtime, st.st_ctime))
                elif sealed is not None:
                    ts = sealed.first_ts
                attr = self._attribute(pid, c.path, ts, terminals)
            key = (
                getattr(attr, "actor", "unknown") or "unknown",
                getattr(attr, "actor_source", "none") or "none",
                getattr(attr, "session_id", None),
                getattr(attr, "tool_call_id", None),
                getattr(attr, "operation", None),
                getattr(attr, "restore_source", None),
            )
            groups.setdefault(key, []).append((c, ts))
        return groups

    async def _commit_changes(
        self,
        pid: str,
        work: str | None,
        changes: list[store.Change],
        sealed: _Sealed | None,
    ) -> None:
        groups = await asyncio.to_thread(
            self._group_changes, pid, work, changes, sealed, self._terminals()
        )

        ordered = sorted(groups.items(), key=lambda kv: max(ts for _, ts in kv[1]))
        sizes = await store.blob_sizes(pid, [c.dst_sha for c in changes if c.status != "D"])
        whole = len(ordered) == 1
        rows: list[dict[str, Any]] = []
        for (actor, source, session, call, op, restored), items in ordered:
            group = [c for c, _ in items]
            ts = max(t for _, t in items)
            parent = await store.head(pid)
            tree = await store.tree_for(pid, group, whole_index=whole, work_tree=work)
            extra = {"tool_call_id": call, "operation": op, "restore_source": restored}
            msg = store.commit_message(pid, group, actor, source, session, **extra)
            sha = await store.write_commit(pid, tree, parent, msg, actor, ts)
            rows.extend(store.change_rows(pid, sha, _iso(ts), group, actor, source,
                                          session, sizes, **extra))
            log.info("change_tracking_commit", project_id=pid, commit=sha[:12],
                     actor=actor, actor_source=source, files=len(group))
        if rows and self._db is not None:
            try:
                await self._db.add_file_changes(rows)
            except Exception:  # noqa: BLE001 — rebuilt from git at next start
                log.warning("change_tracking_index_write_failed", project_id=pid,
                            exc_info=True)
        # After the commit, never in its way: the sender only learns the
        # project has news, and reads the commits from git in its own task.
        self._notify_change_log(pid)
        await self._maybe_gc(pid)

    async def _maybe_gc(self, pid: str) -> None:
        mono = time.monotonic()
        last = self._last_gc.get(pid, self._started_mono)
        if mono - last < GC_INTERVAL_S:
            return
        self._last_gc[pid] = mono
        try:
            await store.gc(pid)
        except Exception:  # noqa: BLE001
            log.info("change_tracking_gc_failed", project_id=pid)


tracker = ChangeTracker()
