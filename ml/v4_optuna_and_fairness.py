"""
Truvak v4 Staged Optuna PR-AUC Tuning & Fairness Ablation (A6).

Implements:
- R-M2 / FR-11: Optuna TPE search maximizing PR-AUC on inner temporal validation fold
  (test set is locked and evaluated once at the end)
- R-P1..R-P3 / A6: PIN-tier fairness audit (flag rate, TPR, FPR, ECE, DP gap vs base-rate gap)
  and geographic-feature removal ablation (A6).
"""

import json
import os
import sys
import warnings
import numpy as np
import pandas as pd
import optuna

from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator
from sklearn.metrics import roc_auc_score, average_precision_score, confusion_matrix
from catboost import CatBoostClassifier

optuna.logging.set_verbosity(optuna.logging.WARNING)
warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.v4_features import build_v4_olist_dataset
from ml.v4_ablation_and_catboost import add_pin_prefix_and_velocity, segment_calibration_report
from ml.train_real_v4 import (
    EMBARGO_DAYS, OUT_DIR, SEED, USE_GPU, CB_TASK_TYPE,
    embargo_temporal_split, expected_calibration_error, precision_at_top_k, bootstrap_ci_and_p,
)


def tune_catboost_temporal(train_df, y_tr, feats, cat_cols, n_trials=12):
    """Coarse Optuna TPE search on an inner 80/20 temporal split inside train_df (R-M2)."""
    split = int(len(train_df) * 0.80)
    in_tr, in_va = train_df.iloc[:split], train_df.iloc[split:]
    yi_tr, yi_va = y_tr[:split], y_tr[split:]
    all_cols = feats + cat_cols

    def objective(trial):
        params = {
            "iterations": 500,
            "depth": trial.suggest_int("depth", 4, 7),
            "learning_rate": trial.suggest_float("learning_rate", 0.02, 0.08, log=True),
            "l2_leaf_reg": trial.suggest_float("l2_leaf_reg", 1.0, 20.0, log=True),
            "random_seed": SEED,
            "verbose": 0,
            "task_type": CB_TASK_TYPE,
            "cat_features": cat_cols,
            "early_stopping_rounds": 40,
        }
        if not USE_GPU:
            params["thread_count"] = 4
        m = CatBoostClassifier(**params)
        m.fit(in_tr[all_cols], yi_tr, eval_set=(in_va[all_cols], yi_va), verbose=False)
        p = m.predict_proba(in_va[all_cols])[:, 1]
        return float(average_precision_score(yi_va, p))

    study = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=SEED))
    study.optimize(objective, n_trials=n_trials)
    return study.best_params, round(float(study.best_value), 4)


def fairness_tier_audit(test_df: pd.DataFrame, y_te: np.ndarray, probs: np.ndarray, top_frac: float = 0.10) -> dict:
    """Audit flag rate, TPR, FPR, and ECE across PIN Tiers 1, 2, 3 at top-10% operating point."""
    th = float(np.quantile(probs, 1.0 - top_frac))
    preds = (probs >= th).astype(int)
    tiers = {}
    for t in [1, 2, 3]:
        mask = test_df["pin_tier"].values == t
        if mask.sum() == 0:
            continue
        yt, yp, pr = y_te[mask], preds[mask], probs[mask]
        tn, fp, fn, tp = confusion_matrix(yt, yp, labels=[0, 1]).ravel()
        tiers[f"tier_{t}"] = {
            "N": int(mask.sum()),
            "base_rate": round(float(yt.mean()), 4),
            "flag_rate": round(float(yp.mean()), 4),
            "TPR": round(float(tp / max(tp + fn, 1)), 4),
            "FPR": round(float(fp / max(fp + tn, 1)), 4),
            "ECE": round(expected_calibration_error(yt, pr, n_bins=8), 4),
        }
    flag_rates = [v["flag_rate"] for v in tiers.values()]
    base_rates = [v["base_rate"] for v in tiers.values()]
    fprs = [v["FPR"] for v in tiers.values()]
    return {
        "threshold": round(th, 4),
        "tiers": tiers,
        "dp_gap": round(float(max(flag_rates) - min(flag_rates)), 4),
        "true_base_rate_gap": round(float(max(base_rates) - min(base_rates)), 4),
        "worst_fpr_gap": round(float(max(fprs) - min(fprs)), 4),
    }


def main():
    n_trials = int(os.environ.get("TRUVAK_OPTUNA_TRIALS", "12"))
    print(f"Building v4 dataset for Optuna tuning (n_trials={n_trials}, GPU={USE_GPU})...")
    df = build_v4_olist_dataset()
    df = add_pin_prefix_and_velocity(df)

    train_df, val_df, test_df = embargo_temporal_split(df, EMBARGO_DAYS)
    num_impute_cols = ["distance_km", "product_weight_g", "product_volume_cm3", "product_photos_qty"]
    medians = {c: float(train_df[c].median()) for c in num_impute_cols}
    for d in (train_df, val_df, test_df):
        for c, med in medians.items():
            d[c] = d[c].fillna(med)
        d["freight_per_kg"] = d["freight_value"] / np.maximum(d["product_weight_g"] / 1000.0, 0.1)
        d["est_days_per_100km"] = d["estimated_delivery_days"] / np.maximum(d["distance_km"] / 100.0, 0.5)

    CAT_ALL = ["product_category_name", "customer_state", "seller_state"]
    CAT_NOGEO = ["product_category_name"]
    for d in (train_df, val_df, test_df):
        for c in CAT_ALL:
            d[c] = d[c].astype(str).fillna("unknown")

    A4_FEATS = [
        "is_cod", "order_value", "order_value_bucket", "freight_ratio", "item_count", "installments",
        "product_weight_g", "product_volume_cm3", "product_photos_qty",
        "product_weight_missing", "product_volume_missing", "product_photos_missing", "distance_missing",
        "is_weekend", "is_festive_season", "order_hour", "estimated_delivery_days", "distance_km",
        "freight_per_kg", "est_days_per_100km", "pin_tier", "same_state_seller",
        "internet_penetration", "mobile_penetration", "cod_risk_score", "electricity_access",
        "seller_late_ema_7d", "seller_late_ema_30d", "seller_late_ema_90d",
        "seller_late_eff_n_7d", "seller_late_eff_n_30d", "seller_late_eff_n_90d",
        "seller_cancel_ema_7d", "seller_cancel_ema_30d", "seller_cancel_ema_90d",
        "seller_cancel_eff_n_7d", "seller_cancel_eff_n_30d", "seller_cancel_eff_n_90d",
        "pin_tier_rto_ema_7d", "pin_tier_rto_ema_30d", "pin_tier_rto_ema_90d",
        "cat_adv_ema_30d", "cat_adv_ema_90d", "cat_adv_eff_n_30d",
        "pin_pfx_rto_ema_7d", "pin_pfx_rto_ema_30d", "pin_pfx_rto_eff_n_30d",
        "buyer_orders_24h", "buyer_orders_7d",
        "buyer_matured_orders", "is_first_order_causal", "buyer_rto_rate_causal", "buyer_lowrev_rate_causal",
    ]
    GEO_COLS = {
        "pin_tier", "same_state_seller", "distance_km", "distance_missing", "est_days_per_100km",
        "internet_penetration", "mobile_penetration", "cod_risk_score", "electricity_access",
        "pin_tier_rto_ema_7d", "pin_tier_rto_ema_30d", "pin_tier_rto_ema_90d",
        "pin_pfx_rto_ema_7d", "pin_pfx_rto_ema_30d", "pin_pfx_rto_eff_n_30d",
    }
    A6_NOGEO_FEATS = [f for f in A4_FEATS if f not in GEO_COLS]

    out = {}
    for target_col, cal_method in [("non_completion", "sigmoid"), ("composite_adverse", "isotonic")]:
        y_tr = train_df[target_col].values
        y_va = val_df[target_col].values
        y_te = test_df[target_col].values

        best_params, inner_pr = tune_catboost_temporal(train_df, y_tr, A4_FEATS, CAT_ALL, n_trials=n_trials)
        cb_kwargs = dict(iterations=500, random_seed=SEED, verbose=0, task_type=CB_TASK_TYPE, cat_features=CAT_ALL, **best_params)
        if not USE_GPU:
            cb_kwargs["thread_count"] = 4
        cb_tuned = CatBoostClassifier(**cb_kwargs).fit(train_df[A4_FEATS + CAT_ALL], y_tr)
        cal_tuned = CalibratedClassifierCV(FrozenEstimator(cb_tuned), method=cal_method).fit(val_df[A4_FEATS + CAT_ALL], y_va)
        p_tuned = cal_tuned.predict_proba(test_df[A4_FEATS + CAT_ALL])[:, 1]

        # A6 No-Geo Fairness Ablation
        cb_nogeo_kw = dict(iterations=400, depth=5, learning_rate=0.04, l2_leaf_reg=5.0, random_seed=SEED, verbose=0, task_type=CB_TASK_TYPE, cat_features=CAT_NOGEO)
        if not USE_GPU:
            cb_nogeo_kw["thread_count"] = 4
        cb_nogeo = CatBoostClassifier(**cb_nogeo_kw).fit(train_df[A6_NOGEO_FEATS + CAT_NOGEO], y_tr)
        cal_nogeo = CalibratedClassifierCV(FrozenEstimator(cb_nogeo), method=cal_method).fit(val_df[A6_NOGEO_FEATS + CAT_NOGEO], y_va)
        p_nogeo = cal_nogeo.predict_proba(test_df[A6_NOGEO_FEATS + CAT_NOGEO])[:, 1]

        ci_tuned = bootstrap_ci_and_p(y_te, p_tuned, p_ref=p_nogeo, n_boot=1000)
        fair_a4 = fairness_tier_audit(test_df, y_te, p_tuned)
        fair_a6 = fairness_tier_audit(test_df, y_te, p_nogeo)

        out[target_col] = {
            "best_params": best_params,
            "inner_val_pr_auc": inner_pr,
            "tuned_A4": {
                "PR_AUC": round(float(average_precision_score(y_te, p_tuned)), 4),
                "PR_AUC_ci": ci_tuned["PR_AUC_ci"],
                "P10": round(precision_at_top_k(y_te, p_tuned, 0.10), 4),
                "AUC": round(float(roc_auc_score(y_te, p_tuned)), 4),
                "ECE": round(expected_calibration_error(y_te, p_tuned), 4),
                "p_val_vs_nogeo": ci_tuned.get("p_val_pr_vs_ref"),
            },
            "A6_no_geo": {
                "PR_AUC": round(float(average_precision_score(y_te, p_nogeo)), 4),
                "P10": round(precision_at_top_k(y_te, p_nogeo, 0.10), 4),
                "AUC": round(float(roc_auc_score(y_te, p_nogeo)), 4),
                "ECE": round(expected_calibration_error(y_te, p_nogeo), 4),
            },
            "fairness_A4": fair_a4,
            "fairness_A6_no_geo": fair_a6,
        }
        print(f"\n[{target_col}] Tuned A4 PR-AUC={out[target_col]['tuned_A4']['PR_AUC']:.4f} | A6 No-Geo PR-AUC={out[target_col]['A6_no_geo']['PR_AUC']:.4f}")
        print(f"  Fairness DP Gap: A4={fair_a4['dp_gap']:.4f} vs A6(NoGeo)={fair_a6['dp_gap']:.4f} (True Base-Rate Gap={fair_a4['true_base_rate_gap']:.4f})")

    out_path = os.path.join(OUT_DIR, "v4_optuna_fairness_results.json")
    with open(out_path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"\nSaved -> {out_path}")


if __name__ == "__main__":
    main()
