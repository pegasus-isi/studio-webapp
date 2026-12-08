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
splits the result into one commit per (actor, actor_source, session) so the
history never credits the AI with the user's edit or vice versa.

Every failure is logged and swallowed: change tracking is a recorder, and a
broken recorder must never break a save.

Research timing (``config.research_timing()``: research mode on and the
research event writer running; otherwise everything below is v1, byte for
byte):

* quiet window 0.25 s, and a new event for a path whose previous event is
  older than that seals the batch first — two saves are two code states even
  when a busy sibling keeps the batch alive;
* only project/path-scoped claim windows defer sealing (an all-projects
  run_command window does not);
* at seal the hinted regular files are read in a thread (the snapshot that
  fixes the code state); the commit pass writes those bytes as blobs and
  stages them through the index, instead of re-reading the disk;
* attribution is resolved ``attribution_grace_s`` after the batch's last
  event (the Jupyter hook claim arrives ~1 s after a save), then the batch
  is queued; queued research batches are never folded, so they commit in
  seal order;
* each committed path emits a File.* research event carrying its own
  observed time.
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

from . import config, store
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


_UNKNOWN = _Attr()


def _research_events():
    # Lazy and optional: the research package must never be able to stop
    # the tracker from importing.
    from services.research import events as _events_mod
    return _events_mod


def _research_config():
    from services.research import config as _rconfig
    return _rconfig


def _research_redact():
    from services.research import redact as _redact
    return _redact


#: Events kept per path in a research batch: the first and the latest ones.
_MAX_PATH_EVENTS = 32

_INITIATOR_BY_ACTOR = {"user": "UserDirectAction", "unknown": "X-Unknown"}
_FILE_EVENT = {"A": "File.Create", "M": "File.Edit", "T": "File.Edit",
               "D": "File.Delete", "R": "File.Rename"}


def _initiator(actor: str | None) -> str:
    if actor and actor.startswith("ai:"):
        return "ToolReaction"
    return _INITIATOR_BY_ACTOR.get(actor or "unknown", "X-Unknown")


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
    #: Research timing only (see the module docstring).
    research: bool = False
    #: rel → [(ts, kind)]: first event + the latest ones (bounded)
    events: dict[str, list[tuple[float, str]]] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)


class _CaptureBudget:
    """Bytes held by seal-time snapshots not yet committed (all projects).

    Reserved by the capture thread, released after the commit pass (or when
    the batch is dropped). Over budget, a file is simply not snapshotted and
    takes v1's disk-staging path."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.used = 0

    def reserve(self, n: int, limit: int) -> bool:
        with self._lock:
            if self.used + n > limit:
                return False
            self.used += n
            return True

    def release(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            self.used = max(0, self.used - n)


_budget = _CaptureBudget()


def _release_capture(sealed: "_Sealed") -> None:
    """Give a batch's snapshot bytes back to the budget (idempotent)."""
    task, sealed.capture_task = sealed.capture_task, None
    if task is not None:
        sealed.drop_captures = True

        def done(fut: asyncio.Future) -> None:
            with contextlib.suppress(BaseException):
                _budget.release(fut.result()[1])

        task.add_done_callback(done)
    n, sealed.capture_bytes = sealed.capture_bytes, 0
    _budget.release(n)
    sealed.captures = {}


@dataclass
class _Capture:
    """A path's content as read when its batch sealed."""
    kind: str  # "file" | "deleted" | "secret"
    data: bytes = b""
    mode: str = "100644"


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
    # --- research timing only ---
    research: bool = False
    overflow: bool = False
    events: dict[str, list[tuple[float, str]]] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    #: rel → event ts, attributed when the grace period ends
    attr_paths: dict[str, float] = field(default_factory=dict)
    attr_due: float = 0.0
    #: The seal-time snapshot, running in a thread → (captures, bytes held)
    capture_task: asyncio.Future | None = None
    captures: dict[str, _Capture] = field(default_factory=dict)
    capture_bytes: int = 0
    #: The project was renamed after the snapshot started: its reads may
    #: have hit the old folder's absence, so the snapshot is not trusted.
    drop_captures: bool = False
    #: Captured paths this pass actually staged from the snapshot.
    staged_captures: set[str] = field(default_factory=set)

    def merge_attrs(self, attrs: dict[str, tuple[Any, float]]) -> None:
        for rel, (attr, ts) in attrs.items():
            if rel not in self.attrs or self.attrs[rel][1] <= ts:
                self.attrs[rel] = (attr, ts)

    def merge(self, other: _Sealed) -> None:
        self.merge_attrs(other.attrs)
        self.tasks.extend(other.tasks)
        self.first_ts = min(self.first_ts, other.first_ts)
        self.force = self.force or other.force
        if other.research:
            # Only reached through _carry (research batches are never
            # folded): keep the observations of both; self is the newer
            # batch, so its snapshot wins where both have one.
            for rel, evs in other.events.items():
                mine = self.events.get(rel, [])
                self.events[rel] = sorted(evs + mine)[-_MAX_PATH_EVENTS:]
                self.counts[rel] = self.counts.get(rel, 0) + other.counts.get(rel, 0)
            self.overflow = self.overflow or other.overflow
            if other.capture_task is not None and other.capture_task is not self.capture_task:
                # Its bytes are not needed: the newer snapshot or the disk
                # stands in for them.
                other.drop_captures = True
            _release_capture(other)

    async def resolve(self) -> None:
        if self.capture_task is not None:
            task, self.capture_task = self.capture_task, None
            try:
                caps, nbytes = await task
                self.capture_bytes = nbytes
                if not self.drop_captures:
                    self.captures = caps
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — no snapshot: v1 disk staging
                log.warning("change_tracking_capture_failed",
                            project_id=self.project_id, exc_info=True)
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
    #: research only: (rel, (size, mtime_ns)) kept out for secret content
    secrets: list[tuple[str, tuple[int, int]]] = field(default_factory=list)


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
        #: Research timing: sealed batches waiting out the attribution
        #: grace period, FIFO per project (= seal order).
        self._graced: dict[str, deque[_Sealed]] = {}
        #: Research: (rel, size, mtime_ns) already reported as secret-skipped
        #: (an untracked secret file stays a candidate on every pass).
        self._redacted_seen: dict[str, set[tuple[str, int, int]]] = {}

    @property
    def running(self) -> bool:
        return self._running

    @property
    def polling(self) -> bool:
        return self._polling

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
            self._release_graced(time.time(), force=True)
            await asyncio.wait_for(self._drained(high_only=True), timeout=STOP_FLUSH_S)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            log.info("change_tracking_stop_flush_incomplete")
        await self._teardown()
        log.info("change_tracking_stopped")

    async def _teardown(self) -> None:
        self._running = False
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

    async def flush(self, project_id: str | None = None, timeout: float = 30.0) -> None:
        """Commit everything now: seal pending batches (attributing them
        now), run a full commit pass for the project(s), wait for the queue
        to drain. Never raises."""
        if not self._running or self._loop is None:
            return
        try:
            if asyncio.get_running_loop() is not self._loop:
                fut = asyncio.run_coroutine_threadsafe(
                    self.flush(project_id, timeout), self._loop
                )
                await asyncio.wait_for(asyncio.wrap_future(fut), timeout + 1)
                return
            # Batches waiting out the attribution grace go first, in seal
            # order, attributed now: a flush means "commit everything now".
            self._release_graced(time.time(), force=True, only=project_id)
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
            await asyncio.wait_for(self._drained(high_only=False), timeout)
        except asyncio.TimeoutError:
            log.warning("change_tracking_flush_timeout", project_id=project_id)
        except Exception:  # noqa: BLE001
            log.warning("change_tracking_flush_failed", project_id=project_id, exc_info=True)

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
        c = self._carry.pop(pid, None)
        if c is not None:
            _release_capture(c)
        for s in self._graced.pop(pid, ()):
            _release_capture(s)
        self._redacted_seen.pop(pid, None)
        for kind, job in self._high:
            if kind == "batch" and job.project_id == pid:
                _release_capture(job)
        self._high = deque(
            j for j in self._high if not (j[0] == "batch" and j[1].project_id == pid)
        )
        self._low = deque(j for j in self._low if j != ("reconcile", pid))
        self._low_set.discard(pid)
        self._clean_index.discard(pid)
        self._last_gc.pop(pid, None)
        self._capped_logged.discard(pid)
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
        log.info("change_tracking_purged", project_id=pid, repo=had_repo, rows=rows)
        self._emit("X-History.Purge", project_id=pid, initiator="UserDirectAction",
                   payload={"repo": had_repo, "rows": rows})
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
        wopen: dict[str, bool] = {}
        research: bool | None = None
        for pid, rel, ts, kind in hints:
            if self._tombstoned(pid):
                continue
            p = self._pending.get(pid)
            if p is not None and p.research and rel in p.events:
                # Research split rule: this path's previous save has been
                # quiet for a full window (a busy sibling kept the batch
                # alive) — it is its own code state, so seal it now.
                if ts - p.events[rel][-1][0] >= config.quiet_s():
                    if pid not in wopen:
                        wopen[pid] = self._window_open(pid, scoped_only=True)
                    if not wopen[pid]:
                        # By now this new write is on disk, so the old
                        # batch must not snapshot `rel`: it would record the
                        # new bytes as the earlier save. `rel` stays pending
                        # in the new batch, which excludes it from the old
                        # batch's pass; only the earlier save's File event is
                        # lost (the tick normally seals before this).
                        self._seal(pid, skip_capture=rel)
                        p = None
            if p is None:
                if research is None:
                    research = config.research_timing()
                p = self._pending[pid] = _Pending(mono, mono, ts, research=research)
            p.last_mono = mono
            if rel in p.paths or len(p.paths) < MAX_PENDING_PATHS:
                p.paths[rel] = ts
                if p.research:
                    evs = p.events.get(rel)
                    if evs is None:
                        p.events[rel] = [(ts, kind)]
                    else:
                        evs.append((ts, kind))
                        if len(evs) > _MAX_PATH_EVENTS:
                            del evs[1]  # keep the first and the latest
                    p.counts[rel] = p.counts.get(rel, 0) + 1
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
                for rel, evs in p.events.items():
                    q.events[rel] = sorted(evs + q.events.get(rel, []))[-_MAX_PATH_EVENTS:]
                    q.counts[rel] = q.counts.get(rel, 0) + p.counts.get(rel, 0)
        graced = self._graced.pop(old, None)
        if graced:
            for g in graced:
                g.project_id = new
                # The snapshot may have read the folder mid-rename.
                _release_capture(g)
            self._graced[new] = deque([*graced, *self._graced.get(new, ())])
        for kind, payload in self._high:
            if kind == "batch" and payload.project_id == old:
                payload.project_id = new
                if payload.research:
                    _release_capture(payload)
        self._low = deque(j for j in self._low if j != ("reconcile", old))
        self._low_set.discard(old)
        self._clean_index.discard(old)
        self._clean_index.discard(new)
        # Ahead of everything: a re-keyed batch for `new` must find the
        # moved repo, not create a fresh one.
        self._high.appendleft(("move", (old, new)))
        self._kick()

    def _window_open(self, pid: str, *, scoped_only: bool = False) -> bool:
        try:
            if scoped_only:
                return bool(_ledger().ledger.has_open_window(pid, scoped_only=True))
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

    def _seal(
        self, pid: str, *, force: bool = False, skip_capture: str | None = None
    ) -> _Sealed | None:
        p = self._pending.pop(pid, None)
        if p is None:
            return None
        sealed = _Sealed(pid, p.first_ts, force=force)
        if not p.research:
            self._attribute_into(sealed, pid, p.paths)
            self._push_high(("batch", sealed))
            return sealed
        sealed.research = True
        sealed.overflow = p.overflow
        sealed.events, sealed.counts = p.events, p.counts
        sealed.attr_paths = dict(p.paths)
        try:
            rconfig = _research_config()
            max_files, budget = rconfig.capture_max_files(), rconfig.capture_budget_bytes()
            grace = rconfig.attribution_grace_s()
        except Exception:  # noqa: BLE001
            max_files, budget, grace = 0, 0, 0.0
        rels = [] if p.overflow or len(p.events) > max_files else sorted(
            r for r in p.events if r != skip_capture)
        if rels and self._root and not force:
            # The snapshot that fixes this save's code state: read now (in a
            # thread), written as blobs by the worker in the commit pass.
            sealed.capture_task = asyncio.ensure_future(asyncio.to_thread(
                self._capture_files, os.path.join(self._root, pid), rels, budget,
            ))
            self._attr_tasks.add(sealed.capture_task)
            sealed.capture_task.add_done_callback(self._attr_tasks.discard)
        sealed.attr_due = max(p.paths.values(), default=time.time()) + grace
        if force:
            self._attribute_into(sealed, pid, sealed.attr_paths)
            self._push_high(("batch", sealed))
        else:
            self._graced.setdefault(pid, deque()).append(sealed)
        return sealed

    @staticmethod
    def _capture_files(
        work: str, rels: list[str], budget: int
    ) -> tuple[dict[str, _Capture], int]:
        """Read the batch's regular files (thread). Paths not captured —
        ignored, symlinks, dirs, specials, too big, over budget, unreadable —
        take v1's disk path at commit time. Returns (captures, bytes held)."""
        caps: dict[str, _Capture] = {}
        held = 0
        cap = config.max_file_bytes()
        try:
            secret_check = _research_redact().has_high_confidence_secret
        except Exception:  # noqa: BLE001
            secret_check = None
        for rel in rels:
            if not rel or config.is_ignored(rel):
                continue
            full = os.path.join(work, rel)
            try:
                st = os.lstat(full)
            except (FileNotFoundError, NotADirectoryError):
                caps[rel] = _Capture("deleted")
                continue
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
                continue
            if _budget.used + st.st_size > budget:
                continue  # over budget: v1 disk staging for this one
            try:
                fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
                try:
                    fst = os.fstat(fd)
                    if not stat.S_ISREG(fst.st_mode):
                        raise OSError("not a regular file")
                    chunks: list[bytes] = []
                    size = 0
                    while size <= cap:
                        chunk = os.read(fd, min(1 << 20, cap + 1 - size))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        size += len(chunk)
                    data = b"".join(chunks)
                    mode = fst.st_mode
                finally:
                    os.close(fd)
            except OSError:
                continue
            if len(data) > cap:
                continue
            if secret_check is not None and secret_check(data):
                caps[rel] = _Capture("secret")
                continue
            if not _budget.reserve(len(data), budget):
                continue
            held += len(data)
            caps[rel] = _Capture("file", data, "100755" if mode & stat.S_IXUSR else "100644")
        return caps, held

    def _release_graced(self, now: float, *, force: bool = False,
                        only: str | None = None) -> None:
        """Queue the research batches whose grace period is over (all of
        them when ``force``), attributing them now — the ledger has the late
        hook claim by then. No-op when nothing waits (always, research off)."""
        if not self._graced:
            return
        for pid in list(self._graced):
            if only is not None and pid != only:
                continue
            q = self._graced[pid]
            while q and (force or q[0].attr_due <= now):
                s = q.popleft()
                self._attribute_into(s, pid, s.attr_paths)
                self._push_high(("batch", s))
            if not q:
                del self._graced[pid]

    def _seal_all(self) -> None:
        for pid in list(self._pending):
            self._seal(pid)

    def _tick(self) -> None:
        mono = time.monotonic()
        quiet, max_wait = config.quiet_s(), config.max_wait_s()
        now = time.time()
        for pid, p in list(self._pending.items()):
            if mono - p.last_mono < quiet and mono - p.first_mono < max_wait:
                # Research: a busy sibling (a log written every 100 ms) keeps
                # the batch from going quiet, and the split rule in _on_hints
                # only fires once the path's NEXT save is already on disk, so
                # the earlier save's bytes would be lost (two saves, one code
                # state). Seal as soon as any path of the batch has been quiet
                # for a full window: its snapshot is then taken before it can
                # change again. The cost is an extra snapshot of the busy
                # sibling, which max_wait would take anyway.
                if not (p.research and any(
                    now - evs[-1][0] >= quiet for evs in p.events.values() if evs
                )):
                    continue
            if mono - p.first_mono < WINDOW_MAX_DEFER_S and (
                self._window_open(pid, scoped_only=True) if p.research
                else self._window_open(pid)
            ):
                continue
            self._seal(pid)
        self._release_graced(time.time())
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
            # Research timing ticks finer: a save's snapshot is taken at the
            # first tick after its quiet window, and the next save may follow
            # within a few hundred ms.
            div = 10 if self._graced or any(p.research for p in self._pending.values()) else 4
            await asyncio.sleep(max(0.02, min(0.25, config.quiet_s() / div)))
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
            if kind == "batch" and not payload.research:
                # Fold every other queued batch for this project into this
                # one: a single commit pass covers them all anyway, and this
                # way it has all their seal-time attributions. Research
                # batches are never folded (nor folded into): each is one
                # save's code state, committed in seal order.
                keep: deque[tuple[str, Any]] = deque()
                for job in self._high:
                    if (job[0] == "batch" and job[1].project_id == payload.project_id
                            and not job[1].research):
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

    async def _drained(self, *, high_only: bool, pending: bool = False) -> None:
        while True:
            empty = not self._high and not self._busy
            if not high_only:
                empty = empty and not self._low
            if pending:
                empty = empty and not self._pending and not self._graced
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
            log.info("change_tracking_project_renamed", old=old, new=new, moved=moved)
            self._emit("X-Project.Rename", project_id=new, initiator="UserDirectAction",
                       payload={"old_project_id": old, "moved": moved})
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

    def _has_research_work(self, pid: str) -> bool:
        if self._graced.get(pid):
            return True
        p = self._pending.get(pid)
        if p is not None and p.research:
            return True
        return any(k == "batch" and j.project_id == pid and j.research
                   for k, j in self._high)

    def _research_excluded(self, pid: str, sealed: _Sealed | None) -> set[str] | None:
        """Research counterpart of _excluded: every path some *later* save of
        this project still has to commit — pending, waiting out the grace,
        or queued. Those saves get their own passes with their own
        snapshots; taking their paths from disk now would commit a later
        state under this save (or, for a reconcile, run ahead of them and
        make their older snapshot look like a revert)."""
        ex: set[str] = set()
        p = self._pending.get(pid)
        later: list[Any] = []
        if p is not None:
            if p.overflow:
                return {""}
            ex.update(p.paths)
        later.extend(self._graced.get(pid, ()))
        later.extend(j for k, j in self._high
                     if k == "batch" and j.project_id == pid and j.research and j is not sealed)
        for s in later:
            if s.overflow:
                return {""}
            ex.update(s.attr_paths)
            ex.update(s.attrs)
        return ex or None

    @staticmethod
    def _filter_candidates(
        work: str,
        cands: list[str],
        excluded: set[str] | None,
        first: set[str] | None = None,
        budget: int | None = None,
        research: bool = False,
    ) -> _Filtered:
        """What of git's candidate list gets staged. Runs in a thread: one
        lstat per path.

        ``budget``: most bytes of file content to take this pass (see
        config.max_project_bytes); files beyond it are counted, not taken.
        ``first``: paths to take before the rest (the live batch's), so the
        edit someone just made is never the one the budget pushes out.
        ``research``: also keep out regular files whose first MiB holds a
        high-confidence secret (listed in ``res.secrets``, path only).
        """
        cap = config.max_file_bytes()
        res = _Filtered()
        secret_check = None
        if research:
            try:
                secret_check = _research_redact().has_high_confidence_secret
            except Exception:  # noqa: BLE001
                secret_check = None
        if first:
            cands = sorted(cands, key=lambda r: r not in first)
        used = 0
        for rel in cands:
            if not rel or rel.endswith("/"):
                # "dir/" = an untracked nested repository: never a gitlink.
                continue
            if config.is_ignored(rel):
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
                if secret_check is not None:
                    try:
                        with open(os.path.join(work, rel), "rb",
                                  opener=lambda f, fl: os.open(
                                      f, fl | getattr(os, "O_NOFOLLOW", 0)
                                      | getattr(os, "O_NONBLOCK", 0))) as fh:
                            head = fh.read(1024 * 1024)
                    except OSError:
                        continue
                    if secret_check(head):
                        res.secrets.append((rel, (st.st_size, st.st_mtime_ns)))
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
        *,
        research: bool = False,
    ) -> _Filtered:
        cands = await store.list_candidates(pid, work)
        if not research:
            return await asyncio.to_thread(
                self._filter_candidates, work, cands,
                set(excluded) if excluded else None, first, config.max_project_bytes(),
            )
        res = await asyncio.to_thread(
            self._filter_candidates, work, cands,
            set(excluded) if excluded else None, first, config.max_project_bytes(), True,
        )
        for rel, sig in res.secrets:
            self._note_secret(pid, rel, sig)
        return res

    def _note_secret(self, pid: str, rel: str, sig: tuple[int, int] | None = None) -> None:
        """A file kept out of the shadow repo for its content: log and emit
        X-Research.Redacted once per (path, version) — path only."""
        key = (rel, *(sig or (-1, -1)))
        seen = self._redacted_seen.setdefault(pid, set())
        if key in seen:
            return
        if len(seen) > 10_000:
            seen.clear()
        seen.add(key)
        log.info("change_tracking_secret_skipped", project_id=pid)
        self._emit("X-Research.Redacted", project_id=pid, path=rel, initiator="ToolReaction",
                   payload={"reason": "secret-content"})

    def _note_capped(self, pid: str, res: _Filtered) -> None:
        """The byte budget left files for later: say so (once per project
        per run, with counts) and queue the pass that takes the next share."""
        if not res.skipped_files:
            return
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
        try:
            await self._commit_project_inner(pid, work, sealed)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._clean_index.discard(pid)
            log.warning("change_tracking_commit_failed", project_id=pid, error=str(e),
                        exc_info=not isinstance(e, store.GitError))

    async def _commit_project_inner(self, pid: str, work: str, sealed: _Sealed | None) -> None:
        try:
            await self._commit_project_pass(pid, work, sealed)
        finally:
            if sealed is not None and sealed.research:
                # The snapshot's bytes are in the repo (or abandoned): give
                # them back to the budget.
                _release_capture(sealed)

    async def _stage_captures(self, pid: str, caps: dict[str, _Capture]) -> None:
        files = [(rel, c) for rel, c in sorted(caps.items()) if c.kind == "file"]
        removals = [rel for rel, c in sorted(caps.items()) if c.kind == "deleted"]
        shas = await store.hash_objects(pid, [c.data for _, c in files])
        await store.stage_blobs(
            pid, [(c.mode, sha, rel) for (rel, c), sha in zip(files, shas)], removals,
        )

    async def _commit_project_pass(self, pid: str, work: str, sealed: _Sealed | None) -> None:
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
        # Research: this batch is one save's code state, staged from its
        # snapshot. A forced batch (flush) is v1's "everything on disk now".
        research = sealed is not None and sealed.research and not sealed.force
        scan_research = config.research_timing()
        if research or (
            not (sealed is not None and sealed.force) and self._has_research_work(pid)
        ):
            excluded = self._research_excluded(pid, sealed)
        else:
            excluded = self._excluded(pid, sealed)
        if sealed is not None:
            await sealed.resolve()
        hinted = set(sealed.attrs) if sealed else set()
        caps: dict[str, _Capture] = {}
        secret_rels: set[str] = set()
        if research and sealed is not None:
            for rel, c in sealed.captures.items():
                if c.kind == "secret":
                    secret_rels.add(rel)
                else:
                    caps[rel] = c
            for rel in sorted(secret_rels):
                self._note_secret(pid, rel)

        # head(), not "a repo dir exists": ensure_repo has just created one,
        # and a first pass that failed after `git init` (timeout, full disk)
        # left a repo with no commits — that project still needs a baseline.
        if pid in self._preexisting and not await store.head(pid):
            # First sight of a project that existed before tracking started:
            # record its current state as a baseline (not indexed as
            # changes — nobody "created" those files just now), minus the
            # paths a live event is about, which get a normal commit below.
            base_ex = (excluded or set()) | hinted | set(caps) | secret_rels
            res = await self._candidates(pid, work, base_ex or None, research=scan_research)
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
            self._emit("X-CodeState.Baseline", project_id=pid, code_state_id=sha,
                       tree_sha=tree, initiator="ToolReaction", payload={"files": len(changes)})

        if caps:
            try:
                await self._stage_captures(pid, caps)
            except store.GitError as e:
                # Fall back to v1 for these paths: whatever is on disk now.
                log.warning("change_tracking_capture_stage_failed", project_id=pid,
                            error=str(e)[:300])
                await store.reset_index(pid, work)
                caps = {}
        if sealed is not None:
            sealed.staged_captures = set(caps)
        skip = set(caps) | secret_rels
        if skip:
            excluded = (set(excluded) if excluded else set()) | skip

        res = await self._candidates(pid, work, excluded, hinted, research=scan_research)
        if res.paths:
            try:
                await store.stage(pid, work, res.paths, res.sizes)
            except store.GitError:
                # Something changed shape between listing and staging (a
                # file became a folder...): list again and retry once.
                await store.reset_index(pid, work)
                if caps:
                    await self._stage_captures(pid, caps)
                res = await self._candidates(pid, work, excluded, hinted, research=scan_research)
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
        attrs_out: dict[str, Any] | None = None,
    ) -> dict[tuple[str, str, str | None], list[tuple[store.Change, float]]]:
        """Attribute each change and group by (actor, source, session).
        Runs in a thread: an lstat and a ledger match per path."""
        now = time.time()
        groups: dict[tuple[str, str, str | None], list[tuple[store.Change, float]]] = {}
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
            )
            groups.setdefault(key, []).append((c, ts))
            if attrs_out is not None:
                attrs_out[c.path] = attr
        return groups

    async def _commit_changes(
        self,
        pid: str,
        work: str | None,
        changes: list[store.Change],
        sealed: _Sealed | None,
    ) -> None:
        # Research events need each change's full attribution (conversation,
        # operation); None when nothing would be emitted (research off).
        attr_map: dict[str, Any] | None = {} if self._emitting() else None
        groups = await asyncio.to_thread(
            self._group_changes, pid, work, changes, sealed, self._terminals(), attr_map
        )

        ordered = sorted(groups.items(), key=lambda kv: max(ts for _, ts in kv[1]))
        sizes = await store.blob_sizes(pid, [c.dst_sha for c in changes if c.status != "D"])
        whole = len(ordered) == 1
        rows: list[dict[str, Any]] = []
        for (actor, source, session), items in ordered:
            group = [c for c, _ in items]
            ts = max(t for _, t in items)
            parent = await store.head(pid)
            tree = await store.tree_for(pid, group, whole_index=whole, work_tree=work)
            extra = None
            if sealed is not None and sealed.research:
                extra = [("Studio-Observed-Ms", str(int(round(ts * 1000))))]
            msg = store.commit_message(pid, group, actor, source, session,
                                       extra_trailers=extra)
            sha = await store.write_commit(pid, tree, parent, msg, actor, ts)
            rows.extend(store.change_rows(pid, sha, _iso(ts), group, actor, source,
                                          session, sizes))
            if attr_map is not None:
                self._emit_file_events(pid, sha, parent, tree, items, attr_map, sealed, sizes)
            log.info("change_tracking_commit", project_id=pid, commit=sha[:12],
                     actor=actor, actor_source=source, files=len(group))
        if rows and self._db is not None:
            try:
                await self._db.add_file_changes(rows)
            except Exception:  # noqa: BLE001 — rebuilt from git at next start
                log.warning("change_tracking_index_write_failed", project_id=pid,
                            exc_info=True)
        await self._maybe_gc(pid)

    # --- research events ---------------------------------------------------------

    @staticmethod
    def _emitting() -> bool:
        try:
            return bool(_research_events().source_active("files"))
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _emit(event_type: str, **kw: Any) -> None:
        """events.emit for source "files"; never raises (emit itself never
        does, but the import might)."""
        try:
            _research_events().emit(event_type, source="files", **kw)
        except Exception:  # noqa: BLE001
            log.debug("change_tracking_research_emit_failed", exc_info=True)

    def _emit_file_events(
        self,
        pid: str,
        sha: str,
        parent: str | None,
        tree: str,
        items: list[tuple[store.Change, float]],
        attr_map: dict[str, Any],
        sealed: _Sealed | None,
        sizes: dict[str, int],
    ) -> None:
        """One File.* event per change of the commit just written. Its ts is
        the path's last observed watcher event (ms); a change no event
        announced (reconcile, missed event) gets the commit's time and
        ``observed: false``."""
        try:
            for c, ts in items:
                etype = _FILE_EVENT.get(c.status, "File.Edit")
                attr = attr_map.get(c.path)
                actor = getattr(attr, "actor", None) or "unknown"
                source = getattr(attr, "actor_source", None) or "none"
                session = getattr(attr, "session_id", None)
                operation = getattr(attr, "operation", None)
                detail = getattr(attr, "detail", None)
                evs = sealed.events.get(c.path) if sealed is not None else None
                payload: dict[str, Any] = {
                    "observed": bool(evs),
                    "captured": sealed is not None and c.path in sealed.staged_captures,
                    "parent_commit": parent,
                }
                if evs:
                    payload["first_observed_ms"] = int(round(evs[0][0] * 1000))
                    payload["n_fs_events"] = (sealed.counts.get(c.path, len(evs))
                                              if sealed is not None else len(evs))
                    payload["fs_kinds"] = sorted({k for _, k in evs})
                if c.status != "D":
                    payload["bytes"] = sizes.get(c.dst_sha)
                    payload["mode"] = c.dst_mode
                if operation:
                    payload["operation"] = operation
                edit_type = None
                if etype == "File.Edit":
                    edit_type = "X-Restore" if operation == "restore" else "GenericEdit"
                if operation == "restore" and detail:
                    payload["restore_source_commit"] = detail
                if c.status == "R":
                    path, dest = c.old_path, c.path
                else:
                    path, dest = c.path, None
                self._emit(
                    etype,
                    ts=evs[-1][0] if evs else ts,
                    initiator=_initiator(actor),
                    actor=actor,
                    actor_source=source,
                    project_id=pid,
                    path=path,
                    dest_path=dest,
                    code_state_id=sha,
                    tree_sha=tree,
                    # For the builtin chat the session is the request id.
                    request_id=session if actor == "ai:pegasus-chat" else None,
                    conversation_id=getattr(attr, "conversation_id", None),
                    edit_type=edit_type,
                    payload=payload,
                )
        except Exception:  # noqa: BLE001 — a recorder problem, never a commit problem
            log.warning("change_tracking_research_events_failed", project_id=pid,
                        exc_info=True)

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
