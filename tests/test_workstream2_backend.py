import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.cache_and_queue import TTLCache, AsyncScoreWriter, fallback_heuristic_prob


class TestWorkstream2Backend(unittest.TestCase):
    def test_ttl_cache_hit_miss_expiry_and_invalidate(self):
        cache = TTLCache("test", ttl_seconds=0.1, maxsize=2)
        self.assertIsNone(cache.get("a"))
        cache.set("a", 1)
        self.assertEqual(cache.get("a"), 1)
        cache.set("b", 2)
        cache.set("c", 3)  # evicts "a"
        self.assertIsNone(cache.get("a"))
        self.assertTrue(cache.invalidate("b"))
        self.assertIsNone(cache.get("b"))
        time.sleep(0.12)
        self.assertIsNone(cache.get("c"))
        stats = cache.stats()
        self.assertGreaterEqual(stats["hits"], 1)
        self.assertGreaterEqual(stats["invalidations"], 1)

    def test_async_score_writer_batches_and_flushes(self):
        written = []
        writer = AsyncScoreWriter(lambda batch: written.extend(batch), batch_size=5)
        for i in range(12):
            self.assertTrue(writer.enqueue({"id": i}))
        self.assertTrue(writer.flush(timeout=2.0))
        writer.stop(timeout=1.0)
        self.assertEqual(len(written), 12)
        self.assertEqual(writer.stats()["written"], 12)

    def test_fallback_heuristic_bounds(self):
        p_low = fallback_heuristic_prob(is_cod=0, pin_tier=1, order_value=200, is_festive_season=0)
        p_high = fallback_heuristic_prob(is_cod=1, pin_tier=3, order_value=5000, is_festive_season=1)
        self.assertLess(p_low, p_high)
        self.assertGreaterEqual(p_low, 0.01)
        self.assertLessEqual(p_high, 0.95)

    def test_chaos_model_failure_and_outcome_cache_invalidation(self):
        tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp_db.close()
        os.environ["DATABASE_URL"] = f"sqlite:////{tmp_db.name}"
        try:
            from fastapi.testclient import TestClient
            import backend.main as m
            m.init_db()
            m.BUYER_HISTORY_CACHE.clear()
            m.ORDER_SCORE_CACHE.clear()

            with TestClient(m.app) as client:
                # 1. Normal score caches buyer history
                r1 = client.post("/v1/score", json={
                    "order_id": "ws2_ord_1",
                    "raw_buyer_id": "+919900001111",
                    "merchant_id": "ws2_merch",
                    "order_value": 900.0,
                    "is_cod": 1,
                    "pin_code": "400001",
                })
                self.assertEqual(r1.status_code, 200)

                # 2. Idempotent repeat returns cached response
                r1_repeat = client.post("/v1/score", json={
                    "order_id": "ws2_ord_1",
                    "raw_buyer_id": "+919900001111",
                    "merchant_id": "ws2_merch",
                    "order_value": 900.0,
                    "is_cod": 1,
                    "pin_code": "400001",
                })
                self.assertEqual(r1_repeat.status_code, 200)
                self.assertGreaterEqual(m.ORDER_SCORE_CACHE.stats()["hits"], 1)

                # 3. Outcome invalidates buyer history cache
                out_r = client.post("/v1/outcome", json={
                    "order_id": "ws2_ord_1",
                    "merchant_id": "ws2_merch",
                    "raw_buyer_id": "+919900001111",
                    "result": "rto",
                })
                self.assertEqual(out_r.status_code, 200)
                self.assertGreaterEqual(m.BUYER_HISTORY_CACHE.stats()["invalidations"], 1)

                # 4. Chaos test: broken model triggers safe fallback_heuristic
                orig_model = m.MODEL
                class BrokenModel:
                    def predict_proba(self, X):
                        raise RuntimeError("Simulated model outage")
                m.MODEL = BrokenModel()
                try:
                    r_fb = client.post("/v1/score", json={
                        "order_id": "ws2_ord_chaos",
                        "raw_buyer_id": "+919900002222",
                        "merchant_id": "ws2_merch",
                        "order_value": 1500.0,
                        "is_cod": 1,
                        "pin_code": "828001",
                    })
                    self.assertEqual(r_fb.status_code, 200)
                    self.assertEqual(r_fb.json()["model_version"], "fallback_heuristic")
                finally:
                    m.MODEL = orig_model

                # 5. Health endpoint exposes cache & async_writer stats
                h = client.get("/health")
                self.assertEqual(h.status_code, 200)
                self.assertIn("cache", h.json())
                self.assertIn("async_writer", h.json())
        finally:
            if os.path.exists(tmp_db.name):
                os.remove(tmp_db.name)


if __name__ == "__main__":
    unittest.main()
