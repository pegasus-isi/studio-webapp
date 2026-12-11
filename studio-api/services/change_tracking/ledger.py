"""Who changed a file: the in-memory claim ledger and the attribution policy.

The watcher only sees *that* a file changed, never who changed it. The code
paths that write on someone's behalf (the Files API, the chat tools, a
marketplace clone, a Jupyter save hook) therefore leave a short-lived *claim*
here before they write, and the change-tracking worker asks
``attribute(project_id, rel_path, ts)`` when it seals a batch of events.

Everything here is memory-only and O(#claims): the hooks sit on request paths
and must not add I/O, and a tracker problem must never surface as a failed
save. That is why the ``*_safely`` helpers swallow everything and why every
method is a no-op when ``STUDIO_CHANGE_TRACKING=0``.

Time base is ``time.time()`` (wall clock) because the worker compares claims
with filesystem event times and file mtimes, which are wall-clock too.

Known limitation: ``run_command`` runs with the API's environment, so an AI
shell can read ``STUDIO_INTERNAL_SECRET`` / the claim-token file and forge a
``user``/``hook`` claim through ``POST /api/history/claim``. Attribution is a
record of who most plausibly made a change, not an access-control boundary.
"""

from __future__ import annotations

import itertools
import os
import threading
import time
from collections import deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import ContextManager, Iterable, Iterator

import structlog

log = structlog.get_logger()

# A point claim is valid for events in [t - PRE, t + POST]. PRE absorbs the
# small skew between "the hook ran" and "the kernel stamped the event"; POST
# absorbs the watcher's own delivery latency (inotify -> thread -> loop).
PRE_S = 1.0
# Hook claims arrive *after* the write (Jupyter's post_save_hook fires once
# the file is on disk, then an HTTP round trip), so they look further back.
HOOK_PRE_S = 5.0
# Claims are kept this long after they end: attribution of paths git reports
# without a watcher event happens at commit time and uses the file's mtime, so
# a claim must outlive the debounce + commit by a wide margin.
RETAIN_S = 600.0
# A window that is never closed (a leaked generator, a cancelled task that
# never ran its finally) stops counting after this long instead of claiming
# every future change for that actor.
MAX_OPEN_S = 3600.0
# The same for an activity span (an OpenCode request whose stream was never
# consumed, so its end was never recorded). Shorter: an open span credits
# *every* unclaimed change in every project to that actor.
MAX_ACTIVITY_OPEN_S = 900.0
# Activity spans kept per actor; a bound, not a tuning knob.
_MAX_ACTIVITY = 1000

BOT_ACTOR = "ai:pegasus-bot"
OPENCODE_ACTOR = "ai:opencode"


def post_s() -> float:
    return _env_float("STUDIO_CHANGE_TRACKING_CLAIM_GRACE_S", 5.0)


def activity_window_s() -> float:
    return _env_float("STUDIO_CHANGE_TRACKING_BOT_WINDOW_S", 120.0)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def _enabled() -> bool:
    try:
        from services.change_tracking import config

        return config.enabled()
    except Exception:  # noqa: BLE001 - config missing/broken: behave as disabled
        return os.environ.get("STUDIO_CHANGE_TRACKING", "1") != "0"


@dataclass(frozen=True)
class Attribution:
    actor: str  # "user" | "ai:pegasus-chat" | "ai:pegasus-bot" | "ai:<tool>" | "unknown"
    actor_source: str  # explicit | hook | inferred | none
    #: The chat turn (request id) for ai:pegasus-chat, the toolbar request id
    #: for ai:pegasus-bot, the terminal id for a terminal inference.
    session_id: str | None = None
    #: The chat tool call that wrote the file (ai:pegasus-chat only).
    tool_call_id: str | None = None
    #: "restore" when the write put a file back from history.
    operation: str | None = None
    #: The commit a restore took its content from.
    restore_source: str | None = None


UNKNOWN = Attribution("unknown", "none", None)


@dataclass
class _Claim:
    project_id: str | None  # None: every project
    rel: str  # "" : the whole project
    actor: str
    actor_source: str
    session_id: str | None
    start: float
    end: float | None  # None while a window is open
    pre: float
    seq: int
    tool_call_id: str | None = None
    operation: str | None = None
    restore_source: str | None = None

    @property
    def specific(self) -> bool:
        return self.project_id is not None and self.rel != ""

    def covers_path(self, project_id: str, rel: str) -> bool:
        if self.project_id is None:
            return True
        if self.project_id != project_id:
            return False
        return self.rel == "" or rel == self.rel or rel.startswith(self.rel + "/")

    def covers_time(self, ts: float, post: float) -> bool:
        if ts < self.start - self.pre:
            return False
        end = self.end if self.end is not None else self.start + MAX_OPEN_S
        if self.end is None:
            # Open window: every event from its start on is ours, up to the cap.
            return ts <= end
        return ts <= end + post

    def expired(self, now: float) -> bool:
        end = self.end if self.end is not None else self.start + MAX_OPEN_S
        return end < now - RETAIN_S


@dataclass
class _Span:
    start: float
    end: float | None  # None while open
    #: The request behind the activity (a bot toolbar request id), if known.
    session_id: str | None = None


def _norm_rel(rel: str) -> str:
    rel = (rel or "").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel.strip("/")


def _scopes(paths: Iterable[str]) -> list[tuple[str | None, str]]:
    """Map filesystem paths to (project_id, rel) claim scopes.

    ``(None, "")`` means "every project": a claim on the projects root itself
    or on one of its ancestors (deleting ``$HOME/workflows`` through the Files
    API) covers everything beneath it. Paths outside the projects tree are not
    tracked and are dropped, as are relative paths (callers resolve first —
    guessing a base here would attribute the wrong file).
    """
    from services.change_tracking import config

    root = config.projects_root()
    out: list[tuple[str | None, str]] = []
    for p in paths:
        if not isinstance(p, str) or not p or not os.path.isabs(p):
            continue
        rp = os.path.realpath(p)
        if rp == root or root.startswith(rp.rstrip(os.sep) + os.sep):
            out.append((None, ""))
            continue
        split = config.split_project_path(rp, root)
        if not split:
            continue
        pid, rel = split
        if not config.valid_project_id(pid):
            continue
        out.append((pid, _norm_rel(rel)))
    return out


class ClaimLedger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        #: Claims bucketed by project id (None: every project), so matching a
        #: path looks at its own project's claims and the all-projects ones,
        #: not every claim of every project — the worker matches each path of
        #: a batch, and a busy chat leaves hundreds of claims behind.
        self._buckets: dict[str | None, list[_Claim]] = {}
        self._activity: dict[str, deque[_Span]] = {}
        self._seq = itertools.count()

    @property
    def _claims(self) -> list[_Claim]:
        """Every claim, oldest first (tests and debugging)."""
        with self._lock:
            return sorted((c for b in self._buckets.values() for c in b),
                          key=lambda c: c.seq)

    def _add_locked(self, claim: _Claim) -> None:
        self._buckets.setdefault(claim.project_id, []).append(claim)

    def _candidates_locked(self, project_id: str) -> list[_Claim]:
        own = self._buckets.get(project_id)
        every = self._buckets.get(None)
        if own and every:
            return own + every
        return own or every or []

    # --- claims ----------------------------------------------------------
    def claim(
        self,
        paths: Iterable[str],
        *,
        actor: str,
        actor_source: str = "explicit",
        session_id: str | None = None,
        tool_call_id: str | None = None,
        operation: str | None = None,
        restore_source: str | None = None,
    ) -> None:
        """Point claim at now on absolute ``paths`` (a directory covers its
        subtree). Valid for events in [now - PRE, now + POST]."""
        if not _enabled():
            return
        now = time.time()
        scopes = _scopes(paths)
        if not scopes:
            return
        pre = HOOK_PRE_S if actor_source == "hook" else PRE_S
        with self._lock:
            self._prune_locked(now)
            for pid, rel in scopes:
                self._add_locked(
                    _Claim(pid, rel, actor, actor_source, session_id,
                           now, now, pre, next(self._seq),
                           tool_call_id, operation, restore_source)
                )

    @contextmanager
    def window(
        self,
        paths: Iterable[str] | None = None,
        *,
        actor: str,
        actor_source: str = "explicit",
        session_id: str | None = None,
        all_projects: bool = False,
        tool_call_id: str | None = None,
        operation: str | None = None,
        restore_source: str | None = None,
    ) -> Iterator[None]:
        """Claim ``paths`` (or every project) for the duration of the block.
        Valid for events in [start - PRE, end + POST]."""
        opened = self._open(paths, actor=actor, actor_source=actor_source,
                            session_id=session_id, all_projects=all_projects,
                            tool_call_id=tool_call_id, operation=operation,
                            restore_source=restore_source)
        try:
            yield
        finally:
            self._close(opened)

    def _open(
        self,
        paths: Iterable[str] | None,
        *,
        actor: str,
        actor_source: str,
        session_id: str | None,
        all_projects: bool,
        tool_call_id: str | None = None,
        operation: str | None = None,
        restore_source: str | None = None,
    ) -> list[_Claim]:
        if not _enabled():
            return []
        now = time.time()
        scopes: list[tuple[str | None, str]] = (
            [(None, "")] if all_projects else _scopes(paths or [])
        )
        pre = HOOK_PRE_S if actor_source == "hook" else PRE_S
        opened = [
            _Claim(pid, rel, actor, actor_source, session_id, now, None, pre,
                   next(self._seq), tool_call_id, operation, restore_source)
            for pid, rel in scopes
        ]
        if opened:
            with self._lock:
                self._prune_locked(now)
                for c in opened:
                    self._add_locked(c)
        return opened

    def _close(self, opened: list[_Claim]) -> None:
        if not opened:
            return
        now = time.time()
        with self._lock:
            for c in opened:
                c.end = now

    def has_open_window(self, project_id: str) -> bool:
        """True while a window covering ``project_id`` is open — the worker
        defers sealing that project's batch so a clone is one commit."""
        with self._lock:
            now = time.time()
            return any(
                c.end is None and c.start + MAX_OPEN_S > now
                for c in self._candidates_locked(project_id)
            )

    def match(
        self,
        project_id: str,
        rel_path: str,
        ts: float,
        *,
        actor_source: str | None = None,
        specific: bool | None = None,
    ) -> Attribution | None:
        """Best claim covering ``rel_path`` at ``ts``.

        Path-specific beats whole-project/all-projects; ties go to the most
        recent start. ``actor_source`` / ``specific`` narrow the candidates
        (the policy in ``attribute`` needs them separately).
        """
        rel = _norm_rel(rel_path)
        post = post_s()
        best: _Claim | None = None
        with self._lock:
            for c in self._candidates_locked(project_id):
                if actor_source is not None and c.actor_source != actor_source:
                    continue
                if specific is not None and c.specific != specific:
                    continue
                if not c.covers_path(project_id, rel) or not c.covers_time(ts, post):
                    continue
                if best is None or (c.specific, c.start, c.seq) > (
                    best.specific, best.start, best.seq
                ):
                    best = c
        if best is None:
            return None
        return Attribution(best.actor, best.actor_source, best.session_id,
                           best.tool_call_id, best.operation, best.restore_source)

    # --- activity (inference signals) --------------------------------------
    def record_activity(
        self, actor: str, ts: float | None = None, session_id: str | None = None
    ) -> None:
        """A point of activity for ``actor`` (a bot search, an OpenCode POST);
        ``session_id`` is the request behind it, if known."""
        if not _enabled():
            return
        t = time.time() if ts is None else ts
        self._add_span(actor, _Span(t, t, session_id))

    def begin_activity(self, actor: str) -> object | None:
        """Open an activity span (a long OpenCode request); pass the returned
        token to ``end_activity``. A span never ended stops counting after
        MAX_ACTIVITY_OPEN_S."""
        if not _enabled():
            return None
        span = _Span(time.time(), None)
        self._add_span(actor, span)
        return span

    def end_activity(self, token: object | None) -> None:
        if isinstance(token, _Span) and token.end is None:
            with self._lock:
                token.end = time.time()

    def _add_span(self, actor: str, span: _Span) -> None:
        with self._lock:
            q = self._activity.get(actor)
            if q is None:
                q = self._activity[actor] = deque(maxlen=_MAX_ACTIVITY)
            q.append(span)

    def recent_activity(
        self, actor: str, ts: float, window_s: float | None = None
    ) -> bool:
        """Was ``actor`` active in [ts - window_s, ts + PRE]?"""
        return self.match_activity(actor, ts, window_s) is not None

    def match_activity(
        self, actor: str, ts: float, window_s: float | None = None
    ) -> _Span | None:
        """The latest-starting span of ``actor`` covering ``ts`` (see
        recent_activity): the request most plausibly behind the change."""
        window = activity_window_s() if window_s is None else window_s
        best: _Span | None = None
        with self._lock:
            for s in self._activity.get(actor, ()):
                end = s.end if s.end is not None else s.start + MAX_ACTIVITY_OPEN_S
                if s.start - PRE_S <= ts <= end + window:
                    if best is None or s.start >= best.start:
                        best = s
        return best

    def record_bot_search(
        self, ts: float | None = None, request_id: str | None = None
    ) -> None:
        self.record_activity(BOT_ACTOR, ts, request_id)

    def recent_bot_search(self, ts: float, window_s: float | None = None) -> bool:
        return self.recent_activity(BOT_ACTOR, ts, window_s)

    # --- housekeeping -----------------------------------------------------
    def prune(self, now: float | None = None) -> None:
        with self._lock:
            self._prune_locked(time.time() if now is None else now)

    def _prune_locked(self, now: float) -> None:
        for key in list(self._buckets):
            kept = [c for c in self._buckets[key] if not c.expired(now)]
            if kept:
                self._buckets[key] = kept
            else:
                del self._buckets[key]
        horizon = now - RETAIN_S - activity_window_s()
        for actor in list(self._activity):
            q = self._activity[actor]
            while q:
                s = q[0]
                end = s.end if s.end is not None else s.start + MAX_ACTIVITY_OPEN_S
                if end >= horizon:
                    break
                q.popleft()
            if not q:
                del self._activity[actor]

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._activity.clear()


ledger = ClaimLedger()


def terminal_snapshot() -> list[tuple[str, dict]] | None:
    """[(type, meta)] of the live terminal sessions, or None if unreadable.

    Call on the event loop: terminal_sessions is mutated there, so a worker
    thread attributing a large batch takes this snapshot with it instead of
    iterating the live dict (a racing iteration raises, and the rule would
    then be skipped for that path — a wrong "unknown").
    """
    try:
        from services import terminal_sessions

        live: list[tuple[str, dict]] = []
        for meta in terminal_sessions.list_sessions():
            sid = meta.get("id")
            sess = terminal_sessions.get(sid) if sid else None
            if sess is None or sess.closed:
                continue
            live.append((str(meta.get("type") or ""), meta))
        return live
    except Exception as e:  # noqa: BLE001
        log.debug("change_attribution_terminal_skipped", error=str(e))
        return None


def _terminal_attribution(
    ts: float, snapshot: list[tuple[str, dict]] | None = None
) -> Attribution | None:
    """Rules 6/7: a live AI CLI terminal, else a live bash terminal.

    ``snapshot`` (from terminal_snapshot()) when called off the loop;
    otherwise the sessions are read here. Lazy import and any failure → skip:
    a racing dict is not worth a failed commit. Attached sessions win over
    detached ones, then the most recently created.
    """
    try:
        if snapshot is None:
            snapshot = terminal_snapshot()
            if snapshot is None:
                return None
        live = [
            (typ, meta) for typ, meta in snapshot
            # opened after the change; it cannot have made it
            if float(meta.get("created") or 0) <= ts + PRE_S
        ]

        def pick(pred) -> dict | None:
            cands = [m for t, m in live if pred(t)]
            if not cands:
                return None
            return max(cands, key=lambda m: (m.get("attached", 0) > 0, m.get("created", 0)))

        tool = pick(lambda t: t.startswith("tool:") and len(t) > 5)
        if tool:
            return Attribution(f"ai:{tool['type'][5:]}", "inferred", tool.get("id"))
        shell = pick(lambda t: t in ("bash", "shell", "sh", "zsh"))
        if shell:
            return Attribution("user", "inferred", shell.get("id"))
    except Exception as e:  # noqa: BLE001
        log.debug("change_attribution_terminal_skipped", error=str(e))
    return None


def attribute(
    project_id: str,
    rel_path: str,
    ts: float,
    *,
    terminals: list[tuple[str, dict]] | None = None,
) -> Attribution:
    """The full attribution policy the worker applies to one changed path.

    Thread-safe (the ledger is lock-protected) provided ``terminals`` — a
    terminal_snapshot() taken on the event loop — is passed when called
    from another thread.

    1. path-specific explicit claim
    2. ``.ipynb`` + a PegasusAI Bot search within the window → ai:pegasus-bot
       (beats a Jupyter save-hook claim: the bot's cell lands in the notebook
       and the *user's* save writes it)
    3. path-specific hook claim (and any other non-explicit specific claim)
    4. broad window (whole project / every project, e.g. run_command)
    5. OpenCode activity within the window → ai:opencode
    6. live AI CLI terminal → ai:<tool>
    7. live bash terminal → user
    8. unknown
    Never raises.
    """
    try:
        rel = _norm_rel(rel_path)
        hit = ledger.match(project_id, rel, ts, actor_source="explicit", specific=True)
        if hit:
            return hit
        if rel.lower().endswith(".ipynb"):
            span = ledger.match_activity(BOT_ACTOR, ts)
            if span is not None:
                # The latest toolbar request before the save: the one whose
                # answer most plausibly became the cell being saved.
                return Attribution(BOT_ACTOR, "inferred", span.session_id)
        hit = ledger.match(project_id, rel, ts, specific=True)
        if hit:
            return hit
        hit = ledger.match(project_id, rel, ts, actor_source="explicit", specific=False)
        if hit:
            return hit
        hit = ledger.match(project_id, rel, ts, specific=False)
        if hit:
            return hit
        # Known limit: the OpenCode proxy cannot see when a turn ends (the UI
        # uses prompt_async, which returns at once, and the Python side must
        # not parse OpenCode's event stream), so "active" means "a session
        # POST within the activity window" (default 120 s). Agent edits made
        # later in a long turn fall through to the rules below; a user's own
        # unclaimed edit right after a prompt is credited to the agent.
        if ledger.recent_activity(OPENCODE_ACTOR, ts):
            return Attribution(OPENCODE_ACTOR, "inferred", None)
        term = _terminal_attribution(ts, terminals)
        if term:
            return term
    except Exception as e:  # noqa: BLE001
        log.warning("change_attribution_failed", error=str(e))
    return UNKNOWN


def claim_safely(paths: Iterable[str], **kw) -> None:
    """``ledger.claim`` that never raises."""
    try:
        ledger.claim(paths, **kw)
    except Exception as e:  # noqa: BLE001
        log.warning("change_claim_failed", error=str(e))


def window_safely(paths: Iterable[str] | None = None, **kw) -> ContextManager[None]:
    """``ledger.window`` that never raises; a nullcontext on any error.

    The window is opened here (eagerly), not on ``__enter__``, so a failure
    surfaces inside this try rather than in the caller's ``with``.
    """
    try:
        opened = ledger._open(
            list(paths) if paths is not None else None,
            actor=kw.pop("actor"),
            actor_source=kw.pop("actor_source", "explicit"),
            session_id=kw.pop("session_id", None),
            all_projects=kw.pop("all_projects", False),
            tool_call_id=kw.pop("tool_call_id", None),
            operation=kw.pop("operation", None),
            restore_source=kw.pop("restore_source", None),
        )
    except Exception as e:  # noqa: BLE001
        log.warning("change_claim_failed", error=str(e))
        return nullcontext()
    return _SafeWindow(opened)


class _SafeWindow:
    """Closes an already-opened window; never raises and never swallows the
    body's exception."""

    def __init__(self, opened: list[_Claim]) -> None:
        self._opened = opened

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc) -> bool:
        try:
            ledger._close(self._opened)
        except Exception as e:  # noqa: BLE001
            log.warning("change_claim_failed", error=str(e))
        return False
