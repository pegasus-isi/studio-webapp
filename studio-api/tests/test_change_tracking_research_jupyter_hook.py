"""The Jupyter side of notebook-cell recording (plan §2.12, owner B):
``docker/jupyter/studio_jupyter_research.py`` and its gated loading from
``jupyter_server_config.py``.

jupyter_server is not installed in the API's test env, so the module is
loaded from its file (as the config does) and the connection class is built
on a stand-in base. A local http.server stands in for studio-api.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import queue
import re
import socket
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

JUPYTER_DIR = Path(__file__).resolve().parents[2] / "docker" / "jupyter"
MODULE = JUPYTER_DIR / "studio_jupyter_research.py"
CONFIG = JUPYTER_DIR / "jupyter_server_config.py"

if not MODULE.exists():
    pytest.skip("studio_jupyter_research.py not present yet", allow_module_level=True)

INGEST_FIELDS = {"type", "kind", "ts_ms", "started_ms", "msg_id", "kernel_id", "session",
                 "cell_id", "execution_count", "status", "notebook_path", "code", "ename",
                 "evalue"}


def _load_module():
    spec = importlib.util.spec_from_file_location("studio_jupyter_research_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _Config(dict):
    """Mimics traitlets.config.Config: Capitalised attributes are sections
    (created on access, empty = falsy); lower-case missing ones raise."""

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        if name in self:
            return self[name]
        if name[:1].isupper():
            child = _Config()
            self[name] = child
            return child
        raise AttributeError(name)

    def __setattr__(self, name: str, value) -> None:
        self[name] = value


def _load_config() -> _Config:
    cfg = _Config()
    glb = {"get_config": lambda: cfg, "__name__": "jupyter_server_config",
           "__file__": str(CONFIG)}
    exec(compile(CONFIG.read_text(), str(CONFIG), "exec"), glb)
    return cfg


class _FakeBase:
    """Stand-in for ZMQChannelsWebsocketConnection."""

    instances: list = []

    def __init__(self):
        self.subprotocol = None
        self.kernel_id = "kernel-1"
        self.session = types.SimpleNamespace(feed_identities=lambda msg, copy=True: ([], msg))
        self.websocket_handler = types.SimpleNamespace(settings={})
        self.incoming: list = []
        self.outgoing: list = []

    def handle_incoming_message(self, incoming_msg):
        self.incoming.append(incoming_msg)
        return "in-ok"

    def handle_outgoing_message(self, stream, outgoing_msg):
        self.outgoing.append((stream, outgoing_msg))
        return "out-ok"


@pytest.fixture
def fake_jupyter_server(monkeypatch):
    """Just enough of the jupyter_server package for the config's import."""
    names = ["jupyter_server", "jupyter_server.services", "jupyter_server.services.kernels",
             "jupyter_server.services.kernels.connection",
             "jupyter_server.services.kernels.connection.channels"]
    for n in names:
        monkeypatch.setitem(sys.modules, n, types.ModuleType(n))
    sys.modules[names[-1]].ZMQChannelsWebsocketConnection = _FakeBase
    return _FakeBase


@pytest.fixture
def stub_api(monkeypatch, tmp_path):
    received: queue.Queue = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            received.put({"path": self.path, "headers": dict(self.headers),
                          "body": self.rfile.read(length)})
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("STUDIO_API_PORT", str(server.server_address[1]))
    monkeypatch.delenv("STUDIO_BIND_ADDR", raising=False)
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "1")
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "s3cret")
    try:
        yield received
    finally:
        server.shutdown()
        server.server_close()


# --------------------------------------------------------------------------- config gating


def test_config_does_not_touch_the_connection_class_by_default(monkeypatch, fake_jupyter_server):
    monkeypatch.delenv("STUDIO_RESEARCH_MODE", raising=False)
    cfg = _load_config()
    assert "kernel_websocket_connection_class" not in cfg.ServerApp
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    cfg = _load_config()
    assert "kernel_websocket_connection_class" not in cfg.ServerApp


def test_config_sets_the_connection_class_in_research_mode(monkeypatch, fake_jupyter_server):
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "1")
    monkeypatch.delenv("STUDIO_RESEARCH_SOURCES", raising=False)
    monkeypatch.delenv("JUPYTER_GATEWAY_URL", raising=False)
    cfg = _load_config()
    cls = cfg.ServerApp.get("kernel_websocket_connection_class")
    assert isinstance(cls, type) and issubclass(cls, fake_jupyter_server)
    # The v1 post-save hook is still there.
    assert callable(cfg.FileContentsManager.get("post_save_hook"))


def test_config_skips_when_notebook_source_disabled(monkeypatch, fake_jupyter_server):
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "1")
    monkeypatch.setenv("STUDIO_RESEARCH_SOURCES", "files,chat")
    cfg = _load_config()
    assert "kernel_websocket_connection_class" not in cfg.ServerApp


def test_config_never_raises_without_jupyter_server(monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "1")
    for n in list(sys.modules):
        if n.startswith("jupyter_server"):
            monkeypatch.delitem(sys.modules, n)
    monkeypatch.setattr(sys, "path", [p for p in sys.path])
    cfg = _load_config()  # ImportError swallowed
    assert "kernel_websocket_connection_class" not in cfg.ServerApp


def test_nothing_imports_studio_api():
    pattern = re.compile(
        r"^\s*(from|import)\s+(services|routers|workspace|main|db|security|loopback_auth)\b",
        re.M)
    assert pattern.search(MODULE.read_text()) is None
    assert pattern.search(CONFIG.read_text()) is None


# --------------------------------------------------------------------------- recorder


def _request(rec, msg_id="m-1", *, kernel="k1", code="x = 1\n", metadata=None, now=1_000):
    rec.on_execute_request(
        kernel_id=kernel,
        header={"msg_id": msg_id, "msg_type": "execute_request", "session": "sess-1",
                "username": "alice-rawname", "date": "2026-12-07T10:00:00.000Z"},
        content={"code": code, "silent": False, "store_history": True},
        metadata={"cellId": "cell-1"} if metadata is None else metadata,
        now_ms=now)


def _reply(rec, msg_id="m-1", *, kernel="k1", content=None, now=1_500):
    return rec.on_execute_reply(
        kernel_id=kernel, parent_header={"msg_id": msg_id, "msg_type": "execute_request"},
        content=content or {"status": "ok", "execution_count": 3}, now_ms=now)


def test_recorder_pairs_request_and_reply():
    mod = _load_module()
    rec = mod.ExecutionRecorder()
    _request(rec)
    got = _reply(rec)
    assert got is not None
    assert set(got) <= INGEST_FIELDS
    assert (got["type"], got["kind"]) == ("Run.Program", "notebook-cell")
    assert got["msg_id"] == "m-1" and got["status"] == "ok"
    assert got["cell_id"] == "cell-1" and got["execution_count"] == 3
    assert got["code"] == "x = 1\n"
    assert got["started_ms"] == 1_000 and got["ts_ms"] == 1_500
    assert got.get("kernel_id") in (None, "k1")
    json.dumps(got)
    # Consumed: a duplicate reply does not report twice.
    assert _reply(rec) is None


def test_recorder_error_and_unknown_and_missing_cell_id():
    mod = _load_module()
    rec = mod.ExecutionRecorder()
    _request(rec, "m-2", metadata={})
    got = _reply(rec, "m-2", content={"status": "error", "execution_count": 4,
                                      "ename": "ZeroDivisionError", "evalue": "division by zero",
                                      "traceback": ["..."]})
    assert got["status"] == "error"
    assert (got["ename"], got["evalue"]) == ("ZeroDivisionError", "division by zero")
    assert got.get("cell_id") is None
    assert "traceback" not in got
    assert _reply(rec, "never-requested") is None
    _request(rec, "m-4")
    assert _reply(rec, "m-4", content={"status": "aborted"})["status"] == "aborted"


def test_recorder_ttl_and_bound():
    mod = _load_module()
    rec = mod.ExecutionRecorder()
    # The TTL is a memory bound applied as requests arrive: a long-running
    # cell's reply still pairs, but a request whose reply never came is
    # dropped once newer traffic is 30 minutes on.
    _request(rec, "long", now=0)
    assert _reply(rec, "long", now=31 * 60 * 1000) is not None
    _request(rec, "old", now=0)
    _request(rec, "new", now=31 * 60 * 1000)
    assert len(rec) == 1
    assert _reply(rec, "old", now=31 * 60 * 1000) is None

    rec = mod.ExecutionRecorder()
    for i in range(300):
        _request(rec, f"m{i}", now=1000 + i)
    assert _reply(rec, "m0", now=2000) is None  # evicted (bound 256)
    assert _reply(rec, "m299", now=2000) is not None


# --------------------------------------------------------------------------- connection class


def test_connection_class_passes_everything_through():
    mod = _load_module()
    cls = mod.make_connection_class(_FakeBase)
    assert issubclass(cls, _FakeBase)
    conn = cls()
    legacy = json.dumps({
        "channel": "shell",
        "header": {"msg_id": "m-9", "msg_type": "execute_request", "session": "s"},
        "parent_header": {}, "metadata": {"cellId": "c-9"},
        "content": {"code": "print(1)"},
    })
    for msg in (legacy, b"\x00garbage", "not json", None, 42):
        assert conn.handle_incoming_message(msg) == "in-ok"
    stream = types.SimpleNamespace(channel="shell")
    for frames in ([b"<IDS|MSG>", b"sig", b"{}", b"{}", b"{}", b"{}"], [b"junk"], [], None):
        assert conn.handle_outgoing_message(stream, frames) == "out-ok"
    assert conn.handle_outgoing_message(types.SimpleNamespace(channel="iopub"), [b"x"]) == "out-ok"
    assert len(conn.incoming) == 5 and len(conn.outgoing) == 5
    assert conn.incoming[0] == legacy  # untouched


# --------------------------------------------------------------------------- token / poster


def test_ingest_token_and_url(monkeypatch, tmp_path):
    mod = _load_module()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "s3cret")
    assert mod.ingest_token() == hmac.new(b"s3cret", b"studio-research-ingest",
                                          hashlib.sha256).hexdigest()
    monkeypatch.delenv("STUDIO_INTERNAL_SECRET")
    d = tmp_path / ".studio" / "research"
    d.mkdir(parents=True)
    (d / ".ingest-token").write_text("file-token-xyz\n")
    assert mod.ingest_token() == "file-token-xyz"
    (d / ".ingest-token").write_text("rotated\n")  # read fresh every time
    assert mod.ingest_token() == "rotated"

    monkeypatch.setenv("STUDIO_API_PORT", "18080")
    monkeypatch.delenv("STUDIO_BIND_ADDR", raising=False)
    assert mod.ingest_url() == "http://127.0.0.1:18080/api/research/ingest"
    monkeypatch.setenv("STUDIO_BIND_ADDR", "0.0.0.0")
    assert mod.ingest_url() == "http://127.0.0.1:18080/api/research/ingest"


def test_ingest_token_matches_the_api(monkeypatch, tmp_path):
    pytest.importorskip("services.research.config")
    from services.research import config

    mod = _load_module()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "abc")
    assert mod.ingest_token() == config.ingest_token()
    monkeypatch.delenv("STUDIO_INTERNAL_SECRET")
    api_token = config.ingest_token()  # creates the file
    assert mod.ingest_token() == api_token


def test_poster_posts_batches(stub_api):
    mod = _load_module()
    poster = mod.Poster()
    rec = {"type": "Run.Program", "kind": "notebook-cell", "ts_ms": 2, "msg_id": "m-1",
           "status": "ok"}
    poster.submit(rec)
    poster.submit({**rec, "msg_id": "m-2"})
    got = []
    while sum(len(json.loads(r["body"])["events"]) for r in got) < 2:
        got.append(stub_api.get(timeout=10))
    req = got[0]
    assert req["path"] == "/api/research/ingest"
    headers = {k.lower(): v for k, v in req["headers"].items()}
    assert headers["x-studio-research"] == hmac.new(
        b"s3cret", b"studio-research-ingest", hashlib.sha256).hexdigest()
    assert headers["x-studio-internal"] == "s3cret"
    ids = [e["msg_id"] for r in got for e in json.loads(r["body"])["events"]]
    assert ids == ["m-1", "m-2"]


def test_poster_never_raises_when_api_is_down(monkeypatch, tmp_path):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("STUDIO_API_PORT", str(port))
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "s3cret")
    errors: list = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))
    mod = _load_module()
    poster = mod.Poster()
    for i in range(600):  # beyond the 512 bound: dropped, not blocking
        poster.submit({"type": "Run.Program", "kind": "notebook-cell", "ts_ms": i,
                       "msg_id": f"m{i}", "status": "ok"})
    poster.submit(None)  # type: ignore[arg-type]
    import time

    time.sleep(0.5)
    assert errors == []
