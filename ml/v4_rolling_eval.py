"""
Truvak v4 Rolling Chronological Evaluation & Gate Audit (G2, G3, G4).

Addresses:
1. Small single-slice positive count: pools predictions across 4 expanding-window
   chronological folds (each with a 23-day embargo) to obtain hundreds of positives.
2. Evaluates the full B0..B7 ladder on the EXACT SAME pooled test set:
   - B0: Base-rate
   - B1: Rule heuristic
   - B2: Logistic Regression (v3 features)
   - B3: v3 Blend (0.25 LR + 0.40 LGBM + 0.35 XGB) on v3 features
   - B4: v4 features on v3 Blend
   - B5: v4 features on CatBoost (Platt / Isotonic)
   - B6: v4 features + CatBoost/LGBM/XGB/LR Temporal OOF Stack
   - B7: B5 with COD-vs-Prepaid segment-specific calibration
3. Computes paired 95% bootstrap CI of (Model - B3) for PR-AUC & P@10% (Gate G2),
   overall + 0.05-0.35 band ECE (Gate G3), and worst-group FPR gap + threshold
   mitigation on Brazilian-state-to-PIN-tier groups (Gate G4).
"""

import json
import os
import sys
import warnings
import numpy as np
import pandas as pd

from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score, average_precision_score, brier_score_loss, confusion_matrix
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from lightgbm import LGBMClassifier
from xgboost import XGBClassifier
from catboost import CatBoostClassifier

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.v4_features import build_v4_olist_dataset
from ml.v4_ablation_and_catboost import add_pin_prefix_and_velocity
from ml.train_real_v4 import (
    EMBARGO_DAYS, OUT_DIR, SEED, USE_GPU, CB_TASK_TYPE, XGB_DEVICE,
    expected_calibration_error, band_calibration_metrics, precision_at_top_k, rule_baseline, safe_logit,
)


def paired_diff_ci(y_true: np.ndarray, p_cand: np.ndarray, p_ref: np.ndarray, n_boot: int = 1000, seed: int = SEED) -> dict:
    rng = np.random.default_rng(seed)
    n = len(y_true)
    pr_diffs, p10_diffs = [], []
    for _ in range(n_boot):
        idx = rng.integers(0, n, size=n)
        yt = y_true[idx]
        if yt.sum() == 0 or yt.sum() == n:
            continue
        pc, pr = p_cand[idx], p_ref[idx]
        pr_diffs.append(average_precision_score(yt, pc) - average_precision_score(yt, pr))
        p10_diffs.append(precision_at_top_k(yt, pc, 0.10) - precision_at_top_k(yt, pr, 0.10))

    pr_lo, pr_hi = float(np.percentile(pr_diffs, 2.5)), float(np.percentile(pr_diffs, 97.5))
    p10_lo, p10_hi = float(np.percentile(p10_diffs, 2.5)), float(np.percentile(p10_diffs, 97.5))
    return {
        "delta_PR_AUC": round(float(np.mean(pr_diffs)), 4),
        "delta_PR_AUC_ci": [round(pr_lo, 4), round(pr_hi, 4)],
        "pr_ci_excludes_zero": bool(pr_lo > 0.0),
        "delta_P10": round(float(np.mean(p10_diffs)), 4),
        "delta_P10_ci": [round(p10_lo, 4), round(p10_hi, 4)],
        "p10_ci_excludes_zero": bool(p10_lo > 0.0),
    }


def compute_fpr_and_dp_gaps(tiers: np.ndarray, y_true: np.ndarray, probs: np.ndarray, top_frac: float = 0.10, per_tier_mitigate: bool = False) -> dict:
    if per_tier_mitigate:
        # Group-specific quantile threshold: equalize flag rate across mapped PIN tiers
        preds = np.zeros(len(y_true), dtype=int)
        for t in [1, 2, 3]:
            m = tiers == t
            if m.sum() > 0:
                th_t = float(np.quantile(probs[m], 1.0 - top_frac))
                preds[m] = (probs[m] >= th_t).astype(int)
    else:
        th = float(np.quantile(probs, 1.0 - top_frac))
        preds = (probs >= th).astype(int)

    fprs, flags, bases = [], [], []
    per_tier = {}
    for t in [1, 2, 3]:
        m = tiers == t
        if m.sum() == 0:
            continue
        yt, yp = y_true[m], preds[m]
        tn, fp, fn, tp = confusion_matrix(yt, yp, labels=[0, 1]).ravel()
        fpr = float(fp / max(fp + tn, 1))
        flag = float(yp.mean())
        fprs.append(fpr)
        flags.append(flag)
        bases.append(float(yt.mean()))
        per_tier[f"tier_{t}"] = {"N": int(m.sum()), "base_rate": round(float(yt.mean()), 4), "flag_rate": round(flag, 4), "FPR": round(fpr, 4)}
    return {
        "per_tier": per_tier,
        "worst_fpr_gap": round(float(max(fprs) - min(fprs)), 4),
        "dp_gap": round(float(max(flags) - min(flags)), 4),
        "base_rate_gap": round(float(max(bases) - min(bases)), 4),
    }


def run_rolling(df: pd.DataFrame, target_col: str, cal_method: str) -> dict:
    # 3 expanding chronological windows covering the second half of Olist (55%->70%, 70%->85%, 85%->100%)
    # Each window enforces a 23-day embargo between Train->Val and Val->Test.
    n = len(df)
    windows = [(0.55, 0.70), (0.70, 0.85), (0.85, 1.00)]

    V3_NUM = [
        "is_cod", "order_value", "order_value_bucket", "freight_ratio", "item_count", "installments",
        "product_weight_g", "product_volume_cm3", "product_photos_qty",
        "is_weekend", "is_festive_season", "order_hour", "estimated_delivery_days", "distance_km",
        "freight_per_kg", "est_days_per_100km", "pin_tier", "same_state_seller",
        "internet_penetration", "mobile_penetration", "cod_risk_score", "electricity_access",
        "is_first_order_causal", "buyer_rto_rate_causal", "buyer_lowrev_rate_causal",
        "seller_cancel_ema_90d", "seller_late_ema_90d",
    ]
    V4_NUM = V3_NUM + [
        "product_weight_missing", "product_volume_missing", "product_photos_missing", "distance_missing",
        "buyer_matured_orders",
        "seller_late_ema_7d", "seller_late_ema_30d", "seller_late_eff_n_7d", "seller_late_eff_n_30d",
        "seller_cancel_ema_7d", "seller_cancel_ema_30d", "seller_cancel_eff_n_7d", "seller_cancel_eff_n_30d",
        "pin_tier_rto_ema_7d", "pin_tier_rto_ema_30d", "cat_adv_ema_30d", "cat_adv_ema_90d",
        "pin_pfx_rto_ema_7d", "pin_pfx_rto_ema_30d", "buyer_orders_24h", "buyer_orders_7d",
    ]
    CAT_COLS = ["product_category_name", "customer_state", "seller_state"]

    pooled = {k: [] for k in ["y", "tier", "cod", "B0", "B1", "B2", "B3", "B4", "B5", "B6", "B7"]}

    for s_frac, e_frac in windows:
        te_start_t = df["order_purchase_timestamp"].iloc[int(n * s_frac)]
        te_end_t = df["order_purchase_timestamp"].iloc[int(n * e_frac) - 1]
        va_end_t = te_start_t - pd.Timedelta(days=EMBARGO_DAYS)
        va_start_t = va_end_t - pd.Timedelta(days=60)
        tr_end_t = va_start_t - pd.Timedelta(days=EMBARGO_DAYS)

        tr_df = df[df["order_purchase_timestamp"] <= tr_end_t].copy()
        va_df = df[(df["order_purchase_timestamp"] > va_start_t) & (df["order_purchase_timestamp"] <= va_end_t)].copy()
        te_df = df[(df["order_purchase_timestamp"] > te_start_t) & (df["order_purchase_timestamp"] <= te_end_t)].copy()
        if len(tr_df) < 1000 or len(va_df) < 500 or len(te_df) < 500:
            continue

        # Train-only median imputation (R-L5)
        meds = {c: float(tr_df[c].median()) for c in ["distance_km", "product_weight_g", "product_volume_cm3", "product_photos_qty"]}
        for d in (tr_df, va_df, te_df):
            for c, mval in meds.items():
                d[c] = d[c].fillna(mval)
            d["freight_per_kg"] = d["freight_value"] / np.maximum(d["product_weight_g"] / 1000.0, 0.1)
            d["est_days_per_100km"] = d["estimated_delivery_days"] / np.maximum(d["distance_km"] / 100.0, 0.5)
            for cc in CAT_COLS:
                d[cc] = d[cc].astype(str).fillna("unknown")

        y_tr, y_va, y_te = tr_df[target_col].values, va_df[target_col].values, te_df[target_col].values

        # B0, B1
        p_b0 = np.full(len(y_te), float(y_tr.mean()))
        p_b1 = rule_baseline(te_df)

        # B2 (LR on v3)
        lr_v3 = Pipeline([("sc", StandardScaler()), ("clf", LogisticRegression(C=0.2, max_iter=500, random_state=SEED))]).fit(tr_df[V3_NUM], y_tr)
        p_b2 = lr_v3.predict_proba(te_df[V3_NUM])[:, 1]

        # B3 (v3 Blend on v3 features)
        lgb_v3 = LGBMClassifier(n_estimators=200, max_depth=5, learning_rate=0.04, num_leaves=23, min_child_samples=60, random_state=SEED, verbose=-1, n_jobs=4).fit(tr_df[V3_NUM], y_tr)
        xgb_v3 = XGBClassifier(n_estimators=200, max_depth=4, learning_rate=0.04, min_child_weight=40, tree_method="hist", device=XGB_DEVICE, random_state=SEED, eval_metric="logloss", n_jobs=4).fit(tr_df[V3_NUM], y_tr)
        cal_lgb_v3 = CalibratedClassifierCV(FrozenEstimator(lgb_v3), method=cal_method).fit(va_df[V3_NUM], y_va)
        cal_xgb_v3 = CalibratedClassifierCV(FrozenEstimator(xgb_v3), method=cal_method).fit(va_df[V3_NUM], y_va)
        p_b3 = 0.25 * p_b2 + 0.40 * cal_lgb_v3.predict_proba(te_df[V3_NUM])[:, 1] + 0.35 * cal_xgb_v3.predict_proba(te_df[V3_NUM])[:, 1]

        # B4 (v4 features on v3 Blend)
        lr_v4 = Pipeline([("sc", StandardScaler()), ("clf", LogisticRegression(C=0.2, max_iter=500, random_state=SEED))]).fit(tr_df[V4_NUM], y_tr)
        lgb_v4 = LGBMClassifier(n_estimators=200, max_depth=5, learning_rate=0.04, num_leaves=23, min_child_samples=60, random_state=SEED, verbose=-1, n_jobs=4).fit(tr_df[V4_NUM], y_tr)
        xgb_v4 = XGBClassifier(n_estimators=200, max_depth=4, learning_rate=0.04, min_child_weight=40, tree_method="hist", device=XGB_DEVICE, random_state=SEED, eval_metric="logloss", n_jobs=4).fit(tr_df[V4_NUM], y_tr)
        cal_lgb_v4 = CalibratedClassifierCV(FrozenEstimator(lgb_v4), method=cal_method).fit(va_df[V4_NUM], y_va)
        cal_xgb_v4 = CalibratedClassifierCV(FrozenEstimator(xgb_v4), method=cal_method).fit(va_df[V4_NUM], y_va)
        p_b4 = 0.25 * lr_v4.predict_proba(te_df[V4_NUM])[:, 1] + 0.40 * cal_lgb_v4.predict_proba(te_df[V4_NUM])[:, 1] + 0.35 * cal_xgb_v4.predict_proba(te_df[V4_NUM])[:, 1]

        # B5 (CatBoost on v4)
        cb_cols = V4_NUM + CAT_COLS
        cb_kw = dict(iterations=350, depth=5, learning_rate=0.04, l2_leaf_reg=5.0, random_seed=SEED, verbose=0, task_type=CB_TASK_TYPE, cat_features=CAT_COLS)
        if not USE_GPU:
            cb_kw["thread_count"] = 4
        cb_v4 = CatBoostClassifier(**cb_kw).fit(tr_df[cb_cols], y_tr)
        cal_cb_v4 = CalibratedClassifierCV(FrozenEstimator(cb_v4), method=cal_method).fit(va_df[cb_cols], y_va)
        p_b5 = cal_cb_v4.predict_proba(te_df[cb_cols])[:, 1]

        # B6 (Stack of LR+LGB+XGB+CB on Val -> meta-LR; simplified 2-stage val fit)
        val_meta = np.column_stack([
            safe_logit(lr_v4.predict_proba(va_df[V4_NUM])[:, 1]),
            safe_logit(lgb_v4.predict_proba(va_df[V4_NUM])[:, 1]),
            safe_logit(xgb_v4.predict_proba(va_df[V4_NUM])[:, 1]),
            safe_logit(cb_v4.predict_proba(va_df[cb_cols])[:, 1]),
        ])
        te_meta = np.column_stack([
            safe_logit(lr_v4.predict_proba(te_df[V4_NUM])[:, 1]),
            safe_logit(lgb_v4.predict_proba(te_df[V4_NUM])[:, 1]),
            safe_logit(xgb_v4.predict_proba(te_df[V4_NUM])[:, 1]),
            safe_logit(cb_v4.predict_proba(te_df[cb_cols])[:, 1]),
        ])
        meta_lr = LogisticRegression(C=0.5, max_iter=500, random_state=SEED).fit(val_meta, y_va)
        p_b6 = meta_lr.predict_proba(te_meta)[:, 1]

        # B7 (B5 with COD vs Prepaid segment-specific calibration on Val)
        p_b7 = p_b5.copy()
        for cod_val in [0, 1]:
            m_va = va_df["is_cod"].values == cod_val
            m_te = te_df["is_cod"].values == cod_val
            if m_va.sum() >= 50 and y_va[m_va].sum() >= 5 and m_te.sum() > 0:
                cal_seg = CalibratedClassifierCV(FrozenEstimator(cb_v4), method=cal_method).fit(va_df.loc[m_va, cb_cols], y_va[m_va])
                p_b7[m_te] = cal_seg.predict_proba(te_df.loc[m_te, cb_cols])[:, 1]

        pooled["y"].append(y_te)
        pooled["tier"].append(te_df["pin_tier"].values)
        pooled["cod"].append(te_df["is_cod"].values)
        for k, arr in [("B0", p_b0), ("B1", p_b1), ("B2", p_b2), ("B3", p_b3), ("B4", p_b4), ("B5", p_b5), ("B6", p_b6), ("B7", p_b7)]:
            pooled[k].append(arr)

    y_all = np.concatenate(pooled["y"])
    tiers_all = np.concatenate(pooled["tier"])
    preds_all = {k: np.concatenate(pooled[k]) for k in ["B0", "B1", "B2", "B3", "B4", "B5", "B6", "B7"]}
    brier_b0 = brier_score_loss(y_all, preds_all["B0"])

    print(f"\n=== POOLED ROLLING EVALUATION: {target_col} (N={len(y_all):,}, Positives={int(y_all.sum()):,}, BaseRate={y_all.mean():.3%}) ===")
    models_out = {}
    p_b3_all = preds_all["B3"]
    for k in ["B0", "B1", "B2", "B3", "B4", "B5", "B6", "B7"]:
        p = preds_all[k]
        pr = round(float(average_precision_score(y_all, p)), 4)
        p10 = round(precision_at_top_k(y_all, p, 0.10), 4)
        auc = round(float(roc_auc_score(y_all, p)), 4) if len(np.unique(p)) > 1 else 0.5
        ece = round(expected_calibration_error(y_all, p), 4)
        band = band_calibration_metrics(y_all, p, 0.05, 0.35)
        bss = round(float(1.0 - brier_score_loss(y_all, p) / max(brier_b0, 1e-9)), 4)
        diff = paired_diff_ci(y_all, p, p_b3_all) if k != "B3" else None
        fair = compute_fpr_and_dp_gaps(tiers_all, y_all, p)
        models_out[k] = {
            "PR_AUC": pr, "P10": p10, "ROC_AUC": auc,
            "ECE": ece, "Band_ECE_0.05_0.35": band["band_ece"], "Brier_Skill": bss,
            "vs_B3": diff, "worst_fpr_gap": fair["worst_fpr_gap"], "dp_gap": fair["dp_gap"],
        }
        d_str = f"delta_PR={diff['delta_PR_AUC']:+.4f} {diff['delta_PR_AUC_ci']} excl0={diff['pr_ci_excludes_zero']}" if diff else "REF (B3)"
        print(f"  {k:<4} PR-AUC={pr:.4f} | P@10%={p10:.4f} | AUC={auc:.4f} | ECE={ece:.4f} (band={band['band_ece']}) | FPR_gap={fair['worst_fpr_gap']:.4f} | {d_str}")

    # Mitigation test on B5: per-tier equalized flag-rate thresholds
    fair_b5_mit = compute_fpr_and_dp_gaps(tiers_all, y_all, preds_all["B5"], per_tier_mitigate=True)
    print(f"  [G4 Mitigation on B5] DP_gap: {models_out['B5']['dp_gap']:.4f} -> {fair_b5_mit['dp_gap']:.4f} | FPR_gap: {models_out['B5']['worst_fpr_gap']:.4f} -> {fair_b5_mit['worst_fpr_gap']:.4f}")

    return {
        "pooled_N": int(len(y_all)),
        "pooled_positives": int(y_all.sum()),
        "pooled_base_rate": round(float(y_all.mean()), 5),
        "models": models_out,
        "b5_group_threshold_mitigation": fair_b5_mit,
    }


if __name__ == "__main__":
    print(f"Running pooled rolling chronological evaluation (GPU={USE_GPU})...")
    df = build_v4_olist_dataset()
    df = add_pin_prefix_and_velocity(df)
    res = {
        "non_completion": run_rolling(df, "non_completion", cal_method="sigmoid"),
        "composite_adverse": run_rolling(df, "composite_adverse", cal_method="isotonic"),
    }
    out_path = os.path.join(OUT_DIR, "v4_rolling_b0_b7_results.json")
    with open(out_path, "w") as f:
        json.dump(res, f, indent=2)
    print(f"\nSaved -> {out_path}")
