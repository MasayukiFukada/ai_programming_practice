"""SQLite-backed long-term memory store for AI programming agents."""

from .db import (
    MemoryStore,
    default_db_path,
    default_sync_exclude_scopes,
    default_sync_jsonl_path,
    default_sync_remote_url,
    detect_remote_url,
    write_text_atomic,
)
from .models import (
    ImportSummary,
    MemoryNotFoundError,
    MemoryRecord,
    MemoryValidationError,
    MergeDecision,
    RetrievalPolicy,
    SCHEMA_VERSION,
    SensitiveDataError,
    SensitiveFinding,
    SyncStatus,
)

__all__ = [
    "ImportSummary",
    "MemoryNotFoundError",
    "MemoryRecord",
    "MemoryStore",
    "MemoryValidationError",
    "MergeDecision",
    "RetrievalPolicy",
    "SCHEMA_VERSION",
    "SensitiveDataError",
    "SensitiveFinding",
    "SyncStatus",
    "default_db_path",
    "default_sync_exclude_scopes",
    "default_sync_jsonl_path",
    "default_sync_remote_url",
    "detect_remote_url",
    "write_text_atomic",
]
