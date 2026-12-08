"""Reader for a run's event list: a legacy JSONL log, or the stampede DB.

Every status / job / count display is derived from one list of events. In a
Studio pod that list comes from the run's stampede DB
(:mod:`services.stampede_reader`): nothing Studio ships writes a JSONL log.
The JSONL path below is kept for run directories that already hold one, from
the standalone ``workflow-monitor --serve`` or the pegasus-monitord
``wfevents`` plugin, both of which predate the monitor that Pegasus 6.0 ships.

That native ``pegasus-monitor`` writes ``workflow-events.jsonl`` too, by
default and into the submit directory, in a different format: its records are
keyed by ``record_type`` and never carry ``event_type``. Read as the schema
below, such a file is a non-empty list with nothing recognisable in it, so the
run reads "planning" with zero jobs and the stampede DB is never consulted.
``find_events_file`` therefore skips it (#656).

Legacy event schema (one JSON object per line), as written by
workflow_monitor.event_log.EventLogger:

  workflow_start  {dax_label, user, planner_version, submit_dir, wf_start}
  jobs_init       {total_jobs, jobs:[{job_id, exec_job_id, type_desc,
                                       transformation?, task_argv?}]}
  workflow_state  {state, status, wf_start?/wf_end?}
  job_state       {job_id, exec_job_id, type_desc, state, exitcode?,
                   stdout_file?, stderr_file?, maxrss?}
  workflow_stats  {stats:{...}}
  workflow_end    {wf_state, wf_status, wf_end, total_jobs, done, failed,
                   elapsed}

Note: per-job ``site`` and ``duration`` are NOT in the JSONL schema, so they
are not surfaced here (they would require an upstream change to the monitor's
event emitter).
"""

from __future__ import annotations

import json
import os
from typing import Any

import structlog

log = structlog.get_logger()

# Legacy event-log filenames, in priority order. Both share the same schema:
#   workflow-events.jsonl — from the standalone `workflow-monitor --serve`
#   wfevents.jsonl        — from the pegasus-monitord `wfevents` plugin
# Neither is installed or enabled by anything in this repo; a run only has one
# if something outside Studio wrote it.
EVENTS_FILENAMES = ("workflow-events.jsonl", "wfevents.jsonl")
EVENTS_FILENAME = EVENTS_FILENAMES[0]


def is_native_monitor_log(path: str) -> bool:
    """Whether ``path`` is a native ``pegasus-monitor`` log, not a legacy one.

    Decided from the first record alone, which in the native format is always
    its ``header``: a JSON object with ``record_type`` and no ``event_type``.
    Anything else (an unreadable file, a torn or non-JSON first line, a legacy
    record) is left to the tolerant legacy parser, as before.
    """
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    return False
                return (
                    isinstance(record, dict)
                    and "record_type" in record
                    and "event_type" not in record
                )
    except (OSError, UnicodeDecodeError):
        return False
    return False


def find_events_file(run_dir: str) -> str | None:
    """Locate a legacy workflow event log for a run dir (or its submit_dir).

    Prefers workflow-events.jsonl, then the wfevents plugin's wfevents.jsonl.
    A native pegasus-monitor log is skipped per candidate rather than once for
    the run, so it neither hides a valid wfevents.jsonl beside it nor stops the
    caller falling back to the stampede DB (#656).
    """
    candidate_dirs = [run_dir]
    braindump = os.path.join(run_dir, "braindump.yml")
    if os.path.isfile(braindump):
        try:
            import yaml

            with open(braindump) as f:
                bd = yaml.safe_load(f) or {}
            submit_dir = bd.get("submit_dir")
            if submit_dir and submit_dir != run_dir:
                candidate_dirs.append(submit_dir)
        except Exception:
            pass

    for d in candidate_dirs:
        for fname in EVENTS_FILENAMES:
            path = os.path.join(d, fname)
            if os.path.isfile(path) and not is_native_monitor_log(path):
                return path
    return None


def read_events(run_dir: str) -> list[dict[str, Any]]:
    """Read and parse all events for a run.

    Uses a legacy JSONL log (workflow-monitor / wfevents plugin) when the run
    has one. Otherwise, which is every run a Studio pod produces, synthesizes
    the events from the Pegasus stampede DB that monitord writes for every run.
    """
    path = find_events_file(run_dir)
    if not path:
        from services.stampede_reader import read_stampede_events

        return read_stampede_events(run_dir)

    events: list[dict[str, Any]] = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError as e:
        log.warning("events_read_failed", run_dir=run_dir, error=str(e))
        return []
    return events


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# Stampede job states during which the job is being worked on: on a worker, or
# in its pre/post-script on the access point. The *_TERMINATED states are the
# moment between one of those ending and its verdict being recorded.
_EXECUTING = frozenset({
    "EXECUTE", "PRE_SCRIPT_STARTED", "POST_SCRIPT_STARTED",
    "JOB_TERMINATED", "PRE_SCRIPT_TERMINATED", "POST_SCRIPT_TERMINATED",
})
# In the HTCondor queue (or about to be), waiting for a machine. An evicted or
# released job is back to waiting. PRE_SCRIPT_SUCCESS is here and not under
# "succeeded": it is the pre-script that succeeded, and the job itself has
# not been submitted yet.
_QUEUED = frozenset({
    "SUBMIT", "GRID_SUBMIT", "GLOBUS_SUBMIT", "JOB_EVICTED", "JOB_RELEASED",
    "PRE_SCRIPT_SUCCESS",
})

#: Every value a job's ``status`` takes. ``pending`` is a job DAGMan has not
#: released yet (no state at all); ``queued`` is one waiting in the queue;
#: ``held`` is one HTCondor has stopped until someone acts. The run header's
#: counts (workflow_detail) are sums over these, so the two cannot disagree:
#: they did when SUBMIT and JOB_HELD were labelled "running" here and counted
#: as queued there. ``unfinished`` is any of the first four once the run has
#: ended (see _settle()). The DAG viewer, lib/tone.ts and lib/vocabulary.ts in
#: studio-web know all seven; a value added here needs adding there.
JOB_STATUSES = (
    "pending", "queued", "held", "running", "succeeded", "failed", "unfinished",
)

#: Run statuses that say the run is over. ``removed`` is a run taken out of
#: the queue (#687): the readers here never produce it, since monitord records
#: a removal as a failure, but workflow_scanner.settle_removed() turns that
#: "failed" into it, and everything that asks "has this run ended?" must
#: count it.
RUN_ENDED = frozenset({"succeeded", "failed", "removed"})

#: The statuses only a run that is still going can have.
_LIVE = frozenset({"pending", "queued", "held", "running"})


def _job_status(state: str | None, exitcode: Any) -> str:
    """Map a stampede job state + exitcode to one of JOB_STATUSES."""
    code = _as_int(exitcode)
    if code is not None:
        return "succeeded" if code == 0 else "failed"
    s = (state or "").upper()
    if s in _QUEUED:
        return "queued"
    if "SUCCESS" in s:
        return "succeeded"
    if "FAIL" in s:
        return "failed"
    if s in _EXECUTING:
        return "running"
    if s == "JOB_HELD":
        return "held"
    return "pending"


def _ended(status: str) -> bool:
    """True for a workflow status that says the run is over.

    Taken from workflow_status() so the roster and the run's status cannot
    disagree. A restarted run that is going again (STARTED after TERMINATED)
    has no workflow_end event from the stampede reader, reads "running" and
    keeps its live labels.
    """
    return status in RUN_ENDED


def _settle(job_list: list[dict[str, Any]]) -> None:
    """Relabel what an ended run left behind as ``unfinished``.

    monitord records what happened to a job, not what did not: a job removed
    from the queue with its workflow keeps EXECUTE or SUBMIT as its last
    state for good, and one DAGMan never released has no state at all. Read
    as they stand, a run removed by hand showed "failed" over "1 running,
    2 queued", and a failed run kept its never-submitted cleanup job as
    "1 queued", days after anything could run.
    """
    for j in job_list:
        if j["status"] in _LIVE:
            j["status"] = "unfinished"


def workflow_status(events: list[dict[str, Any]]) -> str:
    """Derive succeeded / failed / running / planning from the event stream."""
    if not events:
        return "planning"

    end = None
    last_state = None
    saw_start = False
    for ev in events:
        et = ev.get("event_type")
        if et == "workflow_end":
            end = ev
        elif et == "workflow_state":
            last_state = ev
        elif et in ("workflow_start", "jobs_init"):
            saw_start = True

    if end is not None:
        code = _as_int(end.get("wf_status"))
        if code is not None:
            return "succeeded" if code == 0 else "failed"
        return (
            "succeeded"
            if end.get("wf_state") == "WORKFLOW_TERMINATED"
            else "running"
        )

    if last_state is not None:
        if last_state.get("state") == "WORKFLOW_TERMINATED":
            code = _as_int(last_state.get("status"))
            return "succeeded" if (code is None or code == 0) else "failed"
        return "running"

    return "running" if saw_start else "planning"


def jobs(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reconstruct the current per-job roster from jobs_init + job_state events."""
    roster: dict[Any, dict[str, Any]] = {}
    order: list[Any] = []

    def _ensure(jid: Any, exec_job_id: str | None) -> dict[str, Any]:
        entry = roster.get(jid)
        if entry is None:
            entry = {
                "job_id": exec_job_id or str(jid),
                "transformation": None,
                "type_desc": None,
                "state": None,
                "exitcode": None,
                # The program's own exit code when a task failed (negative:
                # killed by that signal). `exitcode` is the job's, which
                # after the post-script is that script's verdict, usually 1.
                "app_exitcode": None,
                "status": "pending",
                "stdout_file": None,
                "stderr_file": None,
                "maxrss": None,
                "site": None,
                "duration": None,
                "stderr": None,
                "host": None,
            }
            roster[jid] = entry
            order.append(jid)
        return entry

    for ev in events:
        if ev.get("event_type") != "jobs_init":
            continue
        for j in ev.get("jobs", []):
            jid = j.get("job_id", j.get("exec_job_id"))
            entry = _ensure(jid, j.get("exec_job_id"))
            entry["transformation"] = j.get("transformation")
            entry["type_desc"] = j.get("type_desc")

    for ev in events:
        if ev.get("event_type") != "job_state":
            continue
        jid = ev.get("job_id", ev.get("exec_job_id"))
        entry = _ensure(jid, ev.get("exec_job_id"))
        if ev.get("state"):
            entry["state"] = ev["state"]
        if ev.get("exitcode") is not None:
            entry["exitcode"] = ev["exitcode"]
        if ev.get("app_exitcode") is not None:
            entry["app_exitcode"] = ev["app_exitcode"]
        if ev.get("stdout_file"):
            entry["stdout_file"] = ev["stdout_file"]
        if ev.get("stderr_file"):
            entry["stderr_file"] = ev["stderr_file"]
        if ev.get("maxrss") is not None:
            entry["maxrss"] = ev["maxrss"]
        if ev.get("transformation"):
            entry["transformation"] = ev["transformation"]
        if ev.get("site"):
            entry["site"] = ev["site"]
        if ev.get("duration") is not None:
            entry["duration"] = ev["duration"]
        if ev.get("stderr"):
            entry["stderr"] = ev["stderr"]
        entry["status"] = _job_status(entry["state"], entry["exitcode"])

    job_list = [roster[k] for k in order]
    if _ended(workflow_status(events)):
        _settle(job_list)
    return job_list


def workflow_detail(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Workflow-level summary (status + job counts) from the event stream."""
    status = workflow_status(events)

    total = done = failed = 0
    for ev in events:
        et = ev.get("event_type")
        if et == "jobs_init":
            total = ev.get("total_jobs", total) or total
        elif et == "workflow_end":
            total = ev.get("total_jobs", total) or total
            done = ev.get("done", done) or done
            failed = ev.get("failed", failed) or failed

    job_list = jobs(events)
    if not total:
        total = len(job_list)
    if not done and not failed:
        done = sum(1 for j in job_list if j["status"] == "succeeded")
        failed = sum(1 for j in job_list if j["status"] == "failed")
    # Running means executing on a worker. Everything else unfinished (in the
    # HTCondor queue, held, or not yet released by DAGMan) is queued: counting
    # it as running showed a 200-step run as "200 running" with one slot busy.
    # The per-job status draws the same line, so the rows add up to this.
    unfinished = max(0, total - done - failed)
    running = min(
        unfinished, sum(1 for j in job_list if j["status"] == "running")
    )
    # Once the run has ended nothing is running or queued (jobs() has already
    # relabelled the rows); what is left over is counted as unfinished, so
    # the four counts and this one still add up to the total.
    ended = _ended(status)

    return {
        "status": status,
        "total_jobs": total,
        "completed_jobs": done,
        "failed_jobs": failed,
        "running_jobs": 0 if ended else running,
        "queued_jobs": 0 if ended else unfinished - running,
        "unfinished_jobs": unfinished if ended else 0,
        "exec_site": None,
    }
