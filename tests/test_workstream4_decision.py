import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.decision_engine import CostPolicy, replay_policy


class TestWorkstream4DecisionEngine(unittest.TestCase):
    def test_cost_threshold_derivation_and_actions(self):
        p = CostPolicy(cost_rto=200.0, cost_lost_sale=60.0, cost_verification=10.0, verification_effectiveness=0.5)
        th = p.derived_thresholds()
        # p_block = 60 / (200 + 60) = 0.2308; p_verify = 10 / (0.5 * 200) = 0.10
        self.assertAlmostEqual(th["p_block"], 0.2308, places=4)
        self.assertAlmostEqual(th["p_verify"], 0.10, places=4)
        self.assertEqual(p.decide(0.05, is_cod=1, order_value=500)["recommended_action"], "approve")
        self.assertEqual(p.decide(0.15, is_cod=1, order_value=500)["recommended_action"], "otp_or_prepay_nudge")
        self.assertEqual(p.decide(0.30, is_cod=1, order_value=500)["recommended_action"], "block_cod")
        self.assertEqual(p.decide(0.30, is_cod=0, order_value=500)["recommended_action"], "approve")

    def test_policy_replay_savings(self):
        p = CostPolicy(cost_rto=250.0, cost_lost_sale=50.0, cost_verification=10.0)
        orders = [
            {"rto_prob": 0.04, "is_cod": 1, "order_value": 500, "actual_rto": 0},
            {"rto_prob": 0.15, "is_cod": 1, "order_value": 500, "actual_rto": 1},
            {"rto_prob": 0.40, "is_cod": 1, "order_value": 500, "actual_rto": 1},
        ]
        rep = replay_policy(orders, p)
        self.assertEqual(rep["total_orders"], 3)
        self.assertGreater(rep["estimated_net_savings"], 0.0)

    def test_policy_replay_and_review_queue_endpoints(self):
        tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp_db.close()
        os.environ["DATABASE_URL"] = f"sqlite:////{tmp_db.name}"
        try:
            from fastapi.testclient import TestClient
            import backend.main as m
            m.init_db()
            with TestClient(m.app) as client:
                # 1. Configure aggressive RTO cost policy for merchant
                upd = client.put("/v1/policy/ws4_merch", json={
                    "cost_rto": 400.0,
                    "cost_lost_sale": 40.0,
                    "cost_verification": 8.0,
                    "verification_effectiveness": 0.5,
                    "high_value_review_threshold": 2000.0,
                })
                self.assertEqual(upd.status_code, 200)
                self.assertAlmostEqual(upd.json()["policy"]["derived_thresholds"]["p_verify"], 0.04, places=3)

                # 2. Score order -> triggers otp_or_prepay_nudge or block_cod -> lands in review queue
                sc = client.post("/v1/score", json={
                    "order_id": "ws4_ord_1",
                    "raw_buyer_id": "+919822223333",
                    "merchant_id": "ws4_merch",
                    "order_value": 1500.0,
                    "is_cod": 1,
                    "pin_code": "828001",
                })
                self.assertEqual(sc.status_code, 200)
                action = sc.json()["recommended_action"]
                self.assertIn(action, {"otp_or_prepay_nudge", "block_cod", "manual_review"})

                # 3. Check review queue & apply override
                q = client.get("/v1/review-queue/ws4_merch")
                self.assertEqual(q.status_code, 200)
                self.assertTrue(any(it["order_id"] == "ws4_ord_1" for it in q.json()["items"]))

                ov = client.post("/v1/review-queue/override", json={
                    "order_id": "ws4_ord_1",
                    "reviewer": "ops_lead",
                    "override_action": "approve",
                    "note": "Verified repeat customer via phone",
                })
                self.assertEqual(ov.status_code, 200)
                self.assertEqual(ov.json()["audit"]["override_action"], "approve")

                aud = client.get("/v1/review-queue/audit/ws4_merch")
                self.assertEqual(aud.status_code, 200)
                self.assertEqual(len(aud.json()["audit_log"]), 1)

                # 4. Replay endpoint
                rep = client.post("/v1/policy/replay", json={
                    "merchant_id": "ws4_merch",
                    "orders": [
                        {"rto_prob": 0.02, "is_cod": 1, "order_value": 500},
                        {"rto_prob": 0.25, "is_cod": 1, "order_value": 1200},
                    ],
                })
                self.assertEqual(rep.status_code, 200)
                self.assertEqual(rep.json()["total_orders"], 2)
        finally:
            if os.path.exists(tmp_db.name):
                os.remove(tmp_db.name)


if __name__ == "__main__":
    unittest.main()
