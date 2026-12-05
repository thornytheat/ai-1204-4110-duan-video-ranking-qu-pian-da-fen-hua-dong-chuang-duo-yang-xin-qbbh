"""Public data contracts for M8 author identity merge registry and attribution adjudication."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

# Merge lifecycle states.
MERGE_PENDING = "pending"
MERGE_CONFIRMED = "confirmed"
MERGE_REVOKED = "revoked"
MERGE_STATES: tuple[str, ...] = (MERGE_PENDING, MERGE_CONFIRMED, MERGE_REVOKED)

# Allowed lifecycle transitions; anything outside this map is rejected.
MERGE_TRANSITIONS: dict[str, frozenset[str]] = {
    MERGE_PENDING: frozenset({MERGE_CONFIRMED, MERGE_REVOKED}),
    MERGE_CONFIRMED: frozenset({MERGE_REVOKED}),
    MERGE_REVOKED: frozenset(),
}


@dataclass(frozen=True)
class AuthorMergeRecord:
    """One author-identity merge case persisted in SQLite WAL.

    ``primary_author_id`` is the surviving subject after confirmation.
    ``secondary_author_id`` is the absorbed account. Historical rows are never
    rewritten; the registry only records the lifecycle and its effective point.
    """

    merge_id: str
    primary_author_id: str
    secondary_author_id: str
    status: str
    requested_ts: float
    effective_ts: float | None
    confirmed_ts: float | None
    revoked_ts: float | None
    updated_ts: float

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> AuthorMergeRecord:
        return cls(
            merge_id=str(row["merge_id"]),
            primary_author_id=str(row["primary_author_id"]),
            secondary_author_id=str(row["secondary_author_id"]),
            status=str(row["status"]),
            requested_ts=float(row["requested_ts"]),
            effective_ts=None if row["effective_ts"] is None else float(row["effective_ts"]),
            confirmed_ts=None if row["confirmed_ts"] is None else float(row["confirmed_ts"]),
            revoked_ts=None if row["revoked_ts"] is None else float(row["revoked_ts"]),
            updated_ts=float(row["updated_ts"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "merge_id": self.merge_id,
            "primary_author_id": self.primary_author_id,
            "secondary_author_id": self.secondary_author_id,
            "status": self.status,
            "requested_ts": self.requested_ts,
            "effective_ts": self.effective_ts,
            "confirmed_ts": self.confirmed_ts,
            "revoked_ts": self.revoked_ts,
            "updated_ts": self.updated_ts,
        }


@dataclass(frozen=True)
class AuthorMergeEvent:
    """Append-only audit entry for a merge lifecycle action."""

    event_id: int | None
    merge_id: str
    action: str
    actor_author_id: str
    target_author_id: str
    status_before: str
    status_after: str
    event_ts: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "merge_id": self.merge_id,
            "action": self.action,
            "actor_author_id": self.actor_author_id,
            "target_author_id": self.target_author_id,
            "status_before": self.status_before,
            "status_after": self.status_after,
            "event_ts": self.event_ts,
        }


@dataclass(frozen=True)
class IdentityResolution:
    """Point-in-time adjudication of a single author id against the merge registry."""

    original_author_id: str
    subject_author_id: str
    merge_id: str | None
    merge_status: str | None
    basis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_author_id": self.original_author_id,
            "subject_author_id": self.subject_author_id,
            "merge_id": self.merge_id,
            "merge_status": self.merge_status,
            "basis": self.basis,
        }


@dataclass(frozen=True)
class MergeAttributionVerdict:
    """Adjudication explanation for a slate produced at a given request time."""

    request_ts: float
    resolutions: tuple[IdentityResolution, ...]
    merged_subjects: tuple[str, ...]
    basis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_ts": self.request_ts,
            "resolutions": [r.to_dict() for r in self.resolutions],
            "merged_subjects": list(self.merged_subjects),
            "basis": self.basis,
        }
