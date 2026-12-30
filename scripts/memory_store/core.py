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
import shlex
from urllib.parse import unquote, urlsplit, urlunsplit

from .models import (
    MemoryRecord,
    MemoryValidationError,
    MergeDecision,
    RetrievalPolicy,
    SCHEMA_VERSION,
    SensitiveFinding,
    SyncStatus,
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


def _check_json_depth(value: object, max_depth: int = 16) -> None:
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise MemoryValidationError(f"JSON nesting depth exceeds limit ({max_depth}).")
        if isinstance(current, dict):
            for child in current.values():
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))
        elif isinstance(current, list):
            for child in current:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))


def split_jsonl_lines(text: str) -> list[str]:
    """Split JSONL text strictly on LF/CRLF so U+2028/U+2029 stay intact."""
    return [line.rstrip("\r") for line in text.split("\n")]


def _inline_code(value: str) -> str:
    """Wrap text in a CommonMark inline code span safe against embedded backticks."""
    runs = re.findall(r"`+", value)
    if not runs:
        if value.startswith(" ") or value.endswith(" "):
            return f"` {value} `"
        return f"`{value}`"
    fence = "`" * (max(len(r) for r in runs) + 1)
    return f"{fence} {value} {fence}"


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
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return encoded.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def parse_import_line(line: str, line_no: int) -> dict[str, object]:
    """Parse and strictly validate a single JSONL import line."""
    try:
        raw = json.loads(line)
    except (json.JSONDecodeError, RecursionError) as exc:
        msg = exc.msg if isinstance(exc, json.JSONDecodeError) else "nesting too deep"
        raise MemoryValidationError(f"Line {line_no}: invalid JSON ({msg}).") from exc

    try:
        _check_json_depth(raw, max_depth=16)
    except MemoryValidationError as exc:
        raise MemoryValidationError(f"Line {line_no}: {exc}") from exc

    if not isinstance(raw, dict):
        raise MemoryValidationError(f"Line {line_no}: JSON value must be an object.")

    missing = _REQUIRED_IMPORT_KEYS - set(raw.keys())
    if missing:
        raise MemoryValidationError(f"Line {line_no}: missing keys: {sorted(missing)}.")

    schema_ver = raw["schema_version"]
    if isinstance(schema_ver, bool) or not isinstance(schema_ver, int) or schema_ver != SCHEMA_VERSION:
        raise MemoryValidationError(
            f"Line {line_no}: unsupported schema_version {schema_ver!r}."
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
        parse_iso_timestamp_utc(rec.created_at, "created_at"),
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
        parse_iso_timestamp_utc(str(data["created_at"]), "created_at"),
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


def _format_host_port(hostname: str, port: int | None) -> str:
    host = f"[{hostname}]" if ":" in hostname else hostname
    if port is None:
        return host
    return f"{host}:{port}"


def sanitize_remote_url(raw_url: str) -> str:
    """Strip credentials, queries, and fragments from Git/jj remote URLs."""
    if not isinstance(raw_url, str):
        raise MemoryValidationError("remote URL must be a string.")
    _reject_control_chars(raw_url, "remote_url")
    cleaned = raw_url.strip()
    if not cleaned:
        raise MemoryValidationError("remote URL must not be empty.")

    if "://" not in cleaned:
        # Strip query/fragment and any password from SCP-like remotes.
        without_qf = cleaned.split("#", 1)[0].split("?", 1)[0]
        if "@" not in without_qf:
            return without_qf
        userinfo, host_part = without_qf.rsplit("@", 1)
        if not host_part:
            raise MemoryValidationError("Invalid remote URL: missing hostname.")
        decoded_user = unquote(userinfo)
        _reject_control_chars(decoded_user, "remote_url")
        safe_user = decoded_user.split(":", 1)[0]
        if not safe_user:
            return host_part
        return f"{safe_user}@{host_part}"

    try:
        parts = urlsplit(cleaned)
        hostname = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise MemoryValidationError(f"Invalid remote URL: {exc}") from exc

    if not hostname:
        raise MemoryValidationError("Invalid remote URL: missing hostname.")

    scheme = parts.scheme.lower()
    host_port = _format_host_port(hostname, port)

    if scheme == "ssh" and parts.username:
        decoded_user = unquote(parts.username)
        _reject_control_chars(decoded_user, "remote_url")
        safe_user = decoded_user.split(":", 1)[0]
        netloc = f"{safe_user}@{host_port}" if safe_user else host_port
    else:
        netloc = host_port

    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def format_display_path(raw_path: str, home_dir: str) -> str:
    """Shorten paths under home_dir to ~/... so local usernames are not exposed."""
    if not home_dir:
        return raw_path
    norm_home = home_dir.rstrip("/\\")
    if not norm_home:
        return raw_path
    if raw_path == norm_home:
        return "~"
    if raw_path.startswith(norm_home + "/"):
        return "~" + raw_path[len(norm_home) :]
    if raw_path.startswith(norm_home + "\\"):
        return "~" + raw_path[len(norm_home) :]
    return raw_path


def compute_sync_diff(
    db_records: Sequence[MemoryRecord],
    jsonl_rows: Sequence[Mapping[str, object]],
    *,
    jsonl_exists: bool,
    export_blocker_ids: Sequence[str] = (),
) -> SyncStatus:
    """Compare DB records against parsed JSONL rows and classify sync differences."""
    db_by_id: dict[str, MemoryRecord] = {}
    for rec in db_records:
        if rec.id in db_by_id:
            raise MemoryValidationError(f"Duplicate id in db_records: {rec.id!r}.")
        db_by_id[rec.id] = rec

    jsonl_by_id: dict[str, Mapping[str, object]] = {}
    for row in jsonl_rows:
        row_id = str(row["id"])
        if row_id in jsonl_by_id:
            raise MemoryValidationError(f"Duplicate id in jsonl_rows: {row_id!r}.")
        jsonl_by_id[row_id] = row

    in_sync_count = 0
    db_only: list[str] = []
    jsonl_only: list[str] = []
    db_newer: list[str] = []
    jsonl_newer: list[str] = []
    conflicts: list[str] = []

    all_ids = sorted(set(db_by_id.keys()) | set(jsonl_by_id.keys()))
    for mem_id in all_ids:
        db_rec = db_by_id.get(mem_id)
        json_row = jsonl_by_id.get(mem_id)
        if db_rec is not None and json_row is None:
            db_only.append(mem_id)
            continue
        if db_rec is None and json_row is not None:
            jsonl_only.append(mem_id)
            continue
        assert db_rec is not None and json_row is not None
        if _logical_tuple_from_record(db_rec) == _logical_tuple_from_dict(json_row):
            in_sync_count += 1
            continue
        db_dt = parse_iso_timestamp_utc(db_rec.updated_at, "db.updated_at")
        json_dt = parse_iso_timestamp_utc(str(json_row["updated_at"]), "jsonl.updated_at")
        if db_dt > json_dt:
            db_newer.append(mem_id)
        elif json_dt > db_dt:
            jsonl_newer.append(mem_id)
        else:
            conflicts.append(mem_id)

    return SyncStatus(
        jsonl_exists=jsonl_exists,
        in_sync_count=in_sync_count,
        db_only_ids=tuple(db_only),
        jsonl_only_ids=tuple(jsonl_only),
        db_newer_ids=tuple(db_newer),
        jsonl_newer_ids=tuple(jsonl_newer),
        conflict_ids=tuple(conflicts),
        export_blocker_ids=tuple(sorted(set(export_blocker_ids))),
    )


def render_memory_index(
    records: Sequence[MemoryRecord],
    generated_date: str,
    max_highlights: int = 15,
    *,
    sync_jsonl_display: str | None = None,
    sync_remote_url: str | None = None,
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
        lines.append(", ".join(f"{_inline_code(tag)} ({count})" for tag, count in top_tags))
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

    if sync_jsonl_display or sync_remote_url:
        lines.extend(["", "## Sync & Migration", ""])
        if sync_remote_url:
            safe_remote = sync_remote_url.replace("\r", "\\r").replace("\n", "\\n")
            lines.append(f"- Sync Remote: {_inline_code(safe_remote)}")
        if sync_jsonl_display:
            safe_display = sync_jsonl_display.replace("\r", "\\r").replace("\n", "\\n")
            lines.append(f"- Sync JSONL: {_inline_code(safe_display)}")
        restore_target = sync_jsonl_display or "<path/to/memory.jsonl>"
        has_newline = "\n" in restore_target or "\r" in restore_target
        if sync_jsonl_display:
            if has_newline:
                safe_oneline = restore_target.replace("\r", "\\r").replace("\n", "\\n")
                quoted_target = shlex.quote(safe_oneline)
            elif restore_target.startswith("~/"):
                rest = restore_target[2:]
                if any(ch in rest for ch in ('"', "$", "`", "\\")):
                    quoted_target = '"$HOME/"' + shlex.quote(rest)
                elif any(ch in rest for ch in (" ", "\t", "'")):
                    quoted_target = f'"$HOME/{rest}"'
                else:
                    quoted_target = restore_target
            else:
                quoted_target = shlex.quote(restore_target)
        else:
            quoted_target = restore_target
        cmd_dry = f"python3 scripts/memory_cli.py import --input {quoted_target} --dry-run"
        cmd_run = f"python3 scripts/memory_cli.py import --input {quoted_target} --strategy strict"
        fence_len = max(
            (len(r) for r in re.findall(r"`+", cmd_dry + "\n" + cmd_run)),
            default=0,
        )
        fence = "`" * max(3, fence_len + 1)
        lines.extend(
            [
                "",
                f"{fence}bash",
                "# Restore on a new machine after cloning the sync repository",
                cmd_dry,
                cmd_run,
                fence,
            ]
        )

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
