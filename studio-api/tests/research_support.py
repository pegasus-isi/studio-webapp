"""Shared helpers for the research-instrument test modules
(``test_change_tracking_research_*.py``).

Not a test module (no ``test_`` prefix), so pytest does not collect it. It
imports the research package lazily: every research module calls
``pytest.importorskip`` first, so importing this file never fails on a
checkout without ``services.research``.

Identifiers are realistic but fake: the raw username ``alice-rawname``, an
email at example.com, AWS's documented example key, a dummy PEM block.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable

import pytest

STUDIO_API = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "research"

RAW_USER = "alice-rawname"
EMAIL = "alice@example.com"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
SK_ANT = "sk-ant-api03-" + "Zx9" * 12 + "AA"
SK_OPENAI = "sk-proj-" + "aB3d" * 10
GHP = "ghp_" + "a1B2c3D4e5" * 3 + "F6g7H8"
PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun\n"
    "VTLw7onLRnrq0/IzW7yWR7QkrmBL7jTKEn5u+qKhbwKfBstIs+bMY2Zkp18gnTxK\n"
    "-----END RSA PRIVATE KEY-----\n"
)
PEM_BODY_LINE = "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun"

STUDY_SALT = "test-study-salt-0001"

#: What a browser sends on a request from a Studio page; a consent grant over
#: HTTP requires it (routers/research.py).
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}

#: Strings that must never appear in anything research writes for export.
FORBIDDEN = (RAW_USER, EMAIL, AWS_KEY, SK_ANT, SK_OPENAI, GHP, PEM_BODY_LINE,
             "BEGIN RSA PRIVATE KEY")


# --------------------------------------------------------------------------- env


def reset_research() -> None:
    """Stop any writer and clear process-wide research state."""
    try:
        from services.research import events
    except Exception:
        return
    events._reset_for_tests()
    # Identity/consent may memoise (participant id, consent record); clear
    # any functools caches so a test's env is what the next call sees.
    for modname in ("services.research.identity", "services.research.consent",
                    "services.research.config"):
        mod = sys.modules.get(modname)
        if mod is None:
            continue
        for value in list(vars(mod).values()):
            clear = getattr(value, "cache_clear", None)
            if callable(clear):
                try:
                    clear()
                except Exception:
                    pass


def set_research_env(monkeypatch, home: Path, **extra: str) -> None:
    for var in ("STUDY_PARTICIPANT_ID", "STUDY_EXPORT_KEY", "STUDY_ID",
                "STUDIO_INTERNAL_SECRET", "STUDIO_AUTH_TOKEN",
                "STUDIO_RESEARCH_SOURCES", "STUDIO_RESEARCH_EDITOR_EVENTS",
                "STUDIO_RESEARCH_TERMINAL_EVENTS", "STUDIO_RESEARCH_CAPTURE_TEXT",
                "STUDIO_RESEARCH_QUEUE_MAX", "STUDIO_RESEARCH_QUIET_S",
                "STUDIO_RESEARCH_ATTRIBUTION_GRACE_S", "STUDIO_RESEARCH_CAPTURE_MAX_BYTES",
                "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        monkeypatch.delenv(var, raising=False)
    env = {
        "HOME": str(home),
        "STUDIO_WORKSPACE_DIR": str(home),
        "STUDIO_RESEARCH_MODE": "1",
        "STUDY_SALT": STUDY_SALT,
        "JUPYTERHUB_USER": RAW_USER,
        # Stoplisted login names: the developer's own $USER must not decide
        # what the redactor rewrites in these tests.
        "USER": "studio",
        "LOGNAME": "studio",
        "LNAME": "studio",
        "USERNAME": "studio",
        **extra,
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)


@pytest.fixture
def research_home(tmp_path, monkeypatch):
    """Research mode on, no consent yet, writer not started; yields $HOME."""
    home = Path(os.path.realpath(tmp_path)) / "home"
    (home / "workflows").mkdir(parents=True)
    set_research_env(monkeypatch, home)
    reset_research()
    yield home
    reset_research()


@pytest.fixture
def research_on(research_home):
    """Research mode on, consent granted, writer running; yields $HOME."""
    from services.research import consent, events

    events.start()
    consent.grant()
    assert wait_for(events.active, timeout=5), "research events never became active"
    yield research_home
    events.stop()


# --------------------------------------------------------------------------- waiting


def wait_for(cond: Callable[[], Any], timeout: float = 20.0, interval: float = 0.05,
             msg: str = "") -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        last = cond()
        if last:
            return last
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s: {msg} (last={last!r})")
        time.sleep(interval)


def rows(**filters: Any) -> list[dict[str, Any]]:
    """Every stored event (after the queue has drained), oldest first."""
    from services.research import events

    events.wait_written(10.0)
    return list(events.iter_events(**filters))


def of_type(evs: Iterable[dict[str, Any]], *types: str) -> list[dict[str, Any]]:
    return [e for e in evs if e["event_type"] in types]


def wait_rows(pred: Callable[[list[dict[str, Any]]], Any], timeout: float = 20.0,
              msg: str = "", **filters: Any) -> Any:
    return wait_for(lambda: pred(rows(**filters)), timeout=timeout, msg=msg)


def payload(ev: dict[str, Any]) -> dict[str, Any]:
    p = ev.get("payload")
    if isinstance(p, str):  # iter_events decodes it; tolerate raw JSON anyway
        p = json.loads(p)
    return p or {}


def events_list(body: Any) -> list[dict[str, Any]]:
    """GET /api/research/events returns a list or {"events": [...]}."""
    if isinstance(body, dict):
        body = body.get("events", [])
    assert isinstance(body, list), body
    return body


# --------------------------------------------------------------------------- export


def run_cli(*args: str, env: dict[str, str] | None = None,
            timeout: float = 120.0) -> subprocess.CompletedProcess:
    """``python -m services.research …`` as a researcher would run it."""
    full_env = dict(os.environ)
    full_env.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "services.research", *args],
        cwd=str(STUDIO_API), env=full_env, capture_output=True, text=True,
        timeout=timeout,
    )


def read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        data = list(reader)
        return list(reader.fieldnames or []), data


def metadata(out: Path) -> dict[str, str]:
    header, data = read_csv(out / "DatasetMetadata.csv")
    assert header == ["Property", "Value"], header
    return {r["Property"]: r["Value"] for r in data}


def all_output_text(out: Path) -> list[tuple[Path, str]]:
    found = []
    for p in sorted(out.rglob("*")):
        if p.is_file() and not p.is_symlink():
            found.append((p, p.read_bytes().decode("utf-8", errors="replace")))
    return found


def assert_no_leaks(out: Path, extra: Iterable[str] = ()) -> None:
    needles = [*FORBIDDEN, *extra]
    hits = []
    for p, text in all_output_text(out):
        for n in needles:
            if n and n in text:
                hits.append((str(p.relative_to(out)), n))
        for n in needles:
            if n and n in str(p.relative_to(out)):
                hits.append((str(p.relative_to(out)), f"name:{n}"))
    assert hits == [], hits


MAIN_TABLE_COLUMNS = [
    "EventType", "EventID", "Order", "SubjectID", "ToolInstances", "CodeStateID",
    "CodeStateSection", "DestinationCodeStateSection", "ServerTimestamp",
    "ServerTimezone", "ClientTimestamp", "ClientTimezone", "SessionID", "ProjectID",
    "ParentEventID", "EventInitiator", "EditType", "CompileResult",
    "CompileMessageType", "CompileMessageData", "ExecutionID", "ExecutionResult",
    "X-Source", "X-Actor", "X-ActorSource", "X-RequestID", "X-ConversationID",
    "X-ExecutionKind", "X-Observed", "X-Captured", "X-FsEventCount",
    "X-ObservedFirstTimestamp", "X-RestoreSourceCodeStateID", "X-EmittedTimestamp",
    "X-StudyID", "X-Payload",
]

FILE_EVENT_TYPES = ("File.Create", "File.Edit", "File.Delete", "File.Rename")


def code_state_dir(out: Path, code_state_id: str) -> Path:
    return out / "CodeStates" / code_state_id


def ordered(table: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(table, key=lambda r: (r["SubjectID"], int(r["Order"])))


# --------------------------------------------------------------------------- chat


def tool_call(call_id: str, name: str, **arguments: Any) -> dict[str, Any]:
    return {"id": call_id, "name": name, "arguments": arguments}


def scripted_dispatch(rounds: list[dict[str, Any]], *, delay: float = 0.0):
    """A stand-in for ``routers.chat._openai_dispatch``: round i answers the
    i-th model call (the last round repeats). ``delay`` is model latency
    before every round but the first, which also keeps successive tool
    writes of one path more than a quiet window apart."""
    import asyncio

    state = {"n": 0}

    async def fake(*_a: Any, **_k: Any):
        i = state["n"]
        state["n"] += 1
        if delay and i:
            await asyncio.sleep(delay)
        r = rounds[min(i, len(rounds) - 1)]
        if r.get("content"):
            yield {"type": "text", "text": r["content"]}
        yield {"type": "result", "result": {
            "content": r.get("content", ""),
            "tool_calls": r.get("tool_calls", []),
            "usage": {"input": 11, "output": 7},
        }}

    fake.state = state  # type: ignore[attr-defined]
    return fake


def chat_turn(c, text: str, *, request_id: str, conversation_id: str) -> str:
    r = c.post("/api/chat/stream", json={
        "messages": [{"role": "user", "content": text}],
        "request_id": request_id,
        "conversation_id": conversation_id,
    })
    assert r.status_code == 200, r.text
    assert '"error"' not in r.text, r.text
    return r.text


def no_command_approval(c) -> None:
    r = c.put("/api/chat/command-approval", json={"require_approval": False})
    assert r.status_code == 200, r.text
