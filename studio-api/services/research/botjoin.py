"""Join PegasusAI Bot Server records (Mongo JSONL exports) onto a Studio export.

Input is what ``Src_PegasusAI_Hackathon_Deployment/inspect_mongo.py --output``
writes: one ``bson.json_util.dumps(doc)`` per line, from the ``research_db``
collections ``chat``, ``cellbutton`` and ``feedback``; a ``_database`` field
appears only when more than one collection went into the same file. Nothing in
those files is pseudonymised, and they hold EVERY user's records, so:

* only docs whose ``request_id`` matches an event in this export are kept —
  everything else (other users, other studies) is dropped unread beyond the id;
* ``user`` (feedback's is resolved from the client IP), ``prompt``, ``source``
  (chat: the user's message; cellbutton: the cell's code), ``outputs``,
  ``messages``, ``notebook_context``, ``payload``/``errors`` and every
  ``tool_call_details[].arguments`` are never copied;
* ids go through the export's pseudonym mapping (the same one MainTable uses,
  so X-RequestID joins), and the response text is redacted (or reduced to
  ``{len, sha256}`` with ``--no-text``).

One Studio chat request_id has SEVERAL ``chat`` docs (one per LLM round). The
link table (keyed by request id, as ProgSnap2 link tables are keyed by one id)
aggregates them; ``Resources/X-BotRounds.csv`` keeps one row per round.

Bot timestamps are naive ``YYYY-MM-DD HH:MM:SS`` strings in the server's local
clock (UTC in the current deployment); ``--bot-tz`` says which zone they are in.
No ``bson`` dependency: extended JSON (``$oid``, ``$date``, ``$numberLong`` …)
is unwrapped by hand.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable, Iterable, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog

log = structlog.get_logger()

COLLECTIONS = ("chat", "cellbutton", "feedback")
_TS_FIELDS = ("invoked_timestamp", "response_timestamp", "feedback_timestamp")
_NAIVE_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
                  "%Y-%m-%dT%H:%M:%S.%f")
_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")
#: Same id grammar as events.emit's sanitiser (plan §2.5): ids in events.db were
#: stored this way, so bot ids must be mapped identically before matching.
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
#: Bound per line: a corrupt export must not make us build a 1 GiB string.
MAX_LINE_BYTES = 4 * 1024 * 1024

LINK_COLUMNS = (
    "X-RequestID", "X-ConversationID", "X-BotCollections", "X-Rounds", "X-FirstInvoked",
    "X-LastResponse", "X-Providers", "X-Models", "X-InputTokens", "X-OutputTokens",
    "X-LatencyNsTotal", "X-ToolCallNames", "X-FeedbackValue", "X-FeedbackLabel",
)
ROUND_COLUMNS = (
    "X-RequestID", "X-Round", "X-BotCollection", "X-BotDocID", "X-Route", "X-Type",
    "X-Provider", "X-Model", "X-InvokedTimestamp", "X-ResponseTimestamp", "X-LatencyNs",
    "X-InputTokens", "X-OutputTokens", "X-ToolCalls", "X-Response",
)


def sanitise_id(value: Any) -> str | None:
    """The events-log id rule: ids matching the grammar are kept, anything else
    becomes ``h_`` + sha256[:16]. Mirrors services.research.events (A)."""
    if value is None:
        return None
    s = str(value)
    if not s:
        return None
    if _ID_RE.match(s):
        return s
    return "h_" + hashlib.sha256(s.encode("utf-8", "surrogatepass")).hexdigest()[:16]


# --- parsing ---------------------------------------------------------------------


def resolve_tz(spec: str | None) -> tzinfo:
    """``UTC``, ``±HHMM`` / ``±HH:MM``, or an IANA ``Area/City``. ValueError if unknown."""
    if not spec or spec.upper() in ("UTC", "Z", "GMT"):
        return timezone.utc
    m = _OFFSET_RE.match(spec.strip())
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours, minutes = int(m.group(2)), int(m.group(3))
        if hours > 23 or minutes > 59:
            raise ValueError(f"invalid offset {spec!r}")
        return timezone(sign * timedelta(hours=hours, minutes=minutes))
    try:
        return ZoneInfo(spec)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone {spec!r}") from exc


def fmt_utc(dt: datetime) -> str:
    """ProgSnap2-style UTC timestamp with no zone: YYYY-MM-DDTHH:MM:SS.fff."""
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def parse_ts(value: Any, tz: tzinfo) -> datetime | None:
    """A bot timestamp as an aware UTC datetime. Naive strings are read in ``tz``;
    aware ISO strings keep their own offset; ``$date`` values were unwrapped to
    ISO (UTC) already."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    dt: datetime | None = None
    for fmt in _NAIVE_FORMATS:
        try:
            dt = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    if dt is None:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def unwrap_ext_json(obj: Any) -> Any:
    """BSON extended JSON → plain values: $oid → str, $date → ISO UTC,
    $numberLong/$numberInt → int, $numberDouble/$numberDecimal → float."""
    if isinstance(obj, dict):
        if len(obj) == 1:
            (key, val), = obj.items()
            if key == "$oid":
                return str(val)
            if key == "$date":
                inner = unwrap_ext_json(val)
                if isinstance(inner, (int, float)) and not isinstance(inner, bool):
                    try:
                        return datetime.fromtimestamp(inner / 1000.0, tz=timezone.utc).isoformat()
                    except (OverflowError, OSError, ValueError):
                        return None
                return str(inner)
            if key in ("$numberLong", "$numberInt"):
                try:
                    return int(val)
                except (TypeError, ValueError):
                    return None
            if key in ("$numberDouble", "$numberDecimal"):
                try:
                    return float(val)
                except (TypeError, ValueError):
                    return None
        return {k: unwrap_ext_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [unwrap_ext_json(v) for v in obj]
    return obj


def infer_collection(doc: dict[str, Any]) -> str | None:
    """Which research_db collection a doc came from, by its shape.

    cellbutton docs carry ``route: "search"`` (the bot route that writes them),
    chat docs ``route: "chat"``; feedback has ``feedback_timestamp``.
    """
    db = doc.get("_database")
    if isinstance(db, str) and db in COLLECTIONS:
        return db
    if "feedback_timestamp" in doc or ("value" in doc and "label" in doc and "route" not in doc):
        return "feedback"
    route = doc.get("route")
    if route == "chat" or "tool_calls" in doc or "conversation_id" in doc:
        return "chat"
    if route == "search" or ("cell_id" in doc and "source" in doc):
        return "cellbutton"
    return None


def parse_spec(spec: str) -> tuple[str | None, str]:
    """``[chat=|cellbutton=|feedback=]FILE`` → (collection or None, path)."""
    name, sep, rest = spec.partition("=")
    if sep and name in COLLECTIONS and rest:
        return name, rest
    return None, spec


@dataclass
class BotDoc:
    collection: str
    doc: dict[str, Any]


@dataclass
class LoadStats:
    lines: int = 0
    bad_lines: int = 0
    unknown_shape: int = 0
    by_collection: dict[str, int] = field(default_factory=dict)


def iter_jsonl(path: str, collection: str | None, stats: LoadStats) -> Iterator[BotDoc]:
    with open(path, "rb") as fh:
        for raw in fh:
            stats.lines += 1
            if len(raw) > MAX_LINE_BYTES:
                stats.bad_lines += 1
                continue
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                stats.bad_lines += 1
                continue
            if not isinstance(obj, dict):
                stats.bad_lines += 1
                continue
            doc = unwrap_ext_json(obj)
            coll = collection or infer_collection(doc)
            if coll not in COLLECTIONS:
                stats.unknown_shape += 1
                continue
            stats.by_collection[coll] = stats.by_collection.get(coll, 0) + 1
            yield BotDoc(coll, doc)


# --- join ------------------------------------------------------------------------


def _int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    return None


def _clean_label(v: Any) -> str:
    """Short provider/model/label strings: no separators, no control chars."""
    if v is None:
        return ""
    s = re.sub(r"[\x00-\x1f\x7f;]", " ", str(v)).strip()
    return s[:200]


def _tool_names(doc: dict[str, Any]) -> list[str]:
    names: list[str] = []
    calls = doc.get("tool_calls")
    if isinstance(calls, list):
        names.extend(_clean_label(c) for c in calls if isinstance(c, str))
    if not names:
        # Older docs may only have tool_call_details; take the NAME only, never
        # the arguments (file contents, commands, paths).
        details = doc.get("tool_call_details")
        if isinstance(details, list):
            names.extend(_clean_label(d.get("name")) for d in details
                         if isinstance(d, dict) and d.get("name"))
    return [n for n in names if n]


@dataclass
class JoinResult:
    link_rows: list[dict[str, Any]]
    round_rows: list[dict[str, Any]]
    kept_docs: int
    dropped_foreign: int
    dropped_no_id: int


def join(
    docs: Iterable[BotDoc],
    request_ids: set[str],
    *,
    pseudo: Callable[[str, str, str], str],
    tz: tzinfo,
    response_text: Callable[[str], str],
) -> JoinResult:
    """Aggregate the docs whose (sanitised) request_id is in ``request_ids``.

    ``pseudo(prefix, kind, value)`` is the export's pseudonym function;
    ``response_text`` turns a raw response into its exported form (redacted
    text, or a digest JSON).
    """
    by_req: dict[str, list[BotDoc]] = {}
    dropped_foreign = dropped_no_id = 0
    for bd in docs:
        rid = sanitise_id(bd.doc.get("request_id"))
        if rid is None:
            dropped_no_id += 1
            continue
        if rid not in request_ids:
            dropped_foreign += 1
            continue
        by_req.setdefault(rid, []).append(bd)

    link_rows: list[dict[str, Any]] = []
    round_rows: list[dict[str, Any]] = []
    kept = 0
    for rid in sorted(by_req):
        group = by_req[rid]
        kept += len(group)
        req_p = pseudo("req_", "request", rid)
        rounds = [bd for bd in group if bd.collection in ("chat", "cellbutton")]
        feedback = [bd for bd in group if bd.collection == "feedback"]

        def round_key(bd: BotDoc) -> tuple[str, str]:
            inv = parse_ts(bd.doc.get("invoked_timestamp"), tz)
            return (fmt_utc(inv) if inv else "", str(bd.doc.get("_id") or ""))

        rounds.sort(key=round_key)
        providers: list[str] = []
        models: list[str] = []
        tool_names: list[str] = []
        conv: str | None = None
        first_inv: datetime | None = None
        last_resp: datetime | None = None
        tok_in = tok_out = lat = 0
        any_in = any_out = any_lat = False
        for n, bd in enumerate(rounds, start=1):
            d = bd.doc
            inv = parse_ts(d.get("invoked_timestamp"), tz)
            resp = parse_ts(d.get("response_timestamp"), tz)
            if inv and (first_inv is None or inv < first_inv):
                first_inv = inv
            if resp and (last_resp is None or resp > last_resp):
                last_resp = resp
            prov, model = _clean_label(d.get("provider")), _clean_label(d.get("model"))
            if prov and prov not in providers:
                providers.append(prov)
            if model and model not in models:
                models.append(model)
            if conv is None and d.get("conversation_id"):
                conv = sanitise_id(d.get("conversation_id"))
            i, o, l_ = _int(d.get("input_tokens")), _int(d.get("output_tokens")), _int(d.get("llm_latency"))
            if i is not None:
                tok_in += i
                any_in = True
            if o is not None:
                tok_out += o
                any_out = True
            if l_ is not None:
                lat += l_
                any_lat = True
            names = _tool_names(d)
            tool_names.extend(names)
            doc_id = d.get("_id")
            response = d.get("response")
            round_rows.append({
                "X-RequestID": req_p,
                "X-Round": n,
                "X-BotCollection": bd.collection,
                "X-BotDocID": pseudo("bdoc_", "botdoc", str(doc_id)) if doc_id else "",
                "X-Route": _clean_label(d.get("route")),
                "X-Type": _clean_label(d.get("type")),
                "X-Provider": prov,
                "X-Model": model,
                "X-InvokedTimestamp": fmt_utc(inv) if inv else "",
                "X-ResponseTimestamp": fmt_utc(resp) if resp else "",
                "X-LatencyNs": "" if l_ is None else l_,
                "X-InputTokens": "" if i is None else i,
                "X-OutputTokens": "" if o is None else o,
                "X-ToolCalls": json.dumps(names) if names else "",
                "X-Response": response_text(response) if isinstance(response, str) else "",
            })

        fb_value = fb_label = ""
        if feedback:
            def fb_key(bd: BotDoc) -> tuple[str, int]:
                ts = parse_ts(bd.doc.get("feedback_timestamp"), tz)
                return (fmt_utc(ts) if ts else "", _int(bd.doc.get("ts_ms")) or 0)

            last = max(feedback, key=fb_key).doc
            fb_value = _clean_label(last.get("value"))
            fb_label = _clean_label(last.get("label"))

        link_rows.append({
            "X-RequestID": req_p,
            "X-ConversationID": pseudo("conv_", "conversation", conv) if conv else "",
            "X-BotCollections": ";".join(sorted({bd.collection for bd in group})),
            "X-Rounds": len(rounds),
            "X-FirstInvoked": fmt_utc(first_inv) if first_inv else "",
            "X-LastResponse": fmt_utc(last_resp) if last_resp else "",
            "X-Providers": ";".join(providers),
            "X-Models": ";".join(models),
            "X-InputTokens": tok_in if any_in else "",
            "X-OutputTokens": tok_out if any_out else "",
            "X-LatencyNsTotal": lat if any_lat else "",
            "X-ToolCallNames": json.dumps(tool_names) if tool_names else "",
            "X-FeedbackValue": fb_value,
            "X-FeedbackLabel": fb_label,
        })
    return JoinResult(link_rows, round_rows, kept, dropped_foreign, dropped_no_id)
