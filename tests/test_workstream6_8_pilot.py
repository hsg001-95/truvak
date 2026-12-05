import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


class TestWorkstream68OnboardingAndPilot(unittest.TestCase):
    def test_shopify_backfill_and_pilot_summary(self):
        tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp_db.close()
        os.environ["DATABASE_URL"] = f"sqlite:////{tmp_db.name}"
        try:
            from fastapi.testclient import TestClient
            import backend.main as m
            m.init_db()
            with TestClient(m.app) as client:
                bf = client.post("/v1/onboarding/shopify-backfill", json={
                    "merchant_id": "pilot_shop_1",
                    "cost_rto": 220.0,
                    "cost_lost_sale": 55.0,
                    "cost_verification": 10.0,
                    "orders": [
                        {"is_cod": 1, "order_value": 999, "pin_code": "828001", "actual_rto": 1},
                        {"is_cod": 0, "order_value": 499, "pin_code": "400001", "actual_rto": 0},
                        {"is_cod": 1, "order_value": 1800, "pin_code": "302001", "actual_rto": 1},
                    ],
                })
                self.assertEqual(bf.status_code, 200)
                data = bf.json()
                self.assertEqual(data["orders_processed"], 3)
                self.assertEqual(data["outcomes_seeded"], 3)
                self.assertGreater(data["estimated_impact"]["estimated_net_savings"], 0.0)

                ps = client.get("/v1/pilot/summary/pilot_shop_1")
                self.assertEqual(ps.status_code, 200)
                self.assertIn("policy_thresholds", ps.json())
        finally:
            if os.path.exists(tmp_db.name):
                os.remove(tmp_db.name)


if __name__ == "__main__":
    unittest.main()
