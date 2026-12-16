"""Project delete as work that outlives the request (#740).

Deleting a project with a dozen runs on NFS takes long enough that the browser
gives up on the request. The delete itself kept going and succeeded, but a
retry re-discovered the project, found its braindump files already gone and
answered 404 for a delete that was in fact working. So the delete runs as a
background task, keyed by project id:

* a second DELETE for a project already being deleted joins the same task
  instead of starting another one or failing discovery;
* the task is shielded, so a closed tab or a dropped request does not cancel
  it halfway;
* progress (``done`` of ``total`` runs) is kept for the page to poll; and
* a finished delete is remembered for a while, so a retry that arrives just
  after it ends hears "deleted", not "not found".

Same shape as ``run_flow``'s broker, minus the event log: a counter is all the
page shows.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import structlog

log = structlog.get_logger()

# How long a finished delete is remembered for a late retry or a last poll.
_KEEP_FINISHED_S = 300.0


@dataclass
class ProjectDelete:
    project_id: str
    project_dir: str
    status: str = "running"  # running | deleted | error
    phase: str = "starting"  # starting | stopping | removing | done
    done: int = 0
    total: int = 0
    output: str = ""
    finished_at: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def snapshot(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "status": self.status,
            "phase": self.phase,
            "done": self.done,
            "total": self.total,
            "output": self.output,
        }


_deletes: dict[str, ProjectDelete] = {}


def _prune() -> None:
    now = time.monotonic()
    for pid, d in list(_deletes.items()):
        if d.finished_at is not None and now - d.finished_at > _KEEP_FINISHED_S:
            _deletes.pop(pid, None)


def get(project_id: str) -> ProjectDelete | None:
    """The delete for this project, running or recently finished."""
    _prune()
    return _deletes.get(project_id)


def start(project_id: str, project_dir: str) -> ProjectDelete:
    """Start deleting a project, or return the delete already running.

    The caller has already validated ``project_dir`` (see the route): this
    removes files on disk.
    """
    from services.workflow_submitter import delete_project

    _prune()
    existing = _deletes.get(project_id)
    if existing is not None and existing.status == "running":
        return existing

    job = ProjectDelete(project_id=project_id, project_dir=project_dir)

    def progress(done: int, total: int, phase: str) -> None:
        job.done, job.total, job.phase = done, total, phase

    async def run() -> None:
        try:
            result = await delete_project(project_dir, on_progress=progress)
        except Exception as exc:  # noqa: BLE001 - reported to the page
            log.exception("project_delete_failed", project_dir=project_dir)
            result = {"status": "error", "output": f"Error: {exc}"}
        job.status = "deleted" if result.get("status") == "deleted" else "error"
        job.output = str(result.get("output") or "")
        job.phase = "done"
        job.finished_at = time.monotonic()

    job.task = asyncio.create_task(run())
    _deletes[project_id] = job
    return job


async def wait(job: ProjectDelete) -> ProjectDelete:
    """Wait for a delete to finish without letting a dropped request cancel it."""
    if job.task is not None:
        # If the request goes away, only this await is cancelled; the shielded
        # task carries on.
        await asyncio.shield(job.task)
    return job


def _reset_for_tests() -> None:
    _deletes.clear()
