"""Usage events only the browser sees (#729).

Most of Studio's usage counters are bumped server-side, by the route that does
the work. A few things never reach the server as a request of their own:
opening the Examples page or Notebooks (the Examples list is also fetched by
the command palette and refetched on focus; Notebooks is an iframe onto
JupyterLab), opening the DAG viewer (a view of data that is polled anyway), a chat turn ending in an engine error (an event
on a stream the API relays without reading), and re-sending the same prompt.
The browser reports those here.

Only the metric, label keys and label values in
``usage_telemetry.CLIENT_EVENTS`` are accepted. Anything else is a 400, so the
endpoint cannot be used to mint arbitrary series or carry text.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/usage", tags=["usage"])


class UsageEvent(BaseModel):
    metric: str = Field(max_length=64)
    labels: dict[str, str] = Field(default_factory=dict)


@router.post("/event", status_code=204)
async def count_event(event: UsageEvent) -> None:
    from main import db
    from services import usage_telemetry

    if not usage_telemetry.client_event_ok(event.metric, event.labels):
        raise HTTPException(status_code=400, detail="Not a countable event")
    labels: dict[str, Any] = dict(event.labels)
    await usage_telemetry.count(db, event.metric, **labels)
