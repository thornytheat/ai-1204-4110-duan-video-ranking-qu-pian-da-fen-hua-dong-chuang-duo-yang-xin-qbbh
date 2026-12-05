"""Integration tests for M8 author merge effects on M4 caps, M6 quota, and M7 slates."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from feed_diversity_arbiter.author_window_cap import (
    AuthorCapConfig,
    AuthorWindowCapService,
    ExposureRecord,
)
from feed_diversity_arbiter.cold_creator_boost import (
    ColdBoostConfig,
    ColdCreatorBoostService,
    ColdCreatorCandidate,
)
from feed_diversity_arbiter.author_merge_registry import AuthorMergeRegistryService
from feed_diversity_arbiter.core import SlateDatabase
from feed_diversity_arbiter.feed_slate_recorder import FeedSlateRecorderService
from feed_diversity_arbiter.feed_slate_recorder.contracts import SlateRerankRequest


def _candidate(item_id: str, author_id: str, *, cold: bool = False, score: float = 0.7) -> dict:
    return {
        "item_id": item_id,
        "author_id": author_id,
        "primary_category": "street_food",
        "topic_id": "none",
        "logged_position": 1,
        "finish_rate": 0.8,
        "like_rate": 0.1,
        "share_rate": 0.02,
        "comment_rate": 0.01,
        "ctr_logit": 1.0,
        "watchtime_logit": 1.0,
        "duration_sec": 40.0,
        "tags": ["wok"],
        "is_cold_creator": cold,
        "creator_tier": "new_rising" if cold else "established",
        "relevance_label": 2.0,
        "history_events": [],
    }


class TestMergeWindowCapIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = SlateDatabase(Path(self._tmp.name) / "cap_merge.sqlite3")
        self.cap_config = AuthorCapConfig(
            lookback_sec=3600.0,
            max_author_impressions_in_window=2,
            max_topic_impressions_in_window=5,
            min_author_slot_gap=3,
            min_topic_slot_gap=0,
            soft_fatigue_penalty=0.20,
        )
        self.cap_service = AuthorWindowCapService(self.db, self.cap_config)
        self.registry = AuthorMergeRegistryService(self.db)
        self.req_ts = 10000.0

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self) -> None:
        # One historical exposure under each of the two to-be-merged accounts.
        self.cap_service.record_impressions(
            [
                ExposureRecord("u1", "auth_keep", "none", "v_keep_1", 0, self.req_ts - 500.0),
                ExposureRecord("u1", "auth_old", "none", "v_old_1", 1, self.req_ts - 400.0),
            ]
        )

    def test_pending_merge_keeps_separate_window_counts(self) -> None:
        self._seed()
        self.registry.register_merge(
            primary_author_id="auth_keep", secondary_author_id="auth_old", requested_ts=self.req_ts - 600.0
        )
        resolver = self.registry.resolve_authors(["auth_keep", "auth_old"], request_ts=self.req_ts)
        snap = self.cap_service.load_window_snapshot(
            "u1", request_ts=self.req_ts,
            subject_resolver=lambda aid: resolver[aid].subject_author_id,
        )
        self.assertEqual(snap.author_counts["auth_keep"], 1)
        self.assertEqual(snap.author_counts["auth_old"], 1)
        # Raw per-account history is preserved.
        self.assertEqual(snap.raw_author_counts, {"auth_keep": 1, "auth_old": 1})

    def test_confirmed_effective_merge_folds_window_counts_onto_one_subject(self) -> None:
        self._seed()
        merge = self.registry.register_merge(
            primary_author_id="auth_keep", secondary_author_id="auth_old", requested_ts=self.req_ts - 600.0
        )
        self.registry.confirm_merge(
            merge.merge_id, confirmed_ts=self.req_ts - 300.0, effective_ts=self.req_ts - 200.0
        )
        resolver = self.registry.resolve_authors(["auth_keep", "auth_old"], request_ts=self.req_ts)
        snap = self.cap_service.load_window_snapshot(
            "u1", request_ts=self.req_ts,
            subject_resolver=lambda aid: resolver[aid].subject_author_id,
        )
        # Both historical exposures now occupy the single surviving subject's cap.
        self.assertEqual(snap.author_counts["auth_keep"], 2)
        self.assertNotIn("auth_old", snap.author_counts)
        # The historical rows themselves are never rewritten.
        self.assertEqual(snap.raw_author_counts, {"auth_keep": 1, "auth_old": 1})

        decision = self.cap_service.evaluate_candidate(
            item_id="v_new", author_id="auth_keep", topic_id="none", snapshot=snap
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "author_window_cap_reached")

    def test_revoked_merge_restores_separate_window_counts(self) -> None:
        self._seed()
        merge = self.registry.register_merge(
            primary_author_id="auth_keep", secondary_author_id="auth_old", requested_ts=self.req_ts - 600.0
        )
        self.registry.confirm_merge(
            merge.merge_id, confirmed_ts=self.req_ts - 300.0, effective_ts=self.req_ts - 200.0
        )
        self.registry.revoke_merge(merge.merge_id, revoked_ts=self.req_ts - 100.0)
        resolver = self.registry.resolve_authors(["auth_keep", "auth_old"], request_ts=self.req_ts)
        snap = self.cap_service.load_window_snapshot(
            "u1", request_ts=self.req_ts,
            subject_resolver=lambda aid: resolver[aid].subject_author_id,
        )
        self.assertEqual(snap.author_counts["auth_keep"], 1)
        self.assertEqual(snap.author_counts["auth_old"], 1)


class TestMergeColdQuotaIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = SlateDatabase(Path(self._tmp.name) / "cold_merge.sqlite3")
        self.cold_service = ColdCreatorBoostService(
            self.db,
            ColdBoostConfig(
                cold_slot_ratio=__import__("decimal").Decimal("0.5"),
                min_cold_slots=1,
                max_cold_slots=4,
                earliest_slot_index=0,
                tier_weights={"new_rising": __import__("decimal").Decimal("1.0")},
            ),
        )
        self.cap_config = AuthorCapConfig(min_author_slot_gap=1)
        self.registry = AuthorMergeRegistryService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_confirmed_merge_dedupicates_cold_quota_per_subject_without_refund(self) -> None:
        # Each account had already consumed one cold slot before the merge.
        keep = ColdCreatorCandidate("k1", "auth_keep", "food", "none", "new_rising", 0.9)
        old = ColdCreatorCandidate("k2", "auth_old", "food", "none", "new_rising", 0.8)
        self.cold_service.commit_grants([keep], user_segment="seg", grant_ts=100.0)
        self.cold_service.commit_grants([old], user_segment="seg", grant_ts=200.0)

        merge = self.registry.register_merge(
            primary_author_id="auth_keep", secondary_author_id="auth_old", requested_ts=300.0
        )
        self.registry.confirm_merge(merge.merge_id, confirmed_ts=400.0, effective_ts=400.0)
        resolver = self.registry.resolve_authors(["auth_keep", "auth_old"], request_ts=500.0)

        consumption = self.cold_service.load_creator_consumption(
            "seg",
            subject_resolver=lambda aid: self.registry.resolve_author(
                aid, request_ts=500.0
            ).subject_author_id,
        )
        # The two accounts fold to one subject carrying both historical consumptions;
        # the raw ledger still holds two rows and no quota was returned.
        self.assertEqual(consumption, {"auth_keep": 2})
        raw_rows = self.cold_service.list_ledger("seg")
        self.assertEqual({row.creator_id for row in raw_rows}, {"auth_keep", "auth_old"})
        self.assertEqual(sum(row.consumed_slots for row in raw_rows), 2)

        # A fresh candidate from the absorbed account is de-duplicated against the subject.
        pool = [
            ColdCreatorCandidate("k3", "auth_old", "food", "none", "new_rising", 0.7),
            ColdCreatorCandidate("k4", "auth_fresh", "food", "none", "new_rising", 0.6),
        ]
        plan = self.cold_service.plan_allocation(
            pool,
            slate_size=4,
            user_segment="seg",
            author_cap_config=self.cap_config,
            subject_resolver=lambda aid: self.registry.resolve_author(
                aid, request_ts=500.0
            ).subject_author_id,
        )
        selected_authors = {item.author_id for item in plan.selected_items}
        self.assertIn("auth_fresh", selected_authors)
        self.assertNotIn("auth_old", selected_authors)


class TestMergeSlateEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "slate_merge.sqlite3"
        self.service = FeedSlateRecorderService.from_paths(self.db_path)
        self.registry = self.service.merge_registry_service

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _request(self, request_ts: float, idempotency_key: str | None = None, user_id: str = "u_merge") -> SlateRerankRequest:
        candidates = (
            _candidate("v_keep", "auth_keep"),
            _candidate("v_old", "auth_old"),
            _candidate("v_other", "auth_other"),
        )
        return SlateRerankRequest(
            user_id=user_id,
            request_ts=request_ts,
            candidates=candidates,
            user_segment="evening_commute",
            slate_size=3,
            persist_state=True,
            idempotency_key=idempotency_key,
        )

    def test_next_slate_occupies_one_subject_after_confirmation_and_restores_after_revoke(self) -> None:
        # First slate (no merge yet): both accounts occupy separately.
        first = self.service.rerank_and_record(self._request(1000.0))
        first_authors = {e["author_id"] for e in first.entries}
        self.assertEqual(first_authors, {"auth_keep", "auth_old", "auth_other"})
        self.assertIsNone(first.merge_attribution)

        merge = self.registry.register_merge(
            primary_author_id="auth_keep", secondary_author_id="auth_old", requested_ts=1100.0
        )

        # Pending: next slate still treats the two accounts separately.
        pending = self.service.rerank_and_record(self._request(1200.0))
        pending_attribution = pending.merge_attribution
        self.assertIsNotNone(pending_attribution)
        self.assertIn("pending", pending_attribution["basis"])
        self.assertEqual(
            {r["original_author_id"]: r["subject_author_id"] for r in pending_attribution["resolutions"]}["auth_old"],
            "auth_old",
        )

        # Confirm with an effective point. On a fresh user whose window holds exactly one
        # exposure under each merged account, folding makes the single subject hit the cap
        # (max 2) so both of its items are suppressed — one subject occupies, never two.
        self.registry.confirm_merge(merge.merge_id, confirmed_ts=1300.0, effective_ts=1400.0)
        fresh_user = "u_bound"
        self.service.author_cap_service.record_impressions(
            [
                ExposureRecord(fresh_user, "auth_keep", "none", "seed_keep", 0, 1450.0),
                ExposureRecord(fresh_user, "auth_old", "none", "seed_old", 1, 1460.0),
            ]
        )
        bound = self.service.rerank_and_record(self._request(1500.0, user_id=fresh_user))
        suppressed_subjects = {item["author_id"] for item in bound.cap_suppressed_items}
        self.assertEqual(suppressed_subjects, {"auth_keep"})  # both merged items map to one subject
        self.assertEqual({e["author_id"] for e in bound.entries}, {"auth_other"})
        self.assertTrue(
            all(item["reason"] == "author_window_cap_reached" for item in bound.cap_suppressed_items)
        )
        # The merge binding itself is adjudicated explicitly on the merged account ids.
        bound_verdict = self.registry.adjudicate_slate(
            ["auth_keep", "auth_old"], request_ts=1500.0
        )
        self.assertIn("confirmed_effective", bound_verdict.basis)
        self.assertEqual(bound_verdict.merged_subjects, ("auth_keep",))

        # Historical slate rows keep their original author ids (never rewritten).
        history = self.service.list_slates(user_id="u_merge")
        detail_first = self.service.get_slate(history[-1].slate_id)
        self.assertIn("auth_old", {item["author_id"] for item in detail_first.items})

        # Revoke: on another fresh user the two accounts are distinct again, each judged on
        # its own single in-window exposure (below cap), so both remain eligible.
        self.registry.revoke_merge(merge.merge_id, revoked_ts=1600.0)
        restored_user = "u_restored"
        self.service.author_cap_service.record_impressions(
            [
                ExposureRecord(restored_user, "auth_keep", "none", "seed_keep_2", 0, 1650.0),
                ExposureRecord(restored_user, "auth_old", "none", "seed_old_2", 1, 1660.0),
            ]
        )
        restored = self.service.rerank_and_record(self._request(1700.0, user_id=restored_user))
        restored_map = {
            r["original_author_id"]: r["subject_author_id"]
            for r in restored.merge_attribution["resolutions"]
        }
        self.assertEqual(restored_map["auth_old"], "auth_old")
        self.assertEqual(restored_map["auth_keep"], "auth_keep")
        self.assertIn("revoked", restored.merge_attribution["basis"])
        self.assertEqual(
            {e["author_id"] for e in restored.entries},
            {"auth_keep", "auth_old", "auth_other"},
        )

    def test_idempotent_retry_returns_same_slate_without_double_accumulation(self) -> None:
        request = self._request(2000.0, idempotency_key="idem-xyz")
        first = self.service.rerank_and_record(request)
        impressions_after_first = self._count_impressions()
        slates_after_first = len(self.service.list_slates(user_id="u_merge"))

        retry = self.service.rerank_and_record(
            self._request(2000.0, idempotency_key="idem-xyz")
        )
        self.assertEqual(retry.slate_id, first.slate_id)
        self.assertEqual(retry.to_dict(), first.to_dict())
        # No extra impressions, no extra slate, no quota movement.
        self.assertEqual(self._count_impressions(), impressions_after_first)
        self.assertEqual(len(self.service.list_slates(user_id="u_merge")), slates_after_first)

    def _count_impressions(self) -> int:
        with self.service.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM author_impressions WHERE user_id = ?",
                ("u_merge",),
            ).fetchone()
        return int(row["n"])


if __name__ == "__main__":
    unittest.main()
