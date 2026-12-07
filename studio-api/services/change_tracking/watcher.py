"""Filesystem watcher: watchdog observer thread → the tracker's event loop.

The observer (inotify on Linux, FSEvents on macOS) runs in its own thread.
Filtering happens there — ignored paths (run dirs, caches, a project's own
.git) are dropped before they cost the loop anything — and the survivors are
buffered and handed over in one ``call_soon_threadsafe`` per burst, so a
`git clone` or an `rm -r` of thousands of files is one loop wakeup, not
thousands.

Events are only *hints*: which project changed, which paths, when. What
changed is decided by git at commit time, so a lost or coalesced event costs
precision of attribution, never a missed change — the worker's periodic
reconcile picks up anything no event announced.

When the watcher cannot run (inotify instance/watch limits: OSError at
schedule/start) or its thread dies, the tracker falls back to polling mode:
periodic worker-driven reconciles. There is deliberately no PollingObserver
fallback — it re-stats the whole tree in Python every interval, which is the
same work `git ls-files` does natively.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Callable

import structlog

from . import config

log = structlog.get_logger()

#: (project_id, rel_posix, ts, kind) — kind is "change", "delete" or "create".
Hint = tuple[str, str, float, str]

_FILE_KINDS = {
    "created": "create",
    "modified": "change",
    "closed": "change",
    "attrib": "change",
    "deleted": "delete",
}
_DIR_KINDS = {"created": "create", "deleted": "delete"}


class ProjectWatcher:
    """Watch the projects root recursively; deliver hints on ``loop``.

    ``on_hints(list[Hint])`` and ``on_lost()`` are called on the loop thread.
    """

    def __init__(
        self,
        root: str,
        loop: asyncio.AbstractEventLoop,
        on_hints: Callable[[list[Hint]], None],
        on_lost: Callable[[], None],
    ) -> None:
        self.root = root
        self._loop = loop
        self._on_hints = on_hints
        self._on_lost = on_lost
        self._observer = None
        self._buf: list[Hint] = []
        self._buf_lock = threading.Lock()
        self._scheduled = False
        self._lost = False
        # stop() may run while start() is still walking the tree in its
        # thread: the flag makes start() tear down the observer it was
        # building instead of leaving it running behind a stopped tracker.
        self._state_lock = threading.Lock()
        self._stopped = False

    # --- lifecycle (call from a worker thread: start() walks the tree) ---

    def start(self) -> bool:
        """Start the observer. False (and logged) if it could not start —
        the caller switches to polling mode — or if stop() was called
        meanwhile. Blocking: inotify adds a watch per directory, so this
        takes as long as walking the whole projects tree."""
        watcher = self
        with self._state_lock:
            if self._stopped:
                return False
        try:
            # Inside the try: a missing watchdog means polling mode, not
            # no tracking at all.
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer

            class _Handler(FileSystemEventHandler):
                def on_any_event(self, event) -> None:  # noqa: ANN001 — watchdog type
                    try:
                        watcher._handle(event)
                    except Exception:  # noqa: BLE001 — never kill the observer thread
                        log.warning("change_tracking_event_failed", exc_info=True)

            os.makedirs(self.root, exist_ok=True)
            observer = Observer()
            observer.daemon = True
            observer.schedule(_Handler(), self.root, recursive=True)
            observer.start()
        except Exception as e:  # noqa: BLE001 — OSError (ENOSPC/EMFILE) and friends
            log.warning(
                "change_tracking_polling_fallback",
                reason="watcher_start_failed",
                root=self.root,
                error=str(e),
            )
            self._observer = None
            return False
        with self._state_lock:
            stopped = self._stopped
            if not stopped:
                self._observer = observer
        if stopped:
            # The tracker stopped while we were walking the tree.
            self._stop_observer(observer, 1.0)
            return False
        log.info("change_tracking_watcher_started", root=self.root,
                 observer=type(observer).__name__)
        return True

    def stop(self, timeout: float = 1.0) -> None:
        """Stop the observer (or make a start() still in progress stop it).
        Joins for at most ``timeout``: the threads are daemons, and shutdown
        has a budget (supervisord's stopwaitsecs)."""
        with self._state_lock:
            self._stopped = True
            observer, self._observer = self._observer, None
        if observer is not None:
            self._stop_observer(observer, timeout)

    @staticmethod
    def _stop_observer(observer, timeout: float) -> None:  # noqa: ANN001
        try:
            observer.stop()
            observer.join(timeout)
        except Exception:  # noqa: BLE001
            log.warning("change_tracking_watcher_stop_failed", exc_info=True)

    def alive(self) -> bool:
        """Observer thread and every emitter thread still running."""
        observer = self._observer
        if observer is None or not observer.is_alive():
            return False
        try:
            return all(e.is_alive() for e in observer.emitters)
        except Exception:  # noqa: BLE001
            return True

    # --- observer thread --------------------------------------------------

    def _handle(self, event) -> None:  # noqa: ANN001
        etype = event.event_type
        if etype == "events_lost":
            # Kernel queue overflow: we no longer know what changed.
            self._lost = True
            self._schedule()
            return
        now = time.time()
        hints: list[Hint] = []
        if etype == "moved":
            # A move is a delete at the source and a create at the
            # destination; git's rename detection pairs them up again.
            self._hint(hints, event.src_path, now, "delete")
            self._hint(hints, getattr(event, "dest_path", "") or "", now, "create")
        else:
            kinds = _DIR_KINDS if event.is_directory else _FILE_KINDS
            kind = kinds.get(etype)
            if kind is None:
                # Dir "modified" fires for every child change (the child has
                # its own event); opened / closed_no_write change nothing.
                return
            self._hint(hints, event.src_path, now, kind)
        if hints:
            with self._buf_lock:
                self._buf.extend(hints)
            self._schedule()

    def _hint(self, hints: list[Hint], path, ts: float, kind: str) -> None:  # noqa: ANN001
        if isinstance(path, bytes):
            path = os.fsdecode(path)
        if not path:
            return
        split = config.split_project_path(path, self.root, resolve=False)
        if split is None:
            return
        pid, rel = split
        if config.is_ignored(rel):
            return
        hints.append((pid, rel, ts, kind))

    def _schedule(self) -> None:
        with self._buf_lock:
            if self._scheduled:
                return
            self._scheduled = True
        try:
            self._loop.call_soon_threadsafe(self._drain)
        except RuntimeError:
            # Loop closed: the server is shutting down.
            with self._buf_lock:
                self._scheduled = False
                self._buf.clear()

    # --- loop thread --------------------------------------------------------

    def _drain(self) -> None:
        with self._buf_lock:
            hints, self._buf = self._buf, []
            lost, self._lost = self._lost, False
            self._scheduled = False
        try:
            if hints:
                self._on_hints(hints)
            if lost:
                self._on_lost()
        except Exception:  # noqa: BLE001
            log.warning("change_tracking_hint_dispatch_failed", exc_info=True)
