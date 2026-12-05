"""End-to-end tests covering CLI subcommands, pure HTTP dispatcher, and live HTTP server."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request

from feed_diversity_arbiter.api import create_http_server, dispatch_feed_api
from feed_diversity_arbiter.cli import main as cli_main
from feed_diversity_arbiter.feed_slate_recorder import FeedSlateRecorderService


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


class TestEndToEndArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.service = FeedSlateRecorderService.from_paths(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_returns_zero_and_valid_json(self) -> None:
        """CLI demo executes end-to-end pipeline and emits valid JSON with WAL mode."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "demo")
        self.assertEqual(payload["journal_mode"], "wal")
        self.assertEqual(payload["persisted_history_count"], 2)
        self.assertGreaterEqual(payload["first_slate"]["debias_summary"]["total_leaked_events_dropped"], 1)

    def test_cli_degraded_verifies_extreme_logits_padding_spam_and_empty(self) -> None:
        """CLI degraded succeeds across TRAP-31, TRAP-53, author spam, and TRAP-43 edge cases."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "degraded")
        self.assertTrue(payload["padding_invariance_check"]["invariant"])
        self.assertEqual(payload["zero_positive_result"]["metrics"]["metric_status"], "zero_positive")
        self.assertEqual(payload["empty_pool_result"]["metrics"]["metric_status"], "empty_pool")

    def test_cli_decay_update_rerank_and_history_with_shared_db(self) -> None:
        """CLI subcommands decay-update -> rerank -> history share persistent SQLite WAL state."""
        trends_file = _repo_root() / "sample_data" / "trend_lifecycle_updates.json"
        cands_file = _repo_root() / "sample_data" / "short_video_candidates.json"
        snap_file = Path(self._tmp.name) / "cli_snap.json"

        out1, out2, out3 = io.StringIO(), io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out1):
            c1 = cli_main(["--db-path", str(self.db_path), "decay-update", "--input", str(trends_file)])
        with contextlib.redirect_stdout(out2):
            c2 = cli_main(
                [
                    "--db-path",
                    str(self.db_path),
                    "rerank",
                    "--input",
                    str(cands_file),
                    "--snapshot",
                    str(snap_file),
                ]
            )
        with contextlib.redirect_stdout(out3):
            c3 = cli_main(["--db-path", str(self.db_path), "history", "--limit", "5"])

        self.assertEqual((c1, c2, c3), (0, 0, 0))
        self.assertEqual(json.loads(out1.getvalue())["upserted_count"], 4)
        self.assertTrue(snap_file.is_file())
        hist = json.loads(out3.getvalue())
        self.assertEqual(hist["count"], 1)

    def test_dispatch_feed_api_full_lifecycle(self) -> None:
        """Pure HTTP dispatcher handles /healthz, /routes, /api/trends/update, /api/rerank, /api/slates."""
        st_h, body_h = dispatch_feed_api(self.service, "GET", "/healthz")
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h["journal_mode"], "wal")

        st_r, body_r = dispatch_feed_api(self.service, "GET", "/routes")
        self.assertEqual(st_r, 200)
        self.assertGreaterEqual(len(body_r["routes"]), 5)

        trends_bytes = (_repo_root() / "sample_data" / "trend_lifecycle_updates.json").read_bytes()
        st_t, body_t = dispatch_feed_api(self.service, "POST", "/api/trends/update", trends_bytes)
        self.assertEqual(st_t, 200)
        self.assertEqual(body_t["upserted_count"], 4)

        cand_bytes = (_repo_root() / "sample_data" / "short_video_candidates.json").read_bytes()
        st_rr, body_rr = dispatch_feed_api(self.service, "POST", "/api/rerank", cand_bytes)
        self.assertEqual(st_rr, 200)
        slate_id = body_rr["slate_id"]

        st_list, body_list = dispatch_feed_api(self.service, "GET", "/api/slates?limit=5")
        self.assertEqual(st_list, 200)
        self.assertEqual(body_list["count"], 1)

        st_det, body_det = dispatch_feed_api(self.service, "GET", f"/api/slates/{slate_id}")
        self.assertEqual(st_det, 200)
        self.assertEqual(body_det["summary"]["slate_id"], slate_id)

    def test_dispatch_feed_api_error_handling(self) -> None:
        """Malformed JSON, unknown routes, and missing slates return structured 4xx JSON."""
        st_bad, _ = dispatch_feed_api(self.service, "POST", "/api/rerank", b"{bad-json")
        self.assertEqual(st_bad, 400)

        st_miss, _ = dispatch_feed_api(self.service, "GET", "/api/slates/nonexistent_id")
        self.assertEqual(st_miss, 404)

        st_unk, _ = dispatch_feed_api(self.service, "GET", "/api/unknown")
        self.assertEqual(st_unk, 404)

    def test_dispatch_author_merge_lifecycle_and_adjudication(self) -> None:
        """M8 merge register/confirm/adjudicate/revoke routes enforce single-subject occupation."""
        register_body = json.dumps(
            {
                "primary_author_id": "keep_author",
                "secondary_author_id": "old_author",
                "requested_ts": 1000.0,
            }
        ).encode()
        st_reg, body_reg = dispatch_feed_api(
            self.service, "POST", "/api/author-merges/register", register_body
        )
        self.assertEqual(st_reg, 200)
        self.assertEqual(body_reg["status"], "pending")
        merge_id = body_reg["merge_id"]

        # Idempotent registration retry returns the same record without a duplicate event.
        st_retry, body_retry = dispatch_feed_api(
            self.service, "POST", "/api/author-merges/register", register_body
        )
        self.assertEqual(st_retry, 200)
        self.assertEqual(body_retry["merge_id"], merge_id)

        st_conf, body_conf = dispatch_feed_api(
            self.service,
            "POST",
            "/api/author-merges/confirm",
            json.dumps(
                {"merge_id": merge_id, "confirmed_ts": 1100.0, "effective_ts": 1200.0}
            ).encode(),
        )
        self.assertEqual(st_conf, 200)
        self.assertEqual(body_conf["status"], "confirmed")

        adjudicate_body = json.dumps(
            {"request_ts": 1300.0, "author_ids": ["keep_author", "old_author", "solo_author"]}
        ).encode()
        st_adj, body_adj = dispatch_feed_api(
            self.service, "POST", "/api/author-merges/adjudicate", adjudicate_body
        )
        self.assertEqual(st_adj, 200)
        self.assertEqual(body_adj["merged_subjects"], ["keep_author"])
        subjects = {r["original_author_id"]: r["subject_author_id"] for r in body_adj["resolutions"]}
        self.assertEqual(subjects["old_author"], "keep_author")
        self.assertEqual(subjects["solo_author"], "solo_author")

        st_det, body_det = dispatch_feed_api(
            self.service, "GET", f"/api/author-merges/{merge_id}"
        )
        self.assertEqual(st_det, 200)
        self.assertEqual([e["action"] for e in body_det["events"]], ["register", "confirm"])

        st_rev, body_rev = dispatch_feed_api(
            self.service,
            "POST",
            "/api/author-merges/revoke",
            json.dumps({"merge_id": merge_id, "revoked_ts": 1400.0}).encode(),
        )
        self.assertEqual(st_rev, 200)
        self.assertEqual(body_rev["status"], "revoked")

        st_missing, _ = dispatch_feed_api(
            self.service, "GET", "/api/author-merges/merge_missing"
        )
        self.assertEqual(st_missing, 404)

    def test_live_threading_http_server_serves_healthz_and_rerank(self) -> None:
        """Real stdlib ThreadingHTTPServer answers live HTTP requests over loopback."""
        server = create_http_server("127.0.0.1", 0, self.service)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            payload = (_repo_root() / "sample_data" / "short_video_candidates.json").read_bytes()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/rerank",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                result = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(result["slot_count"], 10)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
