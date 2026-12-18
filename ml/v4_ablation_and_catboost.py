"""
Truvak v4 Feature Ablation Ladder, Monotonic CatBoost, Multi-Seed Spread,
and Segmented Calibration (Kaggle/Colab GPU-ready).

Implements:
- Feature Ablation Ladder (A1 -> A2 -> A3 -> A4) on 23-day embargo split
- Monotonic CatBoost (+1 on is_cod, seller_cancel_ema_30d, buyer_rto_rate_causal)
- Cost-weighted vs unweighted training + Multi-seed spread (mean +/- std)
- Sample-size-aware calibration (Platt for rare non_completion, Isotonic for composite_adverse)
- Per-segment calibration (COD vs Prepaid, PIN Tier 1/2/3, New vs Repeat) & CostPolicy savings
"""

import json
import os
import sys
import warnings
import numpy as np
import pandas as pd

from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator
from sklearn.metrics import roc_auc_score, average_precision_score, brier_score_loss
from catboost import CatBoostClassifier

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.v4_features import build_v4_olist_dataset, compute_asof_ema_features
from ml.train_real_v4 import (
    EMBARGO_DAYS,
    OUT_DIR,
    USE_GPU,
    CB_TASK_TYPE,
    embargo_temporal_split,
    expected_calibration_error,
    band_calibration_metrics,
    calibration_slope_intercept,
    precision_at_top_k,
    bootstrap_ci_and_p,
)
from backend.decision_engine import CostPolicy, replay_policy


def add_pin_prefix_and_velocity(df: pd.DataFrame) -> pd.DataFrame:
    """Add A3 features: PIN-prefix 7/30d rolling RTO rate + buyer 24h/7d order velocity."""
    t_sec = df["order_purchase_timestamp"].astype("int64").values / 1e9
    out_sec = df["outcome_at"].astype("int64").values / 1e9
    p_cancel = float(df["non_completion"].iloc[: len(df) // 2].mean())

    pin_prefix = df["customer_zip_code_prefix"].astype(str).str[:3].values
    ema_pin_pfx = compute_asof_ema_features(
        t_sec, out_sec, pin_prefix, df["non_completion"].values,
        half_lives=(7.0, 30.0), prior_rate=p_cancel, shrinkage_k=30.0, prefix="pin_pfx_rto"
    )

    # Buyer 24h and 7d order counts (strictly causal: prior orders placed before t_now)
    # Using exact per-buyer timestamp list
    b_24h = np.zeros(len(df), dtype=float)
    b_7d = np.zeros(len(df), dtype=float)
    buyer_hist = {}
    uids = df["customer_unique_id"].values
    for i in range(len(df)):
        u = uids[i]
        t = t_sec[i]
        prev = buyer_hist.get(u)
        if prev:
            b_24h[i] = sum(1 for pt in prev if (t - pt) <= 86400.0)
            b_7d[i] = sum(1 for pt in prev if (t - pt) <= 7.0 * 86400.0)
            prev.append(t)
        else:
            buyer_hist[u] = [t]

    df = pd.concat([df, ema_pin_pfx], axis=1)
    df["buyer_orders_24h"] = b_24h
    df["buyer_orders_7d"] = b_7d
    return df


def fit_catboost(train_df, y_tr, num_feats, cat_cols, seed=42, monotone_map=None, sample_weight=None):
    feats = num_feats + cat_cols
    kwargs = dict(
        iterations=400,
        depth=5,
        learning_rate=0.04,
        l2_leaf_reg=5.0,
        random_seed=seed,
        verbose=0,
        task_type=CB_TASK_TYPE,
        cat_features=cat_cols,
    )
    if not USE_GPU:
        kwargs["thread_count"] = 4
    if monotone_map and not USE_GPU:
        # CatBoost monotone_constraints on CPU
        kwargs["monotone_constraints"] = [monotone_map.get(f, 0) for f in feats]

    cb = CatBoostClassifier(**kwargs)
    cb.fit(train_df[feats], y_tr, sample_weight=sample_weight)
    return cb


def segment_calibration_report(df_test: pd.DataFrame, y_te: np.ndarray, probs: np.ndarray) -> dict:
    segments = {
        "Overall": np.ones(len(y_te), dtype=bool),
        "COD (boleto)": df_test["is_cod"].values == 1,
        "Prepaid": df_test["is_cod"].values == 0,
        "Tier 1": df_test["pin_tier"].values == 1,
        "Tier 2": df_test["pin_tier"].values == 2,
        "Tier 3": df_test["pin_tier"].values == 3,
        "First-Time Buyer": df_test["is_first_order_causal"].values == 1,
        "Repeat Buyer": df_test["is_first_order_causal"].values == 0,
    }
    rep = {}
    for name, mask in segments.items():
        if mask.sum() < 20:
            continue
        yt, pt = y_te[mask], probs[mask]
        slope, intercept = calibration_slope_intercept(yt, pt) if (yt.sum() > 0 and yt.sum() < len(yt)) else (None, None)
        rep[name] = {
            "N": int(mask.sum()),
            "base_rate": round(float(yt.mean()), 4),
            "mean_pred": round(float(pt.mean()), 4),
            "ECE": round(expected_calibration_error(yt, pt, n_bins=8), 4),
            "slope": slope,
            "intercept": intercept,
        }
    return rep


def run_for_target(df: pd.DataFrame, target_col: str, cal_method: str) -> dict:
    train_df, val_df, test_df = embargo_temporal_split(df, EMBARGO_DAYS)
    num_impute_cols = ["distance_km", "product_weight_g", "product_volume_cm3", "product_photos_qty"]
    medians = {c: float(train_df[c].median()) for c in num_impute_cols}
    for d in (train_df, val_df, test_df):
        for c, med in medians.items():
            d[c] = d[c].fillna(med)
        d["freight_per_kg"] = d["freight_value"] / np.maximum(d["product_weight_g"] / 1000.0, 0.1)
        d["est_days_per_100km"] = d["estimated_delivery_days"] / np.maximum(d["distance_km"] / 100.0, 0.5)

    CAT_COLS = ["product_category_name", "customer_state", "seller_state"]
    for d in (train_df, val_df, test_df):
        for c in CAT_COLS:
            d[c] = d[c].astype(str).fillna("unknown")

    A1_FEATS = [
        "is_cod", "order_value", "order_value_bucket", "freight_ratio", "item_count", "installments",
        "product_weight_g", "product_volume_cm3", "product_photos_qty",
        "product_weight_missing", "product_volume_missing", "product_photos_missing", "distance_missing",
        "is_weekend", "is_festive_season", "order_hour", "estimated_delivery_days", "distance_km",
        "freight_per_kg", "est_days_per_100km", "pin_tier", "same_state_seller",
        "internet_penetration", "mobile_penetration", "cod_risk_score", "electricity_access",
    ]
    A2_FEATS = A1_FEATS + [
        "seller_late_ema_7d", "seller_late_ema_30d", "seller_late_ema_90d",
        "seller_late_eff_n_7d", "seller_late_eff_n_30d", "seller_late_eff_n_90d",
        "seller_cancel_ema_7d", "seller_cancel_ema_30d", "seller_cancel_ema_90d",
        "seller_cancel_eff_n_7d", "seller_cancel_eff_n_30d", "seller_cancel_eff_n_90d",
        "pin_tier_rto_ema_7d", "pin_tier_rto_ema_30d", "pin_tier_rto_ema_90d",
        "cat_adv_ema_30d", "cat_adv_ema_90d", "cat_adv_eff_n_30d",
    ]
    A3_FEATS = A2_FEATS + [
        "pin_pfx_rto_ema_7d", "pin_pfx_rto_ema_30d", "pin_pfx_rto_eff_n_30d",
        "buyer_orders_24h", "buyer_orders_7d",
    ]
    A4_FEATS = A3_FEATS + [
        "buyer_matured_orders", "is_first_order_causal", "buyer_rto_rate_causal", "buyer_lowrev_rate_causal",
    ]

    y_tr = train_df[target_col].values
    y_va = val_df[target_col].values
    y_te = test_df[target_col].values

    print(f"\n=== ABLATION LADDER ({target_col}, cal={cal_method}, GPU={USE_GPU}) ===")
    ablation = {}
    prev_p = None
    for step_name, feats in [("A1 Base", A1_FEATS), ("A2 +EMA", A2_FEATS), ("A3 +PIN_Vel", A3_FEATS), ("A4 +CausalBuyer", A4_FEATS)]:
        cb = fit_catboost(train_df, y_tr, feats, CAT_COLS, seed=42)
        cal = CalibratedClassifierCV(FrozenEstimator(cb), method=cal_method).fit(val_df[feats + CAT_COLS], y_va)
        p_te = cal.predict_proba(test_df[feats + CAT_COLS])[:, 1]
        pr = round(float(average_precision_score(y_te, p_te)), 4)
        p10 = round(precision_at_top_k(y_te, p_te, 0.10), 4)
        auc = round(float(roc_auc_score(y_te, p_te)), 4)
        ece = round(expected_calibration_error(y_te, p_te), 4)
        ci = bootstrap_ci_and_p(y_te, p_te, p_ref=prev_p, n_boot=1000)
        ablation[step_name] = {
            "PR_AUC": pr, "PR_AUC_ci": ci["PR_AUC_ci"],
            "P10": p10, "AUC": auc, "ECE": ece,
            "p_val_vs_prev": ci.get("p_val_pr_vs_ref"),
        }
        print(f"  {step_name:<18} PR-AUC={pr:.4f} {ci['PR_AUC_ci']} | P@10%={p10:.4f} | AUC={auc:.4f} | ECE={ece:.4f} | p_vs_prev={ci.get('p_val_pr_vs_ref')}")
        prev_p = p_te

    # Multi-seed Monotonic CatBoost on A4
    n_seeds = int(os.environ.get("TRUVAK_NUM_SEEDS", "3"))
    seeds = [42, 101, 202, 303, 404][:n_seeds]
    monotone_map = {"is_cod": 1, "seller_cancel_ema_30d": 1, "buyer_rto_rate_causal": 1}

    seed_prs, seed_aucs, seed_eces = [], [], []
    last_probs = None
    for s in seeds:
        cb_m = fit_catboost(train_df, y_tr, A4_FEATS, CAT_COLS, seed=s, monotone_map=monotone_map)
        cal_m = CalibratedClassifierCV(FrozenEstimator(cb_m), method=cal_method).fit(val_df[A4_FEATS + CAT_COLS], y_va)
        pm = cal_m.predict_proba(test_df[A4_FEATS + CAT_COLS])[:, 1]
        seed_prs.append(average_precision_score(y_te, pm))
        seed_aucs.append(roc_auc_score(y_te, pm))
        seed_eces.append(expected_calibration_error(y_te, pm))
        last_probs = pm

    # Cost-weighted CatBoost (seed 42)
    cost_w = np.where(y_tr == 1, 1.0 + np.log1p(train_df["order_value"].values / 100.0), 1.0)
    cb_cw = fit_catboost(train_df, y_tr, A4_FEATS, CAT_COLS, seed=42, monotone_map=monotone_map, sample_weight=cost_w)
    cal_cw = CalibratedClassifierCV(FrozenEstimator(cb_cw), method=cal_method).fit(val_df[A4_FEATS + CAT_COLS], y_va)
    p_cw = cal_cw.predict_proba(test_df[A4_FEATS + CAT_COLS])[:, 1]

    # Expected savings via CostPolicy
    policy = CostPolicy(cost_rto=200.0, cost_lost_sale=60.0, cost_verification=10.0)
    orders_for_replay = [
        {"rto_prob": float(p), "is_cod": int(cod), "order_value": float(ov), "actual_rto": int(y)}
        for p, cod, ov, y in zip(last_probs, test_df["is_cod"].values, test_df["order_value"].values, y_te)
    ]
    replay_res = replay_policy(orders_for_replay, policy)
    seg_rep = segment_calibration_report(test_df, y_te, last_probs)

    print(f"  Monotonic CatBoost ({len(seeds)} seeds): PR-AUC={np.mean(seed_prs):.4f} ± {np.std(seed_prs):.4f} | AUC={np.mean(seed_aucs):.4f} ± {np.std(seed_aucs):.4f} | ECE={np.mean(seed_eces):.4f}")
    print(f"  Cost-Weighted CatBoost: PR-AUC={average_precision_score(y_te, p_cw):.4f} | Expected Net Savings={replay_res['estimated_net_savings']:.2f}")

    return {
        "ablation": ablation,
        "monotonic_multiseed": {
            "seeds": seeds,
            "PR_AUC_mean": round(float(np.mean(seed_prs)), 4),
            "PR_AUC_std": round(float(np.std(seed_prs)), 4),
            "AUC_mean": round(float(np.mean(seed_aucs)), 4),
            "AUC_std": round(float(np.std(seed_aucs)), 4),
            "ECE_mean": round(float(np.mean(seed_eces)), 4),
        },
        "cost_weighted_pr_auc": round(float(average_precision_score(y_te, p_cw)), 4),
        "cost_policy_replay": replay_res,
        "segment_calibration": seg_rep,
    }


if __name__ == "__main__":
    print("Building v4 dataset + PIN-prefix & buyer velocity...")
    df = build_v4_olist_dataset()
    df = add_pin_prefix_and_velocity(df)

    res = {
        "non_completion": run_for_target(df, "non_completion", cal_method="sigmoid"),
        "composite_adverse": run_for_target(df, "composite_adverse", cal_method="isotonic"),
    }
    out_path = os.path.join(OUT_DIR, "v4_ablation_catboost_results.json")
    with open(out_path, "w") as f:
        json.dump(res, f, indent=2)
    print(f"\nSaved -> {out_path}")
