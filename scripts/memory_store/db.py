"""SQLite persistence layer (Imperative Shell) for the long-term memory store."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType

from .core import (
    build_search_plan,
    compute_sync_diff,
    detect_sensitive_findings,
    escape_like_pattern,
    format_display_path,
    format_fts_query,
    generate_uuidv7,
    normalize_tags,
    parse_import_line,
    plan_import_merge,
    render_memory_index,
    resolve_retrieval_policy,
    sanitize_remote_url,
    serialize_export_line,
    split_jsonl_lines,
    validate_memory_fields,
    validate_scope,
)
from .models import (
    ImportSummary,
    MemoryNotFoundError,
    MemoryRecord,
    MemoryValidationError,
    SCHEMA_VERSION,
    SensitiveDataError,
    SensitiveFinding,
    SyncStatus,
    VALID_CONFLICT_STRATEGIES,
    VALID_KINDS,
    VALID_OWNERS,
    VALID_STATUSES,
)


def default_db_path() -> Path:
    """Return the configured or default local SQLite memory DB path."""
    env_path = os.environ.get("AGY_MEMORY_DB")
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".local" / "share" / "ai-programming-practice" / "memory.sqlite"


def default_sync_jsonl_path() -> Path | None:
    """Return the configured auto-mirror JSONL path, if any."""
    env_path = os.environ.get("AGY_MEMORY_SYNC_JSONL", "").strip()
    if not env_path:
        return None
    return Path(env_path).expanduser()


def default_sync_exclude_scopes() -> tuple[str, ...]:
    """Return comma-separated scopes excluded from auto-mirror exports."""
    raw = os.environ.get("AGY_MEMORY_SYNC_EXCLUDE_SCOPES", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def default_sync_remote_url() -> str | None:
    """Return the configured sanitized sync repository remote URL, if any."""
    raw = os.environ.get("AGY_MEMORY_SYNC_REMOTE", "").strip()
    if not raw:
        return None
    return sanitize_remote_url(raw)


def _nearest_existing_dir(target_path: Path) -> Path | None:
    candidate = target_path.expanduser()
    if candidate.is_file():
        candidate = candidate.parent
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            return None
        candidate = parent
    return candidate if candidate.is_dir() else candidate.parent


def _run_remote_cmd(args: Sequence[str]) -> str | None:
    try:
        proc = subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def detect_remote_url(target_path: Path) -> str | None:
    """Auto-detect and sanitize the Git or jj remote URL containing target_path."""
    repo_dir = _nearest_existing_dir(target_path)
    if repo_dir is None:
        return None

    git_origin = _run_remote_cmd(("git", "-C", str(repo_dir), "remote", "get-url", "origin"))
    if git_origin:
        return sanitize_remote_url(git_origin)

    git_verbose = _run_remote_cmd(("git", "-C", str(repo_dir), "remote", "-v"))
    if git_verbose:
        for line in git_verbose.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[2] == "(fetch)":
                return sanitize_remote_url(parts[1])

    jj_remotes = _run_remote_cmd(("jj", "--no-pager", "-R", str(repo_dir), "git", "remote", "list"))
    if jj_remotes:
        first_url: str | None = None
        for line in jj_remotes.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            if parts[0] == "origin":
                return sanitize_remote_url(parts[1])
            if first_url is None:
                first_url = parts[1]
        if first_url:
            return sanitize_remote_url(first_url)

    return None


def write_text_atomic(path: Path, content: str) -> None:
    """Atomically write UTF-8 text, preserving symlinks and cleaning up on failure."""
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    replaced = False
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target)
        replaced = True
    finally:
        if not replaced and tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _new_memory_id() -> str:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    return generate_uuidv7(now_ms, os.urandom(10))


def _row_to_record(row: sqlite3.Row) -> MemoryRecord:
    raw_tags = json.loads(row["tags"])
    return MemoryRecord(
        id=row["id"],
        owner=row["owner"],
        from_persona=row["from_persona"],
        scope=row["scope"],
        kind=row["kind"],
        title=row["title"],
        content=row["content"],
        tags=tuple(raw_tags),
        evidence=row["evidence"],
        status=row["status"],
        superseded_by=row["superseded_by"],
        confidence=float(row["confidence"]),
        hit_count=int(row["hit_count"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        last_accessed_at=row["last_accessed_at"],
    )


def _sensitive_fields_map(
    title: str, content: str, evidence: str, tags: Sequence[str]
) -> dict[str, str]:
    return {
        "title": title,
        "content": content,
        "evidence": evidence,
        "tags": " ".join(tags),
    }


def _raise_on_findings(findings: Sequence[SensitiveFinding], context: str) -> None:
    details = ", ".join(
        f"[{f.severity}] {f.rule} in {f.field}: {f.snippet}" for f in findings
    )
    raise SensitiveDataError(f"Blocked {context} due to sensitive data: {details}")


class MemoryStore:
    """Manage a local SQLite + FTS5 long-term memory database."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        raw_path = default_db_path() if db_path is None else db_path
        self._is_memory = str(raw_path) == ":memory:"
        self.db_path = Path(str(raw_path))
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(raw_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if not self._is_memory:
            self._conn.execute("PRAGMA journal_mode = WAL")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def init_schema(self) -> None:
        """Create tables and FTS5 index if schema version is 0."""
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise MemoryValidationError(
                f"Database schema version {version} is newer than supported {SCHEMA_VERSION}."
            )
        if version == SCHEMA_VERSION:
            return

        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    from_persona TEXT,
                    scope TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '[]',
                    evidence TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    superseded_by TEXT REFERENCES memories(id),
                    confidence REAL NOT NULL DEFAULT 0.8,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_accessed_at TEXT
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_owner_status ON memories(owner, status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_kind ON memories(scope, kind)"
            )
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    memory_id UNINDEXED,
                    title,
                    content,
                    tags,
                    evidence,
                    tokenize='trigram'
                )
                """
            )
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _upsert_fts(self, conn: sqlite3.Connection, rec: MemoryRecord) -> None:
        conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (rec.id,))
        conn.execute(
            """
            INSERT INTO memories_fts (memory_id, title, content, tags, evidence)
            VALUES (?, ?, ?, ?, ?)
            """,
            (rec.id, rec.title, rec.content, " ".join(rec.tags), rec.evidence),
        )

    def rebuild_fts(self) -> None:
        """Rebuild the FTS5 index from the memories table."""
        with self._conn:
            self._rebuild_fts_in_tx(self._conn)

    def _rebuild_fts_in_tx(self, conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM memories_fts")
        rows = conn.execute(
            "SELECT id, title, content, tags, evidence FROM memories"
        ).fetchall()
        for row in rows:
            tags_str = " ".join(json.loads(row["tags"]))
            conn.execute(
                """
                INSERT INTO memories_fts (memory_id, title, content, tags, evidence)
                VALUES (?, ?, ?, ?, ?)
                """,
                (row["id"], row["title"], row["content"], tags_str, row["evidence"]),
            )

    def get_memory(self, memory_id: str) -> MemoryRecord:
        row = self._conn.execute(
            "SELECT * FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        if row is None:
            raise MemoryNotFoundError(f"Memory not found: {memory_id}")
        return _row_to_record(row)

    def add_memory(
        self,
        *,
        owner: str = "shared",
        from_persona: str | None = None,
        scope: str = "global",
        kind: str = "fact",
        title: str,
        content: str,
        tags: Iterable[str] = (),
        evidence: str = "",
        confidence: float = 0.8,
        allow_sensitive: bool = False,
    ) -> tuple[MemoryRecord, list[SensitiveFinding]]:
        """Validate, screen for secrets, and persist a new memory record."""
        raw_tags_list = list(tags)
        (
            norm_owner,
            norm_from,
            norm_scope,
            norm_kind,
            norm_status,
            norm_title,
            norm_content,
            norm_evidence,
            norm_conf,
            norm_tags,
        ) = validate_memory_fields(
            owner=owner,
            from_persona=from_persona,
            scope=scope,
            kind=kind,
            status="active",
            title=title,
            content=content,
            evidence=evidence,
            confidence=confidence,
            tags=raw_tags_list,
        )

        raw_tag_str = " ".join(t for t in raw_tags_list if isinstance(t, str))
        findings = detect_sensitive_findings(
            {
                **_sensitive_fields_map(norm_title, norm_content, norm_evidence, norm_tags),
                "tags_raw": raw_tag_str,
            }
        )
        secret_findings = [f for f in findings if f.severity == "secret"]
        if secret_findings and not allow_sensitive:
            _raise_on_findings(secret_findings, "add")

        now_iso = _utc_now_iso()
        rec = MemoryRecord(
            id=_new_memory_id(),
            owner=norm_owner,
            from_persona=norm_from,
            scope=norm_scope,
            kind=norm_kind,
            title=norm_title,
            content=norm_content,
            tags=norm_tags,
            evidence=norm_evidence,
            status=norm_status,
            superseded_by=None,
            confidence=norm_conf,
            hit_count=0,
            created_at=now_iso,
            updated_at=now_iso,
            last_accessed_at=None,
        )

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO memories (
                    id, owner, from_persona, scope, kind, title, content, tags,
                    evidence, status, superseded_by, confidence, hit_count,
                    created_at, updated_at, last_accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.id,
                    rec.owner,
                    rec.from_persona,
                    rec.scope,
                    rec.kind,
                    rec.title,
                    rec.content,
                    json.dumps(list(rec.tags), ensure_ascii=False),
                    rec.evidence,
                    rec.status,
                    rec.superseded_by,
                    rec.confidence,
                    rec.hit_count,
                    rec.created_at,
                    rec.updated_at,
                    rec.last_accessed_at,
                ),
            )
            self._upsert_fts(self._conn, rec)

        return rec, findings

    def search_memories(
        self,
        query: str = "",
        *,
        persona: str | None = None,
        mode: str = "normal",
        scope: str | None = None,
        kind: str | None = None,
        tag: str | None = None,
        include_inactive: bool = False,
        limit: int = 20,
        touch: bool = True,
    ) -> list[MemoryRecord]:
        """Search memories with retrieval isolation and Japanese-safe FTS/LIKE routing."""
        if limit < 1 or limit > 200:
            raise MemoryValidationError("limit must be between 1 and 200.")

        policy = resolve_retrieval_policy(persona, mode)
        search_kind, tokens = build_search_plan(query)

        where: list[str] = []
        params: list[object] = []
        from_clause = "memories m"

        if search_kind == "fts":
            from_clause = "memories_fts JOIN memories m ON m.id = memories_fts.memory_id"
            where.append("memories_fts MATCH ?")
            params.append(format_fts_query(tokens))
        elif search_kind == "like":
            for tok in tokens:
                pat = escape_like_pattern(tok)
                where.append(
                    "(m.title LIKE ? ESCAPE '\\' OR m.content LIKE ? ESCAPE '\\' "
                    "OR m.tags LIKE ? ESCAPE '\\' OR m.evidence LIKE ? ESCAPE '\\')"
                )
                params.extend([pat, pat, pat, pat])

        if policy.owners is not None:
            placeholders = ", ".join("?" for _ in policy.owners)
            where.append(f"m.owner IN ({placeholders})")
            params.extend(policy.owners)
        if policy.kinds is not None:
            placeholders = ", ".join("?" for _ in policy.kinds)
            where.append(f"m.kind IN ({placeholders})")
            params.extend(policy.kinds)

        if scope is not None:
            where.append("m.scope = ?")
            params.append(validate_scope(scope))
        if kind is not None:
            if kind not in VALID_KINDS:
                raise MemoryValidationError(f"Invalid kind: {kind!r}.")
            where.append("m.kind = ?")
            params.append(kind)
        if tag is not None:
            norm_tags = normalize_tags([tag])
            if norm_tags:
                where.append(
                    "EXISTS (SELECT 1 FROM json_each(m.tags) WHERE value = ?)"
                )
                params.append(norm_tags[0])
        if not include_inactive:
            where.append("m.status = 'active'")

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        sql = (
            f"SELECT m.* FROM {from_clause} {where_sql} "
            "ORDER BY m.confidence DESC, m.updated_at DESC, m.id DESC LIMIT ?"
        )
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        records = [_row_to_record(r) for r in rows]

        if touch and records:
            now_iso = _utc_now_iso()
            ids = [r.id for r in records]
            placeholders = ", ".join("?" for _ in ids)
            with self._conn:
                self._conn.execute(
                    f"UPDATE memories SET hit_count = hit_count + 1, last_accessed_at = ? "
                    f"WHERE id IN ({placeholders})",
                    [now_iso, *ids],
                )
        return records

    def list_memories(
        self,
        *,
        owner: str | None = None,
        scope: str | None = None,
        status: str = "active",
        limit: int = 100,
    ) -> list[MemoryRecord]:
        if owner is not None and owner not in VALID_OWNERS:
            raise MemoryValidationError(f"Invalid owner: {owner!r}.")
        if status != "all" and status not in VALID_STATUSES:
            raise MemoryValidationError(f"Invalid status: {status!r}.")
        if limit < 1 or limit > 1000:
            raise MemoryValidationError("limit must be between 1 and 1000.")

        where: list[str] = []
        params: list[object] = []
        if owner is not None:
            where.append("owner = ?")
            params.append(owner)
        if scope is not None:
            where.append("scope = ?")
            params.append(validate_scope(scope))
        if status != "all":
            where.append("status = ?")
            params.append(status)

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        rows = self._conn.execute(
            f"SELECT * FROM memories {where_sql} ORDER BY updated_at DESC, id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        return [_row_to_record(r) for r in rows]

    def supersede_memory(
        self,
        *,
        old_id: str,
        title: str,
        content: str,
        owner: str | None = None,
        from_persona: str | None = None,
        scope: str | None = None,
        kind: str | None = None,
        tags: Iterable[str] | None = None,
        evidence: str | None = None,
        confidence: float | None = None,
        allow_sensitive: bool = False,
    ) -> tuple[MemoryRecord, list[SensitiveFinding]]:
        """Atomically insert a replacement record and mark the old record superseded."""
        old = self.get_memory(old_id)
        if old.status != "active":
            raise MemoryValidationError(
                f"Cannot supersede memory {old_id}: status is {old.status!r} (must be 'active')."
            )
        raw_tags_list = list(old.tags if tags is None else tags)
        (
            norm_owner,
            norm_from,
            norm_scope,
            norm_kind,
            norm_status,
            norm_title,
            norm_content,
            norm_evidence,
            norm_conf,
            norm_tags,
        ) = validate_memory_fields(
            owner=old.owner if owner is None else owner,
            from_persona=old.from_persona if from_persona is None else from_persona,
            scope=old.scope if scope is None else scope,
            kind=old.kind if kind is None else kind,
            status="active",
            title=title,
            content=content,
            evidence=old.evidence if evidence is None else evidence,
            confidence=old.confidence if confidence is None else confidence,
            tags=raw_tags_list,
        )

        raw_tag_str = " ".join(t for t in raw_tags_list if isinstance(t, str))
        findings = detect_sensitive_findings(
            {
                **_sensitive_fields_map(norm_title, norm_content, norm_evidence, norm_tags),
                "tags_raw": raw_tag_str,
            }
        )
        secret_findings = [f for f in findings if f.severity == "secret"]
        if secret_findings and not allow_sensitive:
            _raise_on_findings(secret_findings, "supersede")

        now_iso = _utc_now_iso()
        new_id = _new_memory_id()
        if new_id == old.id:
            new_id = generate_uuidv7(
                int(datetime.now(timezone.utc).timestamp() * 1000) + 1,
                os.urandom(10),
            )
        new_rec = MemoryRecord(
            id=new_id,
            owner=norm_owner,
            from_persona=norm_from,
            scope=norm_scope,
            kind=norm_kind,
            title=norm_title,
            content=norm_content,
            tags=norm_tags,
            evidence=norm_evidence,
            status=norm_status,
            superseded_by=None,
            confidence=norm_conf,
            hit_count=0,
            created_at=now_iso,
            updated_at=now_iso,
            last_accessed_at=None,
        )

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO memories (
                    id, owner, from_persona, scope, kind, title, content, tags,
                    evidence, status, superseded_by, confidence, hit_count,
                    created_at, updated_at, last_accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_rec.id,
                    new_rec.owner,
                    new_rec.from_persona,
                    new_rec.scope,
                    new_rec.kind,
                    new_rec.title,
                    new_rec.content,
                    json.dumps(list(new_rec.tags), ensure_ascii=False),
                    new_rec.evidence,
                    new_rec.status,
                    new_rec.superseded_by,
                    new_rec.confidence,
                    new_rec.hit_count,
                    new_rec.created_at,
                    new_rec.updated_at,
                    new_rec.last_accessed_at,
                ),
            )
            cur = self._conn.execute(
                "UPDATE memories SET status = 'superseded', superseded_by = ?, updated_at = ? "
                "WHERE id = ? AND status = 'active'",
                (new_rec.id, now_iso, old.id),
            )
            if cur.rowcount != 1:
                raise MemoryValidationError(
                    f"Cannot supersede memory {old.id}: record is no longer active."
                )
            self._upsert_fts(self._conn, new_rec)

        return new_rec, findings

    def archive_memory(self, memory_id: str) -> MemoryRecord:
        """Mark a memory record as archived without deleting it."""
        self.get_memory(memory_id)
        now_iso = _utc_now_iso()
        with self._conn:
            self._conn.execute(
                "UPDATE memories SET status = 'archived', updated_at = ? WHERE id = ?",
                (now_iso, memory_id),
            )
        return self.get_memory(memory_id)

    def _collect_export_records(
        self,
        *,
        scope: str | None = None,
        exclude_scopes: Sequence[str] = (),
        owner: str | None = None,
        include_archived: bool = False,
    ) -> tuple[
        list[MemoryRecord],
        list[tuple[str, list[SensitiveFinding]]],
        list[SensitiveFinding],
    ]:
        norm_scope = validate_scope(scope) if scope is not None else None
        norm_excludes = tuple(validate_scope(ex) for ex in exclude_scopes)
        if owner is not None and owner not in VALID_OWNERS:
            raise MemoryValidationError(f"Invalid owner: {owner!r}.")

        where: list[str] = []
        params: list[object] = []

        if norm_scope is not None:
            where.append("scope = ?")
            params.append(norm_scope)
        for ex in norm_excludes:
            where.append("scope != ?")
            params.append(ex)
        if owner is not None:
            where.append("owner = ?")
            params.append(owner)
        if not include_archived:
            where.append("status != 'archived'")

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        rows = self._conn.execute(
            f"SELECT * FROM memories {where_sql} ORDER BY id ASC",
            params,
        ).fetchall()
        records_by_id: dict[str, MemoryRecord] = {
            r["id"]: _row_to_record(r) for r in rows
        }

        def _matches_boundary(rec: MemoryRecord) -> bool:
            if norm_scope is not None and rec.scope != norm_scope:
                return False
            if rec.scope in norm_excludes:
                return False
            if owner is not None and rec.owner != owner:
                return False
            return True

        # Include archived superseded_by targets within the same scope/owner boundary.
        # References crossing excluded scope/owner boundaries are detached in memory only.
        pending = [
            rec.superseded_by
            for rec in records_by_id.values()
            if rec.superseded_by is not None and rec.superseded_by not in records_by_id
        ]
        excluded_ref_ids: set[str] = set()
        while pending:
            ref_id = pending.pop()
            if ref_id in records_by_id or ref_id in excluded_ref_ids:
                continue
            ref_row = self._conn.execute(
                "SELECT * FROM memories WHERE id = ?", (ref_id,)
            ).fetchone()
            if ref_row is None:
                excluded_ref_ids.add(ref_id)
                continue
            ref_rec = _row_to_record(ref_row)
            if not _matches_boundary(ref_rec):
                excluded_ref_ids.add(ref_id)
                continue
            records_by_id[ref_rec.id] = ref_rec
            if ref_rec.superseded_by is not None and ref_rec.superseded_by not in records_by_id:
                pending.append(ref_rec.superseded_by)

        if excluded_ref_ids:
            for rec_id, rec in list(records_by_id.items()):
                if rec.superseded_by in excluded_ref_ids:
                    records_by_id[rec_id] = replace(rec, superseded_by=None)

        records = [records_by_id[k] for k in sorted(records_by_id.keys())]

        flagged: list[tuple[str, list[SensitiveFinding]]] = []
        all_findings: list[SensitiveFinding] = []
        for rec in records:
            findings = detect_sensitive_findings(
                _sensitive_fields_map(rec.title, rec.content, rec.evidence, rec.tags)
            )
            if findings:
                flagged.append((rec.id, findings))
                all_findings.extend(findings)

        return records, flagged, all_findings

    def export_jsonl(
        self,
        output_path: Path | None,
        *,
        scope: str | None = None,
        exclude_scopes: Sequence[str] = (),
        owner: str | None = None,
        include_archived: bool = False,
        force: bool = False,
    ) -> tuple[str, int, list[tuple[str, list[SensitiveFinding]]]]:
        """Export deterministic JSONL sorted by id, blocking secrets and local paths by default."""
        records, flagged, all_findings = self._collect_export_records(
            scope=scope,
            exclude_scopes=exclude_scopes,
            owner=owner,
            include_archived=include_archived,
        )

        if all_findings and not force:
            _raise_on_findings(all_findings, "export")

        lines = [serialize_export_line(rec) for rec in records]
        content = ("\n".join(lines) + "\n") if lines else ""
        if output_path is not None:
            write_text_atomic(output_path, content)

        return content, len(records), flagged

    def sync_status(
        self,
        jsonl_path: Path,
        *,
        scope: str | None = None,
        exclude_scopes: Sequence[str] = (),
        owner: str | None = None,
        include_archived: bool = False,
    ) -> SyncStatus:
        """Compare DB records selected for export against an existing JSONL mirror."""
        records, flagged, _ = self._collect_export_records(
            scope=scope,
            exclude_scopes=exclude_scopes,
            owner=owner,
            include_archived=include_archived,
        )
        blocker_ids = [rec_id for rec_id, _ in flagged]

        if not jsonl_path.exists():
            return compute_sync_diff(
                records,
                (),
                jsonl_exists=False,
                export_blocker_ids=blocker_ids,
            )

        norm_scope = validate_scope(scope) if scope is not None else None
        norm_excludes = tuple(validate_scope(ex) for ex in exclude_scopes)
        if owner is not None and owner not in VALID_OWNERS:
            raise MemoryValidationError(f"Invalid owner: {owner!r}.")

        try:
            raw_text = jsonl_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise MemoryValidationError(f"JSONL mirror is not valid UTF-8: {exc}") from exc

        parsed_rows: list[dict[str, object]] = []
        seen_ids: set[str] = set()
        for idx, raw_line in enumerate(split_jsonl_lines(raw_text), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            item = parse_import_line(stripped, idx)
            mem_id = str(item["id"])
            if mem_id in seen_ids:
                raise MemoryValidationError(f"Line {idx}: duplicate id in JSONL mirror: {mem_id!r}.")
            seen_ids.add(mem_id)
            parsed_rows.append(item)

        # Apply the same scope/owner/archive boundary filter to JSONL rows.
        filtered_by_id: dict[str, dict[str, object]] = {}
        all_rows_by_id = {str(r["id"]): r for r in parsed_rows}
        for item in parsed_rows:
            if norm_scope is not None and item["scope"] != norm_scope:
                continue
            if item["scope"] in norm_excludes:
                continue
            if owner is not None and item["owner"] != owner:
                continue
            if not include_archived and item["status"] == "archived":
                continue
            filtered_by_id[str(item["id"])] = item

        # Include referenced archived targets within the same boundary;
        # detach references crossing out of the boundary to match _collect_export_records.
        pending = [
            str(item["superseded_by"])
            for item in filtered_by_id.values()
            if item["superseded_by"] is not None and str(item["superseded_by"]) not in filtered_by_id
        ]
        excluded_json_ref_ids: set[str] = set()
        while pending:
            ref_id = pending.pop()
            if ref_id in filtered_by_id or ref_id in excluded_json_ref_ids:
                continue
            ref_item = all_rows_by_id.get(ref_id)
            if ref_item is None:
                excluded_json_ref_ids.add(ref_id)
                continue
            if (
                (norm_scope is not None and ref_item["scope"] != norm_scope)
                or ref_item["scope"] in norm_excludes
                or (owner is not None and ref_item["owner"] != owner)
            ):
                excluded_json_ref_ids.add(ref_id)
                continue
            filtered_by_id[ref_id] = ref_item
            if ref_item["superseded_by"] is not None and str(ref_item["superseded_by"]) not in filtered_by_id:
                pending.append(str(ref_item["superseded_by"]))

        if excluded_json_ref_ids:
            for mem_id, item in list(filtered_by_id.items()):
                if item["superseded_by"] in excluded_json_ref_ids:
                    filtered_by_id[mem_id] = {**item, "superseded_by": None}

        filtered_rows = [filtered_by_id[k] for k in sorted(filtered_by_id.keys())]

        return compute_sync_diff(
            records,
            filtered_rows,
            jsonl_exists=True,
            export_blocker_ids=blocker_ids,
        )

    def import_jsonl(
        self,
        lines: Iterable[str],
        *,
        strategy: str = "strict",
        dry_run: bool = False,
    ) -> ImportSummary:
        """Validate and idempotently merge JSONL records using two-pass FK resolution."""
        if strategy not in VALID_CONFLICT_STRATEGIES:
            raise MemoryValidationError(f"Invalid conflict strategy: {strategy!r}.")

        parsed_rows: list[dict[str, object]] = []
        seen_ids: set[str] = set()
        for idx, raw_line in enumerate(lines, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            item = parse_import_line(stripped, idx)
            mem_id = str(item["id"])
            if mem_id in seen_ids:
                raise MemoryValidationError(f"Line {idx}: duplicate id in import batch: {mem_id!r}.")
            seen_ids.add(mem_id)
            parsed_rows.append(item)

        inserted = 0
        updated = 0
        skipped = 0
        kept = 0
        conflicts: list[dict[str, object]] = []
        to_write: list[tuple[str, dict[str, object]]] = []

        for item in parsed_rows:
            mem_id = str(item["id"])
            row = self._conn.execute(
                "SELECT * FROM memories WHERE id = ?", (mem_id,)
            ).fetchone()
            existing = _row_to_record(row) if row is not None else None
            decision = plan_import_merge(existing, item, strategy)
            if decision.action == "insert":
                inserted += 1
                to_write.append(("insert", item))
            elif decision.action == "update_incoming":
                updated += 1
                to_write.append(("update", item))
            elif decision.action == "skip_same":
                skipped += 1
            elif decision.action == "keep_existing":
                kept += 1
            else:
                conflicts.append(
                    {
                        "id": mem_id,
                        "reason": decision.reason,
                        "incoming": {
                            k: (list(v) if isinstance(v, tuple) else v)
                            for k, v in item.items()
                        },
                    }
                )

        # Validate superseded_by references even during dry_run.
        if to_write:
            pending_ids = {str(item["id"]) for _, item in to_write}
            for _, item in to_write:
                sup_id = item["superseded_by"]
                if sup_id is None:
                    continue
                sup_id_str = str(sup_id)
                if sup_id_str in pending_ids:
                    continue
                target = self._conn.execute(
                    "SELECT 1 FROM memories WHERE id = ?", (sup_id_str,)
                ).fetchone()
                if target is None:
                    raise MemoryValidationError(
                        f"Record {item['id']} references missing superseded_by {sup_id_str!r}."
                    )

        if not dry_run and to_write:
            with self._conn:
                # Pass 1: insert/update rows with superseded_by = NULL to avoid FK ordering errors.
                for action, item in to_write:
                    tags_json = json.dumps(list(item["tags"]), ensure_ascii=False)  # type: ignore[arg-type]
                    if action == "insert":
                        self._conn.execute(
                            """
                            INSERT INTO memories (
                                id, owner, from_persona, scope, kind, title, content, tags,
                                evidence, status, superseded_by, confidence, hit_count,
                                created_at, updated_at, last_accessed_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 0, ?, ?, NULL)
                            """,
                            (
                                item["id"],
                                item["owner"],
                                item["from_persona"],
                                item["scope"],
                                item["kind"],
                                item["title"],
                                item["content"],
                                tags_json,
                                item["evidence"],
                                item["status"],
                                item["confidence"],
                                item["created_at"],
                                item["updated_at"],
                            ),
                        )
                    else:
                        self._conn.execute(
                            """
                            UPDATE memories
                            SET owner = ?, from_persona = ?, scope = ?, kind = ?,
                                title = ?, content = ?, tags = ?, evidence = ?,
                                status = ?, superseded_by = NULL, confidence = ?,
                                created_at = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                item["owner"],
                                item["from_persona"],
                                item["scope"],
                                item["kind"],
                                item["title"],
                                item["content"],
                                tags_json,
                                item["evidence"],
                                item["status"],
                                item["confidence"],
                                item["created_at"],
                                item["updated_at"],
                                item["id"],
                            ),
                        )

                # Pass 2: resolve superseded_by references once all rows exist.
                for _, item in to_write:
                    sup_id = item["superseded_by"]
                    if sup_id is None:
                        continue
                    target = self._conn.execute(
                        "SELECT 1 FROM memories WHERE id = ?", (sup_id,)
                    ).fetchone()
                    if target is None:
                        raise MemoryValidationError(
                            f"Record {item['id']} references missing superseded_by {sup_id!r}."
                        )
                    self._conn.execute(
                        "UPDATE memories SET superseded_by = ? WHERE id = ?",
                        (sup_id, item["id"]),
                    )

                self._rebuild_fts_in_tx(self._conn)

        return ImportSummary(
            inserted=inserted,
            updated=updated,
            skipped=skipped,
            kept=kept,
            conflicts=len(conflicts),
            conflict_records=tuple(conflicts),
        )

    def render_index_markdown(
        self,
        generated_date: str | None = None,
        max_highlights: int = 15,
        *,
        sync_jsonl_path: Path | None = None,
        sync_remote_url: str | None = None,
    ) -> str:
        """Render MEMORY_INDEX.md content for currently active records."""
        date_str = generated_date or datetime.now(timezone.utc).date().isoformat()
        records = self.list_memories(status="active", limit=1000)
        display_jsonl: str | None = None
        resolved_remote: str | None = None
        if sync_remote_url is not None:
            resolved_remote = sanitize_remote_url(sync_remote_url)
        if sync_jsonl_path is not None:
            display_jsonl = format_display_path(str(sync_jsonl_path), str(Path.home()))
            if resolved_remote is None:
                resolved_remote = detect_remote_url(sync_jsonl_path)
        return render_memory_index(
            records,
            generated_date=date_str,
            max_highlights=max_highlights,
            sync_jsonl_display=display_jsonl,
            sync_remote_url=resolved_remote,
        )
