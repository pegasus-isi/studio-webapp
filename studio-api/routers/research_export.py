"""POST /api/research/export: write a ProgSnap2 export from inside the container.

Internal-only, like the history claim endpoint: loopback peer, no forwarded
headers (nginx relays every browser request from loopback too), the
``X-Studio-Internal`` secret when one is set, and a token from a 0600 file
under ``~/.studio/research`` (``X-Studio-Export``). A browser page cannot reach
it; a researcher with a shell in the container can (``curl`` on loopback), and
so can anything else running as the user — the same known limitation as the
claim token.

The caller names nothing on disk: bot JSONL inputs are basenames that must
exist directly in ``config.inbox_dir()``, and the output always goes to a new
``config.exports_dir()/<UTC stamp>-<random>/`` (``….partial`` when the leak
scan failed). One export runs at a time; with research mode off it is a 404.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import secrets
import stat
import time
from datetime import datetime, timezone
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

log = structlog.get_logger()

router = APIRouter(prefix="/api/research", tags=["research"])

_MAX_BODY = 16 * 1024
_INBOX_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.jsonl$")
_lock = asyncio.Lock()


def _mod(name: str) -> Any:
    return importlib.import_module(name)


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_jsonl: list[str] = Field(default_factory=list, max_length=20)
    include_provenance: bool = False
    since: str | None = Field(default=None, max_length=64)
    until: str | None = Field(default=None, max_length=64)
    bot_tz: str = Field(default="UTC", max_length=64)
    no_text: bool = False


def _iso_ms(value: str | None, name: str) -> int | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {name}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _inbox_file(inbox: str, name: str) -> str:
    """A regular file directly in the inbox, by basename only."""
    if not _INBOX_NAME_RE.match(name) or name.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid bot_jsonl name")
    path = os.path.join(inbox, name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="bot_jsonl file not in the inbox")
    if not stat.S_ISREG(st.st_mode):
        # A symlink in the inbox could point anywhere the user can read.
        raise HTTPException(status_code=400, detail="bot_jsonl must be a regular file")
    return path


def _authorized(request: Request) -> bool:
    try:
        loopback_auth = _mod("loopback_auth")
        rconfig = _mod("services.research.config")
        return bool(loopback_auth.internal_request_authorized(
            request, token_header="x-studio-export", expected_token=rconfig.export_token,
            log_event="research_export_rejected",
        ))
    except Exception as exc:  # noqa: BLE001 — fail closed
        log.warning("research_export_auth_unavailable", error=type(exc).__name__)
        return False


async def _read_body(request: Request) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _MAX_BODY:
            raise HTTPException(status_code=413, detail="Body too large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/export")
async def research_export(request: Request) -> dict[str, Any]:
    # Before auth, like /ingest: checking the token creates the 0600 token
    # file, and with research mode off nothing may appear under
    # ~/.studio/research.
    if not _mod("services.research.config").research_mode():
        raise HTTPException(status_code=404, detail="Research mode is off")
    # Auth before the body is even read: an unauthorized caller learns nothing.
    if not _authorized(request):
        raise HTTPException(status_code=403, detail="Forbidden")
    raw = await _read_body(request)
    try:
        body = ExportRequest.model_validate(json.loads(raw or b"{}"))
    except (ValueError, ValidationError):
        raise HTTPException(status_code=422, detail="Invalid export body")

    rconfig = _mod("services.research.config")
    export = _mod("services.research.export")
    botjoin = _mod("services.research.botjoin")
    try:
        botjoin.resolve_tz(body.bot_tz)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid bot_tz")
    since_ms, until_ms = _iso_ms(body.since, "since"), _iso_ms(body.until, "until")
    inbox = rconfig.inbox_dir()
    bot_files = [(None, _inbox_file(inbox, n)) for n in body.bot_jsonl]

    if _lock.locked():
        raise HTTPException(status_code=409, detail="An export is already running")
    async with _lock:
        try:
            events_mod = _mod("services.research.events")
            # Drain what is queued, so the export includes everything emitted
            # before this request.
            await asyncio.to_thread(events_mod.wait_written)
        except Exception as exc:  # noqa: BLE001 — export what is on disk
            log.info("research_export_wait_skipped", error=type(exc).__name__)

        root = rconfig.exports_dir()
        os.makedirs(root, mode=0o700, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        out = os.path.join(root, f"{stamp}-{secrets.token_hex(4)}")
        options = export.ExportOptions(
            since_ms=since_ms, until_ms=until_ms, bot_jsonl=bot_files, bot_tz=body.bot_tz,
            include_provenance=body.include_provenance, no_text=body.no_text,
        )
        try:
            result = await asyncio.to_thread(export.run, out, options=options)
        except export.ExportError as exc:
            log.warning("research_export_failed", error=str(exc)[:200])
            raise HTTPException(status_code=400, detail="Export failed")
        except Exception as exc:  # noqa: BLE001 — never leak paths or stack traces
            log.error("research_export_failed", error=type(exc).__name__)
            raise HTTPException(status_code=500, detail="Export failed")
    log.info("research_export_done", events=result.events, leaks=len(result.leaks))
    return {
        # Relative to the research root ("exports/<name>", or
        # "exports/<name>.partial" when the leak scan failed): the absolute
        # path would hand out $HOME, which may hold the user name.
        "path": os.path.relpath(result.path, rconfig.research_root()),
        "events": result.events,
        "code_states": result.code_states,
        "bot_rows": result.bot_rows,
        "leak_scan_passed": result.leak_scan_passed,
        "leaks": len(result.leaks),
    }
