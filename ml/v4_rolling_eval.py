"""
Truvak v4 Rolling Chronological Evaluation & Gate Audit (G2, G3, G4).

Includes:
- Complete B0..B7 metrics: PR-AUC, Lift, P@10%, Capture@10%, ROC-AUC, Overall ECE,
  Band ECE (0.05-0.35) + Band N, Calibration Slope & Intercept, Brier Skill.
- Paired 95% bootstrap CIs vs B3 + Holm-Bonferroni correction across candidates,
  plus explicit B6-vs-B4 paired test (R-M6).
- Per-window breakdown showing temporal base-rate drift.
- Leakage-free G4 fairness mitigation: per-tier thresholds fitted strictly on
  validation (va_df) and applied to test (te_df), reporting cost in Capture/Precision
  and per-tier TPR/FPR.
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
    expected_calibration_error, band_calibration_metrics, calibration_slope_intercept,
    precision_at_top_k, rule_baseline, safe_logit,
)


def capture_at_top_k(y_true: np.ndarray, y_prob: np.ndarray, frac: float = 0.10) -> float:
    """Fraction of all positives captured in top `frac` highest-risk predictions."""
    total_pos = int(y_true.sum())
    if total_pos == 0:
        return 0.0
    k = max(1, int(len(y_true) * frac))
    idx = np.argsort(y_prob)[::-1][:k]
    return float(y_true[idx].sum() / total_pos)


def paired_diff_ci(y_true: np.ndarray, p_cand: np.ndarray, p_ref: np.ndarray, n_boot: int = 1000, seed: int = SEED) -> dict:
    rng = np.random.default_rng(seed)
    n = len(y_true)
    pr_diffs = []
    for _ in range(n_boot):
        idx = rng.integers(0, n, size=n)
        yt = y_true[idx]
        if yt.sum() == 0 or yt.sum() == n:
            continue
        pr_diffs.append(average_precision_score(yt, p_cand[idx]) - average_precision_score(yt, p_ref[idx]))

    pr_arr = np.array(pr_diffs)
    pr_lo, pr_hi = float(np.percentile(pr_arr, 2.5)), float(np.percentile(pr_arr, 97.5))
    p_val_one_sided = float(np.mean(pr_arr <= 0.0))
    return {
        "delta_PR_AUC": round(float(np.mean(pr_arr)), 4),
        "delta_PR_AUC_ci": [round(pr_lo, 4), round(pr_hi, 4)],
        "p_val_one_sided": round(p_val_one_sided, 4),
        "pr_ci_excludes_zero": bool(pr_lo > 0.0),
    }


def evaluate_predictions(tiers: np.ndarray, y_true: np.ndarray, preds: np.ndarray) -> dict:
    fprs, flags, tprs, bases = [], [], [], []
    per_tier = {}
    for t in [1, 2, 3]:
        m = tiers == t
        if m.sum() == 0:
            continue
        yt, yp = y_true[m], preds[m]
        tn, fp, fn, tp = confusion_matrix(yt, yp, labels=[0, 1]).ravel()
        fpr = float(fp / max(fp + tn, 1))
        tpr = float(tp / max(tp + fn, 1))
        flag = float(yp.mean())
        fprs.append(fpr)
        tprs.append(tpr)
        flags.append(flag)
        bases.append(float(yt.mean()))
        per_tier[f"tier_{t}"] = {
            "N": int(m.sum()),
            "base_rate": round(float(yt.mean()), 4),
            "flag_rate": round(flag, 4),
            "TPR": round(tpr, 4),
            "FPR": round(fpr, 4),
        }

    total_flagged = int(preds.sum())
    total_pos = int(y_true.sum())
    tp_all = int(((preds == 1) & (y_true == 1)).sum())
    return {
        "overall_flag_rate": round(float(preds.mean()), 4),
        "precision_at_op": round(float(tp_all / max(total_flagged, 1)), 4),
        "capture_rate": round(float(tp_all / max(total_pos, 1)), 4),
        "per_tier": per_tier,
        "worst_fpr_gap": round(float(max(fprs) - min(fprs)), 4),
        "dp_gap": round(float(max(flags) - min(flags)), 4),
        "base_rate_gap": round(float(max(bases) - min(bases)), 4),
    }


def run_rolling(df: pd.DataFrame, target_col: str, cal_method: str) -> dict:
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

    pooled = {k: [] for k in ["y", "tier", "B0", "B1", "B2", "B3", "B4", "B5", "B6", "B7", "B5_mit_pred"]}
    pooled_val_preds = {k: [] for k in ["B0", "B1", "B2", "B3", "B4", "B5", "B6", "B7"]}
    per_window = []

    for w_i, (s_frac, e_frac) in enumerate(windows, start=1):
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
        p_b0_va = np.full(len(y_va), float(y_tr.mean()))
        p_b1_va = rule_baseline(va_df)

        lr_v3 = Pipeline([("sc", StandardScaler()), ("clf", LogisticRegression(C=0.2, max_iter=500, random_state=SEED))]).fit(tr_df[V3_NUM], y_tr)
        p_b2 = lr_v3.predict_proba(te_df[V3_NUM])[:, 1]
        p_b2_va = lr_v3.predict_proba(va_df[V3_NUM])[:, 1]

        lgb_v3 = LGBMClassifier(n_estimators=200, max_depth=5, learning_rate=0.04, num_leaves=23, min_child_samples=60, random_state=SEED, verbose=-1, n_jobs=4).fit(tr_df[V3_NUM], y_tr)
        xgb_v3 = XGBClassifier(n_estimators=200, max_depth=4, learning_rate=0.04, min_child_weight=40, tree_method="hist", device=XGB_DEVICE, random_state=SEED, eval_metric="logloss", n_jobs=4).fit(tr_df[V3_NUM], y_tr)
        cal_lgb_v3 = CalibratedClassifierCV(FrozenEstimator(lgb_v3), method=cal_method).fit(va_df[V3_NUM], y_va)
        cal_xgb_v3 = CalibratedClassifierCV(FrozenEstimator(xgb_v3), method=cal_method).fit(va_df[V3_NUM], y_va)
        p_b3 = 0.25 * p_b2 + 0.40 * cal_lgb_v3.predict_proba(te_df[V3_NUM])[:, 1] + 0.35 * cal_xgb_v3.predict_proba(te_df[V3_NUM])[:, 1]
        p_b3_va = 0.25 * p_b2_va + 0.40 * cal_lgb_v3.predict_proba(va_df[V3_NUM])[:, 1] + 0.35 * cal_xgb_v3.predict_proba(va_df[V3_NUM])[:, 1]

        lr_v4 = Pipeline([("sc", StandardScaler()), ("clf", LogisticRegression(C=0.2, max_iter=500, random_state=SEED))]).fit(tr_df[V4_NUM], y_tr)
        lgb_v4 = LGBMClassifier(n_estimators=200, max_depth=5, learning_rate=0.04, num_leaves=23, min_child_samples=60, random_state=SEED, verbose=-1, n_jobs=4).fit(tr_df[V4_NUM], y_tr)
        xgb_v4 = XGBClassifier(n_estimators=200, max_depth=4, learning_rate=0.04, min_child_weight=40, tree_method="hist", device=XGB_DEVICE, random_state=SEED, eval_metric="logloss", n_jobs=4).fit(tr_df[V4_NUM], y_tr)
        cal_lgb_v4 = CalibratedClassifierCV(FrozenEstimator(lgb_v4), method=cal_method).fit(va_df[V4_NUM], y_va)
        cal_xgb_v4 = CalibratedClassifierCV(FrozenEstimator(xgb_v4), method=cal_method).fit(va_df[V4_NUM], y_va)
        p_b4 = 0.25 * lr_v4.predict_proba(te_df[V4_NUM])[:, 1] + 0.40 * cal_lgb_v4.predict_proba(te_df[V4_NUM])[:, 1] + 0.35 * cal_xgb_v4.predict_proba(te_df[V4_NUM])[:, 1]
        p_b4_va = 0.25 * lr_v4.predict_proba(va_df[V4_NUM])[:, 1] + 0.40 * cal_lgb_v4.predict_proba(va_df[V4_NUM])[:, 1] + 0.35 * cal_xgb_v4.predict_proba(va_df[V4_NUM])[:, 1]

        cb_cols = V4_NUM + CAT_COLS
        cb_kw = dict(iterations=350, depth=5, learning_rate=0.04, l2_leaf_reg=5.0, random_seed=SEED, verbose=0, task_type=CB_TASK_TYPE, cat_features=CAT_COLS)
        if not USE_GPU:
            cb_kw["thread_count"] = 4
        cb_v4 = CatBoostClassifier(**cb_kw).fit(tr_df[cb_cols], y_tr)
        cal_cb_v4 = CalibratedClassifierCV(FrozenEstimator(cb_v4), method=cal_method).fit(va_df[cb_cols], y_va)
        p_b5_va = cal_cb_v4.predict_proba(va_df[cb_cols])[:, 1]
        p_b5 = cal_cb_v4.predict_proba(te_df[cb_cols])[:, 1]

        # Canonical flagging definition (R-R2): validation-fitted global 90th-percentile threshold
        b5_mit = np.zeros(len(y_te), dtype=int)
        va_tiers = va_df["pin_tier"].values
        te_tiers = te_df["pin_tier"].values
        global_th_va = float(np.quantile(p_b5_va, 0.90))
        for t in [1, 2, 3]:
            m_va = va_tiers == t
            m_te = te_tiers == t
            th_t = float(np.quantile(p_b5_va[m_va], 0.90)) if m_va.sum() >= 20 else global_th_va
            if m_te.sum() > 0:
                b5_mit[m_te] = (p_b5[m_te] >= th_t).astype(int)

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
        p_b6_va = meta_lr.predict_proba(val_meta)[:, 1]
        p_b6 = meta_lr.predict_proba(te_meta)[:, 1]

        p_b7_va = p_b5_va.copy()
        p_b7 = p_b5.copy()
        for cod_val in [0, 1]:
            m_va = va_df["is_cod"].values == cod_val
            m_te = te_df["is_cod"].values == cod_val
            if m_va.sum() >= 50 and y_va[m_va].sum() >= 5 and m_te.sum() > 0:
                cal_seg = CalibratedClassifierCV(FrozenEstimator(cb_v4), method=cal_method).fit(va_df.loc[m_va, cb_cols], y_va[m_va])
                p_b7_va[m_va] = cal_seg.predict_proba(va_df.loc[m_va, cb_cols])[:, 1]
                p_b7[m_te] = cal_seg.predict_proba(te_df.loc[m_te, cb_cols])[:, 1]

        for k, arr_va in [("B0", p_b0_va), ("B1", p_b1_va), ("B2", p_b2_va), ("B3", p_b3_va), ("B4", p_b4_va), ("B5", p_b5_va), ("B6", p_b6_va), ("B7", p_b7_va)]:
            th_k = float(np.quantile(arr_va, 0.90))
            pooled_val_preds[k].append((eval_arr := locals()[f"p_{k.lower()}"] >= th_k).astype(int))

        per_window.append({
            "window": w_i,
            "date_range": f"{te_df['order_purchase_timestamp'].min().date()} to {te_df['order_purchase_timestamp'].max().date()}",
            "N": int(len(y_te)),
            "positives": int(y_te.sum()),
            "base_rate": round(float(y_te.mean()), 4),
            "B3_PR_AUC": round(float(average_precision_score(y_te, p_b3)), 4),
            "B4_PR_AUC": round(float(average_precision_score(y_te, p_b4)), 4),
            "B5_PR_AUC": round(float(average_precision_score(y_te, p_b5)), 4),
        })

        pooled["y"].append(y_te)
        pooled["tier"].append(te_tiers)
        pooled["B5_mit_pred"].append(b5_mit)
        for k, arr in [("B0", p_b0), ("B1", p_b1), ("B2", p_b2), ("B3", p_b3), ("B4", p_b4), ("B5", p_b5), ("B6", p_b6), ("B7", p_b7)]:
            pooled[k].append(arr)

    y_all = np.concatenate(pooled["y"])
    tiers_all = np.concatenate(pooled["tier"])
    preds_all = {k: np.concatenate(pooled[k]) for k in ["B0", "B1", "B2", "B3", "B4", "B5", "B6", "B7"]}
    brier_b0 = brier_score_loss(y_all, preds_all["B0"])
    base_rate = float(y_all.mean())

    print(f"\n=== POOLED ROLLING EVALUATION: {target_col} (N={len(y_all):,}, Positives={int(y_all.sum()):,}, BaseRate={base_rate:.3%}) ===")
    models_out = {}
    p_b3_all = preds_all["B3"]

    # Collect p-values for Holm-Bonferroni correction across B4..B7 vs B3
    pvals_for_holm = {}
    for k in ["B0", "B1", "B2", "B3", "B4", "B5", "B6", "B7"]:
        p = preds_all[k]
        pr = round(float(average_precision_score(y_all, p)), 4)
        lift = round(pr / max(base_rate, 1e-9), 2)
        p10 = round(precision_at_top_k(y_all, p, 0.10), 4)
        cap10 = round(capture_at_top_k(y_all, p, 0.10), 4)
        auc = round(float(roc_auc_score(y_all, p)), 4) if len(np.unique(p)) > 1 else 0.5
        ece = round(expected_calibration_error(y_all, p), 4)
        band = band_calibration_metrics(y_all, p, 0.05, 0.35)
        slope, intercept = calibration_slope_intercept(y_all, p) if len(np.unique(p)) > 1 else (1.0, 0.0)
        bss = round(float(1.0 - brier_score_loss(y_all, p) / max(brier_b0, 1e-9)), 4)
        diff = paired_diff_ci(y_all, p, p_b3_all) if k != "B3" else None
        if k in {"B4", "B5", "B6", "B7"}:
            pvals_for_holm[k] = diff["p_val_one_sided"]
        fair = evaluate_predictions(tiers_all, y_all, np.concatenate(pooled_val_preds[k]))
        models_out[k] = {
            "PR_AUC": pr, "lift_vs_base": lift, "P10": p10, "Capture_10pct": cap10,
            "ROC_AUC": auc, "ECE": ece, "Band_ECE_0.05_0.35": band["band_ece"], "Band_N": band["band_n"],
            "Cal_Slope": slope, "Cal_Intercept": intercept, "Brier_Skill": bss,
            "vs_B3": diff, "worst_fpr_gap": fair["worst_fpr_gap"], "dp_gap": fair["dp_gap"],
        }

    # Holm-Bonferroni across B4..B7 (4 comparisons)
    sorted_k = sorted(pvals_for_holm.items(), key=lambda x: x[1])
    m_tests = len(sorted_k)
    holm_pass = {}
    still_sig = True
    for rank, (k_name, pv) in enumerate(sorted_k):
        thresh = 0.05 / (m_tests - rank)
        if still_sig and pv <= thresh:
            holm_pass[k_name] = True
        else:
            still_sig = False
            holm_pass[k_name] = False
        models_out[k_name]["vs_B3"]["holm_significant_0.05"] = holm_pass[k_name]

    for k in ["B0", "B1", "B2", "B3", "B4", "B5", "B6", "B7"]:
        m = models_out[k]
        d = m["vs_B3"]
        d_str = f"dPR={d['delta_PR_AUC']:+.4f} {d['delta_PR_AUC_ci']} holm={d.get('holm_significant_0.05', '-')}" if d else "REF (B3)"
        print(f"  {k:<3} PR={m['PR_AUC']:.4f} ({m['lift_vs_base']:.2f}x) | P@10%={m['P10']:.4f} | Cap@10%={m['Capture_10pct']:.4f} | AUC={m['ROC_AUC']:.4f} | ECE={m['ECE']:.4f} | BandECE={m['Band_ECE_0.05_0.35']}(N={m['Band_N']}) | Slope={m['Cal_Slope']} | {d_str}")

    # R-M6: Paired B6 vs B4 test
    b6_vs_b4 = paired_diff_ci(y_all, preds_all["B6"], preds_all["B4"])
    print(f"  [R-M6 Paired B6 vs B4] dPR={b6_vs_b4['delta_PR_AUC']:+.4f} {b6_vs_b4['delta_PR_AUC_ci']} excl0={b6_vs_b4['pr_ci_excludes_zero']}")

    # Leakage-free G4 validation-fitted fairness mitigation summary (canonical definition)
    unmit_eval = evaluate_predictions(tiers_all, y_all, np.concatenate(pooled_val_preds["B5"]))
    mit_eval = evaluate_predictions(tiers_all, y_all, np.concatenate(pooled["B5_mit_pred"]))
    print(f"  [G4 Val-Fitted Mitigation on B5] DP: {unmit_eval['dp_gap']:.4f}->{mit_eval['dp_gap']:.4f} | FPR_gap: {unmit_eval['worst_fpr_gap']:.4f}->{mit_eval['worst_fpr_gap']:.4f} | Cap: {unmit_eval['capture_rate']:.4f}->{mit_eval['capture_rate']:.4f} | Prec: {unmit_eval['precision_at_op']:.4f}->{mit_eval['precision_at_op']:.4f}")

    return {
        "pooled_N": int(len(y_all)),
        "pooled_positives": int(y_all.sum()),
        "pooled_base_rate": round(base_rate, 5),
        "per_window": per_window,
        "models": models_out,
        "b6_vs_b4_paired": b6_vs_b4,
        "g4_val_fitted_mitigation_b5": {"before": unmit_eval, "after": mit_eval},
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
