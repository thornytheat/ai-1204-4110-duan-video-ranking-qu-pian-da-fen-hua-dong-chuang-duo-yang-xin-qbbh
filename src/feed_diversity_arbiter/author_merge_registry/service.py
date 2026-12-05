"""SQLite WAL service facade for M8 author identity merge registry and attribution."""

from __future__ import annotations

from typing import Any, Sequence

from ..core import IdentityMergeError, SlateDatabase
from .contracts import (
    MERGE_CONFIRMED,
    MERGE_PENDING,
    MERGE_REVOKED,
    AuthorMergeEvent,
    AuthorMergeRecord,
    IdentityResolution,
    MergeAttributionVerdict,
)
from .merge_resolver import (
    assert_transition_allowed,
    build_merge_id,
    find_active_conflict,
    resolve_author_identity,
    validate_author_pair,
    validate_timestamp,
)


class AuthorMergeRegistryService:
    """Persists merge lifecycle state and adjudicates author occupation at a point in time."""

    def __init__(self, db: SlateDatabase) -> None:
        self.db = db

    # ------------------------------------------------------------------ reads
    def get_merge(self, merge_id: str) -> AuthorMergeRecord | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM author_identity_merges WHERE merge_id = ?",
                (merge_id,),
            ).fetchone()
        return AuthorMergeRecord.from_row(row) if row is not None else None

    def get_merge_by_pair(self, primary_author_id: str, secondary_author_id: str) -> AuthorMergeRecord | None:
        merge_id = build_merge_id(primary_author_id, secondary_author_id)
        return self.get_merge(merge_id)

    def list_merges(self, *, author_id: str | None = None) -> list[AuthorMergeRecord]:
        with self.db.connect() as conn:
            if author_id:
                rows = conn.execute(
                    """
                    SELECT * FROM author_identity_merges
                    WHERE primary_author_id = ? OR secondary_author_id = ?
                    ORDER BY requested_ts ASC, merge_id ASC
                    """,
                    (author_id, author_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM author_identity_merges ORDER BY requested_ts ASC, merge_id ASC"
                ).fetchall()
        return [AuthorMergeRecord.from_row(row) for row in rows]

    def list_events(self, merge_id: str) -> list[AuthorMergeEvent]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT event_id, merge_id, action, actor_author_id, target_author_id,
                       status_before, status_after, event_ts
                FROM author_merge_events
                WHERE merge_id = ?
                ORDER BY event_ts ASC, event_id ASC
                """,
                (merge_id,),
            ).fetchall()
        return [
            AuthorMergeEvent(
                event_id=int(row["event_id"]),
                merge_id=str(row["merge_id"]),
                action=str(row["action"]),
                actor_author_id=str(row["actor_author_id"]),
                target_author_id=str(row["target_author_id"]),
                status_before=str(row["status_before"]),
                status_after=str(row["status_after"]),
                event_ts=float(row["event_ts"]),
            )
            for row in rows
        ]

    def _load_active_index(self, conn: Any) -> dict[str, list[AuthorMergeRecord]]:
        # Include all lifecycle states: the pure resolver decides what binds at the
        # given timestamp. Excluding revoked/pending rows would erase the audit basis.
        rows = conn.execute(
            "SELECT * FROM author_identity_merges ORDER BY updated_ts DESC, merge_id DESC"
        ).fetchall()
        index: dict[str, list[AuthorMergeRecord]] = {}
        for row in rows:
            record = AuthorMergeRecord.from_row(row)
            index.setdefault(record.primary_author_id, []).append(record)
            index.setdefault(record.secondary_author_id, []).append(record)
        return index

    def load_active_index(self) -> dict[str, list[AuthorMergeRecord]]:
        """Map every author id to the merge records mentioning it (all lifecycle states)."""
        with self.db.connect() as conn:
            return self._load_active_index(conn)

    # ------------------------------------------------------------- lifecycle
    def register_merge(
        self,
        *,
        primary_author_id: str,
        secondary_author_id: str,
        requested_ts: float,
        merge_id: str | None = None,
    ) -> AuthorMergeRecord:
        """Register a pending merge. Retries of the same pair return the same record unchanged."""
        validate_author_pair(primary_author_id, secondary_author_id)
        validate_timestamp(requested_ts, "requested_ts")
        deterministic_id = merge_id or build_merge_id(primary_author_id, secondary_author_id)

        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM author_identity_merges WHERE merge_id = ?",
                (deterministic_id,),
            ).fetchone()
            if existing is not None:
                # Idempotent retry: never create a duplicate, never move state.
                return AuthorMergeRecord.from_row(existing)

            all_records = [
                AuthorMergeRecord.from_row(row)
                for row in conn.execute("SELECT * FROM author_identity_merges").fetchall()
            ]
            for author_id in (primary_author_id, secondary_author_id):
                conflict = find_active_conflict(author_id, all_records)
                if conflict is not None:
                    raise IdentityMergeError(
                        f"author {author_id} already participates in active merge {conflict.merge_id}",
                        details={
                            "author_id": author_id,
                            "conflicting_merge_id": conflict.merge_id,
                            "conflicting_status": conflict.status,
                        },
                    )

            conn.execute(
                """
                INSERT INTO author_identity_merges (
                    merge_id, primary_author_id, secondary_author_id, status,
                    requested_ts, effective_ts, confirmed_ts, revoked_ts, updated_ts
                ) VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
                """,
                (
                    deterministic_id,
                    primary_author_id,
                    secondary_author_id,
                    MERGE_PENDING,
                    requested_ts,
                    requested_ts,
                ),
            )
            self._insert_event(
                conn,
                merge_id=deterministic_id,
                action="register",
                actor_author_id=primary_author_id,
                target_author_id=secondary_author_id,
                status_before="",
                status_after=MERGE_PENDING,
                event_ts=requested_ts,
            )
            row = conn.execute(
                "SELECT * FROM author_identity_merges WHERE merge_id = ?",
                (deterministic_id,),
            ).fetchone()
            return AuthorMergeRecord.from_row(row)

    def confirm_merge(
        self,
        merge_id: str,
        *,
        confirmed_ts: float,
        effective_ts: float | None = None,
    ) -> AuthorMergeRecord:
        """Confirm a pending merge and stamp its occupation-effective point.

        Retrying confirmation on an already-confirmed merge returns the record
        unchanged rather than double-applying or touching quota.
        """
        validate_timestamp(confirmed_ts, "confirmed_ts")
        chosen_effective = effective_ts if effective_ts is not None else confirmed_ts
        validate_timestamp(chosen_effective, "effective_ts")
        if chosen_effective < confirmed_ts:
            raise IdentityMergeError("effective_ts cannot precede confirmed_ts")

        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM author_identity_merges WHERE merge_id = ?",
                (merge_id,),
            ).fetchone()
            if row is None:
                raise IdentityMergeError(f"merge not found: {merge_id}")
            record = AuthorMergeRecord.from_row(row)
            if record.status == MERGE_CONFIRMED:
                return record  # idempotent retry
            assert_transition_allowed(record.status, MERGE_CONFIRMED)

            conn.execute(
                """
                UPDATE author_identity_merges
                SET status = ?, confirmed_ts = ?, effective_ts = ?, updated_ts = ?
                WHERE merge_id = ?
                """,
                (MERGE_CONFIRMED, confirmed_ts, chosen_effective, confirmed_ts, merge_id),
            )
            self._insert_event(
                conn,
                merge_id=merge_id,
                action="confirm",
                actor_author_id=record.primary_author_id,
                target_author_id=record.secondary_author_id,
                status_before=record.status,
                status_after=MERGE_CONFIRMED,
                event_ts=confirmed_ts,
            )
            refreshed = conn.execute(
                "SELECT * FROM author_identity_merges WHERE merge_id = ?",
                (merge_id,),
            ).fetchone()
            return AuthorMergeRecord.from_row(refreshed)

    def revoke_merge(self, merge_id: str, *, revoked_ts: float) -> AuthorMergeRecord:
        """Revoke a pending/confirmed merge; later slates restore two-account occupation."""
        validate_timestamp(revoked_ts, "revoked_ts")
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM author_identity_merges WHERE merge_id = ?",
                (merge_id,),
            ).fetchone()
            if row is None:
                raise IdentityMergeError(f"merge not found: {merge_id}")
            record = AuthorMergeRecord.from_row(row)
            if record.status == MERGE_REVOKED:
                return record  # idempotent retry
            assert_transition_allowed(record.status, MERGE_REVOKED)

            conn.execute(
                """
                UPDATE author_identity_merges
                SET status = ?, revoked_ts = ?, updated_ts = ?
                WHERE merge_id = ?
                """,
                (MERGE_REVOKED, revoked_ts, revoked_ts, merge_id),
            )
            self._insert_event(
                conn,
                merge_id=merge_id,
                action="revoke",
                actor_author_id=record.primary_author_id,
                target_author_id=record.secondary_author_id,
                status_before=record.status,
                status_after=MERGE_REVOKED,
                event_ts=revoked_ts,
            )
            refreshed = conn.execute(
                "SELECT * FROM author_identity_merges WHERE merge_id = ?",
                (merge_id,),
            ).fetchone()
            return AuthorMergeRecord.from_row(refreshed)

    @staticmethod
    def _insert_event(
        conn: Any,
        *,
        merge_id: str,
        action: str,
        actor_author_id: str,
        target_author_id: str,
        status_before: str,
        status_after: str,
        event_ts: float,
    ) -> None:
        conn.execute(
            """
            INSERT INTO author_merge_events (
                merge_id, action, actor_author_id, target_author_id,
                status_before, status_after, event_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                merge_id,
                action,
                actor_author_id,
                target_author_id,
                status_before,
                status_after,
                event_ts,
            ),
        )

    # ---------------------------------------------------------- adjudication
    def resolve_author(self, author_id: str, *, request_ts: float) -> IdentityResolution:
        """Adjudicate a single author id against the registry at a point in time."""
        active_index = self.load_active_index()
        return resolve_author_identity(
            author_id,
            request_ts=request_ts,
            active_merges=active_index,
        )

    def resolve_authors(
        self,
        author_ids: Sequence[str],
        *,
        request_ts: float,
    ) -> dict[str, IdentityResolution]:
        """Adjudicate a batch of author ids in one registry read."""
        active_index = self.load_active_index()
        return {
            author_id: resolve_author_identity(
                author_id,
                request_ts=request_ts,
                active_merges=active_index,
            )
            for author_id in dict.fromkeys(author_ids)
        }

    def adjudicate_slate(
        self,
        author_ids: Sequence[str],
        *,
        request_ts: float,
    ) -> MergeAttributionVerdict:
        """Explain how every author on a slate is attributed at ``request_ts``."""
        resolutions_map = self.resolve_authors(author_ids, request_ts=request_ts)
        resolutions = tuple(resolutions_map[author_id] for author_id in dict.fromkeys(author_ids))
        merged_subjects = tuple(
            sorted({r.subject_author_id for r in resolutions if r.merge_id is not None and r.subject_author_id != r.original_author_id})
        )
        if any(r.merge_status == MERGE_PENDING for r in resolutions):
            basis = "pending_merges_do_not_bind_accounts_occupy_separately"
        elif merged_subjects:
            basis = "confirmed_effective_merges_bind_to_single_subject_historical_rows_unchanged"
        elif any(r.merge_status == MERGE_REVOKED for r in resolutions):
            basis = "revoked_merges_do_not_bind_two_accounts_occupy_separately"
        else:
            basis = "no_binding_merge_original_identity_kept"
        return MergeAttributionVerdict(
            request_ts=request_ts,
            resolutions=resolutions,
            merged_subjects=merged_subjects,
            basis=basis,
        )
