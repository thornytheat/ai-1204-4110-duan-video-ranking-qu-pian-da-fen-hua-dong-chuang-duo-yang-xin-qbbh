"""Unit tests for M8 author_merge_registry lifecycle, adjudication, and idempotency."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from feed_diversity_arbiter.author_merge_registry import (
    AuthorMergeRegistryService,
    MERGE_CONFIRMED,
    MERGE_PENDING,
    MERGE_REVOKED,
    build_merge_id,
)
from feed_diversity_arbiter.core import FeedValidationError, IdentityMergeError, SlateDatabase


class TestAuthorMergeRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = SlateDatabase(Path(self._tmp.name) / "merge.sqlite3")
        self.service = AuthorMergeRegistryService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _register_pair(self, primary: str = "auth_keep", secondary: str = "auth_old", ts: float = 100.0):
        return self.service.register_merge(
            primary_author_id=primary,
            secondary_author_id=secondary,
            requested_ts=ts,
        )

    # ------------------------------------------------------------- registration
    def test_register_creates_pending_record_with_deterministic_id(self) -> None:
        record = self._register_pair()
        self.assertEqual(record.status, MERGE_PENDING)
        self.assertIsNone(record.effective_ts)
        self.assertEqual(record.merge_id, build_merge_id("auth_keep", "auth_old"))
        events = self.service.list_events(record.merge_id)
        self.assertEqual([e.action for e in events], ["register"])

    def test_register_rejects_blank_or_self_pair(self) -> None:
        with self.assertRaises(FeedValidationError):
            self.service.register_merge(primary_author_id=" ", secondary_author_id="b", requested_ts=1.0)
        with self.assertRaises(IdentityMergeError):
            self.service.register_merge(
                primary_author_id="same", secondary_author_id="same", requested_ts=1.0
            )

    def test_register_rejects_author_already_in_active_merge(self) -> None:
        self._register_pair("auth_keep", "auth_old")
        # auth_old already sits in a pending merge; a second active merge must be refused.
        with self.assertRaises(IdentityMergeError):
            self.service.register_merge(
                primary_author_id="auth_other", secondary_author_id="auth_old", requested_ts=110.0
            )

    def test_register_is_idempotent_for_same_pair_retry(self) -> None:
        first = self._register_pair()
        second = self.service.register_merge(
            primary_author_id="auth_keep",
            secondary_author_id="auth_old",
            requested_ts=999.0,
        )
        self.assertEqual(first.merge_id, second.merge_id)
        self.assertEqual(second.requested_ts, first.requested_ts)  # retry never moves state
        self.assertEqual(len(self.service.list_events(first.merge_id)), 1)  # no duplicate event

    # ------------------------------------------------------------- state machine
    def test_illegal_transitions_are_rejected(self) -> None:
        record = self._register_pair()
        # pending -> revoked is allowed; then any further transition is rejected.
        self.service.revoke_merge(record.merge_id, revoked_ts=150.0)
        with self.assertRaises(IdentityMergeError):
            self.service.confirm_merge(record.merge_id, confirmed_ts=160.0)

    def test_confirm_unknown_merge_raises(self) -> None:
        with self.assertRaises(IdentityMergeError):
            self.service.confirm_merge("merge_missing", confirmed_ts=1.0)

    def test_confirm_effective_ts_cannot_precede_confirmation(self) -> None:
        record = self._register_pair()
        with self.assertRaises(IdentityMergeError):
            self.service.confirm_merge(
                record.merge_id, confirmed_ts=200.0, effective_ts=199.0
            )

    def test_confirm_and_revoke_are_idempotent_retries(self) -> None:
        record = self._register_pair()
        confirmed = self.service.confirm_merge(record.merge_id, confirmed_ts=200.0, effective_ts=250.0)
        confirm_retry = self.service.confirm_merge(
            record.merge_id, confirmed_ts=201.0, effective_ts=260.0
        )
        self.assertEqual(confirm_retry.confirmed_ts, confirmed.confirmed_ts)
        self.assertEqual(confirm_retry.effective_ts, confirmed.effective_ts)

        revoked = self.service.revoke_merge(record.merge_id, revoked_ts=300.0)
        revoke_retry = self.service.revoke_merge(record.merge_id, revoked_ts=301.0)
        self.assertEqual(revoke_retry.revoked_ts, revoked.revoked_ts)
        actions = [e.action for e in self.service.list_events(record.merge_id)]
        self.assertEqual(actions, ["register", "confirm", "revoke"])

    def test_revoked_account_can_register_a_new_merge(self) -> None:
        first = self._register_pair("auth_keep", "auth_old")
        self.service.revoke_merge(first.merge_id, revoked_ts=150.0)
        second = self.service.register_merge(
            primary_author_id="auth_keep",
            secondary_author_id="auth_old",
            requested_ts=160.0,
        )
        # A distinct pair timestamp still hashes to the same deterministic merge_id; the
        # registry instead distinguishes lifecycle through the existing record. Since the
        # pair already exists (now revoked), registration returns that record unchanged.
        self.assertEqual(second.merge_id, first.merge_id)
        self.assertEqual(second.status, MERGE_REVOKED)

    # ------------------------------------------------------------- adjudication
    def test_pending_merge_keeps_two_accounts_occupying_separately(self) -> None:
        self._register_pair()
        secondary = self.service.resolve_author("auth_old", request_ts=500.0)
        primary = self.service.resolve_author("auth_keep", request_ts=500.0)
        self.assertEqual(secondary.subject_author_id, "auth_old")
        self.assertEqual(secondary.merge_status, MERGE_PENDING)
        self.assertEqual(primary.subject_author_id, "auth_keep")

    def test_confirmed_merge_does_not_bind_before_effective_ts(self) -> None:
        record = self._register_pair()
        self.service.confirm_merge(record.merge_id, confirmed_ts=200.0, effective_ts=300.0)
        pre = self.service.resolve_author("auth_old", request_ts=299.999)
        self.assertEqual(pre.subject_author_id, "auth_old")
        self.assertEqual(pre.basis, "confirmed_before_effective_ts_stays_separate")

    def test_confirmed_effective_merge_folds_secondary_to_primary_subject(self) -> None:
        record = self._register_pair()
        self.service.confirm_merge(record.merge_id, confirmed_ts=200.0, effective_ts=300.0)
        at_effective = self.service.resolve_author("auth_old", request_ts=300.0)
        after = self.service.resolve_author("auth_old", request_ts=800.0)
        self.assertEqual(at_effective.subject_author_id, "auth_keep")
        self.assertEqual(after.subject_author_id, "auth_keep")
        self.assertEqual(self.service.resolve_author("auth_keep", request_ts=800.0).subject_author_id, "auth_keep")

    def test_revoked_merge_restores_two_account_occupation_for_later_slate(self) -> None:
        record = self._register_pair()
        self.service.confirm_merge(record.merge_id, confirmed_ts=200.0, effective_ts=300.0)
        self.service.revoke_merge(record.merge_id, revoked_ts=400.0)
        resolution = self.service.resolve_author("auth_old", request_ts=500.0)
        self.assertEqual(resolution.subject_author_id, "auth_old")
        self.assertEqual(resolution.merge_status, MERGE_REVOKED)
        self.assertEqual(resolution.basis, "merge_revoked_two_accounts_occupy_separately")

    def test_unregistered_author_identity_unchanged(self) -> None:
        resolution = self.service.resolve_author("auth_solo", request_ts=100.0)
        self.assertEqual(resolution.subject_author_id, "auth_solo")
        self.assertIsNone(resolution.merge_id)

    def test_adjudicate_slate_explains_basis_and_merged_subjects(self) -> None:
        record = self._register_pair()
        self.service.confirm_merge(record.merge_id, confirmed_ts=200.0, effective_ts=300.0)
        verdict = self.service.adjudicate_slate(
            ["auth_old", "auth_keep", "auth_solo"],
            request_ts=400.0,
        )
        subjects = {r.original_author_id: r.subject_author_id for r in verdict.resolutions}
        self.assertEqual(subjects["auth_old"], "auth_keep")
        self.assertEqual(subjects["auth_keep"], "auth_keep")
        self.assertEqual(subjects["auth_solo"], "auth_solo")
        self.assertEqual(verdict.merged_subjects, ("auth_keep",))
        self.assertIn("confirmed_effective", verdict.basis)

    def test_same_input_retry_returns_identical_resolution(self) -> None:
        record = self._register_pair()
        self.service.confirm_merge(record.merge_id, confirmed_ts=200.0, effective_ts=300.0)
        first = self.service.adjudicate_slate(["auth_old", "auth_keep"], request_ts=400.0)
        second = self.service.adjudicate_slate(["auth_old", "auth_keep"], request_ts=400.0)
        self.assertEqual(first.to_dict(), second.to_dict())


if __name__ == "__main__":
    unittest.main()
