"""The user name Studio reports to the PegasusAI Bot Server.

One resolver for every record Studio sends there: chat turns (routers/chat.py),
file changes (services/change_tracking/change_log.py) and, through
docker/jupyter/jupyter_server_config.py's ``pegasusBotUserId``, the cell-toolbar
client. The research database joins those records on it, so they must agree.

JUPYTERHUB_USER is set only under JupyterHub. Elsewhere (docker compose, Open
OnDemand) chat used to send "unknown" while the toolbar sent the login name,
which left every chat and file change record of a deployment under one
anonymous user. The order below is the toolbar's: keep the two in step.
"""

from __future__ import annotations

import getpass
import os

UNKNOWN = "unknown"


def studio_user() -> str | None:
    """JUPYTERHUB_USER, else STUDIO_USER, else USER, else the login name;
    None when there is none (a uid with no passwd entry and no env)."""
    for name in ("JUPYTERHUB_USER", "STUDIO_USER", "USER"):
        value = os.environ.get(name)
        if value:
            return value
    try:
        return getpass.getuser() or None
    except Exception:  # noqa: BLE001 - no passwd entry for the uid in a container
        return None


def bot_user() -> str:
    """``studio_user()``, or "unknown" when there is none."""
    return studio_user() or UNKNOWN
