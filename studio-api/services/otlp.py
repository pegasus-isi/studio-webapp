"""OTLP/JSON plumbing shared by Studio's own telemetry exporters.

Studio-api sends a few series of its own (reply ratings, workflow outcomes,
feature usage) to the collector named by `STUDIO_OTLP_ENDPOINT`, the same one
the chat engine's plugin uses, which pods reach without a credential. These
helpers build the payloads by hand rather than pulling in the OpenTelemetry
SDK: the exporters send a handful of gauges a minute, and the SDK's own
periodic reader and in-process counters would start again at zero on every
pod restart, which is exactly what re-reading the DB avoids.

Every series carries the same resource attributes as the engine's, so
Grafana joins them on `enduser_id`. Failures are logged and dropped:
telemetry must never fail the thing it measures.
"""

from __future__ import annotations

import os
import re
from typing import Any

import structlog

log = structlog.get_logger()

_TIMEOUT = 5
_ATTR_SAFE = re.compile(r"[^A-Za-z0-9._@-]")


def endpoint() -> str:
    return (os.environ.get("STUDIO_OTLP_ENDPOINT") or "").strip().rstrip("/")


def user() -> str:
    raw = (
        os.environ.get("JUPYTERHUB_USER")
        or os.environ.get("USER")
        or os.environ.get("LOGNAME")
        or ""
    )
    return _ATTR_SAFE.sub("_", raw.strip())


def safe(value: Any, limit: int = 64) -> str:
    """A label value that is short and can't carry text: an id, a slug."""
    text = _ATTR_SAFE.sub("_", str(value if value is not None else "").strip())
    return (text or "unknown")[:limit]


def kv(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def resource(content_capture: bool) -> dict[str, Any]:
    """The same resource attributes the engine's plugin sends, so these
    series join the engine's on `enduser_id` and the collector's redaction
    rule reads `studio.content_capture` the same way."""
    attrs = [
        kv("service.name", "studio-api"),
        kv("service.namespace", "studio"),
        kv("deployment.environment", os.environ.get("STUDIO_DEPLOYMENT_ENV") or "unknown"),
        kv("studio.content_capture", "true" if content_capture else "false"),
    ]
    who = user()
    if who:
        attrs.append(kv("enduser.id", who))
    return {"attributes": attrs}


def gauge(
    name: str,
    description: str,
    points: list[tuple[dict[str, Any], int | float]],
    now_ns: int,
) -> dict[str, Any]:
    """One gauge metric: `points` is [(attributes, value)]."""
    data_points = []
    for attrs, value in points:
        point: dict[str, Any] = {
            "attributes": [kv(k, v) for k, v in sorted(attrs.items())],
            "timeUnixNano": str(now_ns),
        }
        if isinstance(value, float):
            point["asDouble"] = value
        else:
            point["asInt"] = str(int(value))
        data_points.append(point)
    return {"name": name, "description": description, "gauge": {"dataPoints": data_points}}


def metrics_request(metrics: list[dict[str, Any]]) -> dict[str, Any]:
    """An ExportMetricsServiceRequest holding `metrics`, under studio-api."""
    return {
        "resourceMetrics": [{
            "resource": resource(False),
            "scopeMetrics": [{
                "scope": {"name": "studio-api"},
                "metrics": metrics,
            }],
        }]
    }


async def post(path: str, payload: dict[str, Any], *, event: str = "otlp") -> bool:
    """POST to the collector. False (and a log line) on any failure."""
    import httpx

    url = endpoint()
    if not url:
        return False
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(f"{url}{path}", json=payload)
        if r.status_code >= 300:
            log.warning(f"{event}_rejected", path=path, status=r.status_code)
            return False
        return True
    except Exception as e:  # noqa: BLE001 — telemetry never fails its caller
        log.warning(f"{event}_failed", path=path, error=str(e))
        return False
