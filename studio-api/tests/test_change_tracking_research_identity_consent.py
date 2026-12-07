"""identity.py and consent.py (plan §2.2, §2.3): who the participant is,
and whether anything may be written at all."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import time

import pytest

pytest.importorskip("services.research.events")

from services.research import config, consent, events, identity  # noqa: E402

from tests.research_support import (  # noqa: E402
    RAW_USER,
    STUDY_SALT,
    reset_research,
    rows,
    of_type,
    research_home,  # noqa: F401  (fixture)
    wait_for,
)


def _expected_pid(salt: bytes, raw: str) -> str:
    return "p_" + hmac.new(salt, raw.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


# --------------------------------------------------------------------------- identity


def test_participant_id_is_hmac_of_raw_id(research_home):
    assert identity.raw_participant() == RAW_USER
    pid = identity.participant_id()
    assert pid == _expected_pid(STUDY_SALT.encode(), RAW_USER)
    assert RAW_USER not in pid
    assert identity.participant_id() == pid  # deterministic


def test_study_participant_id_wins_over_jupyterhub_user(research_home, monkeypatch):
    monkeypatch.setenv("STUDY_PARTICIPANT_ID", "S-0042")
    reset_research()
    assert identity.raw_participant() == "S-0042"
    assert identity.participant_id() == _expected_pid(STUDY_SALT.encode(), "S-0042")


def test_same_person_same_salt_same_id_across_homes(research_home, tmp_path, monkeypatch):
    """STUDY_SALT is study-level: two containers (two HOMEs) agree."""
    a = identity.participant_id()
    other = tmp_path / "other-home"
    other.mkdir()
    monkeypatch.setenv("HOME", str(other))
    reset_research()
    assert identity.participant_id() == a


def test_no_raw_id_is_unknown(research_home, monkeypatch):
    monkeypatch.delenv("JUPYTERHUB_USER", raising=False)
    monkeypatch.delenv("STUDY_PARTICIPANT_ID", raising=False)
    reset_research()
    assert identity.raw_participant() is None
    assert identity.participant_id() == "UNKNOWN"


def test_salt_file_when_no_study_salt(research_home, monkeypatch):
    monkeypatch.delenv("STUDY_SALT", raising=False)
    reset_research()
    s1 = identity.salt()
    salt_path = os.path.join(config.research_root(), "salt")
    assert os.path.isfile(salt_path)
    assert _mode(salt_path) == 0o600
    assert _mode(config.research_root()) == 0o700
    assert len(s1) >= 16
    reset_research()
    assert identity.salt() == s1  # read back, not regenerated
    pid = identity.participant_id()
    assert pid.startswith("p_") and len(pid) == 18
    assert pid != _expected_pid(STUDY_SALT.encode(), RAW_USER)


def test_internal_secret_never_feeds_the_id(research_home, monkeypatch):
    a = identity.participant_id()
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "rotates-every-launch-1")
    reset_research()
    b = identity.participant_id()
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "rotates-every-launch-2")
    reset_research()
    assert a == b == identity.participant_id()

    # Same without STUDY_SALT: the salt file, not the secret, decides.
    monkeypatch.delenv("STUDY_SALT")
    reset_research()
    c = identity.participant_id()
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "rotates-every-launch-3")
    reset_research()
    assert identity.participant_id() == c


def test_session_id_is_fixed_per_process(research_home):
    s = identity.session_id()
    assert len(s) == 32 and int(s, 16) >= 0
    assert identity.session_id() == s
    assert events.session_id() == s


def test_raw_identifiers(research_home, monkeypatch):
    monkeypatch.setenv("STUDY_PARTICIPANT_ID", "S-0042-alice")
    reset_research()
    ids = identity.raw_identifiers()
    assert RAW_USER in ids and "S-0042-alice" in ids
    lowered = {i.casefold() for i in ids}
    assert not lowered & {s.casefold() for s in identity.STOPLIST}
    assert all(len(i) >= 3 for i in ids)

    monkeypatch.setenv("JUPYTERHUB_USER", "jovyan")
    monkeypatch.setenv("STUDY_PARTICIPANT_ID", "ab")
    reset_research()
    ids = identity.raw_identifiers()
    assert "jovyan" not in ids and "ab" not in ids


def test_pseudonym():
    key = b"export-key"
    got = identity.pseudonym("proj_", "project", "lab1", key, n=12)
    want = "proj_" + hmac.new(key, b"project:lab1", hashlib.sha256).hexdigest()[:12]
    assert got == want
    assert identity.pseudonym("req_", "request", "r1", key) != \
        identity.pseudonym("req_", "request", "r1", b"other-key")
    assert len(identity.pseudonym("s_", "subject", "p_x", key)) == len("s_") + 16


# --------------------------------------------------------------------------- consent


def test_grant_and_withdraw_write_the_record(research_home):
    assert consent.read() is None
    assert consent.granted() is False

    rec = consent.grant()
    assert rec.status == "granted"
    assert rec.protocol_version == "<PLACEHOLDER: IRB protocol id>"
    assert rec.participant_id == identity.participant_id()
    assert consent.granted() is True

    path = consent.path()
    assert path == os.path.join(config.research_root(), "consent.json")
    assert _mode(path) == 0o600
    raw = open(path, encoding="utf-8").read()
    data = json.loads(raw)
    assert data["status"] == "granted"
    assert data["participant_id"] == identity.participant_id()
    assert data["recorded_at"]
    assert RAW_USER not in raw  # only the pseudonymous id is stored

    rec2 = consent.withdraw()
    assert rec2.status == "withdrawn"
    assert consent.granted() is False
    data = json.loads(open(path, encoding="utf-8").read())
    assert data["status"] == "withdrawn"
    assert _mode(path) == 0o600
    # Atomic replace: no temp files left beside it.
    leftovers = [n for n in os.listdir(config.research_root())
                 if n.startswith("consent") and n != "consent.json"]
    assert leftovers == []


def test_grant_with_protocol_version(research_home):
    rec = consent.grant(protocol_version="IRB-2026-117")
    assert rec.protocol_version == "IRB-2026-117"
    assert consent.read().protocol_version == "IRB-2026-117"


def test_active_transitions(research_home):
    assert events.active() is False  # writer not started
    events.start()
    try:
        assert events.active() is False  # no consent yet
        consent.grant()
        wait_for(events.active, timeout=5, msg="active after grant")
        # Written before the withdrawal: a withdrawal drops what is still
        # queued, including this grant's own ConsentGranted event.
        assert events.wait_written(5)
        consent.withdraw()
        assert events.active() is False  # immediately, not eventually
        consent.grant()
        wait_for(events.active, timeout=5, msg="active after re-grant")
        granted = of_type(rows(), "X-Research.ConsentGranted")
        assert len(granted) >= 2
        assert granted[0]["initiator"] == "UserDirectAction"
    finally:
        events.stop()
    assert events.active() is False


def test_research_off_means_inactive_even_with_consent(research_home, monkeypatch):
    consent.grant()
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    reset_research()
    events.start()
    try:
        assert events.active() is False
        assert events.emit("X-Test.Marker", source="system") is None
    finally:
        events.stop()


def _write_withdrawal_like_another_process(path: str) -> None:
    data = json.loads(open(path, encoding="utf-8").read())
    data["status"] = "withdrawn"
    data["recorded_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    tmp = path + ".other-process"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def test_withdrawal_from_another_process_stops_writes(research_home):
    events.start()
    try:
        consent.grant()
        wait_for(events.active, timeout=5)
        assert events.emit("X-Test.Before", source="system", payload={"i": 0})
        events.wait_written(5)

        # The CLI (another process) rewrites consent.json; this process only
        # sees the file. Re-stat happens at most every 0.5 s.
        _write_withdrawal_like_another_process(consent.path())
        t0 = time.monotonic()
        wait_for(lambda: not consent.granted(), timeout=3, msg="withdrawal noticed")
        assert time.monotonic() - t0 < 1.5
        assert not events.active()

        for i in range(20):
            events.emit("X-Test.After", source="system", payload={"i": i})
        events.wait_written(5)
        stored = rows()
        assert of_type(stored, "X-Test.Before")
        assert of_type(stored, "X-Test.After") == []
    finally:
        events.stop()


def test_events_queued_before_withdrawal_are_dropped(research_home):
    """The writer re-checks consent before each batch: whatever was queued
    but not yet written when consent went away is dropped and counted."""
    events.start()
    try:
        consent.grant()
        wait_for(events.active, timeout=5)
        events.wait_written(5)
        base = events.stats()
        n = 3000
        accepted = sum(1 for i in range(n)
                       if events.emit("X-Test.Burst", source="system", payload={"i": i}))
        consent.withdraw()
        events.wait_written(10)
        written = len(of_type(rows(), "X-Test.Burst"))
        st = events.stats()
        dropped_consent = st["dropped_consent"] - base.get("dropped_consent", 0)
        # Every accepted event is accounted for: written before the withdrawal
        # or dropped because of it — never written after it.
        assert written + dropped_consent >= accepted - (st["dropped_full"] - base.get("dropped_full", 0))
        assert written <= accepted

        # After the withdrawal nothing more is accepted.
        assert events.emit("X-Test.Late", source="system") is None
        events.wait_written(5)
        assert of_type(rows(), "X-Test.Late") == []
    finally:
        events.stop()
