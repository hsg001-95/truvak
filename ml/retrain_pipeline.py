"""
Workstream 3: Scheduled Champion/Challenger Retraining Pipeline.

Trains a challenger model on the latest real-label Olist temporal split,
evaluates PR-AUC and ECE regression gates against the active champion in
ml/model_registry.json, and registers/promotes (or holds in shadow) accordingly.
"""

import json
import os
import pickle
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.mlops import ModelRegistry
from ml.train_real_v2 import build_real_olist_dataset, evaluate_target


def run_retrain(
    challenger_version: str = None,
    ece_max: float = 0.08,
    min_pr_auc_delta: float = -0.005,
    auto_promote: bool = False,
) -> dict:
    registry = ModelRegistry()
    state = registry.get_state()
    champ_ver = state.get("champion")
    champ_metrics = state["models"].get(champ_ver, {}).get("metrics", {})
    champ_pr_auc = float(champ_metrics.get("PR_AUC", 0.0))

    df_real = build_real_olist_dataset()
    metrics = evaluate_target(df_real, "adverse_label", save_model=False)
    cand = metrics["LightGBM + Isotonic"]

    ver = challenger_version or f"rto_model_challenger_{int(time.time())}"
    passes_pr = cand["PR_AUC"] >= (champ_pr_auc + min_pr_auc_delta)
    passes_ece = cand["ECE"] <= ece_max
    gate_passed = passes_pr and passes_ece

    entry = registry.register_model(
        version=ver,
        artifact_path="ml/rto_model_v2.pkl",
        data_snapshot="data/olist (retrain temporal 60/20/20)",
        metrics={
            "ROC_AUC": cand["ROC_AUC"],
            "PR_AUC": cand["PR_AUC"],
            "ECE": cand["ECE"],
        },
        status="shadow" if not (gate_passed and auto_promote) else "champion",
    )
    if gate_passed and auto_promote:
        registry.promote(ver)

    report = {
        "champion_version": champ_ver,
        "champion_pr_auc": champ_pr_auc,
        "challenger_version": ver,
        "challenger_metrics": cand,
        "passes_pr_auc_gate": passes_pr,
        "passes_ece_gate": passes_ece,
        "gate_passed": gate_passed,
        "promoted": bool(gate_passed and auto_promote),
        "registry_entry": entry,
    }
    return report


if __name__ == "__main__":
    res = run_retrain(auto_promote=False)
    print(json.dumps(res, indent=2))
