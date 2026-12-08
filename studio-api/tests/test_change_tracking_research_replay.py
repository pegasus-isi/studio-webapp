"""End-to-end replay of a research session (plan §3.1 item 10).

One synthetic session through the real app (watcher, commit worker,
routers) with research mode on and consent granted through the API:

1. the files API creates, then edits ``lab1/main.py``;
2. a builtin-chat turn (scripted provider) writes ``util.py`` (with an
   email) and ``creds.py`` (with a private key), runs a command that writes
   ``out.txt``, then edits ``util.py`` again; the user message carries an
   AWS key and an Anthropic key;
3. a notebook cell execution arrives on ``POST /api/research/ingest``;
4. a PegasusAI Bot cell-button search and its feedback go through the proxy;
5. ``main.py`` is renamed to ``app.py`` outside Studio;
6. ``util.py`` is restored to its create commit;
7. the session is exported with a bot JSONL fixture and line provenance.

Then the dataset is checked for event ordering, code-state links, the chat
join, line provenance and the absence of raw identifiers and secrets.

The research-off half of this replay is
``test_change_tracking_research_off_golden.py`` (it must run on v1 too, so it
lives in a module without importorskip).
"""

from __future__ import annotations

import csv
import json
import os
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest

pytest.importorskip("services.research.events")
pytest.importorskip("services.research.export")
pytest.importorskip("services.research.provenance")
pytest.importorskip("loopback_auth")

from tests.research_support import (  # noqa: E402
    AWS_KEY,
    EMAIL,
    FILE_EVENT_TYPES,
    FIXTURES,
    PEM,
    RAW_USER,
    SK_ANT,
    assert_no_leaks,
    chat_turn,
    no_command_approval,
    ordered,
    read_csv,
    reset_research,
    rows,
    run_cli,
    scripted_dispatch,
    set_research_env,
    tool_call,
    wait_for,
)
from tests.test_change_tracking_integration import (  # noqa: E402,F401
    api_write,
    bootstrap,
    flush,
    project_dir,
    rows_for,
    settle,
    tracking,
)

PID = "lab1"
MAIN_V1 = "".join(f"step_{i} = {i}\n" for i in range(10))
MAIN_V2 = MAIN_V1 + "print(step_9)\n"
UTIL_V1 = f"def double(x):\n    # questions: {EMAIL}\n    return x * 2\n\nprint(double(21))\n"
UTIL_V2 = UTIL_V1 + "\n\ndef triple(x):\n    return x * 3\n"
CREDS = f"KEY = '''{PEM}'''\n"
REQ, CONV = "req-replay-1", "conv-replay-1"


@pytest.fixture
def rapp(tracking, monkeypatch):
    set_research_env(monkeypatch, tracking.home,
                     STUDIO_RESEARCH_ATTRIBUTION_GRACE_S="0.5",
                     STUDY_EXPORT_KEY="replay-export-key",
                     PEGASUS_BOT_SERVER_URL="http://server.ai-bot:8000")
    reset_research()
    yield tracking
    reset_research()


def _mock_bot(monkeypatch) -> None:
    import routers.pegasus_bot as pb

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={
                "status": "success", "status_code": 200, "provider": "openai",
                "model": "gpt-4o-mini", "response": "It prints your home directory."})
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real(*args, **kwargs)

    monkeypatch.setattr(pb.httpx, "AsyncClient", factory)


def _ingest(c, home: Path) -> None:
    from services.research import config

    now = int(time.time() * 1000)
    body = {"events": [{
        "type": "Run.Program", "kind": "notebook-cell", "ts_ms": now, "started_ms": now - 250,
        "msg_id": "nbmsg-0001", "kernel_id": "kern-1", "session": "nbsess-1",
        "cell_id": "cell-11", "execution_count": 5, "status": "error",
        "notebook_path": str(home / "workflows" / PID / "analysis.ipynb"),
        "code": f"df = load('{home}/workflows/{PID}/{RAW_USER}-data.csv')\nkey = '{SK_ANT}'",
        "ename": "FileNotFoundError",
        "evalue": f"[Errno 2] No such file: '{home}/workflows/{PID}/{RAW_USER}-data.csv'",
    }]}
    r = c.post("/api/research/ingest", json=body,
               headers={"X-Studio-Research": config.ingest_token()})
    assert r.status_code == 204, r.text


def _ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%f")


def _p(row: dict) -> dict:
    return json.loads(row["X-Payload"] or "{}")


def _run_session(rapp, monkeypatch) -> Path:
    import loopback_auth
    import routers.chat as chat
    import routers.history as history

    monkeypatch.setattr(chat, "_openai_dispatch", scripted_dispatch([
        {"tool_calls": [
            tool_call("call_util1", "write_file", path=f"workflows/{PID}/util.py", content=UTIL_V1),
            tool_call("call_creds", "write_file", path=f"workflows/{PID}/creds.py", content=CREDS),
        ]},
        {"tool_calls": [tool_call("call_run", "run_command",
                                  command=f"python3 workflows/{PID}/util.py > workflows/{PID}/out.txt")]},
        {"tool_calls": [
            tool_call("call_util2", "write_file", path=f"workflows/{PID}/util.py", content=UTIL_V2),
        ]},
        {"content": "All done: util.py is in place and prints 42."},
    ], delay=0.6))
    monkeypatch.setattr(loopback_auth, "is_loopback", lambda host: True)
    monkeypatch.setattr(history, "_is_loopback", lambda host: True)
    _mock_bot(monkeypatch)

    from services.research import events

    home = rapp.home
    with rapp.client() as c:
        r = c.post("/api/research/consent", json={"action": "grant"},
                   headers={"Sec-Fetch-Site": "same-origin"})
        assert r.status_code == 200, r.text
        wait_for(events.active, timeout=5)
        no_command_approval(c)

        # 1. user create + edit through the files API
        bootstrap(c, PID, "main.py", MAIN_V1)
        api_write(c, PID, "main.py", MAIN_V2)
        settle(c, PID, lambda: [x for x in rows_for(c, PID, "main.py")
                                if x["change_type"] == "modify"])

        # 2. the chat turn
        chat_turn(c, f"My key is {AWS_KEY} and {SK_ANT}; please write util.py",
                  request_id=REQ, conversation_id=CONV)
        chat_done = time.monotonic()
        assert (project_dir(c, PID) / "out.txt").read_text().strip() == "42"
        settle(c, PID, lambda: len(rows_for(c, PID, "util.py")) >= 2
               and rows_for(c, PID, "out.txt"))

        # 3. a notebook cell
        _ingest(c, home)

        # 4. the bot's cell button and its feedback
        assert c.post("/api/pegasus-bot/search", json={
            "request_id": "bot-req-1", "user": RAW_USER, "cell_id": "cell-3",
            "cell_type": "code", "source": "import os\nprint(os.environ['HOME'])",
            "outputs": [{"text": f"/home/{RAW_USER}"}], "problem_index": 2,
            "problem_label": "Problem 2", "notebook_context": f"cells by {RAW_USER}",
        }).status_code == 200
        assert c.post("/api/pegasus-bot/feedback", json={
            "request_id": "bot-req-1", "cell_id": "cell-3", "value": 1, "label": "helpful",
            "problem_label": "Problem 2", "latency_ms": 2100, "ts_ms": 1_796_637_750_000,
            "feedback_source": "toolbar"}).status_code == 200

        # 5. rename outside Studio. The run_command's all-projects window
        #    still claims unclaimed edits for the ledger's claim grace after
        #    the command ends (v1 attribution); the student's own rename comes
        #    later than that, so it is genuinely unattributed.
        from services.change_tracking.ledger import post_s

        wait_for(lambda: time.monotonic() - chat_done > post_s() + 0.5,
                 timeout=post_s() + 5, interval=0.1, msg="claim grace over")
        os.rename(project_dir(c, PID) / "main.py", project_dir(c, PID) / "app.py")
        settle(c, PID, lambda: [x for x in rows_for(c, PID, "app.py")
                                if x["change_type"] == "rename"])

        # 6. restore util.py to its create commit
        create_sha = next(x["commit_sha"] for x in rows_for(c, PID, "util.py")
                          if x["change_type"] == "create")
        r = c.post(f"/api/history/{PID}/restore", json={"path": "util.py", "rev": create_sha})
        assert r.status_code == 200, r.text
        settle(c, PID, lambda: len(rows_for(c, PID, "util.py")) >= 3)
        flush(c, PID)
        wait_for(lambda: [e for e in rows(event_types=["File.Edit"])
                          if e["edit_type"] == "X-Restore"], timeout=20, msg="restore event")

    # 7. export (app stopped: Session.End written, writer joined)
    reset_research()
    out = rapp.home.parent / "dataset"
    r = run_cli("export", "--out", str(out), "--bot-jsonl", str(FIXTURES / "bot_replay.jsonl"),
                "--bot-tz", "UTC", "--include-provenance")
    assert r.returncode == 0, (r.stdout, r.stderr)
    return out


def test_research_session_replay(rapp, monkeypatch):
    out = _run_session(rapp, monkeypatch)
    header, table = read_csv(out / "MainTable.csv")
    t = ordered(table)
    assert len({r["SubjectID"] for r in t}) == 1

    def find(etype: str, **match: str) -> list[dict]:
        return [r for r in t if r["EventType"] == etype
                and all(r.get(k) == v for k, v in match.items())]

    def call(call_id: str, etype: str = "X-Chat.ToolCall") -> dict:
        got = [r for r in find(etype) if _p(r).get("call_id") == call_id]
        assert len(got) == 1, (etype, call_id, got)
        return got[0]

    # --- ordering ------------------------------------------------------------
    stamps = [_ts(r["ServerTimestamp"]) for r in t]
    assert stamps == sorted(stamps)
    assert [int(r["Order"]) for r in t] == sorted(int(r["Order"]) for r in t)
    assert t[0]["EventType"] in ("Session.Start", "X-Research.ConsentGranted")

    um = find("X-Chat.UserMessage")
    assert len(um) == 1
    um = um[0]
    tc_util = call("call_util1")
    tr_util = call("call_util1", "X-Chat.ToolResult")
    util_create = find("File.Create", CodeStateSection="util.py")
    assert len(util_create) == 1
    util_create = util_create[0]
    assert int(um["Order"]) < int(tc_util["Order"]) < int(util_create["Order"])
    # The file event carries the watcher's observed time, which can trail the
    # write by the watcher's delivery latency (FSEvents: up to ~1 s).
    assert (_ts(util_create["ServerTimestamp"]) - _ts(tr_util["ServerTimestamp"])
            ).total_seconds() < 1.0
    assert tc_util["ParentEventID"] == um["EventID"]
    assert tr_util["ParentEventID"] == tc_util["EventID"]
    assert util_create["X-Actor"] == "ai:pegasus-chat"
    assert util_create["EventInitiator"] == "ToolReaction"
    assert util_create["X-RequestID"] == um["X-RequestID"] != ""
    assert util_create["X-ConversationID"] == um["X-ConversationID"] != ""
    assert "PegasusAI Chat" in util_create["ToolInstances"]

    tc_run = call("call_run")
    runs = [r for r in find("Run.Program") if r["X-ExecutionKind"] == "chat-command"]
    assert len(runs) == 1
    assert runs[0]["ParentEventID"] == tc_run["EventID"]
    assert runs[0]["ExecutionResult"] == "Success"
    assert call("call_run", "X-Chat.ToolResult")["ParentEventID"] == tc_run["EventID"]
    out_txt = find("File.Create", CodeStateSection="out.txt")
    assert out_txt and out_txt[0]["X-Actor"] == "ai:pegasus-chat"

    reply = find("X-Chat.AssistantReply")
    assert len(reply) == 1 and reply[0]["ParentEventID"] == um["EventID"]

    nb = [r for r in find("Run.Program") if r["X-ExecutionKind"] == "notebook-cell"]
    assert len(nb) == 1
    nb = nb[0]
    assert nb["ExecutionResult"] == "Error"
    assert nb["CodeStateSection"] == "analysis.ipynb"
    assert nb["ProjectID"] == util_create["ProjectID"]
    assert nb["ClientTimestamp"] and nb["ClientTimezone"] == "+0000"
    assert "JupyterLab" in nb["ToolInstances"]

    # --- code states ---------------------------------------------------------
    from services.research import redact

    last: dict[str, str] = {}
    for r in t:
        assert r["CodeStateID"], r
        if r["EventType"] in FILE_EVENT_TYPES or r["EventType"] == "X-CodeState.Baseline":
            assert (out / "CodeStates" / r["CodeStateID"]).is_dir(), r
        elif r["ProjectID"]:
            assert r["CodeStateID"] == last.get(r["ProjectID"], "empty"), r
        else:
            assert r["CodeStateID"] == "empty", r
        if r["ProjectID"] and r["CodeStateID"] != "empty":
            last[r["ProjectID"]] = r["CodeStateID"]

    state = out / "CodeStates" / util_create["CodeStateID"]
    util_text = (state / "util.py").read_text()
    assert EMAIL not in util_text
    assert util_text.replace(redact.REDACTED, EMAIL) == UTIL_V1
    main_edit = find("File.Edit", CodeStateSection="main.py")
    assert len(main_edit) == 1 and main_edit[0]["X-Actor"] == "user"
    assert (out / "CodeStates" / main_edit[0]["CodeStateID"] / "main.py").read_text() == MAIN_V2
    util_edits = find("File.Edit", CodeStateSection="util.py")
    assert [e["EditType"] for e in util_edits] == ["GenericEdit", "X-Restore"]
    v2_state = out / "CodeStates" / util_edits[0]["CodeStateID"] / "util.py"
    assert v2_state.read_text().replace(redact.REDACTED, EMAIL) == UTIL_V2

    assert list((out / "CodeStates").rglob("creds.py")) == []
    assert find("X-Research.Redacted", CodeStateSection="creds.py")
    assert not [r for r in t if r["EventType"] in FILE_EVENT_TYPES
                and "creds.py" in (r["CodeStateSection"], r["DestinationCodeStateSection"])]

    ren = find("File.Rename")
    assert len(ren) == 1
    assert (ren[0]["CodeStateSection"], ren[0]["DestinationCodeStateSection"]) == \
        ("main.py", "app.py")
    assert ren[0]["EventInitiator"] == "X-Unknown"
    assert ren[0]["X-Actor"] == "unknown"

    restore = util_edits[1]
    assert restore["X-Actor"] == "user" and restore["EventInitiator"] == "UserDirectAction"
    assert restore["X-RestoreSourceCodeStateID"] == util_create["CodeStateID"]
    restored = (out / "CodeStates" / restore["CodeStateID"] / "util.py").read_text()
    assert restored == util_text
    assert find("X-History.Restore", CodeStateSection="util.py")

    # --- bot join ------------------------------------------------------------
    lh, link = read_csv(out / "LinkTables" / "X-BotRequest.csv")
    assert "user" not in {h.lower() for h in lh}
    chat_rows = [r for r in link if r["X-RequestID"] == um["X-RequestID"]]
    assert len(chat_rows) == 1 and chat_rows[0]["X-Rounds"] == "3"
    assert chat_rows[0]["X-ConversationID"] == um["X-ConversationID"]
    bot_req = find("X-Bot.Request")
    assert len(bot_req) == 1
    cell_rows = [r for r in link if r["X-RequestID"] == bot_req[0]["X-RequestID"]]
    assert len(cell_rows) == 1 and cell_rows[0]["X-FeedbackValue"] == "1"
    assert len(link) == 2  # the foreign user's request is not in the export
    bot_resp = find("X-Bot.Response")
    assert len(bot_resp) == 1 and bot_resp[0]["ParentEventID"] == bot_req[0]["EventID"]
    assert find("X-Bot.Feedback")
    for p in out.rglob("*.csv"):
        with open(p, newline="", encoding="utf-8") as fh:
            first = next(csv.reader(fh), [])
        assert "user" not in {h.lower() for h in first}, p

    # --- provenance ----------------------------------------------------------
    final = last[util_create["ProjectID"]]
    prov = out / "X-Provenance" / final

    def actors(rel: str) -> list[str]:
        ph, prow = read_csv(prov / f"{rel}.csv")
        col = next(h for h in ph if h.lower() in ("actor", "x-actor"))
        return [x[col] for x in prow]

    assert actors("util.py") == ["ai:pegasus-chat"] * UTIL_V1.count("\n")
    assert actors("app.py") == ["user"] * MAIN_V2.count("\n")

    # --- nothing raw anywhere ------------------------------------------------
    assert_no_leaks(out, extra=[str(rapp.home), REQ, CONV, "bot-req-1",
                                "replay-export-key"])
    meta = {r["Property"]: r["Value"] for r in read_csv(out / "DatasetMetadata.csv")[1]}
    assert meta["CodeStateRepresentation"] == "Directory"
