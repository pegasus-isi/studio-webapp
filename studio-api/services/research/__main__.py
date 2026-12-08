"""Researcher CLI: ``python -m services.research <command>`` (run from studio-api/).

    consent grant [--protocol-version V] | withdraw | status
    delete --participant (self|p_…) --reason R [--include-exports] [--yes]
    export --out DIR [--study ID] [--participant p_… ...] [--since ISO] [--until ISO]
           [--bot-jsonl [chat=|cellbutton=|feedback=]FILE ...] [--bot-tz UTC|±HHMM|Area/City]
           [--include-provenance] [--no-text] [--no-redact-code] [--export-key-file F]
           [--contact-name N] [--contact-email E] [--allow-leaks] [--force]
    provenance <project_id> <rev|HEAD> <path> [--json]

Exit codes: 0 ok, 1 not found / failed, 2 usage, 3 export leak scan failed (the
export is then left at OUT.partial, never at OUT).
Works with the API stopped: everything reads files under ``$HOME/.studio``.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from typing import Any, Sequence

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_LEAKS = 0, 1, 2, 3


def _mod(name: str) -> Any:
    return importlib.import_module(f"services.research.{name}")


def _iso_to_ms(value: str | None) -> int | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _record_dict(rec: Any) -> dict[str, Any] | None:
    if rec is None:
        return None
    if hasattr(rec, "__dataclass_fields__"):
        from dataclasses import asdict

        return asdict(rec)
    return dict(rec) if isinstance(rec, dict) else {"value": str(rec)}


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


# --- consent ----------------------------------------------------------------------


def cmd_consent(args: argparse.Namespace) -> int:
    consent = _mod("consent")
    if args.action == "grant":
        rec = consent.grant(protocol_version=args.protocol_version)
    elif args.action == "withdraw":
        rec = consent.withdraw()
    else:
        rec = consent.read()
    _print({"consent": _record_dict(rec)})
    return EXIT_OK


# --- delete -----------------------------------------------------------------------


def cmd_delete(args: argparse.Namespace) -> int:
    events = _mod("events")
    pid = args.participant
    if pid == "self":
        pid = _mod("identity").participant_id()
    if not pid or not (pid == "UNKNOWN" or pid.startswith("p_")):
        print("error: --participant must be 'self' or a p_… id", file=sys.stderr)
        return EXIT_USAGE
    if not args.yes:
        if not sys.stdin.isatty():
            print("error: refusing to delete without --yes (stdin is not a terminal)", file=sys.stderr)
            return EXIT_USAGE
        answer = input(f"Delete every research event of {pid}? Type the id to confirm: ")
        if answer.strip() != pid:
            print("aborted", file=sys.stderr)
            return EXIT_FAIL
    n = events.delete_participant(pid, reason=args.reason)
    removed_exports = 0
    if args.include_exports:
        # Exports are whole datasets of this container; a withdrawal must not
        # leave a copy behind on the same disk.
        root = _mod("config").exports_dir()
        try:
            names = os.listdir(root)
        except FileNotFoundError:
            names = []
        for name in names:
            p = os.path.join(root, name)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.unlink(p)
            removed_exports += 1
    _print({"participant_id": pid, "events_deleted": n, "exports_removed": removed_exports})
    return EXIT_OK


# --- export -----------------------------------------------------------------------


def cmd_export(args: argparse.Namespace) -> int:
    export = _mod("export")
    botjoin = _mod("botjoin")
    participants = None
    if args.participant:
        participants = []
        for p in args.participant:
            participants.append(_mod("identity").participant_id() if p == "self" else p)
    options = export.ExportOptions(
        study=args.study,
        participants=participants,
        since_ms=args.since,
        until_ms=args.until,
        bot_jsonl=[botjoin.parse_spec(s) for s in (args.bot_jsonl or [])],
        bot_tz=args.bot_tz,
        include_provenance=args.include_provenance,
        no_text=args.no_text,
        redact_code=not args.no_redact_code,
        export_key_file=args.export_key_file,
        force=args.force,
        allow_leaks=args.allow_leaks,
        contact_name=args.contact_name,
        contact_email=args.contact_email,
    )
    try:
        botjoin.resolve_tz(args.bot_tz)
        result = export.run(args.out, options=options)
    except export.ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    _print({
        "path": result.path, "events": result.events, "code_states": result.code_states,
        "bot_rows": result.bot_rows, "leak_scan_passed": result.leak_scan_passed,
    })
    if result.contact_placeholder:
        print("warning: README.txt has a placeholder contact; pass --contact-name/--contact-email "
              "or set STUDY_CONTACT_NAME/STUDY_CONTACT_EMAIL", file=sys.stderr)
    if result.leaks:
        # Files and counts only: the matched text is exactly what must not spread.
        for leak in result.leaks:
            print(f"leak: {leak['file']} ({leak['count']} match(es))", file=sys.stderr)
        if not args.allow_leaks:
            print(f"error: leak scan failed; the export was left at {result.path}; inspect the "
                  "files above (or rerun with --allow-leaks)", file=sys.stderr)
            return EXIT_LEAKS
    return EXIT_OK


# --- provenance -------------------------------------------------------------------


async def _provenance(project_id: str, rev: str, path: str) -> list[Any]:
    provenance = _mod("provenance")
    if rev == "HEAD":
        # The only symbolic name accepted, resolved here rather than passed
        # to git: provenance.py itself takes hex only.
        from services.change_tracking import store

        provenance.check_project_id(project_id)
        head = await store.head(project_id)
        if not head:
            raise provenance.ProvenanceNotFound("no history for this project")
        rev = head
    return await provenance.line_provenance(project_id, rev, path, with_text=True)


def cmd_provenance(args: argparse.Namespace) -> int:
    provenance = _mod("provenance")
    try:
        lines = asyncio.run(_provenance(args.project_id, args.rev, args.path))
    except provenance.ProvenanceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except provenance.ProvenanceNotFound as exc:
        print(f"not found: {exc}", file=sys.stderr)
        return EXIT_FAIL
    if args.json:
        _print({"lines": [ln.as_dict() for ln in lines], "summary": provenance.summarize(lines)})
        return EXIT_OK
    for ln in lines:
        actor = f"{ln.actor}/{ln.actor_source}"
        print(f"{ln.line_no:>6} {ln.commit[:12]} {actor:<28} {ln.text or ''}")
    return EXIT_OK


# --- parser -----------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m services.research",
                                 description="Studio research-mode tools.")
    sub = ap.add_subparsers(dest="command", required=True)

    c = sub.add_parser("consent", help="grant, withdraw or show research consent")
    c.add_argument("action", choices=("grant", "withdraw", "status"))
    c.add_argument("--protocol-version", default=None)
    c.set_defaults(func=cmd_consent)

    d = sub.add_parser("delete", help="delete a participant's research events")
    d.add_argument("--participant", required=True, help="'self' or a p_… id")
    d.add_argument("--reason", required=True, choices=("withdrawal", "request", "retention", "test"))
    d.add_argument("--include-exports", action="store_true",
                   help="also remove every export under ~/.studio/research/exports")
    d.add_argument("--yes", action="store_true")
    d.set_defaults(func=cmd_delete)

    e = sub.add_parser("export", help="write a ProgSnap2 dataset")
    e.add_argument("--out", required=True)
    e.add_argument("--study", default=None)
    e.add_argument("--participant", action="append", default=None)
    e.add_argument("--since", type=_iso_to_ms, default=None)
    e.add_argument("--until", type=_iso_to_ms, default=None)
    e.add_argument("--bot-jsonl", action="append", default=None,
                   metavar="[chat=|cellbutton=|feedback=]FILE")
    e.add_argument("--bot-tz", default="UTC")
    e.add_argument("--include-provenance", action="store_true")
    e.add_argument("--no-text", action="store_true")
    e.add_argument("--no-redact-code", action="store_true")
    e.add_argument("--export-key-file", default=None)
    e.add_argument("--contact-name", default=None,
                   help="README.txt contact (default: STUDY_CONTACT_NAME, else a placeholder)")
    e.add_argument("--contact-email", default=None,
                   help="README.txt contact (default: STUDY_CONTACT_EMAIL, else a placeholder)")
    e.add_argument("--allow-leaks", action="store_true")
    e.add_argument("--force", action="store_true")
    e.set_defaults(func=cmd_export)

    p = sub.add_parser("provenance", help="who wrote each line of a file")
    p.add_argument("project_id")
    p.add_argument("rev", help="hex commit id or HEAD")
    p.add_argument("path")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_provenance)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code not in (0, None) else EXIT_OK
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
