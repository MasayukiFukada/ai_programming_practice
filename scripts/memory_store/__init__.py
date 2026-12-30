"""SQLite-backed long-term memory store for AI programming agents."""

from .db import MemoryStore, default_db_path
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
    "default_db_path",
]
