"""/api/research/* (plan §2.6, §2.7): status, consent, the own-participant
event listing, the loopback+token ingest endpoint and client-events."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

pytest.importorskip("services.research.events")
pytest.importorskip("loopback_auth")

from tests.research_support import (  # noqa: E402
    RAW_USER,
    SAME_ORIGIN,
    SK_ANT,
    events_list,
    of_type,
    payload,
    reset_research,
    rows,
    set_research_env,
    wait_for,
)
from tests.test_change_tracking_integration import tracking  # noqa: E402,F401  (fixture)


@pytest.fixture
def rapp(tracking, monkeypatch):
    """App factory with research mode on (tracking off unless asked: the
    research API does not need the tracker)."""
    set_research_env(monkeypatch, tracking.home)
    reset_research()
    yield tracking
    reset_research()


def _client(rapp, **env):
    return rapp.client(**{"STUDIO_CHANGE_TRACKING": "0", **env})


def _grant(c) -> None:
    r = c.post("/api/research/consent", json={"action": "grant"}, headers=SAME_ORIGIN)
    assert r.status_code == 200, r.text
    from services.research import events

    wait_for(events.active, timeout=5, msg="active after grant")


def _loopback(monkeypatch) -> None:
    import loopback_auth

    monkeypatch.setattr(loopback_auth, "is_loopback", lambda host: True)


def _ingest_body(home, **over) -> dict:
    now = int(time.time() * 1000)
    ev = {
        "type": "Run.Program", "kind": "notebook-cell", "ts_ms": now, "started_ms": now - 120,
        "msg_id": "a1b2c3d4-msg_1", "kernel_id": "k-1", "session": "sess-1",
        "cell_id": "cell-7", "execution_count": 4, "status": "error",
        "notebook_path": str(home / "workflows" / "lab1" / "analysis.ipynb"),
        "code": f"df = pd.read_csv('{home}/workflows/lab1/{RAW_USER}.csv')\nkey = '{SK_ANT}'",
        "ename": "FileNotFoundError", "evalue": f"No such file: '{home}/x/{RAW_USER}.csv'",
    }
    ev.update(over)
    return {"events": [ev]}


def _hdr(token: str, **extra: str) -> dict[str, str]:
    return {"X-Studio-Research": token, **extra}


# --------------------------------------------------------------------------- status / consent


def test_status_research_off(rapp, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    with _client(rapp) as c:
        r = c.get("/api/research/status")
        assert r.status_code == 200
        s = r.json()
        assert s["research_mode"] is False and s["active"] is False
        assert c.post("/api/research/consent", json={"action": "grant"},
                      headers=SAME_ORIGIN).status_code == 409
        assert c.get("/api/research/events").status_code == 404
    assert not (rapp.home / ".studio" / "research").exists()


def test_status_and_consent_flow(rapp):
    from services.research import identity

    with _client(rapp) as c:
        s = c.get("/api/research/status").json()
        assert s["research_mode"] is True
        assert s["active"] is False and s["consent"] is None
        assert s["participant_id"] == identity.participant_id()
        assert RAW_USER not in json.dumps(s)
        assert s["session_id"] == identity.session_id()
        assert s["study_id"] == "default"
        assert set(s["sources"]) >= {"files", "chat", "workflows", "notebook", "bot"}
        assert isinstance(s["queue"], dict)

        r = c.post("/api/research/consent", json={"action": "grant",
                                                  "protocol_version": "IRB-2026-117"},
                   headers=SAME_ORIGIN)
        assert r.status_code == 200, r.text
        s = c.get("/api/research/status").json()
        assert s["active"] is True
        assert s["consent"]["status"] == "granted"
        assert s["consent"]["protocol_version"] == "IRB-2026-117"

        assert c.post("/api/research/consent", json={"action": "withdraw"}).status_code == 200
        s = c.get("/api/research/status").json()
        assert s["active"] is False and s["consent"]["status"] == "withdrawn"

        for bad in ({"action": "maybe"}, {}, {"action": "grant", "protocol_version": "x" * 200}):
            assert c.post("/api/research/consent", json=bad,
                          headers=SAME_ORIGIN).status_code == 422, bad


def test_consent_grant_needs_a_studio_page_withdraw_does_not(rapp):
    """No Origin passes CrossOriginWriteMiddleware (curl, an AI run_command):
    such a caller must not be able to grant. Withdraw stays open to anyone."""
    from services.research import consent

    with _client(rapp) as c:
        for headers in ({}, {"Sec-Fetch-Site": "none"}, {"Sec-Fetch-Site": "same-site"},
                        {"Sec-Fetch-Site": "cross-site"}):
            r = c.post("/api/research/consent", json={"action": "grant"}, headers=headers)
            assert r.status_code == 403, (headers, r.status_code)
        assert consent.read() is None
        assert c.get("/api/research/status").json()["active"] is False

        r = c.post("/api/research/consent", json={"action": "grant"}, headers=SAME_ORIGIN)
        assert r.status_code == 200, r.text
        assert r.json()["consent"]["status"] == "granted"

        # Withdraw: no header needed.
        r = c.post("/api/research/consent", json={"action": "withdraw"})
        assert r.status_code == 200, r.text
        assert r.json()["consent"]["status"] == "withdrawn"


def test_consent_is_a_browser_write(rapp):
    """CrossOriginWriteMiddleware applies: a foreign Origin cannot grant."""
    with _client(rapp) as c:
        r = c.post("/api/research/consent", json={"action": "grant"},
                   headers={"Origin": "https://evil.example.org", **SAME_ORIGIN})
        assert r.status_code == 403
        assert c.get("/api/research/status").json()["active"] is False


def test_events_listing_is_own_participant_only(rapp):
    from services.research import config, events

    with _client(rapp) as c:
        _grant(c)
        events.emit("X-Test.Mine", source="system", project_id="lab1")
        events.wait_written(5)
        con = sqlite3.connect(config.events_db_path())
        con.execute(
            "INSERT INTO events (event_id, schema_version, study_id, participant_id, session_id, "
            "event_type, ts_ms, emitted_ms, source, project_id, payload) VALUES "
            "('f'||hex(randomblob(15)), 1, 'default', 'p_00000000000other', 's', 'X-Test.Mine', "
            "1, 1, 'system', 'lab1', '{}')")
        con.commit()
        con.close()

        r = c.get("/api/research/events")
        assert r.status_code == 200, r.text
        evs = events_list(r.json())
        assert evs
        me = c.get("/api/research/status").json()["participant_id"]
        assert all(e["participant_id"] == me for e in evs)
        assert len(of_type(evs, "X-Test.Mine")) == 1

        only = events_list(c.get("/api/research/events",
                                 params={"type": "X-Research.ConsentGranted"}).json())
        assert only and all(e["event_type"] == "X-Research.ConsentGranted" for e in only)
        assert len(events_list(c.get("/api/research/events", params={"limit": 1}).json())) == 1
        assert c.get("/api/research/events", params={"limit": 501}).status_code == 422
        assert c.get("/api/research/events",
                     params={"type": "'; DROP TABLE events; --"}).status_code in (400, 422)
        first = evs[0]["seq"]
        later = events_list(c.get("/api/research/events", params={"after_seq": first}).json())
        assert all(e["seq"] > first for e in later)


# --------------------------------------------------------------------------- ingest


def test_ingest_auth_matrix(rapp, monkeypatch):
    from services.research import config

    with _client(rapp) as c:
        _grant(c)
        body = _ingest_body(rapp.home)
        token = config.ingest_token()
        assert token

        # TestClient's peer is "testclient", not loopback.
        assert c.post("/api/research/ingest", json=body, headers=_hdr(token)).status_code == 403

        _loopback(monkeypatch)
        assert c.post("/api/research/ingest", json=body).status_code == 403
        assert c.post("/api/research/ingest", json=body, headers=_hdr("wrong")).status_code == 403
        for fwd in ("X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP"):
            r = c.post("/api/research/ingest", json=body, headers=_hdr(token, **{fwd: "10.0.0.9"}))
            assert r.status_code == 403, fwd
        # The claim token is not the ingest token.
        from services.change_tracking import config as ct_config

        assert c.post("/api/research/ingest", json=body,
                      headers=_hdr(ct_config.claim_token())).status_code == 403

        r = c.post("/api/research/ingest", json=body, headers=_hdr(token))
        assert r.status_code == 204, r.text
        assert of_type(rows(), "Run.Program")


def test_ingest_with_internal_secret(rapp, monkeypatch):
    import hashlib
    import hmac

    from services.research import config

    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "s3cret-internal")
    with _client(rapp) as c:
        # The proxy stamps X-Studio-Internal on every request once the secret
        # is set; the middleware refuses anything without it.
        c.headers["X-Studio-Internal"] = "s3cret-internal"
        _grant(c)
        _loopback(monkeypatch)
        token = config.ingest_token()
        assert token == hmac.new(b"s3cret-internal", b"studio-research-ingest",
                                 hashlib.sha256).hexdigest()
        body = _ingest_body(rapp.home)
        r = c.post("/api/research/ingest", json=body,
                   headers=_hdr(token, **{"X-Studio-Internal": "not-the-secret"}))
        assert r.status_code == 403
        r = c.post("/api/research/ingest", json=body, headers=_hdr(token))
        assert r.status_code == 204, r.text
        assert of_type(rows(), "Run.Program")


def test_ingest_validation(rapp, monkeypatch):
    from services.research import config

    with _client(rapp) as c:
        _grant(c)
        _loopback(monkeypatch)
        h = _hdr(config.ingest_token())
        home = rapp.home
        for bad in (
            _ingest_body(home, type="Run.Test"),
            _ingest_body(home, kind="terminal"),
            _ingest_body(home, status="weird"),
            _ingest_body(home, msg_id="has space"),
            _ingest_body(home, ts_ms=-1),
            _ingest_body(home, unexpected="x"),
            {"events": []},
            {"events": _ingest_body(home)["events"] * 51},
        ):
            assert c.post("/api/research/ingest", json=bad, headers=h).status_code == 422, bad
        huge = _ingest_body(home, code="x" * 60000)
        huge["events"] = huge["events"] * 10  # ~600 KB > 512 KiB
        assert c.post("/api/research/ingest", json=huge, headers=h).status_code == 413
        assert not of_type(rows(), "Run.Program")


def test_ingest_maps_and_redacts(rapp, monkeypatch):
    from services.research import config

    with _client(rapp) as c:
        _grant(c)
        _loopback(monkeypatch)
        h = _hdr(config.ingest_token())
        home = rapp.home
        body = _ingest_body(home)
        body["events"].append(_ingest_body(
            home, msg_id="m-2", status="ok", cell_id="cell-8", ename=None, evalue=None,
            notebook_path=str(home / "scratch" / "play.ipynb"), code="1 + 1")["events"][0])
        body["events"].append(_ingest_body(home, msg_id="m-3", status="aborted")["events"][0])
        assert c.post("/api/research/ingest", json=body, headers=h).status_code == 204

        evs = {e["execution_id"]: e for e in of_type(rows(), "Run.Program")}
        assert set(evs) == {"a1b2c3d4-msg_1", "m-2", "m-3"}

        err = evs["a1b2c3d4-msg_1"]
        assert err["execution_result"] == "Error"
        assert (err["project_id"], err["path"]) == ("lab1", "analysis.ipynb")
        assert err["actor"] == "user" and err["initiator"] == "UserDirectAction"
        assert err["source"] == "notebook"
        started = body["events"][0]["started_ms"]
        assert err["client_ts_ms"] == started
        p = payload(err)
        assert p["X-ExecutionKind"] == "notebook-cell"
        assert p["cell_id"] == "cell-7" and p["execution_count"] == 4
        assert p["ename"] == "FileNotFoundError"
        flat = json.dumps(err)
        for needle in (RAW_USER, SK_ANT, str(home)):
            assert needle not in flat, needle

        ok = evs["m-2"]
        assert ok["execution_result"] == "Success"
        assert ok["project_id"] is None
        assert payload(ok)["notebook"] == "~/scratch/play.ipynb"
        assert evs["m-3"]["execution_result"] == "X-Aborted"


def test_ingest_drops_silently_when_inactive(rapp, monkeypatch):
    from services.research import config

    with _client(rapp) as c:
        _loopback(monkeypatch)
        # Research on, no consent: accepted and dropped.
        r = c.post("/api/research/ingest", json=_ingest_body(rapp.home),
                   headers=_hdr(config.ingest_token()))
        assert r.status_code == 204
        _grant(c)
        c.post("/api/research/consent", json={"action": "withdraw"})
        r = c.post("/api/research/ingest", json=_ingest_body(rapp.home),
                   headers=_hdr(config.ingest_token()))
        assert r.status_code == 204
        assert not of_type(rows(), "Run.Program")


def test_ingest_research_off_stores_nothing(rapp, monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    with _client(rapp) as c:
        _loopback(monkeypatch)
        r = c.post("/api/research/ingest", json=_ingest_body(rapp.home),
                   headers=_hdr("anything"))
        assert r.status_code in (204, 403)
    assert not (rapp.home / ".studio" / "research" / "events.db").exists()


# --------------------------------------------------------------------------- client events


def _client_event(**over) -> dict:
    ev = {"type": "X-Editor.Change", "client_ts_ms": int(time.time() * 1000),
          "project_id": "lab1", "path": "main.py", "n_changes": 3, "chars_added": 12,
          "chars_removed": 1}
    ev.update(over)
    return ev


def _post_client(c, ev: dict):
    """Keys flat on the event or under "payload": the plan fixes the key
    whitelist, not the nesting, so accept either shape."""
    r = c.post("/api/research/client-events", json={"events": [ev]})
    if r.status_code == 422:
        flat = {k: v for k, v in ev.items() if k in ("type", "client_ts_ms", "project_id", "path")}
        flat["payload"] = {k: v for k, v in ev.items() if k not in flat}
        r = c.post("/api/research/client-events", json={"events": [flat]})
    return r


def test_client_events_off_by_default(rapp):
    with _client(rapp) as c:
        _grant(c)
        r = _post_client(c, _client_event())
        assert r.status_code in (204, 404)
        assert not of_type(rows(), "X-Editor.Change")


def test_client_events_whitelists(rapp):
    with _client(rapp, STUDIO_RESEARCH_EDITOR_EVENTS="1") as c:
        _grant(c)
        r = _post_client(c, _client_event(text="def secret(): pass", user=RAW_USER))
        if r.status_code in (200, 202, 204):
            ev = of_type(rows(), "X-Editor.Change")[0]
            p = payload(ev)
            assert "text" not in p and "user" not in p
            assert p.get("n_changes") == 3
            assert ev["client_ts_ms"] and ev["project_id"] == "lab1" and ev["path"] == "main.py"
            assert ev["initiator"] == "UserDirectAction"
        else:
            assert r.status_code == 422  # unknown keys rejected outright

        ok = _post_client(c, _client_event())
        assert ok.status_code in (200, 202, 204), ok.text
        for bad in (_client_event(type="X-Chat.UserMessage"),
                    _client_event(type="File.Edit"),
                    _client_event(project_id="../etc"),
                    _client_event(path="../../.studio/studio.db"),
                    _client_event(path="/etc/passwd")):
            r = _post_client(c, bad)
            assert 400 <= r.status_code < 500, (bad, r.status_code)
        many = {"events": [_client_event()] * 21}
        assert c.post("/api/research/client-events", json=many).status_code in (413, 422)
        big = {"events": [_client_event(editor="x" * 40000)]}
        assert c.post("/api/research/client-events", json=big).status_code in (413, 422)
        assert c.post("/api/research/client-events", json={"events": [_client_event()]},
                      headers={"Origin": "https://evil.example.org"}).status_code == 403
