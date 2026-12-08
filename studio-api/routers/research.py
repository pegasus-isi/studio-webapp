"""Research instrument endpoints (``/api/research``).

* ``GET /status`` — always 200; what is on and whether consent is recorded.
* ``POST /consent`` — grant / withdraw (409 when research mode is off). A
  grant must come from a Studio page (``Sec-Fetch-Site: same-origin``).
* ``GET /events`` — this participant's own events (404 when research is off).
* ``POST /ingest`` — loopback + token only: notebook cell executions from the
  Jupyter server's websocket recorder.
* ``POST /client-events`` — browser-callable editor events, off by default
  (``STUDIO_RESEARCH_EDITOR_EVENTS=1``), whitelisted types and keys only.

Every write here only validates and calls ``events.emit`` (which never blocks);
nothing opens a file a client names. With research mode off every endpoint
answers without creating anything under ``~/.studio/research``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import posixpath
import re
from typing import Any, Literal

import structlog
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

import loopback_auth
from services.change_tracking import config as ct_config
from services.research import config, consent, events, identity, redact

log = structlog.get_logger()

router = APIRouter(prefix="/api/research", tags=["research"])

_MAX_INGEST_BODY = 512 * 1024
_MAX_CLIENT_BODY = 32 * 1024
_MAX_LIST = 500
_MAX_PATH_LEN = 4096
_TYPE_RE = re.compile(r"^(?:X-)?[A-Z][A-Za-z0-9]*(?:\.[A-Za-z0-9]+)*$")
_ID_VALUE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

_EXEC_RESULT = {"ok": "Success", "error": "Error", "aborted": "X-Aborted"}

#: X-Editor.* event types and the payload keys each may carry. Anything else
#: a client sends is dropped: the browser is not trusted to decide what is
#: recorded, and none of these keys can hold free text.
_EDITOR_KEYS: dict[str, frozenset[str]] = {
    "X-Editor.Open": frozenset({"editor", "lines", "length"}),
    "X-Editor.Close": frozenset({"editor", "lines", "length", "duration_ms"}),
    "X-Editor.Focus": frozenset({"editor", "cell_id", "cell_type"}),
    "X-Editor.Blur": frozenset({"editor", "cell_id", "cell_type", "duration_ms"}),
    "X-Editor.Change": frozenset({"editor", "n_changes", "chars_added", "chars_removed",
                                  "lines", "length", "cell_id", "cell_type", "duration_ms"}),
    "X-Editor.Paste": frozenset({"editor", "length", "lines", "cell_id", "cell_type"}),
    "X-Editor.NotebookChange": frozenset({"editor", "n_changes", "chars_added",
                                          "chars_removed", "lines", "cell_id", "cell_type",
                                          "duration_ms"}),
}


# --- status / consent / listing ------------------------------------------------------


def _consent_view() -> dict[str, Any] | None:
    rec = consent.read()
    if rec is None:
        return None
    return {"status": rec.status, "protocol_version": rec.protocol_version,
            "recorded_at": rec.recorded_at}


@router.get("/status")
async def status() -> dict[str, Any]:
    mode = config.research_mode()
    return {
        "research_mode": mode,
        "active": events.active(),
        # No consent read and no salt file when research mode is off.
        "consent": _consent_view() if mode else None,
        "participant_id": identity.participant_id() if mode else None,
        "session_id": identity.session_id(),
        "study_id": config.study_id(),
        "sources": sorted(s for s in events.SOURCES if config.source_enabled(s)) if mode else [],
        "queue": events.stats(),
    }


class ConsentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["grant", "withdraw"]
    protocol_version: str | None = Field(default=None, max_length=128)


@router.post("/consent")
async def set_consent(body: ConsentBody, request: Request) -> dict[str, Any]:
    if not config.research_mode():
        raise HTTPException(status_code=409, detail="Research mode is off")
    # CrossOriginWriteMiddleware lets a request with no Origin through (curl,
    # the MCP client), and so would anything running as the user — the AI's
    # run_command included, which must not be able to consent on the
    # participant's behalf. Only a browser sets Sec-Fetch-Site, and a page
    # cannot forge it, so "same-origin" means a Studio page the participant
    # clicked in. Withdrawing stays open to every caller; the operator path
    # for a grant is `python -m services.research consent grant`.
    if body.action == "grant" and request.headers.get("sec-fetch-site") != "same-origin":
        log.info("research_consent_grant_rejected",
                 sec_fetch_site=(request.headers.get("sec-fetch-site") or "")[:32])
        raise HTTPException(status_code=403, detail="Consent must be granted from Studio")
    try:
        if body.action == "grant":
            await asyncio.to_thread(consent.grant, protocol_version=body.protocol_version)
        else:
            await asyncio.to_thread(consent.withdraw)
    except OSError as exc:
        log.warning("research_consent_write_failed", error=type(exc).__name__)
        raise HTTPException(status_code=500, detail="Could not record consent")
    return {"consent": _consent_view(), "active": events.active()}


@router.get("/events")
async def list_events(
    project_id: str | None = Query(default=None, max_length=100),
    event_type: str | None = Query(default=None, alias="type", max_length=128),
    limit: int = Query(default=100, ge=1, le=_MAX_LIST),
    after_seq: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    if not config.research_mode():
        raise HTTPException(status_code=404, detail="Research mode is off")
    if project_id is not None and not ct_config.valid_project_id(project_id):
        raise HTTPException(status_code=400, detail="Invalid project id")
    if event_type is not None and not _TYPE_RE.fullmatch(event_type):
        raise HTTPException(status_code=400, detail="Invalid event type")
    pid = identity.participant_id()

    def read() -> list[dict[str, Any]]:
        return list(events.iter_events(
            participant_id=pid, project_id=project_id,
            event_types=[event_type] if event_type else None, after_seq=after_seq, limit=limit,
        ))

    try:
        rows = await asyncio.to_thread(read)
    except Exception as exc:  # noqa: BLE001 — sqlite errors: say little
        log.warning("research_events_read_failed", error=type(exc).__name__)
        raise HTTPException(status_code=500, detail="Could not read events")
    return {"participant_id": pid, "events": rows}


# --- ingest (Jupyter recorder) -------------------------------------------------------


class IngestEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["Run.Program"]
    kind: Literal["notebook-cell"]
    ts_ms: int = Field(ge=0)
    started_ms: int | None = Field(default=None, ge=0)
    msg_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    kernel_id: str | None = Field(default=None, max_length=64)
    session: str | None = Field(default=None, max_length=128)
    cell_id: str | None = Field(default=None, max_length=128)
    execution_count: int | None = None
    status: Literal["ok", "error", "aborted"]
    notebook_path: str | None = Field(default=None, max_length=4096)
    code: str | None = Field(default=None, max_length=65536)
    ename: str | None = Field(default=None, max_length=256)
    evalue: str | None = Field(default=None, max_length=4096)


class IngestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    events: list[IngestEvent] = Field(min_length=1, max_length=50)


def _hash(value: str | None) -> str | None:
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _notebook_location(nb: str | None) -> tuple[str | None, str | None, str | None]:
    """(project_id, project-rel path, display path). Never opens the file."""
    if not nb or "\x00" in nb or not os.path.isabs(nb):
        return None, None, None
    try:
        split = ct_config.split_project_path(nb)
    except (OSError, ValueError):
        split = None
    if split is not None and split[1]:
        return split[0], split[1], split[1]
    return None, None, redact.path(nb)


def _emit_ingest(ev: IngestEvent) -> None:
    project_id, rel, shown = _notebook_location(ev.notebook_path)
    duration = (ev.ts_ms - ev.started_ms) if ev.started_ms is not None else None
    events.emit(
        "Run.Program",
        source="notebook",
        ts=ev.ts_ms / 1000.0,
        client_ts=ev.started_ms / 1000.0 if ev.started_ms is not None else None,
        initiator="UserDirectAction",
        actor="user",
        actor_source="hook",
        project_id=project_id,
        path=rel,
        execution_id=ev.msg_id,
        execution_result=_EXEC_RESULT[ev.status],
        payload={
            "X-ExecutionKind": "notebook-cell",
            "cell_id": ev.cell_id,
            "execution_count": ev.execution_count,
            "notebook": shown,
            "code": redact.content(ev.code),
            "ename": ev.ename,
            "evalue": ev.evalue,
            "duration_ms": duration if duration is None or duration >= 0 else None,
            "kernel_session_hash": _hash(ev.session or ev.kernel_id),
        },
    )


@router.post("/ingest", status_code=204)
async def ingest(request: Request) -> Response:
    # Before auth: with research off, deriving the token would create a file
    # under ~/.studio/research — the off switch must leave no trace.
    if not config.research_mode():
        return Response(status_code=204)
    if not loopback_auth.internal_request_authorized(
        request, token_header="x-studio-research", expected_token=config.ingest_token,
        log_event="research_ingest_rejected",
    ):
        raise HTTPException(status_code=403, detail="Forbidden")
    raw = await loopback_auth.read_limited_body(request, _MAX_INGEST_BODY)
    try:
        body = IngestBody.model_validate(json.loads(raw or b"null"))
    except (ValueError, ValidationError):
        raise HTTPException(status_code=422, detail="Invalid ingest body")
    if not events.source_active("notebook"):
        return Response(status_code=204)
    for ev in body.events:
        _emit_ingest(ev)
    return Response(status_code=204)


# --- client events (browser) ------------------------------------------------------------


def _clean_rel_path(path: str) -> str | None:
    """history._clean_rel_path's textual checks, re-implemented: None = bad."""
    if not path or len(path) > _MAX_PATH_LEN or "\x00" in path:
        return None
    if path.startswith(("/", "\\")):
        return None
    if any(part == ".." for part in re.split(r"[\\/]", path)):
        return None
    if posixpath.normpath(path) != path or path == ".":
        return None
    if ct_config.is_ignored(path):
        return None
    return path


def _clean_value(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if 0 <= value <= 10**12 else None
    if isinstance(value, str) and _ID_VALUE_RE.fullmatch(value):
        return value
    return None


def _parse_client_event(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("event must be an object")
    etype = raw.get("type")
    if etype not in _EDITOR_KEYS:
        raise ValueError("type")
    ts = raw.get("client_ts_ms")
    if isinstance(ts, bool) or not isinstance(ts, int) or ts < 0:
        raise ValueError("client_ts_ms")
    project_id = raw.get("project_id")
    if project_id is not None and (
        not isinstance(project_id, str) or not ct_config.valid_project_id(project_id)
    ):
        raise ValueError("project_id")
    path = raw.get("path")
    if path is not None:
        if not isinstance(path, str) or project_id is None:
            raise ValueError("path")
        path = _clean_rel_path(path)
        if path is None:
            raise ValueError("path")
    allowed = _EDITOR_KEYS[etype]
    payload = {}
    for key, value in raw.items():
        if key in allowed:
            v = _clean_value(value)
            if v is not None:
                payload[key] = v
    return {"type": etype, "client_ts_ms": ts, "project_id": project_id, "path": path,
            "payload": payload}


@router.post("/client-events", status_code=204)
async def client_events(request: Request) -> Response:
    if not events.source_active("editor"):
        return Response(status_code=204)
    raw = await loopback_auth.read_limited_body(request, _MAX_CLIENT_BODY)
    try:
        body = json.loads(raw or b"null")
        if not isinstance(body, dict) or set(body) - {"events"}:
            raise ValueError("body")
        items = body.get("events")
        if not isinstance(items, list) or not 1 <= len(items) <= 20:
            raise ValueError("events")
        parsed = [_parse_client_event(e) for e in items]
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid client events")
    for ev in parsed:
        events.emit(
            ev["type"], source="editor", client_ts=ev["client_ts_ms"] / 1000.0,
            initiator="UserDirectAction", actor="user", actor_source="explicit",
            project_id=ev["project_id"], path=ev["path"], payload=ev["payload"],
        )
    return Response(status_code=204)
