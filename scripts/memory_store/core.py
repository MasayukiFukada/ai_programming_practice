"""Pure domain logic for validation, isolation policies, redaction, search, and sync.

This module intentionally performs no file I/O, network calls, clock reads, or RNG calls.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone

from .models import (
    MemoryRecord,
    MemoryValidationError,
    MergeDecision,
    RetrievalPolicy,
    SCHEMA_VERSION,
    SensitiveFinding,
    VALID_CONFLICT_STRATEGIES,
    VALID_FROM_PERSONAS,
    VALID_KINDS,
    VALID_MODES,
    VALID_OWNERS,
    VALID_STATUSES,
)

_SCOPE_PROJECT_RE = re.compile(r"^project:[A-Za-z0-9._-]{1,100}$")
_ID_INVALID_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_MAX_TITLE_LEN = 200
_MAX_CONTENT_LEN = 4000
_MAX_EVIDENCE_LEN = 1000
_MAX_TAGS = 20
_MAX_TAG_LEN = 50
_MAX_ID_LEN = 64

_REQUIRED_IMPORT_KEYS = frozenset(
    {
        "schema_version",
        "id",
        "owner",
        "from_persona",
        "scope",
        "kind",
        "title",
        "content",
        "tags",
        "evidence",
        "status",
        "superseded_by",
        "confidence",
        "created_at",
        "updated_at",
    }
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_like_key", re.compile(r"(?i)sk-[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"(?i)ghp_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"(?i)github_pat_[A-Za-z0-9_]{20,}")),
    ("google_api_key", re.compile(r"(?i)AIza[0-9A-Za-z_-]{30,}")),
    ("aws_access_key", re.compile(r"(?i)AKIA[0-9A-Z]{16}")),
    ("slack_token", re.compile(r"(?i)xox[baprs]-[0-9A-Za-z-]{10,}")),
    ("private_key_block", re.compile(r"(?i)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    (
        "credential_assignment",
        re.compile(
            r"(?i)(?:['\"]?(?:password|passwd|api[_-]?key|secret|token)['\"]?)\s*[:=]\s*['\"]?[A-Za-z0-9._/+=!-]{8,}"
        ),
    ),
)

_LOCAL_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "posix_home_path",
        re.compile(r"(?i)(?<![A-Za-z0-9_])/(?:home|Users)/[A-Za-z0-9._-]+(?:/|$|[\s'\".,;:)\]])"),
    ),
    (
        "windows_user_path",
        re.compile(r"(?i)[A-Za-z]:\\Users\\[A-Za-z0-9._-]+(?:\\|$|[\s'\".,;:)\]])"),
    ),
)


def _mask_snippet(value: str) -> str:
    if len(value) <= 6:
        return "***"
    return f"{value[:4]}***(len={len(value)})"


def _reject_nul(value: str, field_name: str) -> None:
    if "\x00" in value:
        raise MemoryValidationError(f"{field_name} must not contain NUL bytes.")


def _reject_control_chars(value: str, field_name: str) -> None:
    if _CONTROL_CHARS_RE.search(value):
        raise MemoryValidationError(f"{field_name} must not contain control characters.")


def parse_iso_timestamp_utc(value: str, field_name: str = "timestamp") -> datetime:
    """Parse an ISO-8601 timestamp with timezone info and normalize it to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise MemoryValidationError(f"{field_name} must be a non-empty ISO-8601 string.")
    _reject_control_chars(value, field_name)
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise MemoryValidationError(f"{field_name} is not a valid ISO-8601 timestamp: {value!r}.") from exc
    if dt.tzinfo is None:
        raise MemoryValidationError(f"{field_name} must include timezone offset: {value!r}.")
    return dt.astimezone(timezone.utc)


def generate_uuidv7(timestamp_ms: int, rand_bytes: bytes) -> str:
    """Build an RFC 9562 UUIDv7 string from caller-supplied timestamp and entropy."""
    if not isinstance(timestamp_ms, int) or isinstance(timestamp_ms, bool) or timestamp_ms < 0:
        raise MemoryValidationError("timestamp_ms must be a non-negative integer.")
    if timestamp_ms >= (1 << 48):
        raise MemoryValidationError("timestamp_ms exceeds 48-bit UUIDv7 range.")
    if len(rand_bytes) < 10:
        raise MemoryValidationError("rand_bytes must contain at least 10 bytes.")

    raw = bytearray(16)
    raw[0:6] = timestamp_ms.to_bytes(6, "big")
    raw[6:16] = rand_bytes[:10]
    raw[6] = (raw[6] & 0x0F) | 0x70  # version 7
    raw[8] = (raw[8] & 0x3F) | 0x80  # variant 10xxxxxx
    hex_str = raw.hex()
    return f"{hex_str[0:8]}-{hex_str[8:12]}-{hex_str[12:16]}-{hex_str[16:20]}-{hex_str[20:32]}"


def normalize_tags(raw_tags: Iterable[str]) -> tuple[str, ...]:
    """Normalize tags to trimmed, lowercase, deduplicated, sorted tuples."""
    cleaned: set[str] = set()
    for tag in raw_tags:
        if not isinstance(tag, str):
            raise MemoryValidationError("Each tag must be a string.")
        _reject_control_chars(tag, "tags")
        norm = tag.strip().lower()
        if not norm:
            continue
        if len(norm) > _MAX_TAG_LEN:
            raise MemoryValidationError(f"Tag exceeds max length {_MAX_TAG_LEN}: {norm[:20]}")
        cleaned.add(norm)
    if len(cleaned) > _MAX_TAGS:
        raise MemoryValidationError(f"Too many tags (max {_MAX_TAGS}).")
    return tuple(sorted(cleaned))


def validate_scope(scope: str) -> str:
    """Validate that scope is either 'global' or 'project:<safe-name>'."""
    if not isinstance(scope, str):
        raise MemoryValidationError("scope must be a string.")
    _reject_nul(scope, "scope")
    if scope == "global":
        return scope
    if _SCOPE_PROJECT_RE.fullmatch(scope) and ".." not in scope:
        return scope
    raise MemoryValidationError(f"Invalid scope: {scope!r}. Use 'global' or 'project:<name>'.")


def validate_memory_id(memory_id: str, field_name: str = "id") -> str:
    """Validate a memory record identifier."""
    if not isinstance(memory_id, str) or not memory_id or len(memory_id) > _MAX_ID_LEN:
        raise MemoryValidationError(f"{field_name} must be a non-empty string up to {_MAX_ID_LEN} chars.")
    if _ID_INVALID_CHARS_RE.search(memory_id):
        raise MemoryValidationError(f"{field_name} contains whitespace or control characters.")
    return memory_id


def validate_memory_fields(
    *,
    owner: str,
    from_persona: str | None,
    scope: str,
    kind: str,
    status: str,
    title: str,
    content: str,
    evidence: str,
    confidence: float,
    tags: Iterable[str],
) -> tuple[str, str | None, str, str, str, str, str, str, float, tuple[str, ...]]:
    """Validate and normalize core memory fields."""
    if owner not in VALID_OWNERS:
        raise MemoryValidationError(f"Invalid owner: {owner!r}.")
    if from_persona is not None and from_persona not in VALID_FROM_PERSONAS:
        raise MemoryValidationError(f"Invalid from_persona: {from_persona!r}.")
    norm_scope = validate_scope(scope)
    if kind not in VALID_KINDS:
        raise MemoryValidationError(f"Invalid kind: {kind!r}.")
    if status not in VALID_STATUSES:
        raise MemoryValidationError(f"Invalid status: {status!r}.")

    for name, val in (("title", title), ("content", content), ("evidence", evidence)):
        if not isinstance(val, str):
            raise MemoryValidationError(f"{name} must be a string.")
        if name == "title":
            _reject_control_chars(val, name)
        else:
            _reject_nul(val, name)

    norm_title = title.strip()
    norm_content = content.strip()
    norm_evidence = evidence.strip()
    if not (1 <= len(norm_title) <= _MAX_TITLE_LEN):
        raise MemoryValidationError(f"title length must be between 1 and {_MAX_TITLE_LEN}.")
    if not (1 <= len(norm_content) <= _MAX_CONTENT_LEN):
        raise MemoryValidationError(f"content length must be between 1 and {_MAX_CONTENT_LEN}.")
    if len(norm_evidence) > _MAX_EVIDENCE_LEN:
        raise MemoryValidationError(f"evidence length must be at most {_MAX_EVIDENCE_LEN}.")

    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise MemoryValidationError("confidence must be a finite number between 0.0 and 1.0.")
    conf_float = float(confidence)
    if not math.isfinite(conf_float) or not (0.0 <= conf_float <= 1.0):
        raise MemoryValidationError("confidence must be between 0.0 and 1.0.")

    norm_tags = normalize_tags(tags)
    return (
        owner,
        from_persona,
        norm_scope,
        kind,
        status,
        norm_title,
        norm_content,
        norm_evidence,
        conf_float,
        norm_tags,
    )


def resolve_retrieval_policy(persona: str | None, mode: str) -> RetrievalPolicy:
    """Resolve owner/kind isolation filters for the active retrieval mode."""
    if mode not in VALID_MODES:
        raise MemoryValidationError(f"Invalid retrieval mode: {mode!r}.")

    if persona is not None and persona not in VALID_OWNERS:
        raise MemoryValidationError(f"Invalid persona: {persona!r}.")

    if mode == "goldfish":
        return RetrievalPolicy(owners=("shared",), kinds=("pitfall", "decision"))
    if mode == "research":
        return RetrievalPolicy(owners=("shared", "nayuta"), kinds=("preference", "pitfall"))
    if mode == "all":
        return RetrievalPolicy(owners=None, kinds=None)

    # normal mode
    if persona is None or persona == "shared":
        return RetrievalPolicy(owners=("shared",), kinds=None)
    return RetrievalPolicy(owners=("shared", persona), kinds=None)


def detect_sensitive_findings(fields: Mapping[str, str]) -> list[SensitiveFinding]:
    """Detect probable secrets and machine-specific local paths without echoing raw values."""
    findings: list[SensitiveFinding] = []
    for field_name, text in fields.items():
        if not text:
            continue
        for rule_name, pattern in _SECRET_PATTERNS:
            for match in pattern.finditer(text):
                findings.append(
                    SensitiveFinding(
                        severity="secret",
                        rule=rule_name,
                        field=field_name,
                        snippet=_mask_snippet(match.group(0)),
                    )
                )
        for rule_name, pattern in _LOCAL_PATH_PATTERNS:
            for match in pattern.finditer(text):
                findings.append(
                    SensitiveFinding(
                        severity="local_path",
                        rule=rule_name,
                        field=field_name,
                        snippet=_mask_snippet(match.group(0)),
                    )
                )
    return findings


def build_search_plan(raw_query: str) -> tuple[str, list[str]]:
    """Choose 'none', 'fts' (all tokens >= 3 chars), or 'like' (any token < 3 chars)."""
    if not isinstance(raw_query, str):
        raise MemoryValidationError("query must be a string.")
    _reject_nul(raw_query, "query")
    tokens = [tok for tok in raw_query.split() if tok]
    if not tokens:
        return ("none", [])
    if all(len(tok) >= 3 for tok in tokens):
        return ("fts", tokens)
    return ("like", tokens)


def format_fts_query(tokens: Sequence[str]) -> str:
    """Safely quote tokens for SQLite FTS5 trigram MATCH expressions."""
    quoted = ['"' + tok.replace('"', '""') + '"' for tok in tokens]
    return " AND ".join(quoted)


def escape_like_pattern(token: str) -> str:
    """Escape SQL LIKE wildcards using backslash as the escape character."""
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def serialize_export_line(record: MemoryRecord) -> str:
    """Serialize a MemoryRecord to a deterministic JSONL line without volatile stats."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "id": record.id,
        "owner": record.owner,
        "from_persona": record.from_persona,
        "scope": record.scope,
        "kind": record.kind,
        "title": record.title,
        "content": record.content,
        "tags": list(record.tags),
        "evidence": record.evidence,
        "status": record.status,
        "superseded_by": record.superseded_by,
        "confidence": record.confidence,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def parse_import_line(line: str, line_no: int) -> dict[str, object]:
    """Parse and strictly validate a single JSONL import line."""
    try:
        raw = json.loads(line)
    except json.JSONDecodeError as exc:
        raise MemoryValidationError(f"Line {line_no}: invalid JSON ({exc.msg}).") from exc

    if not isinstance(raw, dict):
        raise MemoryValidationError(f"Line {line_no}: JSON value must be an object.")

    missing = _REQUIRED_IMPORT_KEYS - set(raw.keys())
    if missing:
        raise MemoryValidationError(f"Line {line_no}: missing keys: {sorted(missing)}.")

    if raw["schema_version"] != SCHEMA_VERSION or isinstance(raw["schema_version"], bool):
        raise MemoryValidationError(
            f"Line {line_no}: unsupported schema_version {raw['schema_version']!r}."
        )

    try:
        memory_id = validate_memory_id(raw["id"], "id")
        superseded_by = raw["superseded_by"]
        if superseded_by is not None:
            superseded_by = validate_memory_id(superseded_by, "superseded_by")
            if superseded_by == memory_id:
                raise MemoryValidationError("superseded_by must not reference itself.")
        raw_tags = raw["tags"]
        if not isinstance(raw_tags, list):
            raise MemoryValidationError("tags must be a JSON array.")
        (
            owner,
            from_persona,
            scope,
            kind,
            status,
            title,
            content,
            evidence,
            confidence,
            tags,
        ) = validate_memory_fields(
            owner=raw["owner"],
            from_persona=raw["from_persona"],
            scope=raw["scope"],
            kind=raw["kind"],
            status=raw["status"],
            title=raw["title"],
            content=raw["content"],
            evidence=raw["evidence"],
            confidence=raw["confidence"],
            tags=raw_tags,
        )
        created_at = raw["created_at"]
        updated_at = raw["updated_at"]
        parse_iso_timestamp_utc(created_at, "created_at")
        parse_iso_timestamp_utc(updated_at, "updated_at")
    except MemoryValidationError as exc:
        raise MemoryValidationError(f"Line {line_no}: {exc}") from exc

    return {
        "schema_version": SCHEMA_VERSION,
        "id": memory_id,
        "owner": owner,
        "from_persona": from_persona,
        "scope": scope,
        "kind": kind,
        "title": title,
        "content": content,
        "tags": tags,
        "evidence": evidence,
        "status": status,
        "superseded_by": superseded_by,
        "confidence": confidence,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _logical_tuple_from_record(rec: MemoryRecord) -> tuple[object, ...]:
    return (
        rec.owner,
        rec.from_persona,
        rec.scope,
        rec.kind,
        rec.title,
        rec.content,
        rec.tags,
        rec.evidence,
        rec.status,
        rec.superseded_by,
        rec.confidence,
        rec.created_at,
    )


def _logical_tuple_from_dict(data: Mapping[str, object]) -> tuple[object, ...]:
    return (
        data["owner"],
        data["from_persona"],
        data["scope"],
        data["kind"],
        data["title"],
        data["content"],
        data["tags"],
        data["evidence"],
        data["status"],
        data["superseded_by"],
        data["confidence"],
        data["created_at"],
    )


def plan_import_merge(
    existing: MemoryRecord | None,
    incoming: Mapping[str, object],
    strategy: str,
) -> MergeDecision:
    """Decide how an incoming JSONL record merges with an existing DB record."""
    if strategy not in VALID_CONFLICT_STRATEGIES:
        raise MemoryValidationError(f"Invalid conflict strategy: {strategy!r}.")
    if existing is None:
        return MergeDecision("insert", "new record")

    if _logical_tuple_from_record(existing) == _logical_tuple_from_dict(incoming):
        return MergeDecision("skip_same", "identical logical content")

    if strategy == "overwrite":
        return MergeDecision("update_incoming", "overwrite strategy")
    if strategy == "skip":
        return MergeDecision("conflict", "differs from existing record under skip strategy")

    # strict strategy: compare normalized UTC timestamps
    incoming_dt = parse_iso_timestamp_utc(str(incoming["updated_at"]), "incoming.updated_at")
    existing_dt = parse_iso_timestamp_utc(existing.updated_at, "existing.updated_at")
    if incoming_dt > existing_dt:
        return MergeDecision("update_incoming", "incoming updated_at is newer")
    if incoming_dt < existing_dt:
        return MergeDecision("keep_existing", "existing updated_at is newer")
    return MergeDecision("conflict", "same updated_at with different content")


def render_memory_index(
    records: Sequence[MemoryRecord],
    generated_date: str,
    max_highlights: int = 15,
) -> str:
    """Render a compact, prefix-cache-friendly Markdown index of active memories."""
    active = [r for r in records if r.status == "active"]
    owner_counts = Counter(r.owner for r in active)
    tag_counts = Counter(tag for r in active for tag in r.tags)
    top_tags = sorted(tag_counts.items(), key=lambda item: (-item[1], item[0]))[:20]
    highlights = sorted(
        active,
        key=lambda r: (r.confidence, r.updated_at, r.id),
        reverse=True,
    )[: max(0, max_highlights)]

    lines = [
        "# Memory Index",
        "",
        f"Updated: {generated_date}",
        f"Active records: {len(active)}",
        "",
        "## Counts by Owner",
        "",
        "| Owner | Active Count |",
        "| :--- | ---: |",
    ]
    for owner in VALID_OWNERS:
        lines.append(f"| `{owner}` | {owner_counts.get(owner, 0)} |")

    lines.extend(["", "## Top Tags", ""])
    if top_tags:
        lines.append(", ".join(f"`{tag}` ({count})" for tag, count in top_tags))
    else:
        lines.append("_(none)_")

    lines.extend(["", "## Highlights (Index Only)", ""])
    if highlights:
        for rec in highlights:
            origin = f" from `{rec.from_persona}`" if rec.from_persona else ""
            tag_str = f" [{', '.join(rec.tags)}]" if rec.tags else ""
            lines.append(
                f"- `{rec.owner}`{origin} | `{rec.scope}` | `{rec.kind}` | "
                f"{rec.title}{tag_str}"
            )
    else:
        lines.append("_(no active memories)_")

    lines.extend(
        [
            "",
            "## Query Commands",
            "",
            "```bash",
            "# Normal persona recall (shared + persona)",
            "python3 scripts/memory_cli.py search <query> --persona reika --mode normal",
            "",
            "# Goldfish review isolation (shared pitfalls/decisions only)",
            "python3 scripts/memory_cli.py search <query> --persona sayo --mode goldfish",
            "",
            "# Research isolation (shared/nayuta preferences/pitfalls only)",
            "python3 scripts/memory_cli.py search <query> --persona nayuta --mode research",
            "```",
            "",
        ]
    )
    return "\n".join(lines)
