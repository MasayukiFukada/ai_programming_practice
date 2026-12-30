"""Data models, constants, and exceptions for the long-term memory store."""

from __future__ import annotations

from dataclasses import dataclass

SCHEMA_VERSION = 1

VALID_OWNERS: tuple[str, ...] = (
    "shared",
    "ageha",
    "reika",
    "sayo",
    "kohaku",
    "nayuta",
)

VALID_FROM_PERSONAS: tuple[str, ...] = (
    "user",
    "ageha",
    "reika",
    "sayo",
    "kohaku",
    "nayuta",
)

VALID_KINDS: tuple[str, ...] = (
    "preference",
    "decision",
    "pitfall",
    "observation",
    "fact",
)

VALID_STATUSES: tuple[str, ...] = (
    "active",
    "superseded",
    "archived",
)

VALID_MODES: tuple[str, ...] = (
    "normal",
    "goldfish",
    "research",
    "all",
)

VALID_CONFLICT_STRATEGIES: tuple[str, ...] = (
    "strict",
    "skip",
    "overwrite",
)


class MemoryValidationError(ValueError):
    """Raised when memory input fields or imported JSONL rows are invalid."""


class SensitiveDataError(ValueError):
    """Raised when secrets or disallowed local paths are detected."""


class MemoryNotFoundError(LookupError):
    """Raised when a referenced memory record does not exist."""


@dataclass(frozen=True)
class MemoryRecord:
    id: str
    owner: str
    from_persona: str | None
    scope: str
    kind: str
    title: str
    content: str
    tags: tuple[str, ...]
    evidence: str
    status: str
    superseded_by: str | None
    confidence: float
    hit_count: int
    created_at: str
    updated_at: str
    last_accessed_at: str | None


@dataclass(frozen=True)
class RetrievalPolicy:
    owners: tuple[str, ...] | None
    kinds: tuple[str, ...] | None


@dataclass(frozen=True)
class SensitiveFinding:
    severity: str  # "secret" | "local_path"
    rule: str
    field: str
    snippet: str


@dataclass(frozen=True)
class MergeDecision:
    action: str  # "insert" | "skip_same" | "update_incoming" | "keep_existing" | "conflict"
    reason: str


@dataclass(frozen=True)
class ImportSummary:
    inserted: int
    updated: int
    skipped: int
    kept: int
    conflicts: int
    conflict_records: tuple[dict[str, object], ...]


@dataclass(frozen=True)
class SyncStatus:
    jsonl_exists: bool
    in_sync_count: int
    db_only_ids: tuple[str, ...]
    jsonl_only_ids: tuple[str, ...]
    db_newer_ids: tuple[str, ...]
    jsonl_newer_ids: tuple[str, ...]
    conflict_ids: tuple[str, ...]
    export_blocker_ids: tuple[str, ...]

    @property
    def is_in_sync(self) -> bool:
        return self.jsonl_exists and not (
            self.db_only_ids
            or self.jsonl_only_ids
            or self.db_newer_ids
            or self.jsonl_newer_ids
            or self.conflict_ids
        )
