# JupyterLab server configuration for PegasusAI Studio.
#
# This config enables:
# - Terminals in the browser
# - Iframe embedding (no X-Frame-Options restriction)
# - Permissive CSP for embedding in Studio UI
# - jupyter-ai integration with LLM providers

c = get_config()  # noqa: F821 — Jupyter config magic

# --- Server basics ---
import os as _os_port

c.ServerApp.ip = _os_port.environ.get("STUDIO_BIND_ADDR", "127.0.0.1")
# jupyter.sh passes --ip/--port on the command line, which wins over this
# file. Both read the same environment so the two cannot disagree, and a
# jupyter started without the wrapper still lands on the session's port.
c.ServerApp.port = int(_os_port.environ.get("STUDIO_JUPYTER_PORT") or 8889)
c.ServerApp.base_url = "/jupyter/"
c.ServerApp.token = ""
c.ServerApp.password = ""
c.ServerApp.open_browser = False
c.ServerApp.allow_origin = "*"
c.ServerApp.allow_remote_access = True

# --- Terminals ---
c.ServerApp.terminals_enabled = True
c.TerminalManager.shell_command = ["/bin/bash"]

# --- Iframe embedding ---
# Disable X-Frame-Options so JupyterLab can be embedded in an iframe
c.ServerApp.tornado_settings = {
    "headers": {
        "Content-Security-Policy": (
            "frame-ancestors 'self' * ; "
            "default-src 'self' 'unsafe-inline' 'unsafe-eval' "
            "data: blob: ws: wss: http: https: ;"
        ),
    },
    # Keep websocket_ping_timeout <= websocket_ping_interval. Otherwise
    # jupyter_server logs a warning on every kernel connect and clamps the
    # timeout itself ("websocket_ping_timeout (90000) cannot be longer than
    # websocket_ping_interval (30000)").
    "websocket_ping_interval": 30000,
    "websocket_ping_timeout": 30000,
}

# --- Disable XSRF for API calls from the Studio iframe ---
c.ServerApp.disable_check_xsrf = True

# --- Collaborative editing (jupyter-collaboration / RTC) ---
# Disabled: with jupyter-collaboration 4.x behind the nginx proxy, opening a
# document hangs (the /api/sessions POST never returns and the collaboration
# websocket fails), surfacing in the UI as "Unable to reconnect to the server".
# The studio is single-user, so RTC is not needed — disabling it makes
# JupyterLab use the classic (non-RTC) document model, which opens reliably.
try:
    c.YDocExtension.disable_rtc = True
except Exception:
    pass

# --- jupyter-ai configuration ---
# jupyter-ai reads API keys from environment variables set by the
# Studio API before launching JupyterLab. No static config needed.
# Supported env vars: ANTHROPIC_API_KEY, OPENAI_API_KEY, etc.

# --- PegasusAI Bot cell-toolbar client (@gclab/pegasus-ai-client) ---
# Auto-configure the optional TauferLab bot client without a manual form:
# expose the fixed server URL and the environment-derived user to the
# frontend via PageConfig (our configPlugin overlay reads these). Distinct
# from the studio's own jupyter-pegasusai-chat extension. Set
# STUDIO_ENABLE_PEGASUS_BOT=0 to skip injection (the extension then stays
# inert / falls back to its manual settings form).
import os as _os
import getpass as _getpass

if _os.environ.get("STUDIO_ENABLE_PEGASUS_BOT", "1").lower() not in (
    "0", "false", "no",
):
    _bot_user = (
        _os.environ.get("JUPYTERHUB_USER")
        or _os.environ.get("STUDIO_USER")
        or _os.environ.get("USER")
        or ""
    )
    if not _bot_user:
        try:
            _bot_user = _getpass.getuser()
        except Exception:
            _bot_user = ""
    # The extension fetches its server from the BROWSER, but the bot server
    # (PEGASUS_BOT_SERVER_URL, e.g. http://server.ai-bot:8000) is a
    # cluster-internal HTTP service — unreachable from the browser (mixed
    # content on the HTTPS origin + internal DNS). So point the extension at a
    # same-origin proxy (studio-api /api/pegasus-bot forwards to the real
    # server from inside the pod). Prefix-aware so it routes to this user's
    # pod under JupyterHub. Set PEGASUS_BOT_CLIENT_URL to override (e.g. a
    # browser-reachable server, skipping the proxy).
    _prefix = _os.environ.get("JUPYTERHUB_SERVICE_PREFIX", "").rstrip("/")
    _bot_client_url = _os.environ.get(
        "PEGASUS_BOT_CLIENT_URL", f"{_prefix}/api/pegasus-bot"
    )
    # LabApp.page_config_data surfaces as PageConfig.getOption(...) in the
    # JupyterLab frontend. Evaluated at server start, so it sees the per-user
    # environment (JUPYTERHUB_USER etc.).
    c.LabApp.page_config_data = {
        "pegasusBotServerUrl": _bot_client_url,
        "pegasusBotUserId": _bot_user,
    }

# --- Change tracking: attribute notebook/file saves to the user ---
# Studio keeps a per-project history of every file change (studio-api
# services/change_tracking). A save in JupyterLab is the user's, but the
# watcher that records it cannot tell a Jupyter save from an AI tool's write,
# so after each save this hook tells studio-api "that path was the user's"
# (POST /api/history/claim). Strictly best-effort: a daemon thread, a 1 s
# timeout, every error swallowed — a slow or absent studio-api must never make
# a save hang or fail. Nothing from studio-api is imported: this runs in the
# Jupyter server's interpreter. STUDIO_CHANGE_TRACKING=0 turns it off.
import hashlib as _ct_hashlib
import hmac as _ct_hmac
import json as _ct_json
import logging as _ct_logging
import threading as _ct_threading
import urllib.request as _ct_urlrequest

_ct_log = _ct_logging.getLogger("studio.change_tracking")
_CT_WILDCARD_ADDRS = ("", "0.0.0.0", "::", "[::]", "*")


def _studio_claim_token():
    # Same derivation as studio-api's change_tracking.config.claim_token():
    # with the internal secret set it is derived from it; otherwise studio-api
    # writes a random token file, read fresh on every call because studio-api
    # may (re)create it after Jupyter started.
    secret = _os.environ.get("STUDIO_INTERNAL_SECRET", "")
    if secret:
        return _ct_hmac.new(
            secret.encode(), b"studio-change-claim", _ct_hashlib.sha256
        ).hexdigest()
    home = _os.environ.get("HOME") or "/tmp"
    try:
        with open(_os.path.join(home, ".studio", "history", ".claim-token")) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _studio_claim_url():
    # The API binds STUDIO_BIND_ADDR. A wildcard bind is reachable on
    # loopback, and loopback is what the claim endpoint requires.
    host = (_os.environ.get("STUDIO_BIND_ADDR") or "").strip()
    if host in _CT_WILDCARD_ADDRS:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = (_os.environ.get("STUDIO_API_PORT") or "").strip() or "8080"
    return f"http://{host}:{port}/api/history/claim"


def _studio_send_claim(os_path):
    try:
        token = _studio_claim_token()
        if not token:
            return  # studio-api has not made a token yet: nothing can verify us
        headers = {"Content-Type": "application/json", "X-Studio-Claim": token}
        secret = _os.environ.get("STUDIO_INTERNAL_SECRET", "")
        if secret:
            headers["X-Studio-Internal"] = secret
        body = _ct_json.dumps(
            {"paths": [os_path], "actor": "user", "actor_source": "hook"}
        ).encode()
        req = _ct_urlrequest.Request(
            _studio_claim_url(), data=body, headers=headers, method="POST"
        )
        with _ct_urlrequest.urlopen(req, timeout=1) as resp:
            resp.read()
    except Exception as e:  # noqa: BLE001 - never affects the save
        _ct_log.debug("studio change claim failed: %s", e)


def _studio_resolve_hook(hook):
    # post_save_hook may be configured as an import string ("pkg.mod.func").
    if isinstance(hook, str):
        import importlib

        mod, _, attr = hook.rpartition(".")
        return getattr(importlib.import_module(mod), attr)
    return hook


# A hook configured before this point (an earlier config file) keeps running:
# ours chains it rather than replacing it. Membership, not attribute access —
# reading an unset key on a traitlets Config creates a lazy placeholder value.
_studio_prev_post_save_hook = None
try:
    if "post_save_hook" in c.FileContentsManager:
        _studio_prev_post_save_hook = c.FileContentsManager["post_save_hook"]
except Exception:
    _studio_prev_post_save_hook = None


def _studio_post_save(model=None, os_path=None, contents_manager=None, **kwargs):
    prev = _studio_prev_post_save_hook
    if prev is not None:
        hook = _studio_resolve_hook(prev)
        if callable(hook):
            # Not swallowed: the existing hook's failures are reported by
            # Jupyter exactly as they were before this hook was chained.
            hook(model=model, os_path=os_path, contents_manager=contents_manager, **kwargs)
    try:
        if _os.environ.get("STUDIO_CHANGE_TRACKING", "1") == "0" or not os_path:
            return
        _ct_threading.Thread(
            target=_studio_send_claim,
            args=(_os.path.abspath(str(os_path)),),
            name="studio-change-claim",
            daemon=True,
        ).start()
    except Exception as e:  # noqa: BLE001
        _ct_log.debug("studio change claim not sent: %s", e)


c.FileContentsManager.post_save_hook = _studio_post_save

# --- Research instrument: notebook cell executions (off by default) ---
# Only with STUDIO_RESEARCH_MODE=1, the "notebook" source enabled and no
# kernel gateway: the kernel websocket connection class is swapped for a
# subclass that observes execute_request / execute_reply on the shell channel
# and posts one Run.Program record per cell run to studio-api's loopback-only
# /api/research/ingest (studio_jupyter_research.py, copied next to this file).
# studio-api re-checks research mode and the source and drops records when
# either is off. Any failure here leaves Jupyter's default class in place.
_STUDIO_RESEARCH_DEFAULT_SOURCES = ("files", "chat", "workflows", "notebook", "bot")


def _studio_research_wanted():
    if _os.environ.get("STUDIO_RESEARCH_MODE", "0") != "1":
        return False
    raw = _os.environ.get("STUDIO_RESEARCH_SOURCES")
    if raw is None or not raw.strip():
        srcs = _STUDIO_RESEARCH_DEFAULT_SOURCES
    else:
        srcs = tuple(s.strip().lower() for s in raw.split(",") if s.strip())
    if "notebook" not in srcs:
        return False
    # A gateway replaces the connection class with its own; ours would break it.
    if _os.environ.get("JUPYTER_GATEWAY_URL", "").strip():
        return False
    try:
        if "url" in c.GatewayClient and c.GatewayClient["url"]:
            return False
    except Exception:
        pass
    return True


if _studio_research_wanted():
    try:
        import importlib.util as _sr_importlib_util

        _sr_here = _os.path.dirname(_os.path.abspath(globals().get("__file__") or ""))
        _sr_spec = _sr_importlib_util.spec_from_file_location(
            "studio_jupyter_research",
            _os.path.join(_sr_here, "studio_jupyter_research.py"),
        )
        _sr_mod = _sr_importlib_util.module_from_spec(_sr_spec)
        _sr_spec.loader.exec_module(_sr_mod)
        from jupyter_server.services.kernels.connection.channels import (
            ZMQChannelsWebsocketConnection as _SrZMQConnection,
        )

        c.ServerApp.kernel_websocket_connection_class = _sr_mod.make_connection_class(
            _SrZMQConnection
        )
    except Exception as e:  # noqa: BLE001
        _ct_log.debug("studio research notebook hook not loaded: %s", e)
