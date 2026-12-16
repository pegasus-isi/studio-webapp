"""Notification engine — the event loop and pub/sub hub for studio alerts.

Two halves:

* **Emit / subscribe** — :meth:`NotificationEngine.notify` persists a
  notification and fans it out to every live subscriber (used by the SSE
  endpoint). Any backend code can call ``engine.notify(...)`` to raise an
  alert; this is the generic hook future features plug into.
* **Watch loop** — a background task started at app startup that periodically
  scans workflow runs, diffs their state against the last observation, and
  emits notifications on meaningful transitions (state change, new job
  failures) plus a resource-pressure extension point.

The engine is a process-wide singleton (``engine``); ``start(db)`` is called
from the FastAPI lifespan.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import structlog

from services.workflow_monitor import get_workflow_detail
from services.workflow_scanner import discover_runs_async, get_run_status_async

if TYPE_CHECKING:
    from db import Database

log = structlog.get_logger()

# How often the watch loop scans runs for state changes (seconds).
_POLL_INTERVAL = 10

# Terminal statuses — once a run reaches one of these we stop re-notifying.
_TERMINAL = {"succeeded", "failed", "removed"}

_SEVERITY_FOR_STATUS = {
    "succeeded": "success",
    "failed": "error",
    # Someone took the run out of the queue; nothing went wrong (#687).
    "removed": "info",
    "running": "info",
    "planning": "info",
    "planned": "info",
}


def _run_link(run_id: str, status: str) -> str:
    """In-app link for a run notification, aimed at what the user needs next.

    A completed run's notification should land on its results — the files are
    what they were waiting for, and the run page's Results tab is the default
    anyway. A failure lands on the steps instead, because the diagnosis is
    there and the results are beside the point (#241, Phase 4).
    """
    base = f"/workflows?run={run_id}"
    return base if status == "succeeded" else f"{base}&view=steps"


class _RunState:
    """Last-observed snapshot of a single run, used to detect transitions."""

    __slots__ = ("status", "failed_jobs", "total_jobs")

    def __init__(self, status: str, failed_jobs: int, total_jobs: int) -> None:
        self.status = status
        self.failed_jobs = failed_jobs
        self.total_jobs = total_jobs


class NotificationEngine:
    """Pub/sub hub plus the background workflow-watching loop."""

    def __init__(self) -> None:
        self._db: Database | None = None
        self._workspace_root: str = ""
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._task: asyncio.Task[None] | None = None
        # run_dir -> last observed state
        self._seen: dict[str, _RunState] = {}
        # Notification kinds the user has muted (suppressed entirely).
        self._muted: set[str] = set()
        # "<episode>:<prompt type>" already poked at the browsers, so a prompt
        # that stays due is announced once rather than every 10s scan.
        self._poked: set[str] = set()
        # (status, submitted_by) -> runs, from the latest scan; None until the
        # first scan finishes. Read by services/usage_telemetry so the gauge
        # costs no scan of its own.
        self.run_tally: dict[tuple[str, str], int] | None = None

    _MUTED_SETTING_KEY = "muted_notification_kinds"

    # --- lifecycle ---

    def start(self, db: Database, workspace_root: str) -> None:
        """Begin watching workflows. Idempotent."""
        self._db = db
        self._workspace_root = workspace_root
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._watch_loop())
            log.info("notification_engine_started", interval=_POLL_INTERVAL)

    async def refresh_prefs(self) -> None:
        """Reload muted-kind preferences from the DB into the cache."""
        if self._db is None:
            return
        muted = await self._db.get_setting(self._MUTED_SETTING_KEY, [])
        if isinstance(muted, list):
            self._muted = {str(k) for k in muted}

    def muted_kinds(self) -> list[str]:
        return sorted(self._muted)

    async def set_muted_kinds(self, kinds: list[str]) -> list[str]:
        """Persist and apply the set of muted notification kinds."""
        self._muted = {str(k) for k in kinds}
        if self._db is not None:
            await self._db.set_setting(
                self._MUTED_SETTING_KEY, sorted(self._muted)
            )
        return self.muted_kinds()

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    # --- pub/sub ---

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        """Register a live subscriber. Caller must :meth:`unsubscribe` when done."""
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    async def notify(
        self,
        kind: str,
        title: str,
        body: str | None = None,
        severity: str = "info",
        run_id: str | None = None,
        link: str | None = None,
        dedup_key: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Persist a notification and broadcast it to live subscribers.

        This is the public hook — call it from anywhere in the backend to raise
        an alert. Returns the stored notification (or ``None`` before startup).
        """
        if self._db is None:
            log.warning("notify_before_start", title=title)
            return None
        # Muted categories are recorded as already-read: they still land in
        # history (and stream live to the bell), but raise no toast and don't
        # bump the unread badge.
        muted = kind in self._muted
        notification = await self._db.add_notification(
            kind=kind,
            title=title,
            body=body,
            severity=severity,
            run_id=run_id,
            link=link,
            dedup_key=dedup_key,
            meta=meta,
            read=muted,
        )
        self._broadcast(notification)
        return notification

    def _broadcast(self, notification: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(notification)
            except asyncio.QueueFull:
                # Slow consumer — drop the live push; it still lands in history.
                log.debug("notification_subscriber_full")

    # --- watch loop ---

    async def _watch_loop(self) -> None:
        # Seed current state without notifying, so we don't fire alerts for
        # every pre-existing run the first time the loop runs.
        try:
            await self._scan(seed_only=True)
        except Exception as e:  # pragma: no cover - defensive
            log.warning("notification_seed_failed", error=str(e))

        while True:
            try:
                await asyncio.sleep(_POLL_INTERVAL)
                await self._scan(seed_only=False)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # pragma: no cover - keep the loop alive
                log.warning("notification_scan_failed", error=str(e))

    async def _scan(self, seed_only: bool) -> None:
        # Off-load the blocking scan (BE-1): this runs every 10s and must not
        # freeze the loop that serves requests/streams for the whole container.
        runs = await discover_runs_async(self._workspace_root)
        # Prune _seen for runs that no longer exist (deleted submit dirs), so
        # the map doesn't grow unbounded on a long-lived pod (BE-9).
        live_dirs = {r["run_dir"] for r in runs}
        for gone in [d for d in self._seen if d not in live_dirs]:
            del self._seen[gone]
        # What feedback_episodes needs from this scan, collected as we go and
        # handed over once at the end (see _advance_feedback).
        observations: list[dict[str, Any]] = []
        tally: dict[tuple[str, str], int] = {}
        for run in runs:
            run_dir = run["run_dir"]
            run_id = run["run_id"]
            # Include the workflow name (dax label) so notifications are
            # attributable to a project — "run0001" alone isn't unique across
            # workflows. e.g. "csv_summary / run0001".
            run_name = run.get("run_name") or run_id
            wf_name = run.get("name")
            label = (
                f"{wf_name} / {run_name}"
                if wf_name and wf_name != run_name
                else run_name
            )

            detail = await get_workflow_detail(run_dir)
            status = detail.get("status") or await get_run_status_async(run_dir)
            failed = int(detail.get("failed_jobs", 0) or 0)
            total = int(detail.get("total_jobs", 0) or 0)

            prev = self._seen.get(run_dir)
            self._seen[run_dir] = _RunState(status, failed, total)
            origin = run.get("submitted_by") or "unrecorded"
            tally[(status, origin)] = tally.get((status, origin), 0) + 1
            observations.append({
                "run_id": run_id,
                "run_dir": run_dir,
                "workflow": wf_name,
                "status": status,
                "prev_status": prev.status if prev else None,
            })

            if seed_only or prev is None:
                # First sighting — record baseline. Normally we don't alert,
                # but if the run is already terminal and we've never notified
                # about it (it finished while the engine was down, or completed
                # within one poll interval), emit the state notification now.
                # notification_exists keeps this idempotent across restarts.
                # Not "removed": a run seen for the first time already removed
                # was stopped by its own user, who needs no news of it, and
                # until #687 every such run had been notified as failed, so
                # each would otherwise alert again under a new key.
                if status in ("succeeded", "failed"):
                    await self._notify_terminal_if_new(
                        run_id, label, status, failed, total
                    )
                continue

            await self._diff(run_id, label, prev, status, failed, total)

            # Resource-pressure extension point (see _check_resources docstring).
            await self._check_resources(run_id, label, detail)

        self.run_tally = tally
        await self._advance_feedback(observations, seed_only)

    async def _advance_feedback(
        self, observations: list[dict[str, Any]], seed_only: bool
    ) -> None:
        """Move AI-help feedback episodes along, then poke browsers about any
        prompt that just became due.

        The poke is broadcast-only — never stored — so it cannot land in the
        bell's history: it is a prompt, not a notification. It carries no
        decision either; the browser asks /api/feedback/episodes/pending, which
        applies the per-session rule the broadcast cannot know about.

        Isolated in its own try: feedback is instrumentation, and nothing here
        may cost the user a workflow alert.
        """
        if self._db is None:
            return
        try:
            from services import feedback_episodes

            await feedback_episodes.process_scan(
                self._db, observations, seed_only=seed_only
            )
            due = await feedback_episodes.due_prompts(self._db)
        except Exception as e:  # noqa: BLE001
            log.warning("feedback_scan_failed", error=str(e))
            return
        due_keys = {f"{episode_id}:{prompt_type}" for episode_id, prompt_type in due}
        # Forget what is no longer due, so the set stays as small as the queue.
        self._poked &= due_keys
        for episode_id, prompt_type in due:
            key = f"{episode_id}:{prompt_type}"
            if key in self._poked:
                continue
            self._poked.add(key)
            self._broadcast({
                "id": f"feedback:{key}",
                "kind": "feedback_prompt",
                "severity": "info",
                "title": "",
                "body": None,
                "run_id": None,
                "link": None,
                "meta": {"episode_id": episode_id, "prompt_type": prompt_type},
                # Read, so any consumer that does not know this kind treats it
                # as already seen: no toast, no unread badge.
                "read": True,
                "created_at": "",
            })

    async def _notify_terminal_if_new(
        self, run_id: str, label: str, status: str, failed: int, total: int
    ) -> None:
        """Emit a terminal-state notification once, if none exists yet.

        Shares ``state:<run>:<status>`` with _diff, so a transition already
        alerted won't duplicate; notification_exists makes it idempotent across
        engine restarts (add_notification refreshes on dedup_key)."""
        dedup_key = f"state:{run_id}:{status}"
        if self._db is not None and await self._db.notification_exists(dedup_key):
            return
        if status == "succeeded":
            title = f"Workflow “{label}” completed"
            body = f"All jobs finished successfully ({total} jobs). See the results."
        else:  # failed
            title = f"Workflow “{label}” failed"
            body = (
                f"{failed} job(s) failed."
                if failed
                else "The workflow ended in a failed state."
            )
        await self.notify(
            kind="workflow_state",
            title=title,
            body=body,
            severity=_SEVERITY_FOR_STATUS.get(status, "info"),
            run_id=run_id,
            # A finished run's notification lands on its results rather than
            # the job table (#241, Phase 4) — the files are what the user was
            # waiting for. A failure still opens the steps, where the diagnosis
            # is.
            link=_run_link(run_id, status),
            dedup_key=dedup_key,
        )

    async def _diff(
        self,
        run_id: str,
        label: str,
        prev: _RunState,
        status: str,
        failed: int,
        total: int,
    ) -> None:
        link = _run_link(run_id, status)

        # 1. Status transition.
        if status != prev.status:
            severity = _SEVERITY_FOR_STATUS.get(status, "info")
            if status == "succeeded":
                title = f"Workflow “{label}” completed"
                body = (
                    f"All jobs finished successfully ({total} jobs). "
                    "See the results."
                )
            elif status == "failed":
                title = f"Workflow “{label}” failed"
                body = (
                    f"{failed} job(s) failed."
                    if failed
                    else "The workflow ended in a failed state."
                )
            elif status == "removed":
                title = f"Workflow “{label}” was removed from the queue"
                body = "It stopped before it finished. Nothing failed."
            else:
                title = f"Workflow “{label}” is now {status}"
                body = None
            await self.notify(
                kind="workflow_state",
                title=title,
                body=body,
                severity=severity,
                run_id=run_id,
                link=link,
                # One state-transition notification per (run, status).
                dedup_key=f"state:{run_id}:{status}",
            )

        # 2. New job failures (independent of overall status, so problems
        #    surface before the whole run flips to failed).
        if failed > prev.failed_jobs:
            new_failures = failed - prev.failed_jobs
            await self.notify(
                kind="job_failure",
                title=f"Job failure in “{label}”",
                body=f"{new_failures} job(s) just failed ({failed} total).",
                severity="warning",
                run_id=run_id,
                link=link,
                # Re-fire as the failure count climbs.
                dedup_key=f"jobfail:{run_id}:{failed}",
            )

    async def _check_resources(
        self, run_id: str, label: str, detail: dict[str, Any]
    ) -> None:
        """Flag a running workflow whose jobs are starved for pool capacity.

        Demand comes from ``condor_q`` job ads (Pegasus stamps each job with
        ``pegasus_wf_uuid``, so demand is attributable to this run); supply
        from ``condor_status``. Both arrive via the condor_pool TTL cache, so
        per-run calls inside the 10s scan cost one condor round per TTL
        window. Explainable thresholds only — the notification says what is
        missing and why; acting on it stays manual (Phase 3 adds actions).
        """
        if detail.get("status") != "running":
            return

        from services import condor_pool

        status = await condor_pool.get_status()
        if not status.get("available"):
            return  # no condor — nothing to observe (Condor-optional mode)

        wf_demand = (status.get("demand") or {}).get("by_workflow", {}).get(run_id)
        finding = condor_pool.run_pressure(wf_demand, status["pool"])
        if not finding:
            return

        await self.notify(
            kind="resource",
            title=f"Workflow “{label}” needs resources",
            body=finding["body"],
            severity="warning",
            run_id=run_id,
            link="/provisioning",
            # One live alert per (run, pressure kind); add_notification
            # refreshes on dedup_key so the numbers stay current without spam.
            dedup_key=f"resource:{run_id}:{finding['kind']}",
            meta={"pressure": finding["kind"], "delta": finding["delta"]},
        )


# Process-wide singleton.
engine = NotificationEngine()
