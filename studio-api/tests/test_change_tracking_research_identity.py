"""identity.py (plan §2.2): who the participant is."""

from __future__ import annotations

import hashlib
import hmac
import os
import stat

import pytest

pytest.importorskip("services.research.events")

from services.research import config, events, identity  # noqa: E402

from tests.research_support import (  # noqa: E402
    RAW_USER,
    STUDY_SALT,
    reset_research,
    research_home,  # noqa: F401  (fixture)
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
