"""The JupyterLab post-save hook that claims notebook saves for the user.

jupyter_server is not installed in the API's test environment, so the config
file is exec'd with a stub ``get_config`` — the same way Jupyter loads it —
and the hook is called directly with the keyword arguments Jupyter Server 2.x
passes. A local http.server stands in for studio-api.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

CONFIG = Path(__file__).resolve().parents[2] / "docker" / "jupyter" / "jupyter_server_config.py"


class _Bag:
    """Attribute bag: ``c.A.B = x`` works for any A, like traitlets' Config."""

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        child = _Bag()
        object.__setattr__(self, name, child)
        return child


def _load_config() -> _Bag:
    cfg = _Bag()
    glb = {"get_config": lambda: cfg, "__name__": "jupyter_server_config",
           "__file__": str(CONFIG)}
    exec(compile(CONFIG.read_text(), str(CONFIG), "exec"), glb)
    return cfg


def _hook():
    cfg = _load_config()
    hook = cfg.FileContentsManager.__dict__.get("post_save_hook")
    assert callable(hook), "FileContentsManager.post_save_hook not set"
    return hook


@pytest.fixture
def stub_api(monkeypatch, tmp_path):
    """A local HTTP server recording every request; env points the hook at it."""
    received: queue.Queue = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            received.put({"path": self.path, "headers": dict(self.headers), "body": body})
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):  # keep test output quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("STUDIO_API_PORT", str(server.server_address[1]))
    monkeypatch.delenv("STUDIO_BIND_ADDR", raising=False)
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "s3cret")
    try:
        yield received
    finally:
        server.shutdown()
        server.server_close()


def _join_new_threads(before: set[threading.Thread], timeout: float = 5.0) -> None:
    """Wait for the hook's background sender (and the server's handler) to finish."""
    for t in set(threading.enumerate()) - before:
        if t is not threading.current_thread():
            t.join(timeout)


def _call(hook, os_path: str) -> None:
    hook(model={"type": "notebook", "path": "x.ipynb"}, os_path=os_path,
         contents_manager=object())


def test_config_registers_post_save_hook(monkeypatch):
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    hook = _hook()
    assert callable(hook)


def test_config_leaves_kernel_connection_alone_without_research(monkeypatch):
    # Research mode off (the default): Jupyter's kernel websocket class stays
    # Jupyter's own.
    monkeypatch.delenv("STUDIO_RESEARCH_MODE", raising=False)
    cfg = _load_config()
    assert "kernel_websocket_connection_class" not in cfg.ServerApp.__dict__


def test_hook_posts_claim(stub_api, tmp_path):
    hook = _hook()
    os_path = str(tmp_path / "workflows" / "p" / "analysis.ipynb")

    _call(hook, os_path)
    req = stub_api.get(timeout=5)

    assert req["path"] == "/api/history/claim"
    headers = {k.lower(): v for k, v in req["headers"].items()}
    expected = hmac.new(b"s3cret", b"studio-change-claim", hashlib.sha256).hexdigest()
    assert headers["x-studio-claim"] == expected
    assert headers["x-studio-internal"] == "s3cret"
    body = json.loads(req["body"])
    assert body["paths"] == [os_path]
    assert body["actor"] == "user"
    assert body["actor_source"] == "hook"


def test_hook_reads_token_file_without_secret(stub_api, tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_INTERNAL_SECRET")
    token_dir = tmp_path / ".studio" / "history"
    token_dir.mkdir(parents=True)
    (token_dir / ".claim-token").write_text("file-token-123\n")

    hook = _hook()
    _call(hook, str(tmp_path / "n.ipynb"))
    req = stub_api.get(timeout=5)
    headers = {k.lower(): v for k, v in req["headers"].items()}
    assert headers["x-studio-claim"] == "file-token-123"
    assert "x-studio-internal" not in headers


def test_hook_never_raises_when_api_is_down(monkeypatch, tmp_path):
    # A port that was free a moment ago: connection refused.
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("STUDIO_API_PORT", str(port))
    monkeypatch.delenv("STUDIO_BIND_ADDR", raising=False)
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "s3cret")

    errors: list = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))

    hook = _hook()
    before = set(threading.enumerate())
    _call(hook, str(tmp_path / "n.ipynb"))
    # Odd inputs Jupyter could plausibly pass must not raise either.
    hook(model=None, os_path=str(tmp_path / "n.ipynb"), contents_manager=None)
    hook(model={}, os_path="", contents_manager=None, extra="ignored")
    _join_new_threads(before)
    assert errors == []


def test_hook_is_silent_when_tracking_disabled(stub_api, monkeypatch, tmp_path):
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "0")
    hook = _hook()
    before = set(threading.enumerate())
    _call(hook, str(tmp_path / "n.ipynb"))
    _join_new_threads(before)
    with pytest.raises(queue.Empty):
        stub_api.get(timeout=0.5)


def test_config_imports_nothing_from_studio_api():
    import re

    # Jupyter runs in its own process/venv; studio-api modules are not importable there.
    pattern = re.compile(
        r"^\s*(from|import)\s+(services|routers|workspace|main|db|security)\b", re.M)
    assert pattern.search(CONFIG.read_text()) is None
