"""Tests for runtime failure diagnosis (services/run_diagnosis.py, #241 P5).

The invariant that matters most is structural rather than per-rule: a cause is
never returned without an action. Naming a problem and stopping is the failure
mode of the raw-stderr panel this replaces — information the user cannot act
on, presented as though it were help.
"""

from __future__ import annotations

import asyncio

import pytest

from services import run_diagnosis as rd


# ── the structural invariant ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "stderr",
    [
        "",
        "something nobody wrote a rule for",
        "Segmentation fault",
        "\x00\xff binary garbage",
    ],
)
def test_every_job_failure_gets_a_cause_and_an_action(stderr):
    cause, action = rd.classify_job_failure(stderr, 1)
    assert cause and action, "a cause without an action is not help"


@pytest.mark.parametrize("reason", ["", "unintelligible hold text", "12345"])
def test_every_hold_gets_a_cause_and_an_action(reason):
    cause, action = rd.classify_hold(reason)
    assert cause and action


# ── job failures ──────────────────────────────────────────────────────────


def test_exit_137_is_explained_as_out_of_memory():
    # The least self-evident code a user will ever be shown: 128 + SIGKILL,
    # nearly always the OOM killer, and meaningless without translation.
    cause, action = rd.classify_job_failure("", 137)
    assert "out of memory" in cause.lower()
    assert "memory" in action.lower()


def test_missing_input_file_is_named():
    cause, action = rd.classify_job_failure(
        "IOError: No such file or directory: '/data/subjects.tsv'", 1
    )
    assert "/data/subjects.tsv" in cause
    assert "workspace" in action.lower()


def test_missing_python_package_says_where_to_install_it():
    cause, action = rd.classify_job_failure(
        "ModuleNotFoundError: No module named 'mne'", 1
    )
    assert "mne" in cause
    # The trap this rule exists to close: installing it in a terminal does
    # nothing, because the steps run somewhere else entirely.
    assert "software environment" in action.lower()
    assert "terminal" in action.lower()


def test_disk_full_is_distinguished_from_memory():
    cause, _ = rd.classify_job_failure("No space left on device", 1)
    assert "disk" in cause.lower()
    assert "memory" not in cause.lower()


def test_container_failure_points_at_the_environment():
    cause, action = rd.classify_job_failure(
        "FATAL: while running apptainer: container not found", 255
    )
    assert "software environment" in cause.lower()
    assert "rebuild" in action.lower()


def test_exitcode_alone_is_enough_when_stderr_is_empty():
    # A job killed by the OOM killer often writes nothing at all.
    cause, _ = rd.classify_job_failure("", 137)
    assert cause != rd._JOB_FALLBACK[0]


# ── holds ─────────────────────────────────────────────────────────────────


def test_memory_hold_says_which_number_to_raise():
    cause, action = rd.classify_hold(
        "Error from slot1@node7: Job has gone over memory usage limit"
    )
    assert "memory" in cause.lower()
    assert "increase" in action.lower()


def test_transient_slot_failure_suggests_retrying_first():
    cause, action = rd.classify_hold("Failed to execute /bin/sh: no such file")
    assert "run again" in action.lower()


def test_credential_hold_names_a_human_rather_than_a_retry():
    # Nothing self-service exists here; saying so is still an action, and
    # honest — unlike telling them to retry something that cannot work.
    _, action = rd.classify_hold("Failed to authenticate proxy credential")
    assert "report" in action.lower() or "runs studio" in action.lower()
    # Must not send them round the loop again: retrying an expired credential
    # fails identically every time.
    assert "run again" not in action.lower()
    assert "try again" not in action.lower()


# ── card assembly ─────────────────────────────────────────────────────────


def test_only_failed_jobs_produce_cards():
    jobs = [
        {"job_id": "a", "status": "succeeded", "exitcode": 0},
        {"job_id": "b", "status": "failed", "exitcode": 1, "stderr": "boom"},
        {"job_id": "c", "status": "running", "exitcode": None},
    ]
    cards = rd.diagnose_jobs(jobs)
    assert len(cards) == 1
    assert cards[0]["step"] == "b"


def test_cards_prefer_the_transformation_over_the_pegasus_job_id():
    # `epoch_epoch_1002` names nothing the user wrote; the transformation is
    # the step as their workflow defines it.
    cards = rd.diagnose_jobs([
        {
            "job_id": "epoch_epoch_1002",
            "transformation": "epoch",
            "status": "failed",
            "exitcode": 1,
            "stderr": "boom",
        }
    ])
    assert cards[0]["step"] == "epoch"


def test_nonzero_exitcode_counts_as_failed_even_without_the_status():
    cards = rd.diagnose_jobs([{"job_id": "a", "exitcode": 2, "stderr": "x"}])
    assert len(cards) == 1


def test_stderr_is_preserved_as_technical_detail_not_discarded():
    cards = rd.diagnose_jobs([
        {"job_id": "a", "status": "failed", "exitcode": 1, "stderr": "raw trace"}
    ])
    assert cards[0]["technical"] == "raw trace"


def test_identical_hold_reasons_are_deduplicated():
    # One bad requirement holds every job in a step; forty identical cards is
    # noise, not forty problems.
    cards = rd.diagnose_holds(["over memory limit"] * 40)
    assert len(cards) == 1


def test_blank_hold_reasons_are_dropped():
    assert rd.diagnose_holds(["", "   ", None]) == []


def test_no_failures_yields_no_cards():
    assert rd.diagnose_jobs([]) == []
    assert rd.diagnose_jobs([{"job_id": "a", "status": "succeeded", "exitcode": 0}]) == []


# ── holds belong to a run (#691) ──────────────────────────────────────────

_DEMAND = {
    "held": [
        {"wf_uuid": "run-a", "root_wf_uuid": "run-a", "reason": "held on purpose"},
        {"wf_uuid": "sub-of-a", "root_wf_uuid": "run-a", "reason": "memory"},
        {"wf_uuid": "run-b", "root_wf_uuid": "run-b", "reason": "b's problem"},
        {"wf_uuid": None, "root_wf_uuid": None, "reason": "not pegasus"},
    ],
    # The queue-wide list the cards used to come from: every run saw all of it.
    "held_reasons": ["held on purpose", "memory", "b's problem", "not pegasus"],
}


def test_a_run_gets_only_its_own_holds_and_its_sub_workflows():
    assert rd.held_reasons_for_run(_DEMAND, "run-a") == ["held on purpose", "memory"]
    assert rd.held_reasons_for_run(_DEMAND, "run-b") == ["b's problem"]


def test_a_sub_workflow_run_gets_its_own_holds_not_its_siblings():
    assert rd.held_reasons_for_run(_DEMAND, "sub-of-a") == ["memory"]


def test_a_run_with_no_held_jobs_gets_no_holds_while_others_are_held():
    assert rd.held_reasons_for_run(_DEMAND, "run-c") == []


@pytest.mark.parametrize("status", ["succeeded", "failed"])
def test_an_ended_run_gets_no_holds(status):
    # Nothing still in the queue can be holding a run that is over.
    assert rd.held_reasons_for_run(_DEMAND, "run-a", status) == []


def test_no_wf_uuid_means_no_holds_rather_than_everyones():
    assert rd.held_reasons_for_run(_DEMAND, None) == []
    assert rd.held_reasons_for_run(_DEMAND, "") == []


def _braindump(tmp_path, wf_uuid):
    (tmp_path / "braindump.yml").write_text(
        f'wf_uuid: "{wf_uuid}"\nroot_wf_uuid: "{wf_uuid}"\n'
    )
    return str(tmp_path)


def _snapshot(monkeypatch, demand=None, error=None):
    from services import condor_pool

    async def get_status(force=False):
        if error:
            raise error
        return {"demand": demand or _DEMAND}

    monkeypatch.setattr(condor_pool, "get_status", get_status)


def test_run_hold_cards_reads_the_runs_wf_uuid_from_its_braindump(tmp_path, monkeypatch):
    _snapshot(monkeypatch)
    cards = asyncio.run(rd.run_hold_cards(_braindump(tmp_path, "run-b"), "running"))
    assert [c["technical"] for c in cards] == ["b's problem"]
    assert all(c["kind"] == "held" for c in cards)


def test_run_hold_cards_is_empty_without_a_braindump(tmp_path, monkeypatch):
    _snapshot(monkeypatch)
    assert asyncio.run(rd.run_hold_cards(str(tmp_path), "running")) == []


def test_run_hold_cards_survives_an_unreachable_queue(tmp_path, monkeypatch):
    _snapshot(monkeypatch, error=RuntimeError("condor_q: no schedd"))
    assert asyncio.run(rd.run_hold_cards(_braindump(tmp_path, "run-a"), "running")) == []


# ── endpoint ──────────────────────────────────────────────────────────────


def test_diagnosis_endpoint_404s_for_an_unknown_run(client):
    assert client.get("/api/workflows/nope/diagnosis").status_code == 404


def test_diagnosis_endpoint_shows_no_other_runs_hold(client, tmp_path, monkeypatch):
    # The reported case (#691): a failed run's page carried another run's
    # hold card, because the cards came from every held job in the queue.
    from routers import workflows as wf

    run_dir = _braindump(tmp_path, "run-a")

    async def resolve(run_id):
        return run_dir

    async def jobs(_):
        return [{"job_id": "fails", "status": "failed", "exitcode": 1, "stderr": ""}]

    async def detail(_):
        return {"status": "running"}

    monkeypatch.setattr(wf, "_resolve_run_dir", resolve)
    monkeypatch.setattr(wf, "get_workflow_jobs", jobs)
    monkeypatch.setattr(wf, "get_workflow_detail", detail)
    _snapshot(monkeypatch, demand={"held": [
        {"wf_uuid": "run-b", "root_wf_uuid": "run-b", "reason": "b's problem"},
    ], "held_reasons": ["b's problem"]})

    cards = client.get("/api/workflows/run-a/diagnosis").json()["cards"]
    assert [c["kind"] for c in cards] == ["job"]
