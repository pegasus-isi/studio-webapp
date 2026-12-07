"""The consent record: ``~/.studio/research/consent.json``.

A placeholder mechanism until the IRB protocol fixes the real one: written by
``python -m services.research consent grant|withdraw`` or
``POST /api/research/consent``. Nothing is recorded without a ``granted``
record; there is deliberately no environment variable that pretends consent.

``read()`` is on the hot path (every ``events.emit`` asks ``granted()``), so it
re-stats the file at most every 0.5 s and re-reads it only when its mtime or
size changed. A withdrawal made by another process therefore stops writes
within 0.5 s; one made in this process updates the cache first, at once.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Literal

import structlog

from . import config, identity

log = structlog.get_logger()

PLACEHOLDER_PROTOCOL = "<PLACEHOLDER: IRB protocol id>"
_RESTAT_S = 0.5
_MAX_HISTORY = 100


@dataclass(frozen=True)
class ConsentRecord:
    status: Literal["granted", "withdrawn"]
    protocol_version: str
    recorded_at: str
    participant_id: str


class _Cache:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.path: str | None = None
        self.sig: tuple[int, int] | None = None
        self.checked = 0.0
        self.record: ConsentRecord | None = None


_cache = _Cache()


def path() -> str:
    return os.path.join(config.research_root(), "consent.json")


def _parse(data: Any) -> ConsentRecord | None:
    if not isinstance(data, dict):
        return None
    status = data.get("status")
    if status not in ("granted", "withdrawn"):
        return None
    return ConsentRecord(
        status=status,
        protocol_version=str(data.get("protocol_version") or PLACEHOLDER_PROTOCOL)[:128],
        recorded_at=str(data.get("recorded_at") or ""),
        participant_id=str(data.get("participant_id") or "UNKNOWN"),
    )


def _load(p: str) -> tuple[tuple[int, int] | None, ConsentRecord | None]:
    try:
        st = os.stat(p)
    except OSError:
        return None, None
    sig = (st.st_mtime_ns, st.st_size)
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        # Unreadable or half-written by hand: not consent.
        return sig, None
    return sig, _parse(data)


def read() -> ConsentRecord | None:
    """The current record, or None. Never raises."""
    try:
        p = path()
        now = time.monotonic()
        with _cache.lock:
            if _cache.path == p and now - _cache.checked < _RESTAT_S:
                return _cache.record
            try:
                st = os.stat(p)
                sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
            except OSError:
                sig = None
            if _cache.path != p or sig != _cache.sig:
                sig, rec = _load(p) if sig is not None else (None, None)
                _cache.record = rec
                _cache.sig = sig
                _cache.path = p
            _cache.checked = now
            return _cache.record
    except Exception:  # noqa: BLE001
        log.warning("research_consent_read_failed", exc_info=True)
        return None


def granted() -> bool:
    rec = read()
    return rec is not None and rec.status == "granted"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _write(rec: ConsentRecord) -> None:
    """Atomic 0600 write; keeps a bounded history of earlier records."""
    config.ensure_root()
    p = path()
    history: list[dict[str, Any]] = []
    try:
        with open(p, encoding="utf-8") as fh:
            old = json.load(fh)
        if isinstance(old, dict):
            prev = old.get("history")
            if isinstance(prev, list):
                history = [h for h in prev if isinstance(h, dict)]
            if old.get("status") in ("granted", "withdrawn"):
                history.append({k: old.get(k) for k in
                                ("status", "protocol_version", "recorded_at", "participant_id")})
    except (OSError, ValueError):
        pass
    body = asdict(rec)
    body["history"] = history[-_MAX_HISTORY:]
    tmp = f"{p}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(body, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _set_cache(rec: ConsentRecord) -> None:
    p = path()
    with _cache.lock:
        _cache.path = p
        _cache.record = rec
        try:
            st = os.stat(p)
            _cache.sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            _cache.sig = None
        _cache.checked = time.monotonic()


def grant(*, protocol_version: str | None = None) -> ConsentRecord:
    rec = ConsentRecord(
        status="granted",
        protocol_version=(protocol_version or PLACEHOLDER_PROTOCOL)[:128],
        recorded_at=_now_iso(),
        participant_id=identity.participant_id(),
    )
    _write(rec)
    _set_cache(rec)
    log.info("research_consent_granted")
    try:
        from . import events

        events.on_consent_granted(rec)
    except Exception:  # noqa: BLE001 — the grant itself stands
        log.warning("research_consent_event_failed", exc_info=True)
    return rec


def withdraw() -> ConsentRecord:
    rec = ConsentRecord(
        status="withdrawn",
        protocol_version=(read() or ConsentRecord("withdrawn", PLACEHOLDER_PROTOCOL, "", "")
                          ).protocol_version,
        recorded_at=_now_iso(),
        participant_id=identity.participant_id(),
    )
    # Cache first: writes stop now, even if the file write below fails.
    with _cache.lock:
        _cache.path = path()
        _cache.record = rec
        _cache.checked = time.monotonic()
    _write(rec)
    _set_cache(rec)
    log.info("research_consent_withdrawn")
    return rec


def _reset_for_tests() -> None:
    with _cache.lock:
        _cache.path = None
        _cache.sig = None
        _cache.checked = 0.0
        _cache.record = None
