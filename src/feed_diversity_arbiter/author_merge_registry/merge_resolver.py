"""Pure author identity merge validation and point-in-time adjudication logic for M8."""

from __future__ import annotations

import hashlib
import math
from typing import Mapping, Sequence

from ..core import FeedValidationError, IdentityMergeError
from .contracts import (
    MERGE_CONFIRMED,
    MERGE_PENDING,
    MERGE_REVOKED,
    MERGE_STATES,
    MERGE_TRANSITIONS,
    AuthorMergeRecord,
    IdentityResolution,
)


def build_merge_id(primary_author_id: str, secondary_author_id: str) -> str:
    """Deterministic merge id so retries of the same pair resolve to one record."""
    seed = f"{primary_author_id}|{secondary_author_id}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    return f"merge_{digest}"


def validate_author_pair(primary_author_id: str, secondary_author_id: str) -> None:
    """Reject blank or self-referential merge pairs."""
    primary = (primary_author_id or "").strip()
    secondary = (secondary_author_id or "").strip()
    if not primary or not secondary:
        raise FeedValidationError("primary_author_id and secondary_author_id must be non-empty")
    if primary == secondary:
        raise IdentityMergeError("primary_author_id and secondary_author_id must differ")


def validate_timestamp(ts: float, field: str) -> None:
    if not isinstance(ts, (int, float)) or not math.isfinite(float(ts)):
        raise FeedValidationError(f"{field} must be a finite timestamp")


def assert_transition_allowed(current_status: str, target_status: str) -> None:
    """Guard the merge lifecycle state machine against illegal transitions."""
    if current_status not in MERGE_STATES:
        raise IdentityMergeError(f"unknown merge status persisted: {current_status}")
    if target_status not in MERGE_TRANSITIONS.get(current_status, frozenset()):
        raise IdentityMergeError(
            f"illegal merge transition {current_status} -> {target_status}",
            details={"current_status": current_status, "target_status": target_status},
        )


def find_active_conflict(
    author_id: str,
    records: Sequence[AuthorMergeRecord],
) -> AuthorMergeRecord | None:
    """Return a non-revoked merge that already occupies the given author id, if any."""
    for record in records:
        if record.status == MERGE_REVOKED:
            continue
        if author_id in (record.primary_author_id, record.secondary_author_id):
            return record
    return None


def resolve_author_identity(
    author_id: str,
    *,
    request_ts: float,
    active_merges: Mapping[str, Sequence[AuthorMergeRecord]],
) -> IdentityResolution:
    """Adjudicate one author id at ``request_ts`` against confirmed, effective merges.

    Rules (point-in-time, read-only — no historical row is ever rewritten):

    * A confirmed merge only binds at ``request_ts >= effective_ts``.
    * Pending merges never bind: both accounts keep occupying separately.
    * Revoked merges never bind: later slates restore two-account occupation.
    * When bound, the secondary account is attributed to the surviving primary.
    """
    candidates = active_merges.get(author_id, ())
    for record in candidates:
        if record.status != MERGE_CONFIRMED:
            continue
        effective_ts = record.effective_ts
        if effective_ts is None or request_ts < effective_ts:
            # Confirmed but not yet effective: occupation stays separate until the effective point.
            return IdentityResolution(
                original_author_id=author_id,
                subject_author_id=author_id,
                merge_id=record.merge_id,
                merge_status=MERGE_CONFIRMED,
                basis="confirmed_before_effective_ts_stays_separate",
            )
        if author_id == record.secondary_author_id:
            return IdentityResolution(
                original_author_id=author_id,
                subject_author_id=record.primary_author_id,
                merge_id=record.merge_id,
                merge_status=MERGE_CONFIRMED,
                basis="confirmed_effective_secondary_attributed_to_primary",
            )
        return IdentityResolution(
            original_author_id=author_id,
            subject_author_id=record.primary_author_id,
            merge_id=record.merge_id,
            merge_status=MERGE_CONFIRMED,
            basis="confirmed_effective_primary_is_surviving_subject",
        )

    # No binding merge: pending / revoked / unregistered all keep the original subject.
    pending_match = next(
        (r for r in candidates if r.status == MERGE_PENDING),
        None,
    )
    if pending_match is not None:
        return IdentityResolution(
            original_author_id=author_id,
            subject_author_id=author_id,
            merge_id=pending_match.merge_id,
            merge_status=MERGE_PENDING,
            basis="merge_pending_accounts_occupy_separately",
        )
    revoked_match = next(
        (r for r in candidates if r.status == MERGE_REVOKED),
        None,
    )
    if revoked_match is not None:
        return IdentityResolution(
            original_author_id=author_id,
            subject_author_id=author_id,
            merge_id=revoked_match.merge_id,
            merge_status=MERGE_REVOKED,
            basis="merge_revoked_two_accounts_occupy_separately",
        )
    return IdentityResolution(
        original_author_id=author_id,
        subject_author_id=author_id,
        merge_id=None,
        merge_status=None,
        basis="no_registered_merge_identity_unchanged",
    )
