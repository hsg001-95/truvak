import os
import sys
import tempfile
import unittest
import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.v4_features import compute_asof_ema_features
from ml.train_real_v4 import embargo_temporal_split
from ml.feature_store import build_serving_feature_row_v3, compute_order_value_bucket, compute_freight_ratio


class TestV4LeakageAndEMA(unittest.TestCase):
    def test_rl7_asof_future_outcome_mutation_does_not_leak(self):
        # 5 orders for seller S1:
        # ord 0: placed day 0, matures day 10, y=1
        # ord 1: placed day 5, matures day 15, y=1  (at day 5, ord 0 has NOT matured yet!)
        # ord 2: placed day 12, matures day 20, y=0 (at day 12, ord 0 HAS matured, ord 1 has NOT!)
        t_sec = np.array([0, 5, 12, 25, 30], dtype=float) * 86400.0
        out_sec = np.array([10, 15, 20, 35, 40], dtype=float) * 86400.0
        ent = np.array(["S1", "S1", "S1", "S1", "S1"])
        y_orig = np.array([1.0, 1.0, 0.0, 1.0, 0.0])

        res_orig = compute_asof_ema_features(
            t_sec, out_sec, ent, y_orig, half_lives=(7.0, 30.0), prior_rate=0.10, shrinkage_k=10.0, prefix="s"
        )

        # At day 5 (idx 1), ord 0 hasn't matured yet -> eff_n MUST be 0.0 and rate MUST equal prior 0.10
        self.assertAlmostEqual(res_orig.loc[1, "s_eff_n_7d"], 0.0)
        self.assertAlmostEqual(res_orig.loc[1, "s_ema_7d"], 0.10)

        # At day 12 (idx 2), only ord 0 (matured day 10) is visible -> eff_n = 0.5^(2/7)
        self.assertAlmostEqual(res_orig.loc[2, "s_eff_n_7d"], 0.5 ** (2.0 / 7.0), places=6)

        # Mutate future outcomes (idx 2, 3, 4) -> idx 0, 1, 2 MUST remain bit-for-bit identical
        y_mut = np.array([1.0, 1.0, 1.0, 0.0, 1.0])
        res_mut = compute_asof_ema_features(
            t_sec, out_sec, ent, y_mut, half_lives=(7.0, 30.0), prior_rate=0.10, shrinkage_k=10.0, prefix="s"
        )
        np.testing.assert_allclose(res_orig.iloc[:3].values, res_mut.iloc[:3].values, atol=1e-12)

    def test_rl3_embargo_split_enforces_gap(self):
        dates = pd.date_range("2025-01-01", periods=200, freq="D")
        df = pd.DataFrame({"order_purchase_timestamp": dates, "val": np.arange(200)})
        tr, va, te = embargo_temporal_split(df, embargo_days=23)
        self.assertGreater((va["order_purchase_timestamp"].min() - tr["order_purchase_timestamp"].max()).days, 23)
        self.assertGreater((te["order_purchase_timestamp"].min() - va["order_purchase_timestamp"].max()).days, 23)

    def test_selection_bias_holdout_forces_approve(self):
        tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp_db.close()
        os.environ["DATABASE_URL"] = f"sqlite:////{tmp_db.name}"
        os.environ["TRUVAK_HOLDOUT_RATE"] = "1.0"
        try:
            from fastapi.testclient import TestClient
            import backend.main as m
            m.init_db()
            with TestClient(m.app) as client:
                r = client.post("/v1/score", json={
                    "order_id": "holdout_test_001",
                    "raw_buyer_id": "+919844445555",
                    "merchant_id": "holdout_merch",
                    "order_value": 4500.0,
                    "is_cod": 1,
                    "pin_code": "828001",
                })
                self.assertEqual(r.status_code, 200)
                data = r.json()
                self.assertTrue(data["holdout_exempt"])
                self.assertEqual(data["recommended_action"], "approve")
        finally:
            os.environ["TRUVAK_HOLDOUT_RATE"] = "0.03"
            if os.path.exists(tmp_db.name):
                os.remove(tmp_db.name)

    def test_rf1_offline_online_feature_parity(self):
        # Verify offline helper formulas match online build_serving_feature_row_v3 exactly
        ov, fv, wt, dist, est = 350.0, 35.0, 1400.0, 400.0, 12.0
        fr = compute_freight_ratio(fv, ov)
        df = build_serving_feature_row_v3(
            is_cod=1, order_value=ov, item_count=2, installments=1,
            is_weekend=0, is_festive_season=1, pin_tier=2,
            freight_ratio=fr, product_weight_g=wt,
            distance_km=dist, estimated_delivery_days=est,
        )
        self.assertEqual(int(df.iloc[0]["order_value_bucket"]), compute_order_value_bucket(ov))
        self.assertAlmostEqual(float(df.iloc[0]["freight_ratio"]), fr, places=6)
        self.assertAlmostEqual(float(df.iloc[0]["freight_per_kg"]), fv / (wt / 1000.0), places=5)
        self.assertAlmostEqual(float(df.iloc[0]["est_days_per_100km"]), est / (dist / 100.0), places=5)


if __name__ == "__main__":
    unittest.main()
