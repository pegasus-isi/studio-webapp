"""Automatic change tracking for workflow projects.

Every file change under ``$HOME/workflows/<project>/`` — from the file API,
the AI chat tools, a terminal, Jupyter, or anything else on disk — is
committed to a per-project shadow git repository
(``~/.studio/history/<project>.git``) and indexed in the ``file_changes``
table with who made it (user / AI / unknown). See worker.py for the pipeline
and store.py for the git rules. ``STUDIO_CHANGE_TRACKING=0`` turns it off.
"""

from __future__ import annotations

import importlib
from typing import Any

from . import config, store
from .worker import ChangeTracker, tracker

__all__ = ["ChangeTracker", "config", "ledger", "store", "tracker"]


def __getattr__(name: str) -> Any:
    # The ledger is imported on first use rather than here, so a problem in
    # it surfaces where a claim is made (and is swallowed there) instead of
    # breaking every import of the package.
    if name == "ledger":
        return importlib.import_module(f"{__name__}.ledger")
    raise AttributeError(name)
