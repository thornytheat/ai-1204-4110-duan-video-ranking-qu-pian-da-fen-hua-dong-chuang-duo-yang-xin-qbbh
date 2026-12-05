"""M8: author identity merge registry, point-in-time attribution adjudication, and idempotency."""

from __future__ import annotations

from .contracts import (
    MERGE_CONFIRMED,
    MERGE_PENDING,
    MERGE_REVOKED,
    MERGE_STATES,
    MERGE_TRANSITIONS,
    AuthorMergeEvent,
    AuthorMergeRecord,
    IdentityResolution,
    MergeAttributionVerdict,
)
from .merge_resolver import (
    build_merge_id,
    resolve_author_identity,
    validate_author_pair,
)
from .service import AuthorMergeRegistryService

__all__ = [
    "AuthorMergeEvent",
    "AuthorMergeRecord",
    "AuthorMergeRegistryService",
    "IdentityResolution",
    "MERGE_CONFIRMED",
    "MERGE_PENDING",
    "MERGE_REVOKED",
    "MERGE_STATES",
    "MERGE_TRANSITIONS",
    "MergeAttributionVerdict",
    "build_merge_id",
    "resolve_author_identity",
    "validate_author_pair",
]
