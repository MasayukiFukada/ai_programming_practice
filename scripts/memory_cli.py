#!/usr/bin/env python3
"""CLI entrypoint for the SQLite long-term memory store."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from memory_store import (  # noqa: E402
    MemoryNotFoundError,
    MemoryRecord,
    MemoryStore,
    MemoryValidationError,
    SensitiveDataError,
    default_db_path,
    default_sync_exclude_scopes,
    default_sync_jsonl_path,
    default_sync_remote_url,
    detect_remote_url,
    write_text_atomic,
)
from memory_store.core import format_display_path, sanitize_remote_url, split_jsonl_lines  # noqa: E402
from memory_store.models import (  # noqa: E402
    VALID_CONFLICT_STRATEGIES,
    VALID_FROM_PERSONAS,
    VALID_KINDS,
    VALID_MODES,
    VALID_OWNERS,
    VALID_STATUSES,
)


def _record_to_dict(rec: MemoryRecord) -> dict[str, object]:
    return {
        "id": rec.id,
        "owner": rec.owner,
        "from_persona": rec.from_persona,
        "scope": rec.scope,
        "kind": rec.kind,
        "title": rec.title,
        "content": rec.content,
        "tags": list(rec.tags),
        "evidence": rec.evidence,
        "status": rec.status,
        "superseded_by": rec.superseded_by,
        "confidence": rec.confidence,
        "hit_count": rec.hit_count,
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
        "last_accessed_at": rec.last_accessed_at,
    }


def _parse_tags_arg(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",")]


def _print_records(records: list[MemoryRecord], as_json: bool) -> None:
    if as_json:
        print(json.dumps([_record_to_dict(r) for r in records], ensure_ascii=False, indent=2))
        return
    if not records:
        print("(no matching memories)")
        return
    for rec in records:
        origin = f" from={rec.from_persona}" if rec.from_persona else ""
        tags = f" tags={','.join(rec.tags)}" if rec.tags else ""
        print(
            f"[{rec.id}] owner={rec.owner}{origin} scope={rec.scope} "
            f"kind={rec.kind} status={rec.status} conf={rec.confidence:.2f}{tags}"
        )
        print(f"  title: {rec.title}")
        print(f"  content: {rec.content}")
        if rec.evidence:
            print(f"  evidence: {rec.evidence}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SQLite long-term memory store CLI")
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help=f"Path to SQLite DB (default: AGY_MEMORY_DB or {default_db_path()})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Initialize database schema and FTS5 index")

    p_add = sub.add_parser("add", help="Add a new memory record")
    p_add.add_argument("--owner", choices=VALID_OWNERS, default="shared")
    p_add.add_argument("--from-persona", choices=VALID_FROM_PERSONAS, default=None)
    p_add.add_argument("--scope", default="global")
    p_add.add_argument("--kind", choices=VALID_KINDS, required=True)
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--content", required=True)
    p_add.add_argument("--tags", default="", help="Comma-separated tags")
    p_add.add_argument("--evidence", default="")
    p_add.add_argument("--confidence", type=float, default=0.8)
    p_add.add_argument("--allow-sensitive", action="store_true")
    p_add.add_argument("--sync-jsonl", type=Path, default=None)
    p_add.add_argument("--no-sync", action="store_true")
    p_add.add_argument("--json", action="store_true")

    p_search = sub.add_parser("search", help="Search memories with isolation modes")
    p_search.add_argument("query", nargs="?", default="")
    p_search.add_argument("--persona", choices=VALID_OWNERS, default=None)
    p_search.add_argument("--mode", choices=VALID_MODES, default="normal")
    p_search.add_argument("--scope", default=None)
    p_search.add_argument("--kind", choices=VALID_KINDS, default=None)
    p_search.add_argument("--tag", default=None)
    p_search.add_argument("--include-inactive", action="store_true")
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--no-touch", action="store_true")
    p_search.add_argument("--json", action="store_true")

    p_list = sub.add_parser("list", help="List memory records")
    p_list.add_argument("--owner", choices=VALID_OWNERS, default=None)
    p_list.add_argument("--scope", default=None)
    p_list.add_argument("--status", choices=(*VALID_STATUSES, "all"), default="active")
    p_list.add_argument("--limit", type=int, default=100)
    p_list.add_argument("--json", action="store_true")

    p_sup = sub.add_parser("supersede", help="Replace an existing memory atomically")
    p_sup.add_argument("old_id")
    p_sup.add_argument("--title", required=True)
    p_sup.add_argument("--content", required=True)
    p_sup.add_argument("--owner", choices=VALID_OWNERS, default=None)
    p_sup.add_argument("--from-persona", choices=VALID_FROM_PERSONAS, default=None)
    p_sup.add_argument("--scope", default=None)
    p_sup.add_argument("--kind", choices=VALID_KINDS, default=None)
    p_sup.add_argument("--tags", default=None)
    p_sup.add_argument("--evidence", default=None)
    p_sup.add_argument("--confidence", type=float, default=None)
    p_sup.add_argument("--allow-sensitive", action="store_true")
    p_sup.add_argument("--sync-jsonl", type=Path, default=None)
    p_sup.add_argument("--no-sync", action="store_true")
    p_sup.add_argument("--json", action="store_true")

    p_arch = sub.add_parser("archive", help="Archive a memory record without deleting")
    p_arch.add_argument("memory_id")
    p_arch.add_argument("--sync-jsonl", type=Path, default=None)
    p_arch.add_argument("--no-sync", action="store_true")

    p_exp = sub.add_parser("export", help="Export deterministic JSONL")
    p_exp.add_argument("--output", type=Path, default=None)
    p_exp.add_argument("--scope", default=None)
    p_exp.add_argument("--exclude-scope", action="append", default=[])
    p_exp.add_argument("--owner", choices=VALID_OWNERS, default=None)
    p_exp.add_argument("--include-archived", action="store_true")
    p_exp.add_argument("--force", action="store_true")

    p_imp = sub.add_parser("import", help="Import JSONL idempotently")
    p_imp.add_argument("--input", type=Path, default=None)
    p_imp.add_argument("--strategy", choices=VALID_CONFLICT_STRATEGIES, default="strict")
    p_imp.add_argument("--dry-run", action="store_true")
    p_imp.add_argument("--conflicts-out", type=Path, default=None)

    p_sync = sub.add_parser("sync-status", help="Compare DB against JSONL mirror")
    p_sync.add_argument("--jsonl", type=Path, default=None)
    p_sync.add_argument("--remote", default=None)
    p_sync.add_argument("--scope", default=None)
    p_sync.add_argument("--exclude-scope", action="append", default=None)
    p_sync.add_argument("--owner", choices=VALID_OWNERS, default=None)
    p_sync.add_argument("--include-archived", action="store_true")
    p_sync.add_argument("--check", action="store_true", help="Exit 3 when out of sync")
    p_sync.add_argument("--json", action="store_true")

    p_idx = sub.add_parser("render-index", help="Render lightweight MEMORY_INDEX.md")
    p_idx.add_argument("--output", type=Path, default=None)
    p_idx.add_argument("--max-highlights", type=int, default=15)
    p_idx.add_argument("--sync-jsonl", type=Path, default=None)
    p_idx.add_argument("--sync-remote", default=None)

    return parser


def _emit_warnings(warnings: list[object]) -> None:
    for w in warnings:
        print(
            f"warning: [{w.severity}] {w.rule} in {w.field}: {w.snippet}",  # type: ignore[attr-defined]
            file=sys.stderr,
        )


def _auto_mirror_export(
    store: MemoryStore,
    sync_jsonl_arg: Path | None,
    no_sync: bool,
) -> None:
    if no_sync:
        return
    sync_path = sync_jsonl_arg if sync_jsonl_arg is not None else default_sync_jsonl_path()
    if sync_path is None:
        return
    display_path = format_display_path(str(sync_path), str(Path.home()))
    try:
        exclude_scopes = default_sync_exclude_scopes()
        _, count, _ = store.export_jsonl(
            sync_path,
            exclude_scopes=exclude_scopes,
            force=False,
        )
    except (SensitiveDataError, MemoryValidationError, OSError) as exc:
        print(
            f"warning: auto-mirror skipped ({exc}). "
            "Fix or exclude flagged records, then run sync-status / export.",
            file=sys.stderr,
        )
        return
    print(f"synced: {count} records -> {display_path}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        with MemoryStore(args.db) as store:
            store.init_schema()
            if args.command == "init":
                print(f"initialized: {store.db_path}")
                return 0

            if args.command == "add":
                rec, warnings = store.add_memory(
                    owner=args.owner,
                    from_persona=args.from_persona,
                    scope=args.scope,
                    kind=args.kind,
                    title=args.title,
                    content=args.content,
                    tags=_parse_tags_arg(args.tags),
                    evidence=args.evidence,
                    confidence=args.confidence,
                    allow_sensitive=args.allow_sensitive,
                )
                _emit_warnings(warnings)
                _auto_mirror_export(store, args.sync_jsonl, args.no_sync)
                _print_records([rec], args.json)
                return 0

            if args.command == "search":
                records = store.search_memories(
                    args.query,
                    persona=args.persona,
                    mode=args.mode,
                    scope=args.scope,
                    kind=args.kind,
                    tag=args.tag,
                    include_inactive=args.include_inactive,
                    limit=args.limit,
                    touch=not args.no_touch,
                )
                _print_records(records, args.json)
                return 0

            if args.command == "list":
                records = store.list_memories(
                    owner=args.owner,
                    scope=args.scope,
                    status=args.status,
                    limit=args.limit,
                )
                _print_records(records, args.json)
                return 0

            if args.command == "supersede":
                tags = None if args.tags is None else _parse_tags_arg(args.tags)
                rec, warnings = store.supersede_memory(
                    old_id=args.old_id,
                    title=args.title,
                    content=args.content,
                    owner=args.owner,
                    from_persona=args.from_persona,
                    scope=args.scope,
                    kind=args.kind,
                    tags=tags,
                    evidence=args.evidence,
                    confidence=args.confidence,
                    allow_sensitive=args.allow_sensitive,
                )
                _emit_warnings(warnings)
                _auto_mirror_export(store, args.sync_jsonl, args.no_sync)
                _print_records([rec], args.json)
                return 0

            if args.command == "archive":
                rec = store.archive_memory(args.memory_id)
                _auto_mirror_export(store, args.sync_jsonl, args.no_sync)
                print(f"archived: {rec.id}")
                return 0

            if args.command == "export":
                content, count, flagged = store.export_jsonl(
                    args.output,
                    scope=args.scope,
                    exclude_scopes=args.exclude_scope,
                    owner=args.owner,
                    include_archived=args.include_archived,
                    force=args.force,
                )
                for rec_id, findings in flagged:
                    print(f"warning: record {rec_id} flagged during forced export", file=sys.stderr)
                    _emit_warnings(findings)
                if args.output is None:
                    sys.stdout.write(content)
                else:
                    print(f"exported {count} records to {args.output}", file=sys.stderr)
                return 0

            if args.command == "import":
                try:
                    if args.input is not None:
                        raw_text = args.input.read_bytes().decode("utf-8")
                    else:
                        raw_text = sys.stdin.buffer.read().decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise MemoryValidationError(f"Input is not valid UTF-8: {exc}") from exc
                lines = split_jsonl_lines(raw_text)
                summary = store.import_jsonl(
                    lines,
                    strategy=args.strategy,
                    dry_run=args.dry_run,
                )
                if not args.dry_run and args.conflicts_out is not None and summary.conflict_records:
                    conflict_text = (
                        "\n".join(
                            json.dumps(c, ensure_ascii=False, sort_keys=True)
                            for c in summary.conflict_records
                        )
                        + "\n"
                    )
                    write_text_atomic(args.conflicts_out, conflict_text)
                elif args.dry_run and args.conflicts_out is not None and summary.conflict_records:
                    print(
                        "note: --conflicts-out was not written because --dry-run is enabled",
                        file=sys.stderr,
                    )
                prefix = "dry-run " if args.dry_run else ""
                print(
                    f"{prefix}import: inserted={summary.inserted} updated={summary.updated} "
                    f"skipped={summary.skipped} kept={summary.kept} conflicts={summary.conflicts}"
                )
                return 0

            if args.command == "sync-status":
                jsonl_path = args.jsonl if args.jsonl is not None else default_sync_jsonl_path()
                if jsonl_path is None:
                    raise MemoryValidationError(
                        "No JSONL mirror path specified. Pass --jsonl or set AGY_MEMORY_SYNC_JSONL."
                    )
                exclude_scopes = (
                    tuple(args.exclude_scope)
                    if args.exclude_scope is not None
                    else default_sync_exclude_scopes()
                )
                status = store.sync_status(
                    jsonl_path,
                    scope=args.scope,
                    exclude_scopes=exclude_scopes,
                    owner=args.owner,
                    include_archived=args.include_archived,
                )
                if args.remote is not None:
                    remote_url = sanitize_remote_url(args.remote)
                else:
                    remote_url = default_sync_remote_url() or detect_remote_url(jsonl_path)
                display_jsonl = format_display_path(str(jsonl_path), str(Path.home()))
                payload = {
                    "status": "in_sync" if status.is_in_sync else "out_of_sync",
                    "jsonl_exists": status.jsonl_exists,
                    "sync_jsonl": display_jsonl,
                    "sync_remote": remote_url,
                    "in_sync_count": status.in_sync_count,
                    "db_only_ids": list(status.db_only_ids),
                    "jsonl_only_ids": list(status.jsonl_only_ids),
                    "db_newer_ids": list(status.db_newer_ids),
                    "jsonl_newer_ids": list(status.jsonl_newer_ids),
                    "conflict_ids": list(status.conflict_ids),
                    "export_blocker_ids": list(status.export_blocker_ids),
                }
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print(f"status: {payload['status']}")
                    print(f"sync_jsonl: {display_jsonl}")
                    print(f"sync_remote: {remote_url or '(not detected)'}")
                    print(
                        f"counts: in_sync={status.in_sync_count} "
                        f"db_only={len(status.db_only_ids)} "
                        f"jsonl_only={len(status.jsonl_only_ids)} "
                        f"db_newer={len(status.db_newer_ids)} "
                        f"jsonl_newer={len(status.jsonl_newer_ids)} "
                        f"conflicts={len(status.conflict_ids)} "
                        f"export_blockers={len(status.export_blocker_ids)}"
                    )
                    for label, ids in (
                        ("db_only", status.db_only_ids),
                        ("jsonl_only", status.jsonl_only_ids),
                        ("db_newer", status.db_newer_ids),
                        ("jsonl_newer", status.jsonl_newer_ids),
                        ("conflicts", status.conflict_ids),
                        ("export_blockers", status.export_blocker_ids),
                    ):
                        if ids:
                            print(f"  {label}: {', '.join(ids)}")
                    if not status.is_in_sync:
                        print(
                            "next: run 'export' (if db is newer) or 'import --dry-run' (if jsonl is newer)."
                        )
                if args.check and not status.is_in_sync:
                    return 3
                return 0

            if args.command == "render-index":
                sync_jsonl = (
                    args.sync_jsonl
                    if args.sync_jsonl is not None
                    else default_sync_jsonl_path()
                )
                sync_remote = (
                    args.sync_remote
                    if args.sync_remote is not None
                    else default_sync_remote_url()
                )
                rendered = store.render_index_markdown(
                    max_highlights=args.max_highlights,
                    sync_jsonl_path=sync_jsonl,
                    sync_remote_url=sync_remote,
                )
                if args.output is None:
                    sys.stdout.write(rendered)
                else:
                    write_text_atomic(args.output, rendered)
                    print(f"rendered index to {args.output}", file=sys.stderr)
                return 0

    except SensitiveDataError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (MemoryValidationError, MemoryNotFoundError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
