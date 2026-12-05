"""Service facade for M5 sliding-window category MMR reranking."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..author_window_cap.contracts import SubjectResolver
from ..author_window_cap.service import AuthorWindowCapService
from .contracts import (
    MmrCandidate,
    MmrConfig,
    MmrRerankResult,
    RankedSlateEntry,
    SlateQualityMetrics,
)
from .windowed_mmr_engine import (
    compute_safe_slate_metrics,
    run_sliding_window_mmr,
    validate_mmr_config,
)


class CategoryMmrRerankService:
    """Public service running sliding-window MMR with optional M4 author spacing checks."""

    def __init__(
        self,
        config: MmrConfig | None = None,
        author_cap_service: AuthorWindowCapService | None = None,
    ) -> None:
        self.config = config or MmrConfig()
        validate_mmr_config(self.config)
        self.author_cap_service = author_cap_service

    @classmethod
    def from_config_dict(
        cls,
        raw_cfg: Mapping[str, Any],
        author_cap_service: AuthorWindowCapService | None = None,
    ) -> CategoryMmrRerankService:
        section = dict(raw_cfg.get("category_mmr", raw_cfg))
        return cls(
            config=MmrConfig.from_mapping(section),
            author_cap_service=author_cap_service,
        )

    def rerank(
        self,
        candidates: Sequence[MmrCandidate],
        *,
        slate_size: int,
        subject_resolver: SubjectResolver | None = None,
    ) -> MmrRerankResult:
        """Select a diversified slate respecting sliding-window category caps and M4 spacing.

        ``subject_resolver`` (M8) folds merged accounts onto one occupying subject for
        author spacing/quota, so a confirmed merge can never consume two authors' caps.
        """
        spacing_predicate = None
        if self.author_cap_service is not None:
            cap_svc = self.author_cap_service

            def _resolve(author_id: str) -> str:
                return subject_resolver(author_id) if subject_resolver is not None else author_id

            def _check(
                selected_authors: list[str],
                selected_topics: list[str],
                cand: MmrCandidate,
                in_slate_counts: dict[str, int],
            ) -> bool:
                candidate_subject = _resolve(cand.author_id)
                subject_selected = [_resolve(aid) for aid in selected_authors]
                subject_in_slate_counts = {
                    _resolve(aid): count for aid, count in in_slate_counts.items()
                }
                verdict = cap_svc.check_slot_spacing(
                    selected_authors=subject_selected,
                    selected_topics=selected_topics,
                    candidate_author=candidate_subject,
                    candidate_topic=cand.topic_id,
                    in_slate_author_counts=subject_in_slate_counts,
                    prior_author_hits=cand.prior_author_hits,
                )
                return verdict.allowed

            spacing_predicate = _check

        return run_sliding_window_mmr(
            candidates,
            slate_size=slate_size,
            config=self.config,
            spacing_predicate=spacing_predicate,
        )

    def evaluate_metrics(
        self,
        entries: Sequence[RankedSlateEntry],
        all_pool: Sequence[MmrCandidate],
    ) -> SlateQualityMetrics:
        """Compute TRAP-43 safe ranking and diversity metrics for an existing slate."""
        return compute_safe_slate_metrics(entries, all_pool, self.config.sliding_window_size)
