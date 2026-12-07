"""Research instrument: a consent-gated, append-only event log of a study
participant's work in Studio, exportable as a ProgSnap2 dataset.

Nothing here runs unless ``STUDIO_RESEARCH_MODE=1`` *and* the participant has
consented (``consent.json``). With research mode off no file is created under
``~/.studio/research`` and every hook returns before doing any work.

Modules: ``config`` (flags, paths, tokens), ``identity`` (pseudonymous ids),
``consent``, ``redact`` (pure redaction functions), ``events`` (the store and
its single writer thread). Change tracking v1 (``services.change_tracking``)
works the same either way; it only switches to per-save timing while
``events.active()`` is true.
"""

from __future__ import annotations
