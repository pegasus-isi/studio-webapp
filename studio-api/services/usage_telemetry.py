"""Workflow outcomes and usage counters, out to the cluster's telemetry.

Chat telemetry says how much people talk to the assistant. It says nothing
about whether that got them to a working workflow, the outcome Studio exists
for (#728), or which of Studio's other features they use (#729). This sends
those numbers on the same path as `studio.chat.reply_ratings`
(services/rating_telemetry.py): gauges re-sent every minute to the OTLP
collector named by `STUDIO_OTLP_ENDPOINT`, labelled by the resource's
`enduser.id`, counts only and never text.

Gauges, re-read from durable state on every export, for the reasons the
rating gauge gives: the collector's Prometheus exporter drops a series it has
not heard from in five minutes, and an in-process counter starts again at
zero on every pod restart. Grafana reads them with `max_over_time`, and with
`delta()` / `max_over_time` differences for "how many this week".

Two kinds of source:

* **Derived from state Studio already keeps**, recomputed each export:
  runs by status and by who submitted them (the notification engine's last
  scan plus `run_origin`'s mark), projects by origin, failed runs by failure
  category and what happened next (the feedback episodes), and the
  onboarding funnel's elapsed times.
* **Counters** (`usage_counts` in studio.db) for events that leave nothing
  behind on disk: a Run-button attempt that failed at the plan stage, a
  feature used. Call sites use :func:`record`, which never raises and never
  blocks the request it is in.

Only metric names listed in :data:`COUNTERS` are accepted, with their listed
label keys, and label values are squeezed to short slugs: a typo, or a value
that happens to hold user text, must not become a new series.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import structlog

from services import otlp

log = structlog.get_logger()

INTERVAL_SECONDS = 60

# Counter name -> (description, label keys). Each label key must be given.
COUNTERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "studio.workflows.run_button": (
        "Run-button attempts in this workspace by outcome, and the stage that"
        " ended a failed one (generate, build, plan, submit).",
        ("outcome", "stage"),
    ),
    "studio.feature.uses": (
        "Uses of Studio features in this workspace: Examples, image builds,"
        " Bring Your Own Compute, terminals, notebooks, the DAG viewer,"
        " run and project deletes.",
        ("feature", "action"),
    ),
    "studio.chat.friction": (
        "Chat turns that went wrong: stopped by the user, ended in an engine"
        " or provider error (kind = the error's class), or re-sent unchanged"
        " within a few minutes.",
        ("event", "kind"),
    ),
}

# What the browser may count through POST /api/usage/event, and the values
# each label may take (None: any short slug, e.g. an error class name).
# Everything else is counted server-side, where the request already is.
CLIENT_EVENTS: dict[str, dict[str, frozenset[str] | None]] = {
    "studio.feature.uses": {
        "feature": frozenset({"examples", "notebooks", "dag_viewer"}),
        "action": frozenset({"opened"}),
    },
    "studio.chat.friction": {
        "event": frozenset({"turn_error", "resend"}),
        "kind": None,
    },
}

# Sessions by how many prompts the user sent in them.
SESSION_BUCKETS = ("1", "2-5", "6+")

RUN_STATUSES = ("planning", "planned", "running", "succeeded", "failed", "removed")
RUN_ORIGINS = ("studio", "agent", "unrecorded")

_db: Any = None
_pending: set[asyncio.Task[None]] = set()


def bind(db: Any) -> None:
    """Give :func:`record` the database. Called once from the lifespan."""
    global _db
    _db = db


async def count(db: Any, metric: str, **labels: Any) -> bool:
    """Add one to a counter. False, never an exception, if it can't."""
    spec = COUNTERS.get(metric)
    if spec is None or set(labels) != set(spec[1]):
        log.warning("usage_metric_unknown", metric=metric, labels=sorted(labels))
        return False
    try:
        await db.bump_usage(metric, {k: otlp.safe(v) for k, v in labels.items()})
        return True
    except Exception as e:  # noqa: BLE001 — telemetry never fails its caller
        log.warning("usage_count_failed", metric=metric, error=str(e))
        return False


def record(metric: str, **labels: Any) -> None:
    """Fire-and-forget :func:`count` from code that has no DB at hand (or no
    reason to wait for it). Counts even without a collector, so the series
    has its history by the time one is configured."""
    if _db is None:
        return
    try:
        task = asyncio.get_running_loop().create_task(count(_db, metric, **labels))
    except RuntimeError:  # no running loop
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


def feature(name: str, action: str) -> None:
    """Count one use of a Studio feature (see COUNTERS)."""
    record("studio.feature.uses", feature=name, action=action)


def client_event_ok(metric: str, labels: dict[str, Any]) -> bool:
    """Whether the browser may count this: a listed metric, exactly its
    labels, each value one the list allows."""
    allowed = CLIENT_EVENTS.get(metric)
    if allowed is None or set(labels) != set(allowed):
        return False
    return all(
        isinstance(v, str) and (allowed[k] is None or v in allowed[k])
        for k, v in labels.items()
    )


def chat_turn(path: str, method: str) -> None:
    """Count chat friction from a proxied engine call, by its path alone:
    nothing on the Python side reads an OpenCode payload. A prompt counts
    toward its session's size; an abort is the user pressing Stop."""
    if method != "POST" or _db is None:
        return
    parts = path.strip("/").split("/")
    if len(parts) != 3 or parts[0] != "session":
        return
    session_id, action = parts[1], parts[2]
    if action == "abort":
        record("studio.chat.friction", event="stopped", kind="none")
    elif action in ("prompt_async", "message"):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(_bump_session(_db, otlp.safe(session_id, 128)))
        _pending.add(task)
        task.add_done_callback(_pending.discard)


async def _bump_session(db: Any, session_id: str) -> None:
    try:
        await db.bump_chat_session(session_id)
    except Exception as e:  # noqa: BLE001
        log.warning("usage_session_count_failed", error=str(e))


def session_points(sizes: dict[str, int]) -> list[tuple[dict[str, Any], int]]:
    return [({"user_messages": b}, int(sizes.get(b, 0))) for b in SESSION_BUCKETS]


# --- derived gauges -----------------------------------------------------------


def run_points(tally: dict[tuple[str, str], int]) -> list[tuple[dict[str, Any], int]]:
    """Every status × origin, zeros included: a run that finishes moves from
    one series to another, and the series it left must read 0, not keep its
    last value until the collector forgets it."""
    keys = {(s, o) for s in RUN_STATUSES for o in RUN_ORIGINS} | set(tally)
    return [
        ({"status": otlp.safe(s), "submitted_by": otlp.safe(o)}, tally.get((s, o), 0))
        for s, o in sorted(keys)
    ]


def _is_project(path: str) -> bool:
    from services import workflow_scanner as ws

    if ws.find_generator(path):
        return True
    if os.path.isfile(os.path.join(path, ws.PEGASUSHUB_MARKER)):
        return True
    try:
        names = os.listdir(path)
    except OSError:
        return False
    return any(
        n.endswith((".yml", ".yaml")) and n not in ("braindump.yml", "braindump.yaml")
        for n in names
    )


def _has_remote(path: str) -> bool:
    """A git checkout with a remote: cloned from somewhere (Examples' Add, or
    a `git clone` in a terminal), not started here."""
    try:
        with open(os.path.join(path, ".git", "config"), encoding="utf-8") as fh:
            return any(line.strip().startswith("url =") for line in fh)
    except OSError:
        return False


def project_origins() -> dict[str, int]:
    """Projects by origin: `cloned` (a git checkout with a remote) or
    `authored` (written here, by the assistant or by hand; nothing on disk
    tells those two apart). Same roots and same test for "is a project" as
    the Workflows page, without its per-project run scan."""
    from services import workflow_scanner as ws

    counts = {"cloned": 0, "authored": 0}
    seen: set[str] = set()
    for root in ws.project_roots():
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for entry in entries:
            path = os.path.join(root, entry)
            if entry in seen or not os.path.isdir(path) or not _is_project(path):
                continue
            seen.add(entry)
            counts["cloned" if _has_remote(path) else "authored"] += 1
    return counts


def failed_run_points(rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], int]]:
    points: dict[tuple[str, str, str], int] = {}
    for r in rows:
        key = (
            otlp.safe(r.get("category") or "uncategorized"),
            "yes" if r.get("asked_ai") else "no",
            otlp.safe(r.get("rerun_status") or "none"),
        )
        points[key] = points.get(key, 0) + int(r.get("n") or 0)
    return [
        ({"category": c, "asked_ai": a, "rerun": rr}, n)
        for (c, a, rr), n in sorted(points.items())
    ]


def onboarding_points(snapshot: dict[str, Any]) -> list[tuple[dict[str, Any], float]]:
    """Seconds from first_seen to each milestone reached. A workspace that
    predates the funnel is labelled, not dropped: its times are near zero
    and the dashboard must leave it out of the baseline."""
    pre = "true" if snapshot.get("preexisting_workspace") else "false"
    return [
        ({"milestone": otlp.safe(m), "preexisting": pre}, float(s))
        for m, s in sorted((snapshot.get("seconds_from_first_seen") or {}).items())
    ]


# --- export -------------------------------------------------------------------


async def collect(db: Any, now_ns: int) -> list[dict[str, Any]]:
    """Every metric there is something to say about right now. Each source
    is independent: one failing leaves the others in the export."""
    metrics: list[dict[str, Any]] = []

    from services.notification_engine import engine

    if engine.run_tally is not None:
        metrics.append(otlp.gauge(
            "studio.workflows.runs",
            "Workflow runs in this workspace by status and by who submitted"
            " them: studio (the Run button), agent (an assistant Studio"
            " launched), unrecorded (a terminal, a notebook, or older runs).",
            run_points(engine.run_tally), now_ns,
        ))

    try:
        origins = await asyncio.get_running_loop().run_in_executor(None, project_origins)
        metrics.append(otlp.gauge(
            "studio.workflows.projects",
            "Workflow projects in this workspace by origin (cloned or authored).",
            [({"origin": o}, n) for o, n in sorted(origins.items())], now_ns,
        ))
    except Exception as e:  # noqa: BLE001
        log.warning("usage_projects_failed", error=str(e))

    try:
        rows = await db.failed_run_outcomes()
        if rows:
            metrics.append(otlp.gauge(
                "studio.workflows.failed_runs",
                "Failed runs by failure category, whether the AI was asked"
                " about the failure, and how the re-run ended.",
                failed_run_points(rows), now_ns,
            ))
    except Exception as e:  # noqa: BLE001
        log.warning("usage_failed_runs_failed", error=str(e))

    try:
        from services import onboarding_metrics

        points = onboarding_points(await onboarding_metrics.snapshot(db))
        if points:
            metrics.append(otlp.gauge(
                "studio.onboarding.seconds",
                "Seconds from the workspace's first use to each onboarding"
                " milestone (first_workflow, first_run, first_success).",
                points, now_ns,
            ))
    except Exception as e:  # noqa: BLE001
        log.warning("usage_onboarding_failed", error=str(e))

    try:
        sizes = await db.chat_session_sizes()
        if any(sizes.values()):
            metrics.append(otlp.gauge(
                "studio.chat.sessions",
                "Chat sessions by how many prompts the user sent in them;"
                " user_messages=1 is opened, asked once, left.",
                session_points(sizes), now_ns,
            ))
    except Exception as e:  # noqa: BLE001
        log.warning("usage_sessions_failed", error=str(e))

    try:
        by_metric: dict[str, list[tuple[dict[str, Any], int]]] = {}
        for row in await db.usage_counts():
            if row["metric"] in COUNTERS:
                by_metric.setdefault(row["metric"], []).append((row["labels"], int(row["n"])))
        for name, points in sorted(by_metric.items()):
            metrics.append(otlp.gauge(name, COUNTERS[name][0], points, now_ns))
    except Exception as e:  # noqa: BLE001
        log.warning("usage_counters_failed", error=str(e))

    return metrics


async def export(db: Any) -> bool:
    """Send the current gauges. No-op without a collector."""
    if not otlp.endpoint():
        return False
    metrics = await collect(db, time.time_ns())
    if not metrics:
        return False
    return await otlp.post("/v1/metrics", otlp.metrics_request(metrics), event="usage_telemetry")


async def run_forever(db: Any) -> None:
    """Re-send the gauges every minute while the server runs."""
    if not otlp.endpoint():
        return
    while True:
        await export(db)
        await asyncio.sleep(INTERVAL_SECONDS)
