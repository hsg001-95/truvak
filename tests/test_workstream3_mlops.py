import os
import sys
import tempfile
import unittest
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.mlops import ModelRegistry, DriftMonitor, compute_psi


class TestWorkstream3MLOps(unittest.TestCase):
    def test_psi_zero_on_identical_and_high_on_shifted(self):
        rng = np.random.default_rng(7)
        base = rng.beta(1.5, 9.5, size=1000)
        same = rng.beta(1.5, 9.5, size=1000)
        shifted = rng.beta(5.0, 2.0, size=1000)
        self.assertLess(compute_psi(base, same), 0.10)
        self.assertGreater(compute_psi(base, shifted), 0.25)

    def test_registry_register_promote_rollback(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        tmp.close()
        os.remove(tmp.name)
        try:
            reg = ModelRegistry(path=tmp.name)
            s0 = reg.get_state()
            self.assertEqual(s0["champion"], "rto_model_v2")

            reg.register_model(
                version="rto_model_v3",
                artifact_path="ml/rto_model_v2.pkl",
                data_snapshot="test_snap",
                metrics={"ROC_AUC": 0.78, "PR_AUC": 0.35, "ECE": 0.03},
                status="shadow",
            )
            self.assertEqual(reg.get_state()["shadow"], "rto_model_v3")

            reg.promote("rto_model_v3")
            s1 = reg.get_state()
            self.assertEqual(s1["champion"], "rto_model_v3")
            self.assertEqual(s1["models"]["rto_model_v2"]["status"], "archived")

            reg.rollback("rto_model_v2")
            self.assertEqual(reg.get_state()["champion"], "rto_model_v2")
        finally:
            if os.path.exists(tmp.name):
                os.remove(tmp.name)

    def test_drift_monitor_and_mlops_endpoints(self):
        tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp_db.close()
        os.environ["DATABASE_URL"] = f"sqlite:////{tmp_db.name}"
        try:
            from fastapi.testclient import TestClient
            import backend.main as m
            m.init_db()
            with TestClient(m.app) as client:
                r = client.post("/v1/score", json={
                    "order_id": "ws3_ord_1",
                    "raw_buyer_id": "+919811112222",
                    "merchant_id": "ws3_merch",
                    "order_value": 1100.0,
                    "is_cod": 1,
                    "pin_code": "400001",
                })
                self.assertEqual(r.status_code, 200)

                reg_resp = client.get("/v1/mlops/registry")
                self.assertEqual(reg_resp.status_code, 200)
                self.assertIn("champion", reg_resp.json())

                mon_resp = client.get("/v1/mlops/monitoring")
                self.assertEqual(mon_resp.status_code, 200)
                mon = mon_resp.json()
                self.assertGreaterEqual(mon["drift"]["window_count"], 1)
                self.assertIn("tier_1", mon["drift"]["flag_rate_by_tier"])
        finally:
            if os.path.exists(tmp_db.name):
                os.remove(tmp_db.name)


if __name__ == "__main__":
    unittest.main()
