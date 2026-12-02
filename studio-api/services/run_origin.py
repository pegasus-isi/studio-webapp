"""Who submitted a run: Studio's Run button, or an AI agent.

Every run a user's workspace holds was planned under the user's identity, so
the scheduler, the audit trail and the run list all attribute it to the user,
whichever of them started it. That says nothing about whether the *user* or an
*assistant acting for them* made the decision to submit. This module records
that distinction on the run itself.

How the mark gets there
-----------------------
Through Pegasus properties, because the planner already writes every
``pegasus.*`` property it saw into the run directory
(``pegasus.<n>.properties``, named by ``braindump.yml``'s ``properties`` key),
and no path into ``pegasus-plan`` can skip the planner.

- **Agents** get two environment variables in the process Studio launches
  them as (the OpenCode engine behind the chat panel, an AI tool terminal).
  Pegasus turns any ``_PEGASUS...`` variable into a property
  (``CommonProperties.retrievePropertiesFromEnvironment``: drop the leading
  ``_``, lower-case, ``__`` becomes ``.``), so
  ``_PEGASUS__STUDIO__SUBMITTED_BY=agent`` is ``pegasus.studio.submitted_by``.
  Every command the agent runs inherits them, which is what makes this work
  for the path agents actually take: ``python workflow_generator.py`` calling
  ``Workflow.plan(submit=True)``, which runs ``$PEGASUS_HOME/bin/pegasus-plan``
  by absolute path, so a ``pegasus-plan`` wrapper on PATH would never see it.
- **Studio's own Run** passes ``-Dpegasus.studio.submitted_by=studio`` on the
  planner's command line, which works the same whether planning runs here or
  on the submit host (``remote_exec`` uses ``getenv = false``, so an
  environment variable would not survive the trip).

What it is not
--------------
A record, not a control. A process the user owns can unset the variables, and
anything planned from a plain terminal, a notebook, or before this existed
carries no mark at all; it reads as ``None`` ("not recorded"), never as "the
user". An agent the user starts by hand from a plain terminal inherits that
terminal's (empty) marking. The mark answers "did an assistant Studio launched
submit this?", which is what the run list needs to show; it is not evidence
that a human did not.
"""

from __future__ import annotations

import os
import re
from typing import Any

import structlog

log = structlog.get_logger()

PROP_SUBMITTED_BY = "pegasus.studio.submitted_by"
PROP_AGENT = "pegasus.studio.agent"

SUBMITTED_BY_STUDIO = "studio"
SUBMITTED_BY_AGENT = "agent"
_SUBMITTED_BY_VALUES = (SUBMITTED_BY_STUDIO, SUBMITTED_BY_AGENT)

# The environment spelling of each property (see the module docstring).
ENV_SUBMITTED_BY = "_PEGASUS__STUDIO__SUBMITTED_BY"
ENV_AGENT = "_PEGASUS__STUDIO__AGENT"

# A tool id is shown in the UI and fed to the model, and it is read back from a
# file any process the user runs can write. Keep it to a short identifier.
_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")

# A properties file larger than this is not one the planner wrote.
_MAX_PROPERTIES_BYTES = 1_000_000


def agent_env(agent: str) -> dict[str, str]:
    """Environment overlay marking every plan made under it as *agent*'s."""
    tool = (agent or "").strip().lower()
    env = {ENV_SUBMITTED_BY: SUBMITTED_BY_AGENT}
    if _AGENT_RE.match(tool):
        env[ENV_AGENT] = tool
    return env


def studio_plan_args() -> list[str]:
    """Planner arguments marking a plan as made by Studio's Run."""
    return [f"-D{PROP_SUBMITTED_BY}={SUBMITTED_BY_STUDIO}"]


def _unescape(value: str) -> str:
    r"""Undo java.util.Properties.store() escaping (``\:``, ``\=``, ``\ ``...).

    Only what a short identifier can contain; ``\uXXXX`` is decoded too so a
    hand-edited file reads the same as a stored one.
    """
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            if nxt == "u" and i + 5 < len(value):
                try:
                    out.append(chr(int(value[i + 2 : i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append({"t": "\t", "n": "\n", "r": "\r", "f": "\f"}.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _read_props(path: str, wanted: tuple[str, ...]) -> dict[str, str]:
    """The *wanted* keys from a Java properties file, or {} if unreadable.

    Deliberately not a full parser: the planner writes one ``key=value`` per
    line, and the two keys read here never span lines.
    """
    found: dict[str, str] = {}
    try:
        if os.path.getsize(path) > _MAX_PROPERTIES_BYTES:
            return found
        with open(path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line[0] in "#!":
                    continue
                m = re.match(r"((?:\\.|[^=:\s\\])+)\s*[=:\s]\s*(.*)$", line)
                if not m:
                    continue
                key = _unescape(m.group(1))
                if key in wanted:
                    found[key] = _unescape(m.group(2)).strip()
    except OSError:
        return {}
    return found


def read_origin(run_dir: str, braindump: dict[str, Any]) -> dict[str, str | None]:
    """``{"submitted_by": ..., "agent": ...}`` for a run, from its own files.

    ``submitted_by`` is ``"studio"``, ``"agent"`` or None (not recorded);
    ``agent`` is the tool id, or None. Never raises: a run whose origin cannot
    be read is a run whose origin was not recorded.
    """
    origin: dict[str, str | None] = {"submitted_by": None, "agent": None}
    name = braindump.get("properties") if isinstance(braindump, dict) else None
    if not isinstance(name, str) or not name:
        return origin
    # braindump names the file relative to the run dir; refuse anything that
    # would read outside it.
    path = os.path.join(run_dir, name)
    if os.path.dirname(os.path.normpath(path)) != os.path.normpath(run_dir):
        return origin
    props = _read_props(path, (PROP_SUBMITTED_BY, PROP_AGENT))
    by = props.get(PROP_SUBMITTED_BY, "").lower()
    if by in _SUBMITTED_BY_VALUES:
        origin["submitted_by"] = by
    agent = props.get(PROP_AGENT, "").lower()
    if by == SUBMITTED_BY_AGENT and _AGENT_RE.match(agent):
        origin["agent"] = agent
    return origin
