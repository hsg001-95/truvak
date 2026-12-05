import os
import sys
import tempfile
import unittest
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.feature_store import (
    FEATURE_COLUMNS_V2,
    build_serving_feature_row,
    compute_order_value_bucket,
    compute_freight_ratio,
    bayesian_smoothed_rate,
    extract_top_shap_reasons,
)


class TestWorkstream1FeatureStore(unittest.TestCase):
    def test_feature_row_columns_and_order(self):
        df = build_serving_feature_row(
            is_cod=1,
            order_value=350.0,
            item_count=2,
            installments=1,
            is_weekend=0,
            is_festive_season=1,
            pin_tier=2,
        )
        self.assertEqual(list(df.columns), FEATURE_COLUMNS_V2)
        self.assertEqual(len(df), 1)
        self.assertEqual(int(df.iloc[0]["order_value_bucket"]), 4)

    def test_bucket_and_freight_helpers(self):
        self.assertEqual(compute_order_value_bucket(25), 1)
        self.assertEqual(compute_order_value_bucket(75), 2)
        self.assertEqual(compute_order_value_bucket(150), 3)
        self.assertEqual(compute_order_value_bucket(300), 4)
        self.assertEqual(compute_order_value_bucket(1000), 5)
        self.assertAlmostEqual(compute_freight_ratio(50.0, 0.0), 2.0)
        self.assertAlmostEqual(compute_freight_ratio(20.0, 100.0), 0.2)

    def test_bayesian_smoothed_rate_zero_prior(self):
        self.assertAlmostEqual(bayesian_smoothed_rate(0, 0, 0.05, alpha=10.0), 0.05)

    def test_shap_reason_extraction(self):
        df = build_serving_feature_row(
            is_cod=1, order_value=500.0, item_count=1, installments=1,
            is_weekend=0, is_festive_season=1, pin_tier=3,
        )
        sv = np.zeros(len(FEATURE_COLUMNS_V2))
        sv[0] = 0.45   # is_cod
        sv[10] = 0.25  # pin_tier
        sv[9] = 0.15   # is_festive_season
        sv[1] = -0.05  # order_value
        reasons = extract_top_shap_reasons(sv, df, top_k=3)
        self.assertEqual(len(reasons), 3)
        self.assertEqual(reasons[0]["feature"], "is_cod")
        self.assertEqual(reasons[1]["feature"], "pin_tier")
        self.assertEqual(reasons[2]["feature"], "is_festive_season")

    def test_serving_v2_and_shap_end_to_end(self):
        tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp_db.close()
        os.environ["DATABASE_URL"] = f"sqlite:////{tmp_db.name}"
        try:
            from fastapi.testclient import TestClient
            from backend.main import app, init_db
            init_db()
            with TestClient(app) as client:
                resp = client.post("/v1/score", json={
                    "order_id": "test_ws1_001",
                    "raw_buyer_id": "+919876543210",
                    "merchant_id": "test_merchant",
                    "order_value": 1200.0,
                    "is_cod": 1,
                    "pin_code": "400001",
                    "item_count": 2,
                    "installments": 1,
                    "order_month": 11,
                })
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertIn(data["model_version"], {"rto_model_v2", "rto_model_v3"})
                self.assertEqual(len(data["reason_codes"]), 3)
                self.assertGreaterEqual(data["model_rto_prob"], 0.0)
                self.assertLessEqual(data["model_rto_prob"], 1.0)
        finally:
            if os.path.exists(tmp_db.name):
                os.remove(tmp_db.name)


if __name__ == "__main__":
    unittest.main()
