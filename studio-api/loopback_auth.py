"""Authorisation for local-plumbing endpoints (loopback + token).

Lifted from ``routers/history._claim_authorized`` so the research ingest and
export endpoints share one implementation. history.py keeps its own copy for
now: an integration test monkeypatches ``history._is_loopback``.

The token is the real control: nginx and the Next server both reach the API
over loopback, so the peer address only rules out remote callers, and the
forwarded-header check only rules out requests a proxy relayed (a browser
page cannot reach the API without going through one). ``X-Studio-Internal``
alone proves nothing here: nginx stamps it on every request it relays.
"""

from __future__ import annotations

import hmac
import ipaddress
from typing import Callable

import structlog
from fastapi import HTTPException, Request

from security import internal_secret

log = structlog.get_logger()

#: Headers a reverse proxy adds; same six as history._FORWARDED_HEADERS.
FORWARDED_HEADERS: tuple[str, ...] = (
    "x-forwarded-for",
    "x-real-ip",
    "x-forwarded-proto",
    "x-forwarded-host",
    "x-forwarded-prefix",
    "forwarded",
)


def is_loopback(host: str | None) -> bool:
    """True if the TCP peer is this machine (``::ffff:127.0.0.1`` included)."""
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def internal_request_authorized(
    request: Request,
    *,
    token_header: str,
    expected_token: Callable[[], str],
    log_event: str,
) -> bool:
    """Every check, in order. False → the caller raises 403. Logs reasons,
    never header or token values."""
    host = request.client.host if request.client else None
    if not is_loopback(host):
        log.warning(log_event, reason="not_loopback")
        return False
    present = [h for h in FORWARDED_HEADERS if h in request.headers]
    if present:
        log.warning(log_event, reason="forwarded", headers=present)
        return False
    secret = internal_secret()
    if secret is not None:
        # The middleware enforces this too; checked again so the endpoint
        # does not depend on middleware order or presence.
        provided = request.headers.get("x-studio-internal", "")
        if not hmac.compare_digest(provided.encode(), secret.encode()):
            log.warning(log_event, reason="internal_secret")
            return False
    provided_token = request.headers.get(token_header, "")
    if not provided_token:
        log.warning(log_event, reason="no_token")
        return False
    try:
        expected = expected_token()
    except Exception as exc:  # noqa: BLE001 — unreadable token file: refuse
        log.warning(log_event, reason="token_unavailable", error=type(exc).__name__)
        return False
    if not expected or not hmac.compare_digest(provided_token.encode(), expected.encode()):
        log.warning(log_event, reason="bad_token")
        return False
    return True


async def read_limited_body(request: Request, limit: int) -> bytes:
    """The request body, or 413 as soon as it exceeds ``limit`` bytes."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="Request body too large")
        chunks.append(chunk)
    return b"".join(chunks)
