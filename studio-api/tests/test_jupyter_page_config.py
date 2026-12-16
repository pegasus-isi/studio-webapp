"""The Pegasus bot's page config must not use a JupyterLab trait that 4.7 removed.

JupyterLab 4.7 dropped ``LabApp.page_config_data``. Setting a trait that no
longer exists is fatal at startup ("Bad config encountered during
initialization"), so the :develop image's JupyterLab crash-looped and
Notebooks, its terminal and its chat were all unavailable (#749). The values
go through ``ServerApp.tornado_settings["page_config_data"]`` instead, which
both 4.6 and 4.7 read.
"""

from __future__ import annotations

import os
import types

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_JUPYTER_CFG = os.path.join(_REPO, "docker", "jupyter", "jupyter_server_config.py")


def _load(monkeypatch, **env):
    class _Config:
        def __getattr__(self, name):
            sec = types.SimpleNamespace()
            object.__setattr__(self, name, sec)
            return sec

    c = _Config()
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with open(_JUPYTER_CFG, encoding="utf-8") as fh:
        exec(compile(fh.read(), _JUPYTER_CFG, "exec"), {"get_config": lambda: c})
    return c


def test_bot_page_config_goes_through_tornado_settings(monkeypatch):
    c = _load(
        monkeypatch,
        STUDIO_ENABLE_PEGASUS_BOT="1",
        JUPYTERHUB_USER="alice",
        JUPYTERHUB_SERVICE_PREFIX="/user/alice/",
    )
    assert "LabApp" not in vars(c) or not hasattr(c.LabApp, "page_config_data")
    page = c.ServerApp.tornado_settings["page_config_data"]
    assert page["pegasusBotUserId"] == "alice"
    assert page["pegasusBotServerUrl"] == "/user/alice/api/pegasus-bot"
    # The iframe headers set earlier in the file are kept, not replaced.
    assert "Content-Security-Policy" in c.ServerApp.tornado_settings["headers"]


def test_no_page_config_when_the_bot_is_off(monkeypatch):
    c = _load(monkeypatch, STUDIO_ENABLE_PEGASUS_BOT="0")
    assert "page_config_data" not in c.ServerApp.tornado_settings


def test_config_never_sets_the_removed_labapp_trait():
    with open(_JUPYTER_CFG, encoding="utf-8") as fh:
        code = [l for l in fh if not l.lstrip().startswith("#")]
    assert not any("LabApp.page_config_data" in l for l in code)
