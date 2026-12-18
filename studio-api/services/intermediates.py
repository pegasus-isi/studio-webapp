"""Keep a run's intermediate files so a later re-run can start mid-workflow (#683).

Why this exists
---------------
Re-running from a step (#680, services/rerun.py) reuses what earlier runs left
behind. Files copied to the output folder are always there, but intermediates
(outputs with ``stageOut: false``) live in the staging site's scratch, and
Pegasus's default cleanup deletes them during the run. So re-running from a
step in the middle of a workflow still re-ran whatever made its inputs.

How
---
Opt-in per project, on the hosted deployment only (decided on #683: the user
homes share one 2 TB NFS export with no per-user quota, and on Open OnDemand
the cluster's scratch has its own layout and purge rules).

- **Keeping.** With the project's switch on, the Run flow plans with
  ``--cleanup none``, so the run's scratch folder survives the run, and with
  ``-Dpegasus.studio.keep_intermediates=true``, which the planner records in
  the run's own properties file. That mark is what lets the sweep below tell a
  scratch folder Studio asked to keep from anything else.
- **Finding.** The planner's cache file in the run directory
  (``<label>-0.cache``) lists where Pegasus put every file, scratch included.
  services/rerun.py reads it for outputs that were never copied out, with the
  same freshness rule it applies to the output folder.
- **Sweeping** (startup, then every 10 minutes). Nothing is touched while
  any run of the project is still going: a re-run stages its reused files in
  from an older run's scratch. Then, among the runs carrying the mark, only the current copy of each
  intermediate is kept: the one a re-run would reuse (services/rerun.py).
  Usually all of them sit in the newest successful run; after a partial
  re-run, some are still an older run's. Everything else in those scratch
  folders goes (staged-in inputs and executables, replaced copies), and a
  folder with nothing current left goes entirely. All of it goes once the
  project has had no run for 30 days, or when the switch is turned off.

Studio deletes only a folder that (1) belongs to a run carrying the mark,
(2) is named after that run, and (3) lies inside the project's own
``wf-scratch``. Runs still going are never touched, and nothing outside the
scratch folder (outputs, logs, submit directories, stampede DBs) ever is.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any

import structlog

log = structlog.get_logger()

PROP_KEEP = "pegasus.studio.keep_intermediates"

# Per-project switch, beside the re-run replica file in the project's own
# .studio dir: on shared storage, and removed with the project.
_SETTINGS = os.path.join(".studio", "intermediates.json")

# The backstop: a project with no run for this long keeps nothing.
MAX_IDLE_S = 30 * 24 * 3600

# Pegasus's scratch root for a local staging site, relative to the project.
_SCRATCH_ROOT = "wf-scratch"

# Run states in which a run's scratch is final. Anything else (running, held,
# planned, unknown) may still be read or written by a job, so it is left alone.
_FINISHED = ("succeeded", "failed", "removed")

# States that always mean work is under way, however long it has taken.
_ACTIVE = ("running", "planning")

# A run in any other unfinished state ("planned", or one the scanner cannot
# read) counts as about to start only while this young. A plan that is never
# submitted would otherwise hold a project's cleanup forever.
_PENDING_GRACE_S = 24 * 3600


# ── the switch ───────────────────────────────────────────────────────────


def available() -> bool:
    """Whether keeping intermediates is offered on this deployment."""
    from services import site_config

    return site_config.deployment() == "hosted"


def enabled(project_dir: str) -> bool:
    try:
        with open(os.path.join(project_dir, _SETTINGS), encoding="utf-8") as f:
            return bool(json.load(f).get("keep"))
    except (OSError, ValueError, AttributeError):
        return False


def set_enabled(project_dir: str, keep: bool) -> None:
    path = os.path.join(project_dir, _SETTINGS)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"keep": bool(keep)}, f)
    os.replace(tmp, path)


def plan_args(project_dir: str) -> list[str]:
    """Extra planner arguments for a Run of this project ([] when off)."""
    if not (available() and enabled(project_dir)):
        return []
    return ["--cleanup", "none", f"-D{PROP_KEEP}=true"]


# ── reading a run ────────────────────────────────────────────────────────


def kept_by_studio(run_dir: str) -> bool:
    """Whether this run was planned to keep its intermediates."""
    from services.run_origin import _read_props
    from services.workflow_scanner import _parse_braindump

    try:
        name = _parse_braindump(os.path.join(run_dir, "braindump.yml")).get("properties")
    except Exception:  # noqa: BLE001 — unreadable braindump: not ours
        return False
    if not isinstance(name, str) or not name:
        return False
    path = os.path.join(run_dir, name)
    if os.path.dirname(os.path.normpath(path)) != os.path.normpath(run_dir):
        return False
    return _read_props(path, (PROP_KEEP,)).get(PROP_KEEP, "").lower() == "true"


def cached_paths(run_dir: str) -> dict[str, str]:
    """lfn -> local path, from the planner's cache file for this run.

    Only ``file://`` locations: a scratch copy on another host is not one the
    planner can hand back to a later run as a local file.
    """
    import glob
    import shlex

    found: dict[str, str] = {}
    for cache in glob.glob(os.path.join(run_dir, "*.cache")):
        try:
            with open(cache, encoding="utf-8", errors="replace") as f:
                for raw in f:
                    try:
                        parts = shlex.split(raw)
                    except ValueError:
                        continue
                    if len(parts) < 2 or not parts[1].startswith("file://"):
                        continue
                    found[parts[0]] = os.path.normpath(parts[1][len("file://"):])
        except OSError:
            continue
    return found


def scratch_dir(run_dir: str, project_dir: str) -> str | None:
    """The run's own scratch folder, if it is one Studio may manage.

    Taken from where the cache file says Pegasus put this run's files, and
    accepted only if it is named after the run and lies inside the project's
    wf-scratch. Anything else is None, and is never deleted.
    """
    root = os.path.realpath(os.path.join(project_dir, _SCRATCH_ROOT))
    run_name = os.path.basename(os.path.normpath(run_dir))
    for path in cached_paths(run_dir).values():
        parent = os.path.dirname(path)
        while parent and parent != os.path.dirname(parent):
            if os.path.basename(parent) == run_name:
                real = os.path.realpath(parent)
                if real.startswith(root + os.sep):
                    return real
                break
            parent = os.path.dirname(parent)
    return None


def _size(path: str) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


# ── the sweep ────────────────────────────────────────────────────────────


def trim(scratch: str, keep: set[str]) -> int:
    """Delete everything in a scratch folder except the paths in *keep*.

    Pegasus also leaves the staged-in inputs and the executables there (they
    are copies of files that live elsewhere), and an intermediate a newer run
    has since replaced is no longer the one a re-run would use. Returns the
    number of files removed.
    """
    keep_real = {os.path.realpath(p) for p in keep}
    removed = 0
    for dirpath, _dirs, files in os.walk(scratch):
        for name in files:
            path = os.path.join(dirpath, name)
            if os.path.realpath(path) in keep_real:
                continue
            try:
                os.remove(path)
                removed += 1
            except OSError as e:
                log.info("intermediates_trim_failed", path=path, error=str(e))
    return removed


def _last_run_at(runs: list[str]) -> float:
    latest = 0.0
    for run_dir in runs:
        try:
            latest = max(latest, os.stat(run_dir).st_mtime)
        except OSError:
            pass
    return latest


def _in_progress(run_dir: str, status: str, now: float) -> bool:
    if status in _FINISHED:
        return False
    if status in _ACTIVE:
        return True
    try:
        age = now - os.stat(run_dir).st_mtime
    except OSError:
        return False
    return age < _PENDING_GRACE_S


def sweep(project_dir: str, *, now: float | None = None) -> dict[str, Any]:
    """Apply the retention rules to one project. Never raises.

    What is kept is exactly what a re-run would reuse: the current copy of
    each intermediate, as services/rerun.py decides it (the newest run in
    which its producing step succeeded). Usually that is all in the newest
    successful run. After a partial re-run it is not: a re-run from the last
    step makes none of the intermediates, so the copies an older run left are
    still the current ones, and deleting that run's scratch would cost the
    next re-run the steps that made them.
    """
    from services.rerun import produced_files, project_runs
    from services.workflow_scanner import get_run_status

    result: dict[str, Any] = {"kept": [], "deleted": [], "trimmed": 0}
    # A project that never had the switch has no marked runs: Studio adds the
    # mark only when the switch is on. Skipping it keeps the periodic pass
    # from reading every run of every project.
    if not available() or not os.path.exists(os.path.join(project_dir, _SETTINGS)):
        return result
    try:
        runs = project_runs(project_dir)
        marked = [r for r in runs if kept_by_studio(r)]
        if not marked:
            return result
        # A re-run stages its reused files in from an older run's scratch
        # while it runs, and the replica file it was planned with names them
        # by path. Any run of the project still going (Run, the assistant or
        # a terminal, marked or not) can be reading any kept folder, so
        # nothing is trimmed or deleted until all of them have finished.
        status = {r: get_run_status(r) for r in runs}
        clock = now or time.time()
        busy = [r for r in runs if _in_progress(r, status[r], clock)]
        if busy:
            result["waiting_on"] = [os.path.basename(r) for r in busy]
            return result
        idle = clock - _last_run_at(runs)
        current: set[str] = set()
        if enabled(project_dir) and idle < MAX_IDLE_S:
            current = {os.path.realpath(p.path) for p in produced_files(project_dir).values()}
        for run_dir in marked:
            scratch = scratch_dir(run_dir, project_dir)
            if not scratch or not os.path.isdir(scratch):
                continue
            keep = {p for p in current if p.startswith(scratch + os.sep)}
            if keep:
                result["trimmed"] += trim(scratch, keep)
                result["kept"].append(run_dir)
                continue
            shutil.rmtree(scratch, ignore_errors=True)
            result["deleted"].append(run_dir)
            log.info("intermediates_deleted", run_dir=run_dir, scratch=scratch)
    except Exception as e:  # noqa: BLE001 — a sweep must never take Studio down
        log.warning("intermediates_sweep_failed", project_dir=project_dir, error=str(e))
    return result


def sweep_all(project_dirs: list[str]) -> None:
    for project_dir in project_dirs:
        sweep(project_dir)


# ── what the Run panel shows ─────────────────────────────────────────────


def state(project_dir: str) -> dict[str, Any]:
    """{"available", "enabled", "kept": {runs, bytes, expires_at} | None}.

    ``runs`` are the runs whose scratch folders hold kept files, oldest first.
    """
    from services.rerun import project_runs

    out: dict[str, Any] = {
        "available": available(),
        "enabled": enabled(project_dir),
        "kept": None,
    }
    if not out["available"]:
        return out
    runs = project_runs(project_dir)
    held: list[str] = []
    total = 0
    for run_dir in runs:
        if not kept_by_studio(run_dir):
            continue
        scratch = scratch_dir(run_dir, project_dir)
        if scratch and os.path.isdir(scratch):
            held.append(os.path.basename(run_dir))
            total += _size(scratch)
    if held:
        expires = _last_run_at(runs) + MAX_IDLE_S
        out["kept"] = {
            "runs": held,
            "bytes": total,
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires)),
        }
    return out
