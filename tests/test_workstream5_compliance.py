import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.compliance import FairnessAuditor, CrossSellerPrivacySignal


class TestWorkstream5Compliance(unittest.TestCase):
    def test_fairness_auditor_detects_dp_gap(self):
        aud = FairnessAuditor(max_dp_gap=0.20)
        res = aud.audit_from_drift({
            "flag_rate_by_tier": {
                "tier_1": {"count": 100, "flag_rate": 0.20, "mean_prob": 0.10},
                "tier_3": {"count": 50, "flag_rate": 0.55, "mean_prob": 0.25},
            }
        })
        self.assertEqual(res["status"], "ALERT_DP_GAP")
        self.assertAlmostEqual(res["demographic_parity_gap"], 0.35, places=4)
        self.assertTrue(res["mitigation_recommended"])

    def test_cross_seller_k_anonymity_suppression_and_release(self):
        sig = CrossSellerPrivacySignal(min_merchants=3, epsilon=1.0, seed=42)
        sig.record_outcome("+919800001111", "m1", 1)
        sig.record_outcome("+919800001111", "m2", 1)
        # Only 2 merchants -> must be suppressed
        q1 = sig.query_signal("+919800001111")
        self.assertTrue(q1["suppressed"])
        self.assertEqual(q1["risk_band"], "INSUFFICIENT_DATA")

        # 3rd merchant -> released with noisy aggregate band
        sig.record_outcome("+919800001111", "m3", 1)
        q2 = sig.query_signal("+919800001111")
        self.assertFalse(q2["suppressed"])
        self.assertEqual(q2["distinct_merchants_bucket"], ">=3")
        self.assertIn(q2["risk_band"], {"LOW", "ELEVATED"})

    def test_compliance_and_appeal_endpoints(self):
        tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp_db.close()
        os.environ["DATABASE_URL"] = f"sqlite:////{tmp_db.name}"
        try:
            from fastapi.testclient import TestClient
            import backend.main as m
            m.init_db()
            with TestClient(m.app) as client:
                # Score an order -> logs DPDP purpose
                sc = client.post("/v1/score", json={
                    "order_id": "ws5_ord_1",
                    "raw_buyer_id": "+919833334444",
                    "merchant_id": "ws5_merch",
                    "order_value": 800.0,
                    "is_cod": 1,
                    "pin_code": "400001",
                })
                self.assertEqual(sc.status_code, 200)

                plogs = client.get("/v1/compliance/purpose-logs")
                self.assertEqual(plogs.status_code, 200)
                self.assertGreaterEqual(len(plogs.json()["logs"]), 1)

                fair = client.get("/v1/compliance/fairness")
                self.assertEqual(fair.status_code, 200)
                self.assertIn("demographic_parity_gap", fair.json())

                cs = client.post("/v1/compliance/cross-seller-signal", json={"raw_buyer_id": "+919833334444"})
                self.assertEqual(cs.status_code, 200)
                self.assertTrue(cs.json()["suppressed"])

                # Customer appeal flow
                ap = client.post("/v1/appeals", json={
                    "order_id": "ws5_ord_1",
                    "merchant_id": "ws5_merch",
                    "customer_note": "I can verify via OTP",
                })
                self.assertEqual(ap.status_code, 200)
                self.assertEqual(ap.json()["status"], "open")
                self.assertNotIn("trustworthiness", ap.json()["explanation"].lower().replace("never personal trustworthiness", ""))

                res = client.post("/v1/appeals/ws5_ord_1/resolve", json={
                    "resolution": "Approved after OTP verification",
                    "reviewer": "support_agent",
                })
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json()["status"], "resolved")
        finally:
            if os.path.exists(tmp_db.name):
                os.remove(tmp_db.name)


if __name__ == "__main__":
    unittest.main()
