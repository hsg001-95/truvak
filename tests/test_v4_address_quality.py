import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.address_quality import score_address_quality
from ml.v4_domain_adapt import extract_checkout_intent_features


class TestV4AddressQuality(unittest.TestCase):
    def test_complete_valid_address_scores_high(self):
        res = score_address_quality(
            "Flat 402, Lotus Tower, Near Metro Station, Andheri West",
            pin_code="400053",
            city="Mumbai",
            state="Maharashtra",
        )
        self.assertEqual(res["addr_missing"], 0)
        self.assertEqual(res["addr_pin_valid"], 1)
        self.assertEqual(res["addr_has_house_marker"], 1)
        self.assertEqual(res["addr_has_landmark"], 1)
        self.assertGreaterEqual(res["address_quality_score"], 75.0)
        # R-F6: raw address text must not be in returned dict
        self.assertNotIn("Lotus Tower", str(res))

    def test_gibberish_and_invalid_pin_score_low(self):
        res = score_address_quality(
            "asdfgh xxxxx qqqqq",
            pin_code="000000",
            city="Nowhere",
            state="Unknown",
        )
        self.assertEqual(res["addr_pin_valid"], 0)
        self.assertGreater(res["addr_gibberish_score"], 0.5)
        self.assertLess(res["address_quality_score"], 30.0)

    def test_missing_address_sets_missing_indicator(self):
        res = score_address_quality(None, pin_code="400001")
        self.assertEqual(res["addr_missing"], 1)
        self.assertEqual(res["addr_pin_valid"], 1)

    def test_checkout_intent_extraction(self):
        empty = extract_checkout_intent_features(None)
        self.assertEqual(empty["checkout_events_missing"], 1)

        evs = [
            {"event_type": "cart_edit", "event_at_sec": 100.0},
            {"event_type": "payment_attempt", "payment_method": "upi", "event_at_sec": 120.0},
            {"event_type": "payment_failed", "payment_method": "upi", "event_at_sec": 125.0},
            {"event_type": "cod_selected", "payment_method": "cod", "event_at_sec": 150.0},
        ]
        res = extract_checkout_intent_features(evs)
        self.assertEqual(res["checkout_events_missing"], 0)
        self.assertEqual(res["prepaid_failed_then_cod"], 1)
        self.assertEqual(res["payment_attempt_count"], 2)
        self.assertEqual(res["cart_edit_count"], 1)
        self.assertAlmostEqual(res["checkout_dwell_seconds"], 50.0)

    def test_checkout_events_endpoint(self):
        import tempfile
        tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp_db.close()
        os.environ["DATABASE_URL"] = f"sqlite:////{tmp_db.name}"
        try:
            from fastapi.testclient import TestClient
            import backend.main as m
            m.init_db()
            with TestClient(m.app) as client:
                r1 = client.post("/v1/checkout-events", json={
                    "order_id": "ce_001", "tenant_id": "t1", "event_type": "payment_failed",
                    "event_at_sec": 100.0, "payment_method": "upi"
                })
                self.assertEqual(r1.status_code, 200)
                r2 = client.post("/v1/checkout-events", json={
                    "order_id": "ce_001", "tenant_id": "t1", "event_type": "cod_selected",
                    "event_at_sec": 120.0, "payment_method": "cod"
                })
                self.assertEqual(r2.status_code, 200)
                feats = r2.json()["derived_features"]
                self.assertEqual(feats["prepaid_failed_then_cod"], 1)
                self.assertAlmostEqual(feats["checkout_dwell_seconds"], 20.0)
        finally:
            if os.path.exists(tmp_db.name):
                os.remove(tmp_db.name)


if __name__ == "__main__":
    unittest.main()
