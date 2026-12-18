"""Workflow submitter — pegasus-plan --submit wrapper."""

from __future__ import annotations

import asyncio
import glob as _glob
import os
import re
import shutil
import sys
import time
from typing import Callable

import structlog

from services import schedd
from services.procutil import communicate_or_kill
from workspace import workspace_root

log = structlog.get_logger()

WORKSPACE_ROOT = workspace_root()

_CMD_TIMEOUT = 300  # 5 minutes

# Deleting a run on NFS: a file a just-cancelled process still holds open
# lingers as a `.nfsXXXX` silly-rename that can't be unlinked until the handle
# closes ("Device or resource busy"). Retry a few times to let monitord/DAGMan
# exit after pegasus-remove before falling back to a best-effort delete.
_DELETE_RETRIES = 4
_DELETE_RETRY_DELAY = 1.5

# Deleting a project: how many runs are removed at once (NFS rmtree is mostly
# waiting on round trips, so a few in parallel cut a project of a dozen runs
# from ~40 s to a few, #740), and how long to wait for cancelled runs' DAGMan
# to exit before removing their directories, so a still-live monitord cannot
# write the tree back after the rmtree.
_PROJECT_DELETE_CONCURRENCY = 4
_STOP_WAIT_S = 30.0
_STOP_POLL_S = 1.0


async def submit_workflow(
    workflow_dir: str,
    site: str | None = None,
    output_site: str = "local",
) -> dict[str, str]:
    """Plan and submit a Pegasus workflow.

    Finds the workflow YAML/DAX file in the directory and runs
    pegasus-plan --submit.

    Returns dict with status, run_dir (if successful), and output.
    """
    if not os.path.isdir(workflow_dir):
        return {"status": "error", "output": f"Directory not found: {workflow_dir}"}

    # Find workflow file
    wf_file = _find_workflow_file(workflow_dir)
    if not wf_file:
        return {
            "status": "error",
            "output": f"No workflow file (.yml/.yaml/.dax) found in {workflow_dir}",
        }

    from services.execution_sites import resolve_site

    site = await resolve_site(workflow_dir, site)

    cmd = [
        "pegasus-plan",
        "--dir", SUBMIT_BASE,
        "--submit",
        "-s", site,
        "-o", output_site,
    ]
    from services.execution_sites import plan_output_dir

    output_dir = plan_output_dir(workflow_dir, output_site)
    if output_dir:
        cmd += ["--output-dir", output_dir]
    # Marks the run as Studio's, not an assistant's (services/run_origin.py).
    from services.run_origin import studio_plan_args

    cmd += studio_plan_args()
    # The project's keep-intermediates switch applies to every Studio plan,
    # not just the one-button Run (services/intermediates.py, #683).
    from services import intermediates

    cmd += intermediates.plan_args(workflow_dir)
    cmd.append(wf_file)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workflow_dir,
        )
        stdout, stderr = await communicate_or_kill(proc, _CMD_TIMEOUT)

        out = stdout.decode("utf-8", errors="replace")
        err = stderr.decode("utf-8", errors="replace")
        output = out
        if err:
            output += f"\nstderr:\n{err}"

        if proc.returncode == 0:
            # DAGMan otherwise waits for the schedd's timer (#494).
            schedd.nudge()
            # Try to extract run directory from output
            run_dir = _extract_run_dir(out) or _newest_run_dir(workflow_dir)
            log.info(
                "workflow_submitted",
                workflow_dir=workflow_dir,
                run_dir=run_dir,
                site=site,
            )
            # No monitor to start here: pegasus-monitord fills the run's
            # stampede DB, and that is what the status views read.
            return {
                "status": "submitted",
                "run_dir": run_dir or "",
                "output": output,
            }
        else:
            log.warning(
                "workflow_submit_failed",
                workflow_dir=workflow_dir,
                returncode=proc.returncode,
            )
            return {"status": "error", "output": output}

    except FileNotFoundError:
        return {"status": "error", "output": "pegasus-plan not found"}
    except asyncio.TimeoutError:
        return {"status": "error", "output": "pegasus-plan timed out"}
    except Exception as e:
        return {"status": "error", "output": f"Error: {e}"}


async def run_planned_workflow(
    workflow_dir: str,
    run_dir: str | None = None,
    site: str | None = None,
    output_site: str = "local",
) -> dict[str, str]:
    """Submit an already-planned run directory via ``pegasus-run``.

    This is the "Run" action: it submits the workflow that a prior "Plan"
    produced, instead of re-planning. ``run_dir`` is the dir returned by Plan;
    if it's missing or invalid (e.g. the page was refreshed), fall back to the
    most recent planned dir under ``workflow_dir``. If no planned dir exists at
    all, fall back to a full plan+submit so Run still works standalone.

    Returns dict with status, run_dir (if successful), and output.
    """
    target: str | None = None
    if run_dir:
        candidate = os.path.realpath(os.path.expanduser(run_dir))
        # Reuse the freshly-planned dir from Plan only if it hasn't already
        # been submitted — pegasus-run on an already-running/submitted dir
        # fails with "workflow already running (remove monitord.pid)".
        if (
            os.path.isdir(candidate)
            and os.path.isfile(os.path.join(candidate, "braindump.yml"))
            and not _is_submitted(candidate)
        ):
            target = candidate
            gone = missing_stage_in_sources(candidate)
            if gone:
                # Planned against files that have since been deleted (kept
                # intermediates swept, #683): submitting would fail at
                # stage-in, so plan again from what exists now.
                log.info(
                    "planned_run_inputs_gone", run_dir=candidate, missing=gone[:10],
                )
                target = None

    # No reusable planned dir (no Plan handshake for this run, or it was
    # already submitted) — plan and submit a fresh run. We never re-run an
    # existing dir, which would either hit "workflow already running" or
    # re-submit a stale plan.
    if target is None:
        return await submit_workflow(
            workflow_dir, site=site, output_site=output_site
        )

    try:
        proc = await asyncio.create_subprocess_exec(
            "pegasus-run", target,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await communicate_or_kill(proc, _CMD_TIMEOUT)
        out = stdout.decode("utf-8", errors="replace")
        err = stderr.decode("utf-8", errors="replace")
        output = out + (f"\nstderr:\n{err}" if err else "")

        if proc.returncode == 0:
            # DAGMan otherwise waits for the schedd's timer (#494).
            schedd.nudge()
            log.info("workflow_run_submitted", run_dir=target, site=site)
            return {"status": "submitted", "run_dir": target, "output": output}

        log.warning(
            "workflow_run_failed", run_dir=target, returncode=proc.returncode
        )
        return {"status": "error", "run_dir": target, "output": output}

    except FileNotFoundError:
        return {"status": "error", "output": "pegasus-run not found"}
    except asyncio.TimeoutError:
        return {"status": "error", "output": "pegasus-run timed out"}
    except Exception as e:
        return {"status": "error", "output": f"Error: {e}"}


async def cancel_workflow(run_dir: str) -> dict[str, str]:
    """Cancel a running workflow using pegasus-remove."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "pegasus-remove", run_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await communicate_or_kill(proc, 60)
        output = stdout.decode("utf-8", errors="replace")
        if stderr:
            output += "\n" + stderr.decode("utf-8", errors="replace")

        if proc.returncode == 0:
            log.info("workflow_cancelled", run_dir=run_dir)
            return {"status": "cancelled", "output": output}
        return {"status": "error", "output": output}

    except FileNotFoundError:
        return {"status": "error", "output": "pegasus-remove not found"}
    except asyncio.TimeoutError:
        return {"status": "error", "output": "pegasus-remove timed out"}
    except Exception as e:
        return {"status": "error", "output": f"Error: {e}"}


def _best_effort_rmtree(run_dir: str) -> list[str]:
    """Remove everything under ``run_dir`` that isn't held open; return the
    paths that could not be removed (NFS ``.nfsXXXX`` silly-renames of files a
    live process still has open)."""
    held: list[str] = []

    if sys.version_info >= (3, 12):
        # onexc replaced the deprecated onerror in 3.12 (prod runs 3.12); it
        # passes the exception instead of an exc_info tuple.
        def _onexc(func, path, exc):  # noqa: ANN001 - shutil callback shape
            held.append(path)

        shutil.rmtree(run_dir, onexc=_onexc)
    else:
        def _onerror(func, path, exc_info):  # noqa: ANN001 - shutil callback shape
            held.append(path)

        shutil.rmtree(run_dir, onerror=_onerror)
    return held


def _is_live(run_dir: str) -> bool:
    """True if a run may still have DAGMan in the queue, so it needs a cancel.

    A run that finished (monitord.done, or a verdict in DAGMan's own log) has
    nothing in the queue; running ``pegasus-remove`` on it costs a few seconds
    for nothing, and a project of finished runs used to pay that per run
    (#740). A plan-only directory was never submitted, so it is not live
    either.
    """
    from services.workflow_scanner import dagman_exit_status

    if not _is_submitted(run_dir):
        return False
    if os.path.exists(os.path.join(run_dir, "monitord.done")):
        return False
    return dagman_exit_status(run_dir) is None


async def _pegasus_remove(run_dir: str) -> None:
    """Best-effort ``pegasus-remove``; a failure is logged, never raised,
    because a cancel that fails must not block the delete."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "pegasus-remove", run_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await communicate_or_kill(proc, 60)
    except (FileNotFoundError, asyncio.TimeoutError, OSError) as e:
        log.warning("delete_run_cancel_failed", run_dir=run_dir, error=str(e))


async def delete_run(run_dir: str, *, cancel: bool = True) -> dict[str, str]:
    """Delete a run: cancel it if still active, then remove its submit dir.

    Best-effort ``pegasus-remove`` first when the run is still live (so a live
    DAG leaves the Condor queue), then ``rmtree`` the directory. ``cancel=False``
    is for a caller that has already cancelled it (``delete_project``). The caller MUST validate that ``run_dir`` is
    inside the workspace before calling — this deletes files on disk.

    On NFS, a file a just-cancelled process still holds open lingers as a
    ``.nfsXXXX`` file that can't be unlinked yet, so ``rmtree`` is retried a few
    times to let those processes exit. If some files are still held after that,
    we remove everything else (crucially ``braindump.yml``, so the run drops off
    the list) and report success — the leftover stubs clear when the holder
    exits.
    """
    if cancel and _is_live(run_dir):
        await _pegasus_remove(run_dir)

    loop = asyncio.get_event_loop()
    last_err: OSError | None = None
    for attempt in range(_DELETE_RETRIES):
        try:
            await loop.run_in_executor(None, lambda: shutil.rmtree(run_dir))
            log.info("run_deleted", run_dir=run_dir)
            return {"status": "deleted"}
        except FileNotFoundError:
            return {"status": "deleted"}  # already gone
        except OSError as e:
            last_err = e
            if attempt < _DELETE_RETRIES - 1:
                await asyncio.sleep(_DELETE_RETRY_DELAY)

    # Still blocked. Remove everything we can and check whether the run is now
    # undiscoverable (its braindump.yml is gone) — if so, it's effectively
    # deleted; only NFS-held stubs remain and will clear on their own.
    held = await loop.run_in_executor(None, _best_effort_rmtree, run_dir)
    if not os.path.exists(os.path.join(run_dir, "braindump.yml")):
        log.warning("run_deleted_partial", run_dir=run_dir, held=len(held))
        return {"status": "deleted"}

    log.warning("run_delete_blocked", run_dir=run_dir, error=str(last_err))
    return {
        "status": "error",
        "output": (
            "Could not delete the run — files are still held open by a running "
            "process (NFS 'device or resource busy'). Stop/cancel the run and "
            f"try again once it has finished. ({last_err})"
        ),
    }


async def _wait_until_stopped(run_dirs: list[str]) -> list[str]:
    """Wait up to ``_STOP_WAIT_S`` for cancelled runs to stop; return the ones
    still live. DAGMan writes its EXITING line when ``pegasus-remove`` takes
    it out of the queue, which is what ``_is_live`` reads."""
    loop = asyncio.get_event_loop()
    deadline = time.monotonic() + _STOP_WAIT_S
    pending = list(run_dirs)
    while pending:
        live = await loop.run_in_executor(
            None, lambda: [r for r in pending if _is_live(r)]
        )
        pending = live
        if not pending or time.monotonic() >= deadline:
            break
        await asyncio.sleep(_STOP_POLL_S)
    return pending


def project_run_dirs(project_dir: str) -> list[str]:
    """Every run directory under a project, the way the delete finds them.

    The dialog's count comes from here too (``runs_on_disk``), so it says what
    will actually be removed rather than what the run list grouped (#740).
    """
    return sorted(
        os.path.dirname(bd)
        for bd in _glob.glob(
            os.path.join(project_dir, "**", "braindump.yml"), recursive=True
        )
    )


ProgressFn = Callable[[int, int, str], None]


async def delete_project(
    project_dir: str, on_progress: ProgressFn | None = None
) -> dict[str, str]:
    """Delete a whole workflow project: its runs, then the directory itself.

    The caller MUST validate that ``project_dir`` is inside the workflows
    directory before calling — this deletes files on disk.

    Runs are deleted first, individually, rather than by rmtree'ing the project
    outright. That is not tidiness: a run still in the Condor queue whose submit
    directory vanishes leaves jobs that reference files that no longer exist,
    and no way to reach them. So every live run is cancelled first, all of
    them at once, and given time to leave the queue; only then is anything
    removed. Finished runs are not cancelled at all (#740).

    With nothing left in the queue, the runs are removed a few at a time. A run
    that cannot be removed (files held open on NFS) leaves the project
    directory in place and reports an error, so the user can retry once the
    holder exits.

    ``on_progress(done, total, phase)`` is called as runs go, for the delete
    broker's progress (``services/project_delete``).
    """
    def report(done: int, total: int, phase: str) -> None:
        if on_progress is not None:
            on_progress(done, total, phase)

    loop = asyncio.get_event_loop()
    runs = await loop.run_in_executor(None, project_run_dirs, project_dir)
    total = len(runs)

    live = await loop.run_in_executor(
        None, lambda: [r for r in runs if _is_live(r)]
    )
    if live:
        report(0, total, "stopping")
        await asyncio.gather(*(_pegasus_remove(r) for r in live))
        still = await _wait_until_stopped(live)
        if still:
            # Removing them anyway is what #740 left behind: monitord writes
            # the tree back after the rmtree. Still go on, the queue entry is
            # gone or going, and the final sweep below catches the rest.
            log.warning(
                "project_delete_runs_still_live",
                project_dir=project_dir, runs=len(still),
            )

    report(0, total, "removing")
    sem = asyncio.Semaphore(_PROJECT_DELETE_CONCURRENCY)
    done = 0

    async def remove(run_dir: str) -> tuple[str, dict[str, str]]:
        nonlocal done
        async with sem:
            result = await delete_run(run_dir, cancel=False)
        done += 1
        report(done, total, "removing")
        return run_dir, result

    results = await asyncio.gather(*(remove(r) for r in runs))
    blocked = [(r, res) for r, res in results if res.get("status") != "deleted"]
    if blocked:
        run_dir, result = blocked[0]
        log.warning(
            "project_delete_blocked_by_run",
            project_dir=project_dir, run_dir=run_dir, blocked=len(blocked),
        )
        return {
            "status": "error",
            "output": (
                "Couldn't delete this workflow because "
                + ("one of its runs" if len(blocked) == 1 else f"{len(blocked)} of its runs")
                + " could not be removed yet. "
                + str(result.get("output") or "")
            ).strip(),
        }

    loop = asyncio.get_event_loop()
    last_err: OSError | None = None
    for attempt in range(_DELETE_RETRIES):
        try:
            await loop.run_in_executor(None, lambda: shutil.rmtree(project_dir))
            log.info("project_deleted", project_dir=project_dir, runs=len(runs))
            return {"status": "deleted"}
        except FileNotFoundError:
            return {"status": "deleted"}  # already gone
        except OSError as e:
            last_err = e
            if attempt < _DELETE_RETRIES - 1:
                await asyncio.sleep(_DELETE_RETRY_DELAY)

    # Same NFS reasoning as delete_run: strip what we can, and treat the
    # project as gone once nothing is left for the scanner to find.
    held = await loop.run_in_executor(None, _best_effort_rmtree, project_dir)
    if not os.path.isdir(project_dir) or not os.listdir(project_dir):
        log.warning(
            "project_deleted_partial", project_dir=project_dir, held=len(held)
        )
        return {"status": "deleted"}

    log.warning(
        "project_delete_blocked", project_dir=project_dir, error=str(last_err)
    )
    return {
        "status": "error",
        "output": (
            "Could not delete this workflow — some of its files are still held "
            "open by a running process. Try again in a moment. "
            f"({last_err})"
        ),
    }


# YAML files that are catalogs / aux config — never the abstract workflow.
# Feeding any of these to pegasus-plan triggers
# "Illegal key <...> for element workflow".
_NON_WORKFLOW_YML = {
    "braindump.yml", "braindump.yaml",
    "sites.yml", "sites.yaml",
    "transformations.yml", "transformations.yaml",
    "replicas.yml", "replicas.yaml",
    "pegasus.properties",
}


def _is_abstract_workflow(path: str) -> bool:
    """True if a YAML file is a Pegasus abstract workflow (DAX).

    The abstract workflow has a top-level ``jobs`` key; the site /
    transformation / replica catalogs do not.
    """
    try:
        import yaml

        with open(path) as f:
            data = yaml.safe_load(f)
        return isinstance(data, dict) and "jobs" in data
    except Exception:
        return False


def _find_workflow_file(workflow_dir: str) -> str | None:
    """Find the abstract workflow (DAX) file in a directory.

    Earlier this returned the first ``*.yml`` glob match, which is in
    arbitrary filesystem order — so a catalog (e.g. transformations.yml) could
    be handed to pegasus-plan and fail. Now we (1) prefer the canonical
    ``workflow.yml``/``.yaml`` name, (2) then any ``*.dax``, (3) then the first
    YAML whose content is actually an abstract workflow — never a catalog.
    """
    # 1. Canonical workflow filename
    for name in ("workflow.yml", "workflow.yaml"):
        candidate = os.path.join(workflow_dir, name)
        if os.path.isfile(candidate):
            return candidate

    # 2. Explicit .dax files
    dax_files = sorted(_glob.glob(os.path.join(workflow_dir, "*.dax")))
    if dax_files:
        return dax_files[0]

    # 3. Content-detect: skip known catalogs, return the first real workflow
    candidates = sorted(
        _glob.glob(os.path.join(workflow_dir, "*.yml"))
        + _glob.glob(os.path.join(workflow_dir, "*.yaml"))
    )
    for match in candidates:
        if os.path.basename(match) in _NON_WORKFLOW_YML:
            continue
        if _is_abstract_workflow(match):
            return match
    return None


_RUN_DIR_RE = re.compile(r"(/[^\s\"']+/run\d{4})\b")


# Where pegasus-plan puts run directories, relative to the project directory.
#
# Pegasus numbers runs per submit base (<base>/<user>/pegasus/<wf>/runNNNN),
# and each base keeps its own counter. The GUI used to plan with no --dir, so
# its base was the project root, while the scaffold skill tells the assistant
# to plan with `--dir submit`. A project that had been run both ways ended up
# with two run0002s in two trees, interleaved in the list by name and told
# apart by nothing. One base for both launchers means one sequence; the skill's
# choice wins because it also keeps the <user>/pegasus/... tree out of the
# project root, and because it is the portable convention outside Studio.
SUBMIT_BASE = "submit"


def _extract_run_dir(output: str) -> str | None:
    """Extract the run directory path from pegasus-plan output.

    Pegasus 5.x prefixes every output line with a timestamp + level
    ("2026.06.12 ... [INFO] ..."), so a bare path never starts a line —
    scan for /.../runNNNN tokens anywhere instead, keeping the last one
    that exists on disk (the final summary repeats it).
    """
    candidates = [
        m.group(1)
        for m in _RUN_DIR_RE.finditer(output)
        if os.path.isdir(m.group(1))
    ]
    if candidates:
        return candidates[-1]
    # Legacy format: a bare path on its own line
    for line in output.split("\n"):
        line = line.strip()
        if line.startswith("/") and "run" in line.lower() and os.path.isdir(line):
            return line
    return None


def _newest_run_dir(workflow_dir: str) -> str | None:
    """Filesystem fallback: the just-created run dir (fresh braindump.yml)."""
    candidates: list[tuple[float, str]] = []
    for bd in _glob.glob(
        os.path.join(workflow_dir, "**", "braindump.yml"), recursive=True
    ):
        try:
            mtime = os.path.getmtime(bd)
        except OSError:
            continue
        if time.time() - mtime < 600:
            candidates.append((mtime, os.path.dirname(bd)))
    return max(candidates)[1] if candidates else None


def missing_stage_in_sources(run_dir: str) -> list[str]:
    """LFNs a planned run would stage in from local files that no longer exist.

    A plan fixes its stage-in sources by path when it is made. A re-run's
    reused files are paths into an older run's kept scratch
    (services/intermediates.py, #683), which the sweep deletes once nothing
    is running; a plan left unsubmitted past the sweep's grace period would
    then fail at stage-in. Only ``file://`` sources are checked, and a
    transfer counts as missing only when every one of its sources is a local
    file that is gone: a remote URL cannot be checked from here.
    """
    import json

    missing: list[str] = []
    for path in _glob.glob(os.path.join(run_dir, "**", "stage_in_*.in"), recursive=True):
        try:
            with open(path, encoding="utf-8") as f:
                transfers = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(transfers, list):
            continue
        for t in transfers:
            if not isinstance(t, dict):
                continue
            urls = [u.get("url", "") for u in t.get("src_urls") or [] if isinstance(u, dict)]
            if not urls or not all(u.startswith("file://") for u in urls):
                continue
            if not any(os.path.exists(u[len("file://"):]) for u in urls):
                missing.append(str(t.get("lfn", "")))
    return missing


def _is_submitted(run_dir: str) -> bool:
    """True if a run dir has already been submitted (DAGMan / monitord ran).

    pegasus-run refuses such a dir ("workflow already running — remove the
    monitord.pid file"), so the Run action must not re-run it. A plan-only dir
    (pegasus-plan without --submit) has none of these markers.
    """
    if os.path.exists(os.path.join(run_dir, "monitord.pid")) or os.path.exists(
        os.path.join(run_dir, "monitord.started")
    ):
        return True
    return bool(_glob.glob(os.path.join(run_dir, "*.dag.dagman.out")))
