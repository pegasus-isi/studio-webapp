"""Notebook cell executions for Studio's research event log.

Loaded by ``jupyter_server_config.py`` (next to which the Dockerfile copies
it) only when ``STUDIO_RESEARCH_MODE=1``, the ``notebook`` source is enabled
and no kernel gateway is configured. It then replaces the server's kernel
websocket connection class with a subclass that *watches* the shell channel:
an ``execute_request`` going to the kernel and the matching ``execute_reply``
coming back become one ``Run.Program`` record, posted to studio-api's
loopback-only ``POST /api/research/ingest``.

Rules, because this sits on every kernel message:

* Observation never changes or delays a message. Each observer is wrapped in
  ``try/except: pass`` and runs before the unmodified ``super()`` call; it
  exits at once unless the channel is ``shell``, and only then unpacks the
  (small) header to look at ``msg_type``.
* Posting happens on one daemon thread with a bounded queue and a 2 s timeout;
  a full queue drops, an absent studio-api is ignored.
* Nothing from studio-api is imported (this runs in Jupyter's interpreter),
  and nothing from Jupyter is imported at module level, so ``ExecutionRecorder``
  and ``Poster`` are testable without jupyter_server installed.

The record carries the raw code and error text; studio-api redacts it (and
reduces it to a digest when text capture is off) before anything is stored.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.request
from collections import OrderedDict
from typing import Any

log = logging.getLogger("studio.research")

_WILDCARD_ADDRS = ("", "0.0.0.0", "::", "[::]", "*")
_V1_PROTOCOL = "v1.kernel.websocket.jupyter.org"
_MSG_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_STATUSES = ("ok", "error", "aborted")

# Field caps matching studio-api's IngestEvent model (extra="forbid", so the
# record must carry exactly these keys).
_CODE_MAX = 65536
_ENAME_MAX = 256
_EVALUE_MAX = 4096
_PATH_MAX = 4096


def ingest_token() -> str:
    """Same derivation as studio-api's ``research.config.ingest_token()``.

    Derived from the internal secret when one is set; otherwise studio-api
    keeps a random token in a 0600 file, read fresh on every call because
    studio-api may (re)create it after Jupyter started.
    """
    secret = os.environ.get("STUDIO_INTERNAL_SECRET", "")
    if secret:
        return hmac.new(secret.encode(), b"studio-research-ingest", hashlib.sha256).hexdigest()
    home = os.environ.get("HOME") or "/tmp"
    try:
        with open(os.path.join(home, ".studio", "research", ".ingest-token")) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def ingest_url() -> str:
    # The API binds STUDIO_BIND_ADDR. A wildcard bind is reachable on
    # loopback, and loopback is what the ingest endpoint requires.
    host = (os.environ.get("STUDIO_BIND_ADDR") or "").strip()
    if host in _WILDCARD_ADDRS:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = (os.environ.get("STUDIO_API_PORT") or "").strip() or "8080"
    return f"http://{host}:{port}/api/research/ingest"


def _cap(v: Any, limit: int) -> str | None:
    if v is None:
        return None
    s = v if isinstance(v, str) else str(v)
    return s[:limit]


def _safe_id(v: Any, limit: int) -> str | None:
    if not isinstance(v, str) or not v:
        return None
    return v[:limit]


class ExecutionRecorder:
    """Pairs ``execute_request`` with its ``execute_reply``. Pure: no I/O.

    Bounded (``max_entries``, oldest dropped first) and with a TTL, because a
    request whose reply never comes (kernel died, websocket dropped) must not
    stay in memory for the life of the server.
    """

    def __init__(self, *, max_entries: int = 256, ttl_ms: int = 30 * 60 * 1000) -> None:
        self.max_entries = max_entries
        self.ttl_ms = ttl_ms
        self._pending: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._pending)

    def _expire(self, now_ms: int) -> None:
        cutoff = now_ms - self.ttl_ms
        while self._pending:
            _, first = next(iter(self._pending.items()))
            if first["started_ms"] >= cutoff and len(self._pending) <= self.max_entries:
                break
            self._pending.popitem(last=False)

    def on_execute_request(
        self, *, kernel_id: str, header: dict, content: dict, metadata: dict, now_ms: int
    ) -> None:
        msg_id = header.get("msg_id") if isinstance(header, dict) else None
        if not isinstance(msg_id, str) or not msg_id:
            return
        content = content if isinstance(content, dict) else {}
        metadata = metadata if isinstance(metadata, dict) else {}
        # JupyterLab puts the cell id in the request metadata ("cellId").
        cell_id = metadata.get("cellId") or metadata.get("cell_id")
        code = content.get("code")
        with self._lock:
            self._pending[msg_id] = {
                "kernel_id": kernel_id,
                "session": header.get("session"),
                "started_ms": int(now_ms),
                "cell_id": cell_id if isinstance(cell_id, str) else None,
                "code": code if isinstance(code, str) else None,
                "silent": bool(content.get("silent")),
            }
            self._pending.move_to_end(msg_id)
            self._expire(int(now_ms))

    def on_execute_reply(
        self, *, kernel_id: str, parent_header: dict, content: dict, now_ms: int
    ) -> dict | None:
        """The ``IngestEvent``-shaped record for a finished execution, or
        None when the request was not seen (or was a silent one)."""
        msg_id = parent_header.get("msg_id") if isinstance(parent_header, dict) else None
        if not isinstance(msg_id, str) or not msg_id:
            return None
        with self._lock:
            req = self._pending.pop(msg_id, None)
        if req is None or req["silent"]:
            return None
        content = content if isinstance(content, dict) else {}
        status = content.get("status")
        if status not in _STATUSES:
            status = "error"
        ec = content.get("execution_count")
        if not _MSG_ID_RE.match(msg_id):
            msg_id = "h_" + hashlib.sha256(msg_id.encode("utf-8", "replace")).hexdigest()[:16]
        return {
            "type": "Run.Program",
            "kind": "notebook-cell",
            "ts_ms": max(0, int(now_ms)),
            "started_ms": max(0, req["started_ms"]),
            "msg_id": msg_id,
            "kernel_id": _safe_id(req["kernel_id"] or kernel_id, 64),
            "session": _safe_id(req["session"], 128),
            "cell_id": _safe_id(req["cell_id"], 128),
            "execution_count": ec if isinstance(ec, int) and not isinstance(ec, bool) else None,
            "status": status,
            "notebook_path": None,
            "code": _cap(req["code"], _CODE_MAX),
            "ename": _cap(content.get("ename"), _ENAME_MAX) if status == "error" else None,
            "evalue": _cap(content.get("evalue"), _EVALUE_MAX) if status == "error" else None,
        }


class Poster:
    """Posts records to studio-api in batches from one daemon thread."""

    def __init__(self, *, maxsize: int = 512, batch: int = 50, timeout: float = 2.0) -> None:
        self._q: queue.Queue = queue.Queue(maxsize=maxsize)
        self._batch = batch
        self._timeout = timeout
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self.dropped = 0

    def submit(self, record: dict) -> None:
        try:
            self._ensure_thread()
            self._q.put_nowait(record)
        except queue.Full:
            self.dropped += 1
        except Exception as e:  # noqa: BLE001 — never affects the kernel message
            log.debug("studio research submit failed: %s", type(e).__name__)

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run, name="studio-research-poster", daemon=True
            )
            self._thread.start()

    def _run(self) -> None:
        while True:
            try:
                batch = [self._q.get()]
                while len(batch) < self._batch:
                    try:
                        batch.append(self._q.get_nowait())
                    except queue.Empty:
                        break
                self._post(batch)
            except Exception as e:  # noqa: BLE001 — the thread must survive
                log.debug("studio research post failed: %s", type(e).__name__)

    def _post(self, batch: list[dict]) -> None:
        token = ingest_token()
        if not token:
            return  # studio-api has not made a token yet: nothing can verify us
        headers = {"Content-Type": "application/json", "X-Studio-Research": token}
        secret = os.environ.get("STUDIO_INTERNAL_SECRET", "")
        if secret:
            headers["X-Studio-Internal"] = secret
        body = json.dumps({"events": batch}).encode()
        req = urllib.request.Request(ingest_url(), data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                resp.read()
        except Exception as e:  # noqa: BLE001 — API down / 4xx: drop the batch
            log.debug("studio research ingest failed: %s", type(e).__name__)


_RECORDER = ExecutionRecorder()
_POSTER = Poster()

# kernel_id -> (expires_monotonic, absolute notebook path | None)
_PATHS: dict[str, tuple[float, str | None]] = {}
_PATHS_PENDING: set[str] = set()
_PATH_TTL_S = 60.0


def _bytes(part: Any) -> bytes:
    if isinstance(part, (bytes, bytearray, memoryview)):
        return bytes(part)
    b = getattr(part, "bytes", None)  # zmq.Frame / zmq.Message
    if isinstance(b, (bytes, bytearray)):
        return bytes(b)
    if isinstance(part, str):
        return part.encode()
    raise TypeError("unsupported message part")


def _unpack(conn: Any, part: Any) -> Any:
    raw = _bytes(part)
    try:
        return conn.session.unpack(raw)
    except Exception:  # noqa: BLE001 — default packer is JSON
        return json.loads(raw)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _notebook_path(conn: Any, kernel_id: str) -> str | None:
    """Cached absolute notebook path for a kernel; schedules a lookup on a
    miss. The session manager is async, so the first execution of a fresh
    kernel may be recorded without a path."""
    now = time.monotonic()
    hit = _PATHS.get(kernel_id)
    if hit and hit[0] > now:
        return hit[1]
    if kernel_id in _PATHS_PENDING:
        return hit[1] if hit else None
    try:
        import asyncio

        settings = conn.websocket_handler.settings
        sm = settings["session_manager"]
        root = getattr(settings.get("contents_manager"), "root_dir", "") or ""
        _PATHS_PENDING.add(kernel_id)

        async def _lookup() -> None:
            path = None
            try:
                model = await sm.get_session(kernel_id=kernel_id)
                rel = (model or {}).get("path") or ((model or {}).get("notebook") or {}).get("path")
                if isinstance(rel, str) and rel:
                    path = rel if os.path.isabs(rel) else os.path.join(root, rel)
                    path = path[:_PATH_MAX]
            except Exception:  # noqa: BLE001 — no session (console, API client)
                path = None
            finally:
                _PATHS_PENDING.discard(kernel_id)
            if len(_PATHS) > 512:
                _PATHS.clear()
            _PATHS[kernel_id] = (time.monotonic() + _PATH_TTL_S, path)

        asyncio.ensure_future(_lookup())
    except Exception:  # noqa: BLE001
        _PATHS_PENDING.discard(kernel_id)
    return hit[1] if hit else None


def _observe_incoming(conn: Any, incoming_msg: Any) -> None:
    kernel_id = str(getattr(conn, "kernel_id", "") or "")
    if getattr(conn, "subprotocol", None) == _V1_PROTOCOL:
        from jupyter_server.services.kernels.connection.base import deserialize_msg_from_ws_v1

        channel, msg_list = deserialize_msg_from_ws_v1(incoming_msg)
        if channel != "shell" or len(msg_list) < 4:
            return
        header = _unpack(conn, msg_list[0])
        if not isinstance(header, dict) or header.get("msg_type") != "execute_request":
            return
        metadata = _unpack(conn, msg_list[2])
        content = _unpack(conn, msg_list[3])
    else:
        if isinstance(incoming_msg, (bytes, bytearray)):
            from jupyter_server.services.kernels.connection.base import deserialize_binary_message

            msg = deserialize_binary_message(incoming_msg)
        else:
            # Cheap pre-check: most traffic is not an execute request.
            if "execute_request" not in incoming_msg:
                return
            msg = json.loads(incoming_msg)
        if not isinstance(msg, dict) or msg.get("channel", "shell") != "shell":
            return
        header = msg.get("header") or {}
        if header.get("msg_type") != "execute_request":
            return
        metadata = msg.get("metadata") or {}
        content = msg.get("content") or {}
    _RECORDER.on_execute_request(
        kernel_id=kernel_id, header=header, content=content, metadata=metadata,
        now_ms=_now_ms(),
    )
    if kernel_id:
        _notebook_path(conn, kernel_id)


def _observe_outgoing(conn: Any, stream: Any, outgoing_msg: list) -> None:
    channel = stream if isinstance(stream, str) else getattr(stream, "channel", None)
    if channel != "shell":
        return
    _, fed = conn.session.feed_identities(outgoing_msg)
    # fed = [signature, header, parent_header, metadata, content, *buffers]
    if len(fed) < 5:
        return
    header = _unpack(conn, fed[1])
    if not isinstance(header, dict) or header.get("msg_type") != "execute_reply":
        return
    parent = _unpack(conn, fed[2])
    content = _unpack(conn, fed[4])
    kernel_id = str(getattr(conn, "kernel_id", "") or "")
    record = _RECORDER.on_execute_reply(
        kernel_id=kernel_id, parent_header=parent, content=content, now_ms=_now_ms()
    )
    if record is None:
        return
    if kernel_id:
        record["notebook_path"] = _notebook_path(conn, kernel_id)
    _POSTER.submit(record)


def make_connection_class(base: type) -> type:
    """A subclass of ``base`` (``ZMQChannelsWebsocketConnection``) that
    observes shell traffic and then behaves exactly like ``base``."""

    class StudioResearchConnection(base):  # type: ignore[valid-type, misc]
        def handle_incoming_message(self, incoming_msg):  # noqa: ANN001
            try:
                _observe_incoming(self, incoming_msg)
            except Exception:  # noqa: BLE001 — never affects the message
                pass
            return super().handle_incoming_message(incoming_msg)

        def handle_outgoing_message(self, stream, outgoing_msg):  # noqa: ANN001
            try:
                _observe_outgoing(self, stream, outgoing_msg)
            except Exception:  # noqa: BLE001 — never affects the message
                pass
            return super().handle_outgoing_message(stream, outgoing_msg)

    StudioResearchConnection.__name__ = f"StudioResearch{base.__name__}"
    StudioResearchConnection.__qualname__ = StudioResearchConnection.__name__
    return StudioResearchConnection
