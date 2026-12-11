"""Same-origin reverse proxy for the PegasusAI Bot cell-toolbar client.

The ``@gclab/pegasus-ai-client`` JupyterLab extension calls its server from
the browser. The bot server (``PEGASUS_BOT_SERVER_URL``, default
``http://server.ai-bot:8000``) is a cluster-internal HTTP service — not
reachable from the browser: it would be blocked as mixed content on the HTTPS
studio origin, and its hostname only resolves inside the cluster. So the
extension is pointed at this same-origin endpoint, which forwards the request
to the configured bot server from inside the pod (Python resolves cluster DNS
at request time, so studio startup doesn't depend on the bot being up).

Only the extension's known endpoints are forwarded, and only to the single
configured upstream — this is not an open proxy.
"""

from __future__ import annotations

import json
import os

import httpx
import structlog
from fastapi import APIRouter, Request, Response


log = structlog.get_logger()

router = APIRouter(prefix="/api/pegasus-bot", tags=["pegasus-bot"])

# Endpoints the extension calls: sendSearchRequest -> /search,
# sendFeedbackRequest -> /feedback.
_ALLOWED = {"search", "feedback"}
_TIMEOUT = 120.0
# A request id longer than this is not one the extension made; not recorded.
_MAX_REQUEST_ID = 200


def _request_id(body: bytes) -> str | None:
    """The ``request_id`` of a search payload, if it has a usable one.

    The bot server stores the toolbar request under this id, so it is what
    joins a notebook change credited to the bot to the bot's own record.
    """
    try:
        value = json.loads(body).get("request_id")
    except (ValueError, AttributeError):
        return None
    if isinstance(value, str) and 0 < len(value) <= _MAX_REQUEST_ID:
        return value
    return None


def _upstream() -> str:
    return os.environ.get(
        "PEGASUS_BOT_SERVER_URL", "http://server.ai-bot:8000"
    ).rstrip("/")


@router.post("/{path:path}")
async def proxy(path: str, request: Request) -> Response:
    """Forward a bot request to the configured upstream and relay the reply."""
    top = path.split("/", 1)[0]
    if top not in _ALLOWED:
        return Response(status_code=404)

    url = f"{_upstream()}/{path}"
    body = await request.body()
    content_type = request.headers.get("content-type", "application/json")
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            upstream = await client.post(
                url, content=body, headers={"Content-Type": content_type}
            )
    except httpx.HTTPError as e:
        log.warning("pegasus_bot_proxy_failed", url=url, error=str(e))
        return Response(
            status_code=502,
            content='{"detail": "PegasusAI Bot server unreachable"}',
            media_type="application/json",
        )
    if top == "search" and 200 <= upstream.status_code < 300:
        # The bot's answer becomes a notebook cell; the change tracker credits
        # the next notebook save to the bot (inferred, not proven: Studio never
        # sees the cell itself). In-memory only, and never fails the reply.
        try:
            from services.change_tracking.ledger import ledger

            ledger.record_bot_search(request_id=_request_id(body))
        except Exception as e:  # noqa: BLE001
            log.warning("change_claim_failed", source="pegasus_bot", error=str(e))
    return Response(
        status_code=upstream.status_code,
        content=upstream.content,
        media_type=upstream.headers.get("content-type", "application/json"),
    )
