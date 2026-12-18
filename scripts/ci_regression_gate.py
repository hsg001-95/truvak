"""
Workstream 7: CI Regression Gate Script.

Enforces:
1. All Workstream 1-8 unit, leakage, cache, MLOps, decision, and compliance tests pass
2. ML model quality gate: PR-AUC beats Rule Baseline and ECE <= 0.08
3. Latency smoke gate: TestClient /v1/score p99 < 150 ms
"""

import json
import os
import sys
import tempfile
import time
import unittest
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def check_unit_tests() -> None:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite([
        loader.discover(os.path.join(ROOT, "tests"), pattern="test_workstream*.py"),
        loader.discover(os.path.join(ROOT, "tests"), pattern="test_v4_*.py"),
    ])
    runner = unittest.TextTestRunner(verbosity=2)
    res = runner.run(suite)
    if not res.wasSuccessful():
        sys.exit(1)


def check_ml_gates() -> None:
    res_v2_path = os.path.join(ROOT, "ml", "revision_outputs", "real_v2_results.json")
    res_v3_path = os.path.join(ROOT, "ml", "revision_outputs", "real_v3_results.json")
    if not os.path.exists(res_v2_path):
        print(f"MISSING ML metrics file: {res_v2_path}")
        sys.exit(1)
    with open(res_v2_path) as f:
        data = json.load(f)
    adv = data["adverse_outcome"]
    rule_pr = adv["Rule Baseline"]["PR_AUC"]
    if os.path.exists(res_v3_path):
        with open(res_v3_path) as f:
            v3 = json.load(f)
        cand_pr, cand_ece, label = v3["PR_AUC"], v3["ECE"], "v3 Blend"
    else:
        cand_pr = adv["LightGBM + Isotonic"]["PR_AUC"]
        cand_ece = adv["LightGBM + Isotonic"]["ECE"]
        label = "LightGBM+Isotonic"
    assert cand_pr > rule_pr, f"PR-AUC gate failed: {cand_pr} <= {rule_pr}"
    assert cand_ece <= 0.08, f"ECE gate failed: {cand_ece} > 0.08"
    print(f"[ML GATE PASS] {label} PR-AUC={cand_pr:.4f} > Rule={rule_pr:.4f}, ECE={cand_ece:.4f} <= 0.08")


def check_latency_gate() -> None:
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()
    os.environ["DATABASE_URL"] = f"sqlite:////{tmp_db.name}"
    try:
        from fastapi.testclient import TestClient
        import backend.main as m
        m.init_db()
        lats = []
        with TestClient(m.app) as client:
            for i in range(40):
                t0 = time.perf_counter()
                r = client.post("/v1/score", json={
                    "order_id": f"ci_lat_{i}",
                    "raw_buyer_id": f"+91980000{i:04d}",
                    "merchant_id": "ci_merch",
                    "order_value": 1000.0,
                    "is_cod": 1,
                    "pin_code": "400001",
                })
                assert r.status_code == 200
                lats.append((time.perf_counter() - t0) * 1000.0)
        p99 = float(np.percentile(lats, 99))
        assert p99 < 150.0, f"Latency gate failed: p99={p99:.2f}ms >= 150ms"
        print(f"[LATENCY GATE PASS] /v1/score p99={p99:.2f}ms < 150.0ms")
    finally:
        if os.path.exists(tmp_db.name):
            os.remove(tmp_db.name)


if __name__ == "__main__":
    check_unit_tests()
    check_ml_gates()
    check_latency_gate()
    print("\nALL CI REGRESSION GATES PASSED.")
