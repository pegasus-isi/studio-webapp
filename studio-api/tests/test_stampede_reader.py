"""Tests for the stampede-DB fallback reader."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3

from services import event_reader
from services.stampede_reader import read_stampede_events


def _make_stampede_db(run_dir: str) -> None:
    """Create a minimal stampede DB mirroring a failed csv-summary run:
    8 abstract jobs, 3 succeeded, 1 compute failed (exit 1, which the DB
    stores as the raw wait status 256), 4 never ran.
    """
    os.makedirs(run_dir, exist_ok=True)
    # braindump points submit_dir at run_dir so the reader finds the DB.
    with open(os.path.join(run_dir, "braindump.yml"), "w") as f:
        f.write(f"submit_dir: {run_dir}\n")

    db = os.path.join(run_dir, "csv_summary-0.stampede.db")
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE workflow (wf_id INTEGER, wf_uuid TEXT, dax_label TEXT,
            submit_dir TEXT, user TEXT, planner_version TEXT, timestamp REAL,
            parent_wf_id INTEGER);
        CREATE TABLE workflowstate (wf_id INTEGER, state TEXT, status INTEGER,
            timestamp REAL);
        CREATE TABLE job (job_id INTEGER, wf_id INTEGER, exec_job_id TEXT,
            type_desc TEXT);
        CREATE TABLE job_instance (job_id INTEGER, job_instance_id INTEGER,
            site TEXT, exitcode INTEGER, stdout_file TEXT, stderr_file TEXT,
            stderr_text TEXT, local_duration REAL, cluster_duration REAL,
            job_submit_seq INTEGER);
        CREATE TABLE jobstate (job_instance_id INTEGER, state TEXT,
            jobstate_submit_seq INTEGER);
        CREATE TABLE task (job_id INTEGER, transformation TEXT);
        CREATE TABLE invocation (job_instance_id INTEGER, exitcode INTEGER,
            maxrss INTEGER, transformation TEXT, remote_duration REAL);
        """
    )
    con.execute(
        "INSERT INTO workflow VALUES (1,'uuid','csv_summary',?, 'kthare10','6.0',1.0,NULL)",
        (run_dir,),
    )
    con.executemany(
        "INSERT INTO workflowstate VALUES (1,?,?,?)",
        [("WORKFLOW_STARTED", None, 1.0), ("WORKFLOW_TERMINATED", 1, 9.0)],
    )
    # 8 jobs: 3 ran ok, 1 compute failed, 4 never produced an instance.
    jobs = [
        (1, "summarize_csv_x", "compute"),
        (2, "stage_in_x", "stage-in-tx"),
        (3, "create_dir_x", "create-dir"),
        (4, "stage_in_y", "stage-in-tx"),
        (5, "cleanup_a", "cleanup"),
        (6, "stage_out_x", "stage-out-tx"),
        (7, "cleanup_b", "cleanup"),
        (8, "cleanup_c", "cleanup"),
    ]
    con.executemany("INSERT INTO job VALUES (?,1,?,?)", jobs)
    con.execute("INSERT INTO task VALUES (1,'summarize_csv')")
    # instances: job1 failed (256), jobs 2/3/4 succeeded (0).
    # cols: job_id, jiid, site, exitcode, stdout, stderr_file, stderr_text,
    #       local_duration, cluster_duration, job_submit_seq
    instances = [
        (1, 101, "condorpool", 256, "out1", "err1", "Traceback: boom\n", 12.3, None, 4),
        (2, 102, "local", 0, "out2", "err2", None, 1.5, None, 1),
        (3, 103, "local", 0, "out3", "err3", None, 0.4, None, 2),
        (4, 104, "local", 0, "out4", "err4", None, 2.0, None, 3),
    ]
    con.executemany(
        "INSERT INTO job_instance VALUES (?,?,?,?,?,?,?,?,?,?)", instances
    )
    con.executemany(
        "INSERT INTO jobstate VALUES (?,?,?)",
        [
            (101, "POST_SCRIPT_FAILED", 4),
            (102, "POST_SCRIPT_SUCCESS", 1),
            (103, "POST_SCRIPT_SUCCESS", 2),
            (104, "POST_SCRIPT_SUCCESS", 3),
        ],
    )
    con.executemany(
        "INSERT INTO invocation VALUES (?,?,?,?,?)",
        [
            (101, 256, 2048, "summarize_csv", 11.0),
            (102, 0, 512, "pegasus::transfer", 1.2),
        ],
    )
    con.commit()
    con.close()


def test_stampede_fallback_reconstructs_jobs_and_status(tmp_path):
    run_dir = str(tmp_path / "run0002")
    _make_stampede_db(run_dir)

    events = read_stampede_events(run_dir)
    assert events, "expected synthesized events from stampede DB"

    # Overall workflow status reflects the TERMINATED status=1 -> failed.
    assert event_reader.workflow_status(events) == "failed"

    jobs = event_reader.jobs(events)
    assert len(jobs) == 8  # all abstract jobs listed
    by_name = {j["job_id"]: j for j in jobs}

    # The compute job failed (exit 1, stored as 256), with site, duration,
    # and stderr.
    compute = by_name["summarize_csv_x"]
    assert compute["status"] == "failed"
    assert compute["exitcode"] == 1
    assert compute["app_exitcode"] == 1
    assert compute["transformation"] == "summarize_csv"
    assert compute["maxrss"] == 2048
    assert compute["site"] == "condorpool"
    assert compute["duration"] == 12.3
    assert compute["stderr"] and "boom" in compute["stderr"]

    # Jobs that produced a 0-exit instance succeeded, with site/duration and
    # no stderr attached (only failed jobs carry it).
    succeeded = by_name["stage_in_x"]
    assert succeeded["status"] == "succeeded"
    assert succeeded["site"] == "local"
    assert succeeded["duration"] == 1.5
    assert succeeded["stderr"] is None
    # Jobs that never ran are unfinished, not pending: the run has ended, so
    # nothing is waiting any more (DAG still renders them gray).
    assert by_name["cleanup_a"]["status"] == "unfinished"

    detail = event_reader.workflow_detail(events)
    assert detail["status"] == "failed"
    assert detail["total_jobs"] == 8
    assert detail["completed_jobs"] == 3
    assert detail["failed_jobs"] == 1


def test_read_events_uses_stampede_when_no_jsonl(tmp_path):
    """read_events() transparently falls back to the stampede DB."""
    run_dir = str(tmp_path / "run0003")
    _make_stampede_db(run_dir)
    events = event_reader.read_events(run_dir)
    assert event_reader.workflow_status(events) == "failed"
    assert len(event_reader.jobs(events)) == 8


def test_stampede_job_details_map(tmp_path):
    from services.stampede_reader import read_stampede_job_details

    run_dir = str(tmp_path / "run0009")
    _make_stampede_db(run_dir)
    details = read_stampede_job_details(run_dir)

    compute = details["summarize_csv_x"]
    assert compute["site"] == "condorpool"
    assert compute["duration"] == 12.3
    assert compute["stderr"] and "boom" in compute["stderr"]
    assert compute["transformation"] == "summarize_csv"

    # A job that never ran has no instance data.
    assert details["cleanup_a"]["site"] is None
    assert details["cleanup_a"]["duration"] is None


def test_get_workflow_jobs_enriches_jsonl_from_stampede(tmp_path):
    """When a JSONL exists but its job_state lacks site/duration/stderr, those
    fields are filled from the stampede DB."""
    from services.workflow_monitor import get_workflow_jobs

    run_dir = str(tmp_path / "run0010")
    _make_stampede_db(run_dir)  # also writes braindump.yml (submit_dir=run_dir)

    # A JSONL that wins over the stampede fallback but omits site/duration/stderr.
    events = [
        {"event_type": "workflow_start", "submit_dir": run_dir},
        {"event_type": "jobs_init", "total_jobs": 1,
         "jobs": [{"job_id": 1, "exec_job_id": "summarize_csv_x",
                   "type_desc": "compute"}]},
        {"event_type": "job_state", "job_id": 1,
         "exec_job_id": "summarize_csv_x", "type_desc": "compute",
         "state": "POST_SCRIPT_FAILED", "exitcode": 256},
        {"event_type": "workflow_end", "wf_state": "WORKFLOW_TERMINATED",
         "wf_status": 1, "total_jobs": 1},
    ]
    with open(os.path.join(run_dir, "workflow-events.jsonl"), "w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")

    jobs = asyncio.run(get_workflow_jobs(run_dir))
    compute = next(j for j in jobs if j["job_id"] == "summarize_csv_x")
    assert compute["status"] == "failed"        # from JSONL exitcode
    assert compute["site"] == "condorpool"       # enriched from stampede
    assert compute["duration"] == 12.3           # enriched from stampede
    assert compute["stderr"] and "boom" in compute["stderr"]  # enriched
    assert compute["transformation"] == "summarize_csv"        # enriched


def _add_hosts(run_dir: str, hosts: dict[int, str]) -> None:
    """Give the minimal DB the real schema's host link: job_instance.host_id
    plus a host table, as monitord writes them from kickstart records."""
    con = sqlite3.connect(os.path.join(run_dir, "csv_summary-0.stampede.db"))
    con.executescript(
        """
        ALTER TABLE job_instance ADD COLUMN host_id INTEGER;
        CREATE TABLE host (host_id INTEGER, wf_id INTEGER, site TEXT,
            hostname TEXT, ip TEXT, uname TEXT, total_memory INTEGER);
        """
    )
    for n, (inst, hostname) in enumerate(hosts.items(), start=1):
        con.execute("INSERT INTO host VALUES (?,1,'compute',?,'',NULL,NULL)", (n, hostname))
        con.execute("UPDATE job_instance SET host_id=? WHERE job_instance_id=?", (n, inst))
    con.commit()
    con.close()


def test_job_details_include_the_host_a_job_ran_on(tmp_path):
    from services.stampede_reader import read_stampede_job_details

    run_dir = str(tmp_path / "run0011")
    _make_stampede_db(run_dir)
    _add_hosts(run_dir, {101: "exp-1-19.expanse.sdsc.edu"})
    details = read_stampede_job_details(run_dir)

    assert details["summarize_csv_x"]["host"] == "exp-1-19.expanse.sdsc.edu"
    # Never ran, so no instance and no host.
    assert details["cleanup_a"]["host"] is None


def test_unknown_host_falls_back_to_the_pegasuslite_line(tmp_path):
    """monitord stores "unknown" when kickstart found no reverse DNS for the
    node, while PegasusLite's stderr line still names it (#709)."""
    from services.stampede_reader import read_stampede_job_details

    run_dir = str(tmp_path / "run0014")
    _make_stampede_db(run_dir)
    _add_hosts(run_dir, {101: "unknown"})
    con = sqlite3.connect(os.path.join(run_dir, "csv_summary-0.stampede.db"))
    # As monitord writes it: the job's stderr, URL-encoded.
    con.execute(
        "UPDATE job_instance SET stderr_text=? WHERE job_instance_id=101",
        ("2026-12-08 16:44:24: Executing on host 8247-node1.novalocal IP=10.30.6.155"
         "%0A%0A########################[Pegasus Lite] Setting up workdir",),
    )
    con.commit()
    con.close()
    assert read_stampede_job_details(run_dir)["summarize_csv_x"]["host"] == "8247-node1.novalocal"


def test_unknown_host_without_a_pegasuslite_line_stays_unknown(tmp_path):
    from services.stampede_reader import read_stampede_job_details

    run_dir = str(tmp_path / "run0015")
    _make_stampede_db(run_dir)
    _add_hosts(run_dir, {101: "unknown"})
    assert read_stampede_job_details(run_dir)["summarize_csv_x"]["host"] == "unknown"


def test_missing_host_table_leaves_the_other_details_intact(tmp_path):
    """Older and hand-built databases have no host table; the lookup must
    degrade to no host, not to no details."""
    from services.stampede_reader import read_stampede_job_details

    run_dir = str(tmp_path / "run0012")
    _make_stampede_db(run_dir)
    compute = read_stampede_job_details(run_dir)["summarize_csv_x"]
    assert compute["host"] is None
    assert compute["site"] == "condorpool"
    assert compute["duration"] == 12.3


def test_get_workflow_jobs_carries_the_host(tmp_path):
    from services.workflow_monitor import get_workflow_jobs

    run_dir = str(tmp_path / "run0013")
    _make_stampede_db(run_dir)
    _add_hosts(run_dir, {101: "exp-1-17.expanse.sdsc.edu"})
    jobs = asyncio.run(get_workflow_jobs(run_dir))
    compute = next(j for j in jobs if j["job_id"] == "summarize_csv_x")
    assert compute["host"] == "exp-1-17.expanse.sdsc.edu"
