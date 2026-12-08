"""Export, bot join and provenance (research mode, agent C's modules).

Agent A's modules (services.research.{config,identity,redact,events},
loopback_auth) are built in parallel. When they are importable these tests run
against them; when they are not, the ``research`` fixture installs small fakes
that follow the frozen interfaces in the plan (§2), only for the duration of
each test (monkeypatch on sys.modules). Assertions therefore only rely on
behaviour both must share.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import importlib
import importlib.util
import io
import json
import os
import re
import sys
import types
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.change_tracking import store

USER = "alice-rawname"
KEY = b"k" * 32
PID = "lab1"


# --- fakes for agent A's modules (used only when the real ones are absent) ------


def _fake_config(home: str) -> types.ModuleType:
    m = types.ModuleType("services.research.config")

    def research_root() -> str:
        return os.path.join(os.environ.get("HOME", home), ".studio", "research")

    def ensure_root() -> str:
        r = research_root()
        os.makedirs(r, mode=0o700, exist_ok=True)
        return r

    m.research_root = research_root
    m.ensure_root = ensure_root
    m.exports_dir = lambda: os.path.join(research_root(), "exports")
    m.inbox_dir = lambda: os.path.join(research_root(), "inbox")
    m.export_token = lambda: "export-token"
    return m


def _fake_identity() -> types.ModuleType:
    m = types.ModuleType("services.research.identity")

    def pseudonym(prefix, kind, value, key, n=16):
        return prefix + hmac.new(key, f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()[:n]

    m.pseudonym = pseudonym
    m.raw_identifiers = lambda: frozenset(
        v for v in (os.environ.get("JUPYTERHUB_USER"),) if v and len(v) >= 3)
    m.participant_id = lambda: "p_" + "0" * 16
    return m


_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRET = re.compile(r"AKIA[0-9A-Z]{16}|sk-ant-[A-Za-z0-9_-]+|-----BEGIN [A-Z ]*PRIVATE KEY-----")


def _fake_redact() -> types.ModuleType:
    m = types.ModuleType("services.research.redact")

    def text(s, *, max_bytes=None, identifiers=None):
        s = _SECRET.sub("[REDACTED]", s)
        s = _EMAIL.sub("[REDACTED]", s)
        home = os.environ.get("HOME", "")
        if home:
            s = s.replace(home, "~")
        for ident in identifiers if identifiers is not None else m._idents():
            s = re.sub(rf"\b{re.escape(ident)}\b", "<user>", s)
        return s

    def payload(obj, *, max_field_bytes=None, _depth=0):
        if isinstance(obj, dict):
            return {k: payload(v) for k, v in obj.items()
                    if not re.search(r"password|secret|token|api_?key", k, re.I)}
        if isinstance(obj, list):
            return [payload(v) for v in obj]
        if isinstance(obj, str):
            return text(obj)
        return obj

    def find_leaks(s, identifiers, home):
        hits = [i for i in identifiers if re.search(rf"\b{re.escape(i)}\b", s)]
        if home and home in s:
            hits.append("home")
        hits += _EMAIL.findall(s) + _SECRET.findall(s)
        return hits

    m._idents = lambda: [v for v in (os.environ.get("JUPYTERHUB_USER"),) if v]
    m.text = text
    m.payload = payload
    m.find_leaks = find_leaks
    m.digest = lambda s: {"len": len(s), "sha256": hashlib.sha256(
        s.encode() if isinstance(s, str) else s).hexdigest()}
    m.has_high_confidence_secret = lambda data: bool(
        _SECRET.search(data[: 1024 * 1024].decode("latin-1")))
    return m


def _fake_events() -> types.ModuleType:
    m = types.ModuleType("services.research.events")
    m.ROWS = []
    m.EMITTED = []
    m.iter_events = lambda **kw: iter(list(m.ROWS))
    m.wait_written = lambda timeout=5.0: True
    m.emit = lambda event_type, **kw: m.EMITTED.append((event_type, kw)) or "e" * 32
    return m


def _fake_loopback_auth() -> types.ModuleType:
    m = types.ModuleType("loopback_auth")
    m.ALLOW = False
    m.internal_request_authorized = lambda request, **kw: m.ALLOW
    return m


def _real(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


@pytest.fixture
def research(tmp_path, monkeypatch):
    """HOME/workspace in tmp, tracking on, A's modules real or faked."""
    home = tmp_path / "home"
    (home / "workflows").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("STUDIO_WORKSPACE_DIR", str(home))
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.setenv("JUPYTERHUB_USER", USER)
    monkeypatch.setenv("STUDY_SALT", "fixed")
    monkeypatch.delenv("STUDIO_INTERNAL_SECRET", raising=False)
    monkeypatch.delenv("STUDY_EXPORT_KEY", raising=False)
    import routers.files

    monkeypatch.setattr(routers.files, "WORKSPACE_ROOT", str(home))

    import services.research as pkg

    fakes = {
        "config": lambda: _fake_config(str(home)),
        "identity": _fake_identity,
        "redact": _fake_redact,
        "events": _fake_events,
    }
    mods: dict[str, Any] = {}
    for name, make in fakes.items():
        full = f"services.research.{name}"
        if _real(full):
            mods[name] = importlib.import_module(full)
        else:
            fake = make()
            monkeypatch.setitem(sys.modules, full, fake)
            monkeypatch.setattr(pkg, name, fake, raising=False)
            mods[name] = fake
    if _real("loopback_auth"):
        mods["loopback_auth"] = importlib.import_module("loopback_auth")
    else:
        fake = _fake_loopback_auth()
        monkeypatch.setitem(sys.modules, "loopback_auth", fake)
        mods["loopback_auth"] = fake

    from services.research import export

    ns = types.SimpleNamespace(home=home, mods=mods, export=export, tmp=tmp_path)
    return ns


# --- helpers -------------------------------------------------------------------


def T(n: int) -> str:
    """A fake 40-hex sha derived from n."""
    return hashlib.sha1(str(n).encode()).hexdigest()


def ev(seq: int, event_type: str, ts_ms: int, **kw) -> dict[str, Any]:
    row = {
        "seq": seq, "event_id": f"{seq:032x}", "schema_version": 1, "study_id": "s1",
        "participant_id": "p_" + "a" * 16, "session_id": "sess" + "0" * 28,
        "event_type": event_type, "ts_ms": ts_ms, "emitted_ms": ts_ms + 2000,
        "client_ts_ms": None, "source": "files", "initiator": None, "actor": None,
        "actor_source": None, "project_id": None, "path": None, "dest_path": None,
        "code_state_id": None, "tree_sha": None, "parent_event_id": None, "request_id": None,
        "conversation_id": None, "execution_id": None, "edit_type": None,
        "execution_result": None, "compile_result": None, "compile_message_type": None,
        "payload": {},
    }
    row.update(kw)
    return row


class FakeReader:
    """In-memory code states: commit -> tree, tree -> [(mode, kind, sha, name)]."""

    def __init__(self) -> None:
        self.trees: dict[str, str] = {}
        self.entries: dict[str, list] = {}
        self.blobs: dict[str, bytes] = {}
        self.list_calls: list[str] = []

    def add_state(self, commit: str, tree: str, files: dict[bytes, tuple[str, bytes]]) -> None:
        from services.research.export import TreeEntry

        self.trees[commit] = tree
        ents = []
        for name, (mode, data) in files.items():
            sha = hashlib.sha1(data + name).hexdigest()
            kind = "commit" if mode == "160000" else "blob"
            ents.append(TreeEntry(mode, kind, sha, name))
            self.blobs[sha] = data
        self.entries[tree] = ents

    async def tree_of(self, pid, commit):
        return self.trees.get(commit)

    async def list_tree(self, pid, tree):
        self.list_calls.append(tree)
        return list(self.entries.get(tree, []))

    async def read_blobs(self, pid, shas):
        return {s: self.blobs[s] for s in shas if s in self.blobs}

    async def blame(self, pid, commit, path):
        return []


def read_csv(path) -> tuple[list[str], list[dict[str, str]]]:
    with open(path, newline="", encoding="utf-8") as fh:
        r = csv.DictReader(fh)
        rows = list(r)
        return list(r.fieldnames or []), rows


def run_export(r, out, events, reader, **opts):
    options = r.export.ExportOptions(export_key=KEY, identifiers=[USER], **opts)
    return r.export.run(str(out), options=options, events=events, reader=reader)


def _basic(r):
    reader = FakeReader()
    c1, t1 = T(1), T(101)
    c2, t2 = T(2), T(102)
    reader.add_state(c1, t1, {b"main.py": ("100644", b"print('v1')\n")})
    reader.add_state(c2, t2, {b"main.py": ("100644", b"print('v2')\n"),
                              b"util.py": ("100644", b"x = 1\n")})
    events = [
        ev(1, "X-Chat.UserMessage", 1000, source="chat", actor="user", project_id=PID,
           request_id="req-1", conversation_id="conv-1", initiator="UserDirectAction"),
        ev(2, "File.Create", 2000, project_id=PID, path="main.py", code_state_id=c1,
           actor="user", actor_source="hook", initiator="UserDirectAction",
           payload={"observed": True, "captured": True, "n_fs_events": 3,
                    "first_observed_ms": 1900}),
        ev(3, "X-Chat.ToolCall", 2500, source="chat", actor="ai:pegasus-chat",
           project_id=PID, request_id="req-1", parent_event_id=f"{1:032x}",
           payload={"tool": "write_file", "provider": "anthropic", "model": "m1"}),
        ev(4, "File.Create", 3000, project_id=PID, path="util.py", code_state_id=c2,
           tree_sha=t2, actor="ai:pegasus-chat", actor_source="explicit",
           initiator="ToolReaction", request_id="req-1"),
        ev(5, "X-Chat.AssistantReply", 3500, source="chat", actor="ai:pegasus-chat",
           project_id=PID, request_id="req-1", parent_event_id="f" * 32),
        ev(6, "X-Workflow.StatusChange", 3600, source="workflows"),
        # Another participant, interleaved in time, and a second project.
        ev(7, "X-Chat.UserMessage", 1500, participant_id="p_" + "b" * 16, source="chat",
           project_id="lab2"),
        ev(8, "File.Edit", 1600, participant_id="p_" + "b" * 16, project_id="lab2",
           path="main.py", code_state_id=c1, tree_sha=t1, edit_type="GenericEdit"),
        ev(9, "X-Chat.UserMessage", 1600, participant_id="p_" + "b" * 16, source="chat",
           project_id="lab2"),
    ]
    return reader, events, (t1, t2)


# --- export: files, metadata, order, code states --------------------------------


def test_output_files_headers_and_metadata(research):
    r = research
    reader, events, _ = _basic(r)
    out = r.tmp / "out"
    res = run_export(r, out, events, reader)
    assert res.events == len(events)
    for name in ("README.txt", "DatasetMetadata.csv", "MainTable.csv", "X-Export.json"):
        assert (out / name).is_file(), name
    assert (out / "CodeStates" / "empty").is_dir()
    assert not (out / "LinkTables").exists()  # only with --bot-jsonl

    header, rows = read_csv(out / "MainTable.csv")
    assert tuple(header) == r.export.MAIN_COLUMNS
    assert len(rows) == len(events)
    _, meta = read_csv(out / "DatasetMetadata.csv")
    props = {m["Property"]: m["Value"] for m in meta}
    assert props["Version"] == "6"
    assert props["IsEventOrderingConsistent"] == "true"
    assert props["EventOrderScope"] == "Restricted"
    assert props["EventOrderScopeColumns"] == "SubjectID"
    assert props["CodeStateRepresentation"] == "Directory"
    assert props["X-StudyID"] == "s1"
    assert "X-ResearchSchemaVersion" in props and "X-ExportedAt" in props

    by_id = {row["EventID"]: row for row in rows}
    fc = by_id[f"{2:032x}"]
    assert fc["ServerTimestamp"] == "1970-01-01T00:00:02.000" and fc["ServerTimezone"] == "+0000"
    assert fc["X-Observed"] == "true" and fc["X-FsEventCount"] == "3"
    assert fc["X-ObservedFirstTimestamp"] == "1970-01-01T00:00:01.900"
    assert fc["EventInitiator"] == "UserDirectAction"
    # Raw ids never appear; pseudonyms are keyed and prefixed.
    assert fc["ProjectID"].startswith("proj_") and PID not in fc["ProjectID"]
    assert fc["SubjectID"].startswith("s_")
    tc = by_id[f"{3:032x}"]
    assert tc["X-RequestID"].startswith("req_") and "req-1" not in tc["X-RequestID"]
    assert tc["ParentEventID"] == f"{1:032x}"
    assert "PegasusAI Chat (builtin) anthropic/m1" in tc["ToolInstances"]
    assert tc["ToolInstances"].startswith("Studio ")
    # A parent outside the export is blanked.
    assert by_id[f"{5:032x}"]["ParentEventID"] == ""
    summary = json.loads((out / "X-Export.json").read_text())
    assert summary["leak_scan"]["passed"] is True
    assert "export.key" not in os.listdir(out)


def test_order_is_unique_dense_and_by_time_per_subject(research):
    r = research
    reader, events, _ = _basic(r)
    out = r.tmp / "out"
    run_export(r, out, events, reader)
    _, rows = read_csv(out / "MainTable.csv")
    by_subject: dict[str, list[dict]] = {}
    for row in rows:
        by_subject.setdefault(row["SubjectID"], []).append(row)
    assert len(by_subject) == 2
    for subj_rows in by_subject.values():
        orders = [int(x["Order"]) for x in subj_rows]
        assert sorted(orders) == list(range(1, len(orders) + 1))
        ranked = sorted(subj_rows, key=lambda x: int(x["Order"]))
        stamps = [x["ServerTimestamp"] for x in ranked]
        assert stamps == sorted(stamps)
    # Ties on ts are broken by seq: event 8 (File.Edit) before 9.
    b = {row["EventID"]: int(row["Order"]) for row in rows}
    assert b[f"{8:032x}"] < b[f"{9:032x}"]


def test_code_state_id_rule_own_previous_empty(research):
    r = research
    reader, events, (t1, t2) = _basic(r)
    out = r.tmp / "out"
    run_export(r, out, events, reader)
    _, rows = read_csv(out / "MainTable.csv")
    cs = {row["EventID"]: row["CodeStateID"] for row in rows}
    e = lambda n: cs[f"{n:032x}"]  # noqa: E731
    assert e(1) == "empty"                     # before any file event
    assert e(2) == f"{t1[:2]}/{t1}"            # own (tree resolved via reader)
    assert e(3) == f"{t1[:2]}/{t1}"            # previous of same subject+project
    assert e(4) == f"{t2[:2]}/{t2}"            # own (tree_sha from the event)
    assert e(5) == f"{t2[:2]}/{t2}"
    assert e(6) == "empty"                     # no project
    assert e(7) == "empty"                     # other subject: never inherits p_a's states
    assert e(9) == f"{t1[:2]}/{t1}"
    assert (out / "CodeStates" / t1[:2] / t1 / "main.py").read_bytes() == b"print('v1')\n"
    assert (out / "CodeStates" / t2[:2] / t2 / "util.py").read_bytes() == b"x = 1\n"


def test_code_states_are_deduplicated_by_tree(research):
    r = research
    reader, events, (t1, _t2) = _basic(r)
    out = r.tmp / "out"
    res = run_export(r, out, events, reader)
    # t1 is referenced by two events in two projects, t2 by one.
    assert res.code_states == 2
    assert sorted(reader.list_calls) == sorted({T(101), T(102)})
    assert sorted(os.listdir(out / "CodeStates" / t1[:2])) == [t1]


def test_missing_commit_is_unavailable_not_inherited(research):
    r = research
    reader, events, _ = _basic(r)
    events.append(ev(10, "File.Edit", 9000, project_id=PID, path="main.py",
                     code_state_id=T(999)))
    out = r.tmp / "out"
    run_export(r, out, events, reader)
    _, rows = read_csv(out / "MainTable.csv")
    assert {row["EventID"]: row["CodeStateID"] for row in rows}[f"{10:032x}"] == "unavailable"
    assert (out / "CodeStates" / "unavailable").is_dir()


def test_malicious_tree_entries_cannot_escape(research):
    r = research
    reader = FakeReader()
    c, t = T(5), T(105)
    reader.add_state(c, t, {
        b"../evil": ("100644", b"x"),
        b"../../evil2": ("100644", b"x"),
        b"/abs-evil": ("100644", b"x"),
        b"a/../../evil3": ("100644", b"x"),
        b"a//b": ("100644", b"x"),
        b"./dot": ("100644", b"x"),
        b".git/config": ("100644", b"x"),
        b"sub/.GIT/hooks/x": ("100644", b"x"),
        b"nul\x00evil": ("100644", b"x"),
        b"ctl\nevil": ("100644", b"x"),
        b"\xff\xfe": ("100644", b"x"),
        b"link": ("120000", b"/etc/passwd"),
        b"vendored": ("160000", b""),
        b".env": ("100644", b"A=1"),
        b"keys/creds.py": ("100644", b"AKIAABCDEFGHIJKLMNOP\n"),
        b"src/ok.py": ("100644", b"ok\n"),
    })
    out = r.tmp / "deep" / "out"
    out.parent.mkdir()
    run_export(r, out, [ev(1, "File.Create", 1, project_id=PID, path="src/ok.py",
                           code_state_id=c)], reader)
    base = out / "CodeStates" / t[:2] / t
    written = sorted(
        os.path.relpath(os.path.join(d, f), base) for d, _, fs in os.walk(base) for f in fs)
    assert written == ["src/ok.py"]
    for p in r.tmp.rglob("*evil*"):
        raise AssertionError(f"escaped: {p}")
    summary = json.loads((out / "X-Export.json").read_text())
    reasons = {(s["path"], s["reason"]) for s in summary["skipped"]}
    assert ("link", "symlink") in reasons and ("vendored", "gitlink") in reasons
    assert sum(1 for s in summary["skipped"] if s["reason"] == "unsafe-name") == 11
    redacted = {(s["path"], s["reason"]) for s in summary["redacted"]}
    assert (".env", "secret-name") in redacted
    assert ("keys/creds.py", "secret-content") in redacted


def test_check_rel_name(research):
    check = research.export.check_rel_name
    for bad in ("", "/x", "../x", "a/../b", "a/./b", "a//b", "a/", ".git", "x/.Git/y",
                "a\x00b", "a\tb", "x" * 300):
        assert check(bad) is None, bad
    for good in ("a.py", "dir/sub/file.txt", "*.py", "-p", "--output=x", "a b/c"):
        assert check(good) == good


def test_out_dir_refused_unless_empty_or_force(research, tmp_path):
    r = research
    reader, events, _ = _basic(r)
    out = tmp_path / "out"
    out.mkdir()
    (out / "notes.txt").write_text("keep me")
    with pytest.raises(r.export.ExportError):
        run_export(r, out, events, reader)
    run_export(r, out, events, reader, force=True)
    # --force replaces only an export's own entries, and works twice.
    run_export(r, out, events, reader, force=True)
    assert (out / "notes.txt").read_text() == "keep me"
    link = tmp_path / "linkout"
    os.symlink(tmp_path / "out", link)
    with pytest.raises(r.export.ExportError):
        run_export(r, link, events, reader, force=True)


def test_force_does_not_follow_planted_symlinks(research, tmp_path):
    r = research
    reader, events, (t1, _) = _basic(r)
    victim = tmp_path / "victim"
    victim.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    (out / "CodeStates").symlink_to(victim)
    (out / "MainTable.csv").symlink_to(victim / "main.csv")
    run_export(r, out, events, reader, force=True)
    # The links were removed, not followed; the export went into real dirs.
    assert not os.listdir(victim)
    assert not (out / "CodeStates").is_symlink() and (out / "CodeStates" / t1[:2]).is_dir()

    # The writer itself refuses to traverse or overwrite through a link.
    root = tmp_path / "w"
    root.mkdir()
    (root / "d").symlink_to(victim)
    (root / "f").symlink_to(victim / "f")
    w = r.export.SafeWriter(str(root))
    with pytest.raises(OSError):
        w.write("d/x", b"x")
    with pytest.raises(OSError):
        w.write("f", b"x")
    with pytest.raises(ValueError):
        w.write("../x", b"x")
    assert not os.listdir(victim)


def test_same_key_gives_stable_pseudonyms(research, tmp_path):
    r = research
    reader, events, _ = _basic(r)
    run_export(r, tmp_path / "a", events, reader)
    run_export(r, tmp_path / "b", events, reader)
    opts = r.export.ExportOptions(export_key=b"x" * 32, identifiers=[USER])
    r.export.run(str(tmp_path / "c"), options=opts, events=events, reader=reader)
    cols = ("SubjectID", "ProjectID", "X-RequestID", "X-ConversationID")
    rows = {n: read_csv(tmp_path / n / "MainTable.csv")[1] for n in "abc"}
    proj = lambda rs: [tuple(x[c] for c in cols) for x in rs]  # noqa: E731
    assert proj(rows["a"]) == proj(rows["b"])
    assert proj(rows["a"]) != proj(rows["c"])


def test_no_text_digests_payload_text(research, tmp_path):
    r = research
    reader, events, _ = _basic(r)
    events.append(ev(11, "X-Chat.AssistantReply", 4000, source="chat",
                     payload={"content": "a long secretless reply"}))
    run_export(r, tmp_path / "o", events, reader, no_text=True)
    _, rows = read_csv(tmp_path / "o" / "MainTable.csv")
    payload = json.loads({x["EventID"]: x for x in rows}[f"{11:032x}"]["X-Payload"])
    assert payload["content"]["len"] == len("a long secretless reply")
    assert "secretless" not in (tmp_path / "o" / "MainTable.csv").read_text()


def test_readme_mentions_every_x_column_and_type(research, tmp_path):
    r = research
    reader, events, _ = _basic(r)
    jsonl = tmp_path / "bot.jsonl"
    jsonl.write_text(json.dumps({"route": "chat", "request_id": "req-1", "response": "hi"}) + "\n")
    events.append(ev(12, "X-Brand.NewThing", 5000))
    out = tmp_path / "out"
    run_export(r, out, events, reader, bot_jsonl=[(None, str(jsonl))])
    readme = (out / "README.txt").read_text()
    headers: set[str] = set()
    for csv_path in out.rglob("*.csv"):
        headers |= set(read_csv(csv_path)[0])
    x_headers = {h for h in headers if h.startswith("X-")}
    assert x_headers, "expected X- columns"
    for h in sorted(x_headers):
        assert re.search(rf"^{re.escape(h)}: ", readme, re.M), h
    _, rows = read_csv(out / "MainTable.csv")
    for t in {x["EventType"] for x in rows if x["EventType"].startswith("X-")}:
        assert f"{t}: " in readme, t
    assert "<PLACEHOLDER: contact name>" in readme and "<PLACEHOLDER: contact email>" in readme


# --- bot join ------------------------------------------------------------------


def _bot_docs() -> list[dict]:
    def oid(n):
        return {"$oid": f"badc0de{n:017x}"}

    return [
        # Three LLM rounds of the same Studio request, out of order in the file.
        {"_id": oid(3), "_database": "chat", "route": "chat", "type": "allowed", "user": "bob-real",
         "request_id": "req-1", "conversation_id": "conv-1", "source": "SOURCE-TEXT",
         "provider": "anthropic", "model": "m1", "invoked_timestamp": "2026-10-27 10:00:20",
         "response_timestamp": "2026-10-27 10:00:25", "prompt": "PROMPT-TEXT",
         "response": "round three mail me at x@example.com",
         "input_tokens": {"$numberLong": "30"}, "output_tokens": 3, "llm_latency": 300,
         "tool_calls": None},
        {"_id": oid(1), "_database": "chat", "route": "chat", "user": "bob-real",
         "request_id": "req-1", "conversation_id": "conv-1", "provider": "anthropic",
         "model": "m1", "invoked_timestamp": "2026-10-27 10:00:00",
         "response_timestamp": "2026-10-27 10:00:05", "prompt": "PROMPT-TEXT",
         "response": "round one", "input_tokens": 10, "output_tokens": 1, "llm_latency": 100,
         "tool_calls": ["write_file"],
         "tool_call_details": [{"id": "t1", "name": "write_file",
                                "arguments": {"content": "ARGS-TEXT"}}]},
        {"_id": oid(2), "route": "chat", "user": "bob-real", "request_id": "req-1",
         "conversation_id": "conv-1", "provider": "openai", "model": "m2",
         "invoked_timestamp": "2026-10-27 10:00:10", "response_timestamp": "2026-10-27 10:00:15",
         "prompt": "PROMPT-TEXT", "response": "round two", "input_tokens": 20,
         "output_tokens": 2, "llm_latency": 200, "tool_calls": ["run_command"]},
        # Someone else's request: must vanish entirely.
        {"_id": oid(9), "route": "chat", "user": "carol-real", "request_id": "req-foreign",
         "response": "FOREIGN-TEXT", "invoked_timestamp": "2026-10-27 09:00:00"},
        {"_id": oid(8), "route": "search", "user": "carol-real", "request_id": "req-foreign2",
         "cell_id": "c1", "source": "FOREIGN-CODE", "outputs": [{"x": 1}],
         "response": "FOREIGN-TEXT"},
        # Feedback on our request; `user` is IP-resolved and must not survive.
        {"_id": oid(7), "type": "feedback", "user": "dave-ip", "request_id": "req-1",
         "feedback_timestamp": "2026-10-27 10:01:00", "cell_id": "c9", "value": "1",
         "label": "Yes", "feedback_source": "chat"},
    ]


def test_bot_join_rounds_link_and_privacy(research, tmp_path):
    r = research
    reader, events, _ = _basic(r)
    jsonl = tmp_path / "mongo.jsonl"
    jsonl.write_text("".join(json.dumps(d) + "\n" for d in _bot_docs()) + "not json\n")
    out = tmp_path / "out"
    res = run_export(r, out, events, reader, bot_jsonl=[(None, str(jsonl))], bot_tz="-0500")
    assert res.bot_rows == 4

    link_h, links = read_csv(out / "LinkTables" / "X-Request.csv")
    round_h, rounds = read_csv(out / "Resources" / "X-BotRounds.csv")
    assert len(links) == 1 and len(rounds) == 3
    assert "user" not in link_h and "user" not in round_h
    link = links[0]
    _, main = read_csv(out / "MainTable.csv")
    main_req = {x["X-RequestID"] for x in main if x["X-RequestID"]}
    assert main_req == {link["X-RequestID"]}
    assert link["X-ConversationID"] == next(
        x["X-ConversationID"] for x in main if x["X-ConversationID"])
    assert link["X-Rounds"] == "3"
    assert link["X-BotCollections"] == "chat;feedback"
    assert link["X-InputTokens"] == "60" and link["X-OutputTokens"] == "6"
    assert link["X-LatencyNsTotal"] == "600"
    assert json.loads(link["X-ToolCallNames"]) == ["write_file", "run_command"]
    assert link["X-Providers"] == "anthropic;openai" and link["X-Models"] == "m1;m2"
    assert link["X-FeedbackValue"] == "1" and link["X-FeedbackLabel"] == "Yes"
    # Naive bot time in -0500 -> UTC.
    assert link["X-FirstInvoked"] == "2026-10-27T15:00:00.000"
    assert link["X-LastResponse"] == "2026-10-27T15:00:25.000"
    assert [x["X-Round"] for x in rounds] == ["1", "2", "3"]
    assert [x["X-InvokedTimestamp"] for x in rounds] == [
        "2026-10-27T15:00:00.000", "2026-10-27T15:00:10.000", "2026-10-27T15:00:20.000"]
    assert all(x["X-BotDocID"].startswith("bdoc_") for x in rounds)
    assert "[REDACTED]" in rounds[2]["X-Response"] and "x@example.com" not in rounds[2]["X-Response"]

    blob = "".join(p.read_text(errors="replace") for p in out.rglob("*") if p.is_file())
    for raw in ("bob-real", "carol-real", "dave-ip", "PROMPT-TEXT", "SOURCE-TEXT", "ARGS-TEXT",
                "FOREIGN-TEXT", "FOREIGN-CODE", "req-foreign", "conv-1", "badc0de"):
        assert raw not in blob, raw
    summary = json.loads((out / "X-Export.json").read_text())
    assert summary["bot"]["dropped_foreign"] == 2 and summary["bot"]["bad_lines"] == 1


def test_bot_collection_inference_and_prefix(research, tmp_path):
    from services.research import botjoin

    assert botjoin.infer_collection({"_database": "feedback", "route": "chat"}) == "feedback"
    assert botjoin.infer_collection({"route": "chat"}) == "chat"
    assert botjoin.infer_collection({"tool_calls": [], "request_id": "x"}) == "chat"
    assert botjoin.infer_collection({"route": "search", "cell_id": "c"}) == "cellbutton"
    assert botjoin.infer_collection({"cell_id": "c", "source": "s"}) == "cellbutton"
    assert botjoin.infer_collection({"feedback_timestamp": "x", "value": "1"}) == "feedback"
    assert botjoin.infer_collection({"request_id": "x"}) is None
    assert botjoin.parse_spec("chat=/x/y.jsonl") == ("chat", "/x/y.jsonl")
    assert botjoin.parse_spec("other=/x.jsonl") == (None, "other=/x.jsonl")
    # A CLI prefix wins over the shape.
    f = tmp_path / "c.jsonl"
    f.write_text(json.dumps({"request_id": "r", "cell_id": "c", "source": "s"}) + "\n")
    stats = botjoin.LoadStats()
    docs = list(botjoin.iter_jsonl(str(f), "chat", stats))
    assert docs[0].collection == "chat"


def test_bot_timezones_and_ext_json(research):
    from services.research import botjoin

    utc = botjoin.resolve_tz("UTC")
    ny = botjoin.resolve_tz("America/New_York")
    assert botjoin.fmt_utc(botjoin.parse_ts("2026-07-01 12:00:00", ny)) == "2026-07-01T16:00:00.000"
    assert botjoin.fmt_utc(botjoin.parse_ts("2026-12-01 12:00:00", ny)) == "2026-12-01T17:00:00.000"
    assert botjoin.fmt_utc(botjoin.parse_ts("2026-12-01 12:00:00",
                                            botjoin.resolve_tz("+0530"))) == "2026-12-01T06:30:00.000"
    assert botjoin.fmt_utc(botjoin.parse_ts("2026-12-01T12:00:00+01:00", utc)) == "2026-12-01T11:00:00.000"
    with pytest.raises(ValueError):
        botjoin.resolve_tz("Mars/Olympus")
    doc = botjoin.unwrap_ext_json({"_id": {"$oid": "abc"}, "n": {"$numberLong": "5"},
                                   "d": {"$date": {"$numberLong": "0"}}, "l": [{"$numberInt": "2"}]})
    assert doc == {"_id": "abc", "n": 5, "d": "1970-01-01T00:00:00+00:00", "l": [2]}
    assert botjoin.sanitise_id("abc-1") == "abc-1"
    assert botjoin.sanitise_id("has space").startswith("h_")


# --- real shadow repo: provenance + git-backed export ---------------------------


async def _commit(pid: str, files: dict[str, bytes | None], actor: str, source: str = "explicit",
                  session: str | None = None, observed_ms: int | None = None, ts: float = 1.0e9) -> str:
    work = store.project_dir(pid)
    os.makedirs(work, exist_ok=True)
    for rel, data in files.items():
        p = os.path.join(work, rel)
        if data is None:
            os.unlink(p)
        else:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as fh:
                fh.write(data)
    await store.ensure_repo(pid)
    await store.stage(pid, work, list(files))
    changes = await store.staged_changes(pid, work)
    tree = await store.tree_for(pid, changes, whole_index=True, work_tree=work)
    msg = store.commit_message(pid, changes, actor, source, session)
    if observed_ms is not None:
        msg += f"Studio-Observed-Ms: {observed_ms}\n"   # v2 trailer, same trailer block
    return await store.write_commit(pid, tree, await store.head(pid), msg, actor, ts)


def _make_repo() -> list[str]:
    async def go():
        a = await _commit(PID, {"main.py": b"a = 1\nb = 2\n", "*.py": b"star\n",
                                "-p": b"dash\n"}, "user", "hook")
        b = await _commit(PID, {"main.py": b"a = 1\nb = 2\nc = 3  # alice@example.com\n"},
                          "ai:pegasus-chat", "explicit", session="req-1", observed_ms=1234567)
        return [a, b]

    return asyncio.run(go())


def test_provenance_maps_lines_to_actors(research):
    from services.research import provenance

    a, b = _make_repo()
    lines = asyncio.run(provenance.line_provenance(PID, b, "main.py", with_text=True))
    assert [(ln.line_no, ln.actor, ln.commit) for ln in lines] == [
        (1, "user", a), (2, "user", a), (3, "ai:pegasus-chat", b)]
    assert lines[0].actor_source == "hook" and lines[0].session_id is None
    assert lines[2].session_id == "req-1" and lines[2].observed_ms == 1234567
    assert lines[2].text.startswith("c = 3")
    assert provenance.summarize(lines) == {"user": 2, "ai:pegasus-chat": 1}
    # Abbreviated hex works; literal pathspec-looking names blame themselves.
    assert len(asyncio.run(provenance.line_provenance(PID, b[:10], "main.py"))) == 3
    star = asyncio.run(provenance.line_provenance(PID, b, "*.py", with_text=True))
    assert [ln.text for ln in star] == ["star"]
    dash = asyncio.run(provenance.line_provenance(PID, b, "-p", with_text=True))
    assert [ln.text for ln in dash] == ["dash"]


@pytest.mark.parametrize("rev", ["HEAD", "--output=x", "-p", "abc1234~1", "abc^", "main",
                                 "ABCDEF1", "a" * 41, "", "abc"])
def test_provenance_rejects_bad_revs(research, rev):
    from services.research import provenance

    _make_repo()
    with pytest.raises(provenance.ProvenanceError):
        asyncio.run(provenance.line_provenance(PID, rev, "main.py"))


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", "a/../main.py", "./main.py", "a\x00b",
                                  "", ".env", "dir/", "..\\x"])
def test_provenance_rejects_bad_paths(research, path):
    from services.research import provenance

    a, _ = _make_repo()
    with pytest.raises(provenance.ProvenanceError):
        asyncio.run(provenance.line_provenance(PID, a, path))


def test_provenance_unknown_rev_path_project(research):
    from services.research import provenance

    a, _ = _make_repo()
    with pytest.raises(provenance.ProvenanceNotFound):
        asyncio.run(provenance.line_provenance(PID, "0" * 40, "main.py"))
    with pytest.raises(provenance.ProvenanceNotFound):
        asyncio.run(provenance.line_provenance(PID, a, "nope.py"))
    with pytest.raises(provenance.ProvenanceNotFound):
        asyncio.run(provenance.line_provenance("other", a, "main.py"))
    with pytest.raises(provenance.ProvenanceError):
        asyncio.run(provenance.line_provenance("../x", a, "main.py"))


def test_provenance_endpoint(research):
    from routers import history

    a, b = _make_repo()
    app = FastAPI()
    app.include_router(history.router)
    c = TestClient(app)
    r = c.get(f"/api/history/{PID}/provenance", params={"rev": b, "path": "main.py"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rev"] == b and body["path"] == "main.py"
    assert [ln["actor"] for ln in body["lines"]] == ["user", "user", "ai:pegasus-chat"]
    assert body["lines"][0]["text"] is None
    assert body["summary"] == {"user": 2, "ai:pegasus-chat": 1}
    assert c.get(f"/api/history/{PID}/provenance",
                 params={"rev": "HEAD", "path": "main.py"}).status_code == 400
    assert c.get(f"/api/history/{PID}/provenance",
                 params={"rev": b, "path": "../x"}).status_code == 400
    assert c.get(f"/api/history/{PID}/provenance",
                 params={"rev": "0" * 40, "path": "main.py"}).status_code == 404
    assert c.get(f"/api/history/{PID}/provenance",
                 params={"rev": a, "path": "gone.py"}).status_code == 404


def test_git_backed_export_with_provenance(research, tmp_path):
    r = research
    a, b = _make_repo()
    events = [
        ev(1, "File.Create", 1000, project_id=PID, path="main.py", code_state_id=a, actor="user"),
        ev(2, "File.Edit", 2000, project_id=PID, path="main.py", code_state_id=b,
           actor="ai:pegasus-chat", request_id="req-1"),
    ]
    out = tmp_path / "out"
    options = r.export.ExportOptions(export_key=KEY, identifiers=[USER], include_provenance=True)
    res = r.export.run(str(out), options=options, events=events)
    assert res.code_states == 2 and res.leak_scan_passed, res.leaks
    _, rows = read_csv(out / "MainTable.csv")
    csid = rows[1]["CodeStateID"]
    state = out / "CodeStates" / csid
    text = (state / "main.py").read_text()
    # Redacted in place, line count kept.
    assert "alice@example.com" not in text and text.count("\n") == 3
    assert (state / "*.py").read_bytes() == b"star\n"
    _, prov = read_csv(out / "X-Provenance" / csid / "main.py.csv")
    assert [p["X-Actor"] for p in prov] == ["user", "user", "ai:pegasus-chat"]
    assert prov[2]["X-RequestID"] == rows[1]["X-RequestID"] != ""
    assert prov[0]["X-OriginCodeStateID"] == rows[0]["CodeStateID"]
    assert prov[2]["X-OriginEventID"] == f"{2:032x}"
    assert prov[2]["X-ObservedTimestamp"] != ""


def test_planted_username_fails_leak_scan_exit_3(research, tmp_path, monkeypatch):
    r = research
    from services.research import __main__ as cli

    async def go():
        return await _commit(PID, {"notes.py": f"# written by {USER}\n".encode()}, "user")

    sha = asyncio.run(go())
    rows = [ev(1, "File.Create", 1000, project_id=PID, path="notes.py", code_state_id=sha)]
    monkeypatch.setattr(r.mods["events"], "iter_events", lambda **kw: iter(list(rows)))
    key = tmp_path / "key"
    key.write_bytes(KEY)
    out = tmp_path / "leaky"
    code = cli.main(["export", "--out", str(out), "--no-redact-code",
                     "--export-key-file", str(key)])
    assert code == 3
    # A failed scan leaves only OUT.partial: nothing at OUT looks like a dataset.
    partial = tmp_path / "leaky.partial"
    assert not out.exists() and partial.is_dir()
    summary = json.loads((partial / "X-Export.json").read_text())
    assert summary["leak_scan"]["passed"] is False
    assert any(f["file"].endswith("notes.py") for f in summary["leak_scan"]["files"])
    # The default (redact code) passes, and --allow-leaks turns 3 into 0.
    assert cli.main(["export", "--out", str(tmp_path / "clean"),
                     "--export-key-file", str(key)]) == 0
    assert (tmp_path / "clean" / "MainTable.csv").is_file()
    assert not (tmp_path / "clean.partial").exists()
    # A leftover OUT.partial is replaced only with --force.
    assert cli.main(["export", "--out", str(out), "--no-redact-code", "--allow-leaks",
                     "--export-key-file", str(key)]) == 2
    assert cli.main(["export", "--out", str(out), "--force", "--no-redact-code", "--allow-leaks",
                     "--export-key-file", str(key)]) == 0
    assert (out / "X-Export.json").is_file() and not partial.exists()
    # Non-empty --out without --force is a usage error.
    assert cli.main(["export", "--out", str(out), "--export-key-file", str(key)]) == 2


def test_cli_provenance_and_usage(research, capsys):
    from services.research import __main__ as cli

    _a, b = _make_repo()
    assert cli.main(["provenance", PID, b, "main.py", "--json"]) == 0
    text = capsys.readouterr().out   # structlog may print first
    out = json.loads(text[text.index('{\n  "lines"'):])
    assert out["summary"] == {"user": 2, "ai:pegasus-chat": 1}
    assert cli.main(["provenance", PID, "HEAD", "main.py"]) == 0
    assert cli.main(["provenance", PID, "--output=x", "main.py"]) == 2
    assert cli.main(["provenance", PID, b, "../etc/passwd"]) == 2
    assert cli.main(["provenance", PID, "0" * 40, "main.py"]) == 1
    assert cli.main(["nonsense"]) == 2
    assert cli.main(["export"]) == 2  # --out is required


# --- endpoint ------------------------------------------------------------------


def test_export_endpoint_auth_inbox_and_output(research, monkeypatch):
    r = research
    from routers import research_export

    reader, events, _ = _basic(r)
    monkeypatch.setattr(r.mods["events"], "iter_events", lambda **kw: iter(list(events)))
    monkeypatch.setattr(r.mods["events"], "wait_written", lambda timeout=5.0: True)
    monkeypatch.setenv("STUDY_EXPORT_KEY", "endpoint-key-0123456789")
    monkeypatch.setattr(r.export, "GitCodeStateReader", lambda: reader)
    allow = {"ok": False}
    monkeypatch.setattr(r.mods["loopback_auth"], "internal_request_authorized",
                        lambda request, **kw: allow["ok"])
    app = FastAPI()
    app.include_router(research_export.router)
    c = TestClient(app)

    # Research mode off: 404 before authorisation, so no token file appears
    # (the auth check would create ~/.studio/research/.export-token).
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    allow["ok"] = True
    assert c.post("/api/research/export", json={}).status_code == 404
    assert not (r.home / ".studio" / "research" / ".export-token").exists()
    assert not (r.home / ".studio" / "research").exists()
    allow["ok"] = False
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "1")

    assert c.post("/api/research/export", json={}).status_code == 403
    allow["ok"] = True
    rconfig = r.mods["config"]
    inbox = rconfig.inbox_dir()
    os.makedirs(inbox, exist_ok=True)
    with open(os.path.join(inbox, "bot.jsonl"), "w") as fh:
        fh.write(json.dumps({"route": "chat", "request_id": "req-1", "response": "x"}) + "\n")
    outside = r.tmp / "outside.jsonl"
    outside.write_text("{}\n")
    os.symlink(outside, os.path.join(inbox, "link.jsonl"))
    for bad in (["../outside.jsonl"], [str(outside)], ["link.jsonl"], ["bot.txt"], [".x.jsonl"]):
        resp = c.post("/api/research/export", json={"bot_jsonl": bad})
        assert resp.status_code in (400, 404), (bad, resp.status_code)
    assert c.post("/api/research/export", json={"bot_jsonl": ["missing.jsonl"]}).status_code == 404
    assert c.post("/api/research/export", json={"evil": 1}).status_code == 422
    assert c.post("/api/research/export", json={"bot_tz": "Mars/X"}).status_code == 400

    resp = c.post("/api/research/export", json={"bot_jsonl": ["bot.jsonl"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["events"] == len(events) and body["leak_scan_passed"] is True
    # Relative to the research root: the absolute path would expose $HOME.
    rel = body["path"]
    assert not os.path.isabs(rel) and str(r.home) not in rel
    assert os.path.dirname(rel) == "exports" and not rel.endswith(".partial")
    path = os.path.join(rconfig.research_root(), rel)
    assert os.path.dirname(path) == rconfig.exports_dir()
    assert os.path.isfile(os.path.join(path, "LinkTables", "X-Request.csv"))
    assert (os.stat(path).st_mode & 0o777) == 0o700


# --- history: restore window + X-History.Restore --------------------------------


def test_restore_window_keywords_follow_the_ledger(research, monkeypatch):
    from routers import history
    from services.change_tracking import ledger as ledger_mod

    seen: list[dict] = []

    class V2:
        @contextmanager
        def window(self, paths=None, *, actor, actor_source="explicit", session_id=None,
                   all_projects=False, conversation_id=None, operation=None, detail=None):
            seen.append({"operation": operation, "detail": detail})
            yield

    class V1:
        @contextmanager
        def window(self, paths=None, *, actor, actor_source="explicit", session_id=None,
                   all_projects=False):
            seen.append({"v1": True})
            yield

    class Liar:
        """Declares the keywords but raises TypeError for them (wrapper drift)."""

        def window(self, paths=None, *, actor, actor_source="explicit", operation=None,
                   detail=None):
            if operation is not None:
                raise TypeError("unexpected keyword")
            seen.append({"fallback": True})
            return contextmanager(lambda: (yield))()

    for led, expect in ((V2(), {"operation": "restore", "detail": "f" * 40}),
                        (V1(), {"v1": True}), (Liar(), {"fallback": True})):
        seen.clear()
        monkeypatch.setattr(ledger_mod, "ledger", led)
        with history._restore_window("/x/y", "f" * 40):
            pass
        assert seen == [expect]


def test_restore_emits_history_restore_and_never_raises(research, monkeypatch):
    from routers import history

    events = r_events = research.mods["events"]
    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(r_events, "emit", lambda t, **kw: emitted.append((t, kw)) or "id")
    a, _b = _make_repo()
    app = FastAPI()
    app.include_router(history.router)
    c = TestClient(app)
    resp = c.post(f"/api/history/{PID}/restore", json={"path": "main.py", "rev": a})
    assert resp.status_code == 200, resp.text
    assert (research.home / "workflows" / PID / "main.py").read_bytes() == b"a = 1\nb = 2\n"
    assert emitted == [("X-History.Restore", {
        "source": "files", "initiator": "UserDirectAction", "actor": "user",
        "actor_source": "explicit", "project_id": PID, "path": "main.py",
        "payload": {"source_commit": a, "bytes": len(b"a = 1\nb = 2\n")}})]

    def boom(*a, **k):
        raise RuntimeError("writer gone")

    monkeypatch.setattr(events, "emit", boom)
    assert c.post(f"/api/history/{PID}/restore",
                  json={"path": "main.py", "rev": a}).status_code == 200


# --- review fixes: pseudonyms in text, file names, enum, contact ----------------


def test_raw_project_ids_are_pseudonymised_inside_payload_strings(research, tmp_path):
    """A project folder name next to its pseudonymised ProjectID would undo
    the pseudonym: every raw id is replaced inside payload strings too."""
    r = research
    reader, events, _ = _basic(r)
    home = str(r.home)
    events += [
        ev(20, "X-Chat.ToolResult", 4000, source="chat", project_id=PID,
           payload={"applied_paths": [f"{PID}/util.py", "lab2/main.py"],
                    "args": {"path": f"workflows/{PID}/util.py"},
                    "result": f"wrote {home}/workflows/{PID}/util.py and lab10/x.py, {PID}.py"}),
        ev(21, "X-Workflow.RunStage", 4100, source="workflows", project_id=PID,
           payload={"stage": "plan", "detail": f"Planning {PID}."}),
        ev(22, "Compile", 4200, source="workflows", project_id=PID, compile_result="Error",
           payload={"output_tail": f"error in workflows/{PID}/wf.py"}),
        ev(23, "X-Project.Rename", 4300, project_id="lab3",
           payload={"old_project_id": "lab9", "note": "lab9 -> lab3"}),
    ]
    out = tmp_path / "o"
    run_export(r, out, events, reader)
    _, rows = read_csv(out / "MainTable.csv")
    by = {x["EventID"]: x for x in rows}
    pseudo = by[f"{20:032x}"]["ProjectID"]
    assert pseudo.startswith("proj_")
    p20 = json.loads(by[f"{20:032x}"]["X-Payload"])
    assert p20["applied_paths"][0] == f"{pseudo}/util.py"
    assert p20["applied_paths"][1] == f"{by[f'{7:032x}']['ProjectID']}/main.py"
    assert p20["args"]["path"] == f"workflows/{pseudo}/util.py"
    # Boundary-aware: lab10 and lab1.py are other names, kept.
    assert p20["result"] == f"wrote ~/workflows/{pseudo}/util.py and lab10/x.py, {PID}.py"
    assert json.loads(by[f"{21:032x}"]["X-Payload"])["detail"] == f"Planning {pseudo}."
    assert by[f"{22:032x}"]["CompileMessageData"] == f"error in workflows/{pseudo}/wf.py"
    p23 = json.loads(by[f"{23:032x}"]["X-Payload"])
    assert p23["old_project_id"].startswith("proj_")
    assert p23["note"] == f"{p23['old_project_id']} -> {by[f'{23:032x}']['ProjectID']}"
    table = (out / "MainTable.csv").read_text()
    for raw in (f"{PID}/", f"/{PID}/", "lab2/", "lab9 ", "Planning lab1"):
        assert raw not in table, raw


def test_identifier_file_names_are_rewritten_consistently(research, tmp_path):
    """CodeStateSection and the CodeStates file names get the same <user>
    rewrite, so the section still names a file on disk; ignore rules still
    see the real name."""
    r = research
    reader = FakeReader()
    c1, t1 = T(1), T(101)
    reader.add_state(c1, t1, {
        f"{USER}-notes.py".encode(): ("100644", b"x = 1\n"),
        f"docs/{USER.upper()}/a.md".encode(): ("100644", b"hi\n"),
        f"{USER}.env".encode(): ("100644", b"A=1\n"),
    })
    events = [
        # Raw path (an event written before _finalise rewrote paths) and the
        # already-rewritten form: both must come out the same.
        ev(1, "File.Create", 1000, project_id=PID, path=f"{USER}-notes.py", code_state_id=c1,
           tree_sha=t1),
        ev(2, "File.Rename", 1100, project_id=PID, path="old.md", dest_path="docs/<user>/a.md",
           code_state_id=c1, tree_sha=t1),
    ]
    out = tmp_path / "o"
    res = run_export(r, out, events, reader)
    assert res.leak_scan_passed, res.leaks
    _, rows = read_csv(out / "MainTable.csv")
    assert rows[0]["CodeStateSection"] == "<user>-notes.py"
    assert rows[1]["DestinationCodeStateSection"] == "docs/<user>/a.md"
    state = out / "CodeStates" / t1[:2] / t1
    for row, col in ((rows[0], "CodeStateSection"), (rows[1], "DestinationCodeStateSection")):
        assert (state / row[col]).is_file(), row[col]
    names = {str(p.relative_to(state)) for p in state.rglob("*") if p.is_file()}
    assert names == {"<user>-notes.py", "docs/<user>/a.md"}
    summary = json.loads((out / "X-Export.json").read_text())
    assert {"code_state": f"{t1[:2]}/{t1}", "path": "<user>.env", "reason": "secret-name"} \
        in summary["redacted"]
    assert USER not in json.dumps(summary)


def test_aborted_execution_is_error_in_main_table(research, tmp_path):
    """ProgSnap2's ExecutionResult enum has no extension: X-Aborted (kept in
    events.db) is exported as Error with the detail in X-Payload."""
    r = research
    reader, events, _ = _basic(r)
    events += [
        ev(30, "Run.Program", 5000, source="notebook", execution_id="m-1",
           execution_result="X-Aborted", payload={"X-ExecutionKind": "notebook-cell"}),
        ev(31, "Run.Program", 5100, source="notebook", execution_id="m-2",
           execution_result="Success", payload={"X-ExecutionKind": "notebook-cell"}),
    ]
    out = tmp_path / "o"
    run_export(r, out, events, reader)
    _, rows = read_csv(out / "MainTable.csv")
    by = {x["EventID"]: x for x in rows}
    assert by[f"{30:032x}"]["ExecutionResult"] == "Error"
    assert json.loads(by[f"{30:032x}"]["X-Payload"])["status"] == "aborted"
    assert by[f"{31:032x}"]["ExecutionResult"] == "Success"
    assert "status" not in json.loads(by[f"{31:032x}"]["X-Payload"] or "{}")
    assert {x["ExecutionResult"] for x in rows} <= {"", "Success", "Timeout", "Error", "TestFailed"}
    assert "X-Aborted" not in (out / "README.txt").read_text()


def test_readme_contact_from_options_env_or_placeholder(research, tmp_path, monkeypatch, capsys):
    r = research
    reader, events, _ = _basic(r)
    monkeypatch.delenv("STUDY_CONTACT_NAME", raising=False)
    monkeypatch.delenv("STUDY_CONTACT_EMAIL", raising=False)

    res = run_export(r, tmp_path / "a", events, reader)
    readme = (tmp_path / "a" / "README.txt").read_text()
    assert "Contact: <PLACEHOLDER: contact name> <PLACEHOLDER: contact email>" in readme
    assert res.contact_placeholder is True

    res = run_export(r, tmp_path / "b", events, reader, contact_name="Dr. Study Lead",
                     contact_email="study-lead@uni.example.edu")
    readme = (tmp_path / "b" / "README.txt").read_text()
    assert "Contact: Dr. Study Lead study-lead@uni.example.edu" in readme
    # The operator's own address is not a leak.
    assert res.contact_placeholder is False and res.leak_scan_passed, res.leaks

    monkeypatch.setenv("STUDY_CONTACT_NAME", "Env Lead")
    monkeypatch.setenv("STUDY_CONTACT_EMAIL", "env-lead@uni.example.edu")
    run_export(r, tmp_path / "c", events, reader)
    assert "Contact: Env Lead env-lead@uni.example.edu" in (tmp_path / "c" / "README.txt").read_text()

    # CLI options win over the environment; without either, a warning.
    from services.research import __main__ as cli

    monkeypatch.setattr(r.mods["events"], "iter_events", lambda **kw: iter(list(events)))
    monkeypatch.setattr(r.export, "GitCodeStateReader", lambda: reader)
    key = tmp_path / "key"
    key.write_bytes(KEY)
    assert cli.main(["export", "--out", str(tmp_path / "d"), "--export-key-file", str(key),
                     "--contact-name", "Cli Lead", "--contact-email", "cli@uni.example.edu"]) == 0
    assert "Contact: Cli Lead cli@uni.example.edu" in (tmp_path / "d" / "README.txt").read_text()
    assert "placeholder contact" not in capsys.readouterr().err
    monkeypatch.delenv("STUDY_CONTACT_NAME")
    monkeypatch.delenv("STUDY_CONTACT_EMAIL")
    assert cli.main(["export", "--out", str(tmp_path / "e"), "--export-key-file", str(key)]) == 0
    assert "warning: README.txt has a placeholder contact" in capsys.readouterr().err


def test_export_endpoint_reports_a_failed_scan_as_partial(research, monkeypatch):
    r = research
    from routers import research_export

    reader = FakeReader()
    reader.add_state(T(1), T(101), {b"notes.py": ("100644", f"# by {USER}\n".encode())})
    events = [ev(1, "File.Create", 1000, project_id=PID, path="notes.py", code_state_id=T(1))]
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "1")
    monkeypatch.setattr(r.mods["events"], "iter_events", lambda **kw: iter(list(events)))
    monkeypatch.setattr(r.mods["events"], "wait_written", lambda timeout=5.0: True)
    monkeypatch.setenv("STUDY_EXPORT_KEY", "endpoint-key-0123456789")
    monkeypatch.setattr(r.export, "GitCodeStateReader", lambda: reader)
    # Code redaction cannot be turned off over HTTP: make the scan fail.
    real_find = r.mods["redact"].find_leaks
    monkeypatch.setattr(r.mods["redact"], "find_leaks",
                        lambda s, idents, home: real_find(s, idents, home) or
                        (["planted"] if "notes.py" in s else []))
    monkeypatch.setattr(r.mods["loopback_auth"], "internal_request_authorized",
                        lambda request, **kw: True)
    app = FastAPI()
    app.include_router(research_export.router)
    body = TestClient(app).post("/api/research/export", json={}).json()
    assert body["leak_scan_passed"] is False and body["leaks"] >= 1
    assert body["path"].startswith("exports/") and body["path"].endswith(".partial")
    root = r.mods["config"].research_root()
    assert os.path.isdir(os.path.join(root, body["path"]))
    assert not os.path.exists(os.path.join(root, body["path"][: -len(".partial")]))
