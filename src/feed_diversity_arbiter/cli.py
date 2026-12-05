"""Command-line interface for feed_diversity_arbiter."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Sequence

from .core import ArbiterError, default_config_path
from .ctr_watchtime_scorer.contracts import MultiObjectiveInput
from .feed_slate_recorder.contracts import SlateRerankRequest
from .feed_slate_recorder.service import FeedSlateRecorderService


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _sample_file(filename: str) -> Path:
    return _repo_root() / "sample_data" / filename


def _build_service(db_path: str | None, config_path: str | None) -> FeedSlateRecorderService:
    resolved_db = db_path or os.environ.get("ARBITER_DB_PATH") or "data/feed_arbiter.sqlite3"
    resolved_cfg = config_path or str(default_config_path())
    return FeedSlateRecorderService.from_paths(resolved_db, resolved_cfg)


def _run_demo(args: argparse.Namespace) -> dict[str, Any]:
    fixture = json.loads(_sample_file("short_video_candidates.json").read_text(encoding="utf-8"))
    if args.db_path:
        svc = _build_service(args.db_path, args.config_path)
        return _execute_demo_flow(svc, fixture)

    with tempfile.TemporaryDirectory(prefix="feed_arbiter_demo_") as tmp_dir:
        db_file = Path(tmp_dir) / "demo.sqlite3"
        snap_file = Path(tmp_dir) / "demo_slate.json"
        svc = FeedSlateRecorderService.from_paths(db_file, args.config_path)
        return _execute_demo_flow(svc, fixture, snapshot_path=str(snap_file))


def _execute_demo_flow(
    svc: FeedSlateRecorderService,
    fixture: dict[str, Any],
    snapshot_path: str | None = None,
) -> dict[str, Any]:
    trend_summary = svc.update_viral_topics(
        fixture.get("initial_trends", []),
        updated_ts=float(fixture["request_ts"]),
    )
    first_req = SlateRerankRequest(
        user_id=str(fixture["user_id"]),
        user_segment=str(fixture.get("user_segment", "evening_commute")),
        request_ts=float(fixture["request_ts"]),
        candidates=tuple(fixture["candidates"]),
        slate_size=int(fixture.get("slate_size", 10)),
        persist_state=True,
        snapshot_path=snapshot_path,
    )
    first_report = svc.rerank_and_record(first_req)

    followup_ts = float(fixture.get("followup_request_ts", float(fixture["request_ts"]) + 900.0))
    second_req = SlateRerankRequest(
        user_id=str(fixture["user_id"]),
        user_segment=str(fixture.get("user_segment", "evening_commute")),
        request_ts=followup_ts,
        candidates=tuple(fixture["candidates"]),
        slate_size=int(fixture.get("slate_size", 10)),
        persist_state=True,
    )
    second_report = svc.rerank_and_record(second_req)
    history = svc.list_slates(user_id=str(fixture["user_id"]), limit=5)

    return {
        "mode": "demo",
        "journal_mode": svc.db.journal_mode(),
        "trend_update": trend_summary.to_dict(),
        "first_slate": first_report.to_dict(),
        "followup_slate": second_report.to_dict(),
        "persisted_history_count": len(history),
        "creator_ledger_count": len(svc.cold_boost_service.list_ledger()),
    }


def _run_degraded(args: argparse.Namespace) -> dict[str, Any]:
    fixture = json.loads(_sample_file("degraded_feed_cases.json").read_text(encoding="utf-8"))
    req_ts = float(fixture["request_ts"])

    def _execute(svc: FeedSlateRecorderService) -> dict[str, Any]:
        ext_case = fixture["extreme_logits_case"]
        ext_report = svc.rerank_and_record(
            SlateRerankRequest(
                user_id=str(ext_case["user_id"]),
                request_ts=req_ts,
                candidates=tuple(ext_case["candidates"]),
                slate_size=int(ext_case["slate_size"]),
                persist_state=True,
            )
        )

        inv_case = fixture["padding_invariance_case"]
        valid_inputs = [
            MultiObjectiveInput(
                item_id=str(r["item_id"]),
                author_id=str(r["author_id"]),
                primary_category=str(r["primary_category"]),
                topic_id=str(r["topic_id"]),
                ctr_logit=float(r["ctr_logit"]),
                watchtime_logit=float(r["watchtime_logit"]),
                debiased_score=float(r["debiased_score"]),
                duration_sec=float(r["duration_sec"]),
                is_padding=False,
            )
            for r in inv_case["valid_items"]
        ]
        pad_inputs = [
            MultiObjectiveInput(
                item_id=str(r["item_id"]),
                author_id=str(r["author_id"]),
                primary_category=str(r["primary_category"]),
                topic_id=str(r["topic_id"]),
                ctr_logit=float(r["ctr_logit"]),
                watchtime_logit=float(r["watchtime_logit"]),
                debiased_score=float(r["debiased_score"]),
                duration_sec=float(r["duration_sec"]),
                is_padding=True,
            )
            for r in inv_case["padding_items"]
        ]
        invariance_check = svc.scorer_service.verify_padding_invariance(valid_inputs, pad_inputs)

        spam_case = fixture["author_spam_dominance_case"]
        spam_report = svc.rerank_and_record(
            SlateRerankRequest(
                user_id=str(spam_case["user_id"]),
                request_ts=req_ts,
                candidates=tuple(spam_case["candidates"]),
                slate_size=int(spam_case["slate_size"]),
                persist_state=True,
            )
        )

        zp_case = fixture["zero_positive_bucket_case"]
        zp_report = svc.rerank_and_record(
            SlateRerankRequest(
                user_id=str(zp_case["user_id"]),
                request_ts=req_ts,
                candidates=tuple(zp_case["candidates"]),
                slate_size=int(zp_case["slate_size"]),
                persist_state=True,
            )
        )

        empty_report = svc.rerank_and_record(
            SlateRerankRequest(
                user_id="u_degraded_empty",
                request_ts=req_ts,
                candidates=(),
                slate_size=5,
                persist_state=True,
            )
        )

        return {
            "mode": "degraded",
            "extreme_logits_result": ext_report.to_dict(),
            "padding_invariance_check": invariance_check,
            "author_spam_result": spam_report.to_dict(),
            "zero_positive_result": zp_report.to_dict(),
            "empty_pool_result": empty_report.to_dict(),
        }

    if args.db_path:
        svc = _build_service(args.db_path, args.config_path)
        return _execute(svc)

    with tempfile.TemporaryDirectory(prefix="feed_arbiter_degraded_") as tmp_dir:
        svc = FeedSlateRecorderService.from_paths(Path(tmp_dir) / "degraded.sqlite3", args.config_path)
        return _execute(svc)


def _run_rerank(args: argparse.Namespace) -> dict[str, Any]:
    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    svc = _build_service(args.db_path, args.config_path)
    if payload.get("initial_trends"):
        svc.update_viral_topics(payload["initial_trends"], updated_ts=float(payload.get("request_ts", 0.0)))
    req = SlateRerankRequest.from_payload(payload)
    if args.snapshot:
        req = SlateRerankRequest(
            user_id=req.user_id,
            request_ts=req.request_ts,
            candidates=req.candidates,
            user_segment=req.user_segment,
            slate_size=req.slate_size,
            slate_id=req.slate_id,
            persist_state=req.persist_state,
            snapshot_path=args.snapshot,
        )
    report = svc.rerank_and_record(req)
    return report.to_dict()


def _run_decay_update(args: argparse.Namespace) -> dict[str, Any]:
    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    svc = _build_service(args.db_path, args.config_path)
    topics = payload["topics"] if isinstance(payload, dict) else payload
    updated_ts = float(payload["updated_ts"]) if isinstance(payload, dict) and "updated_ts" in payload else None
    summary = svc.update_viral_topics(topics, updated_ts=updated_ts)
    return summary.to_dict()


def _run_history(args: argparse.Namespace) -> dict[str, Any]:
    svc = _build_service(args.db_path, args.config_path)
    slates = svc.list_slates(user_id=args.user_id, limit=args.limit)
    return {
        "count": len(slates),
        "slates": [row.to_dict() for row in slates],
    }


def _run_merge_register(args: argparse.Namespace) -> dict[str, Any]:
    svc = _build_service(args.db_path, args.config_path)
    record = svc.merge_registry_service.register_merge(
        primary_author_id=args.primary_author,
        secondary_author_id=args.secondary_author,
        requested_ts=args.requested_ts,
        merge_id=args.merge_id,
    )
    return record.to_dict()


def _run_merge_confirm(args: argparse.Namespace) -> dict[str, Any]:
    svc = _build_service(args.db_path, args.config_path)
    record = svc.merge_registry_service.confirm_merge(
        args.merge_id,
        confirmed_ts=args.confirmed_ts,
        effective_ts=args.effective_ts,
    )
    return record.to_dict()


def _run_merge_revoke(args: argparse.Namespace) -> dict[str, Any]:
    svc = _build_service(args.db_path, args.config_path)
    record = svc.merge_registry_service.revoke_merge(
        args.merge_id,
        revoked_ts=args.revoked_ts,
    )
    return record.to_dict()


def _run_merge_list(args: argparse.Namespace) -> dict[str, Any]:
    svc = _build_service(args.db_path, args.config_path)
    records = svc.merge_registry_service.list_merges(author_id=args.author_id)
    return {
        "count": len(records),
        "merges": [record.to_dict() for record in records],
    }


def _run_merge_adjudicate(args: argparse.Namespace) -> dict[str, Any]:
    svc = _build_service(args.db_path, args.config_path)
    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    verdict = svc.merge_registry_service.adjudicate_slate(
        [str(a) for a in payload["author_ids"]],
        request_ts=float(payload["request_ts"]),
    )
    return verdict.to_dict()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="feed_diversity_arbiter",
        description="Short-video feed reranker CLI (IPS debiasing, MMR diversity, half-life decay, cold boost).",
    )
    parser.add_argument("--db-path", default=None, help="Path to SQLite WAL database")
    parser.add_argument("--config-path", default=None, help="Path to rerank JSON config")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal short-video rerank demo with state propagation")
    sub.add_parser("degraded", help="Run degraded edge-case fixtures (extreme logits, padding, spam, empty)")

    p_rerank = sub.add_parser("rerank", help="Rerank candidate JSON payload and record slate")
    p_rerank.add_argument("--input", required=True, help="Input JSON file with user_id, request_ts, candidates")
    p_rerank.add_argument("--snapshot", default=None, help="Optional atomic JSON snapshot output path")

    p_decay = sub.add_parser("decay-update", help="Upsert trending topic half-life definitions")
    p_decay.add_argument("--input", required=True, help="JSON file with trending topic lifecycle windows")

    p_hist = sub.add_parser("history", help="List persisted slates from SQLite WAL")
    p_hist.add_argument("--user-id", default=None, help="Filter by user_id")
    p_hist.add_argument("--limit", type=int, default=20, help="Maximum records to return")

    p_mreg = sub.add_parser("merge-register", help="Register a pending author identity merge")
    p_mreg.add_argument("--primary-author", required=True, help="Surviving author account id")
    p_mreg.add_argument("--secondary-author", required=True, help="Absorbed author account id")
    p_mreg.add_argument("--requested-ts", type=float, required=True, help="Registration timestamp")
    p_mreg.add_argument("--merge-id", default=None, help="Optional explicit merge id")

    p_mconf = sub.add_parser("merge-confirm", help="Confirm a merge and set its effective point")
    p_mconf.add_argument("merge_id", help="Merge record id")
    p_mconf.add_argument("--confirmed-ts", type=float, required=True, help="Confirmation timestamp")
    p_mconf.add_argument("--effective-ts", type=float, default=None, help="Occupation-effective timestamp")

    p_mrev = sub.add_parser("merge-revoke", help="Revoke a merge; later slates restore two accounts")
    p_mrev.add_argument("merge_id", help="Merge record id")
    p_mrev.add_argument("--revoked-ts", type=float, required=True, help="Revocation timestamp")

    p_mlist = sub.add_parser("merge-list", help="List author identity merge records")
    p_mlist.add_argument("--author-id", default=None, help="Filter by an author account id")

    p_madj = sub.add_parser(
        "merge-adjudicate",
        help="Adjudicate author attribution at a point in time without rewriting history",
    )
    p_madj.add_argument("--input", required=True, help="JSON file with request_ts and author_ids")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "demo": _run_demo,
        "degraded": _run_degraded,
        "rerank": _run_rerank,
        "decay-update": _run_decay_update,
        "history": _run_history,
        "merge-register": _run_merge_register,
        "merge-confirm": _run_merge_confirm,
        "merge-revoke": _run_merge_revoke,
        "merge-list": _run_merge_list,
        "merge-adjudicate": _run_merge_adjudicate,
    }
    try:
        output = handlers[args.command](args)
    except ArbiterError as exc:
        print(json.dumps(exc.to_payload(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": "CLI_ERROR", "message": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
