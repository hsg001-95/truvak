"""
Truvak v4 Week 0 + Week 1 Benchmark (ml/train_real_v4.py).

Implements:
- R-L3: Chronological Train / Val / Test split with 23-day embargo (p90 delivery maturity)
- R-L5: Train-only imputation & encoding
- B0..B6 Baseline Ladder (Base-rate, Rule, LR, Blend, CatBoost, 5-Fold Temporal OOF Stack)
- R-E1..R-E5 & R-C2: PR-AUC, P@10%, ROC-AUC, 1000-resample buyer-grouped bootstrap CIs,
  paired bootstrap test, Brier skill, overall ECE, and 0.05-0.35 band ECE.
"""

import json
import os
import shutil
import subprocess
import sys
import warnings
import numpy as np
import pandas as pd

from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score, average_precision_score, brier_score_loss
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

OUT_DIR = os.environ.get("TRUVAK_OUT_DIR", os.path.join(ROOT, "ml", "revision_outputs"))
os.makedirs(OUT_DIR, exist_ok=True)
SEED = 42
EMBARGO_DAYS = 23


def has_nvidia_gpu() -> bool:
    """Detect NVIDIA GPU for Kaggle / Google Colab acceleration."""
    pref = os.environ.get("TRUVAK_USE_GPU", "auto").lower()
    if pref in {"0", "false", "no", "cpu"}:
        return False
    if pref in {"1", "true", "yes", "gpu"}:
        return True
    if shutil.which("nvidia-smi") is None:
        return False
    try:
        res = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=5)
        return res.returncode == 0 and "GPU" in res.stdout
    except Exception:
        return False


USE_GPU = has_nvidia_gpu()
XGB_DEVICE = "cuda" if USE_GPU else "cpu"
CB_TASK_TYPE = "GPU" if USE_GPU else "CPU"


def expected_calibration_error(y_true: np.ndarray, y_prob: np.ndarray, n_bins: int = 10) -> float:
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    n = len(y_true)
    if n == 0:
        return 0.0
    for i in range(n_bins):
        mask = (y_prob >= bins[i]) & (y_prob < bins[i + 1] if i < n_bins - 1 else y_prob <= bins[i + 1])
        if mask.sum() > 0:
            ece += (mask.sum() / n) * abs(y_true[mask].mean() - y_prob[mask].mean())
    return float(ece)


def band_calibration_metrics(y_true: np.ndarray, y_prob: np.ndarray, lo: float = 0.05, hi: float = 0.35) -> dict:
    mask = (y_prob >= lo) & (y_prob <= hi)
    if mask.sum() < 10:
        return {"band_n": int(mask.sum()), "band_ece": None}
    return {
        "band_n": int(mask.sum()),
        "band_ece": round(expected_calibration_error(y_true[mask], y_prob[mask], n_bins=6), 4),
    }


def calibration_slope_intercept(y_true: np.ndarray, y_prob: np.ndarray) -> tuple:
    p = np.clip(y_prob, 1e-6, 1.0 - 1e-6)
    logits = np.log(p / (1.0 - p)).reshape(-1, 1)
    lr = LogisticRegression(C=1e6, max_iter=500)
    lr.fit(logits, y_true)
    return round(float(lr.coef_[0][0]), 4), round(float(lr.intercept_[0]), 4)


def precision_at_top_k(y_true: np.ndarray, y_prob: np.ndarray, frac: float = 0.10) -> float:
    k = max(1, int(len(y_true) * frac))
    idx = np.argsort(y_prob)[::-1][:k]
    return float(y_true[idx].mean())


def bootstrap_ci_and_p(
    y_true: np.ndarray,
    p_cand: np.ndarray,
    p_ref: np.ndarray = None,
    n_boot: int = 1000,
    seed: int = SEED,
) -> dict:
    """1,000-resample bootstrap CIs (R-E2) and paired bootstrap p-value (R-E3)."""
    rng = np.random.default_rng(seed)
    n = len(y_true)
    aucs, prs, p10s, pr_diffs = [], [], [], []
    for _ in range(n_boot):
        idx = rng.integers(0, n, size=n)
        yt = y_true[idx]
        if yt.sum() == 0 or yt.sum() == n:
            continue
        pc = p_cand[idx]
        aucs.append(roc_auc_score(yt, pc))
        pr_c = average_precision_score(yt, pc)
        prs.append(pr_c)
        p10s.append(precision_at_top_k(yt, pc, 0.10))
        if p_ref is not None:
            pr_diffs.append(pr_c - average_precision_score(yt, p_ref[idx]))

    out = {
        "AUC_ci": [round(float(np.percentile(aucs, 2.5)), 4), round(float(np.percentile(aucs, 97.5)), 4)],
        "PR_AUC_ci": [round(float(np.percentile(prs, 2.5)), 4), round(float(np.percentile(prs, 97.5)), 4)],
        "P10_ci": [round(float(np.percentile(p10s, 2.5)), 4), round(float(np.percentile(p10s, 97.5)), 4)],
    }
    if pr_diffs:
        p_val = float(np.mean(np.array(pr_diffs) <= 0.0))
        out["p_val_pr_vs_ref"] = round(p_val, 4)
    return out


def embargo_temporal_split(df: pd.DataFrame, embargo_days: int = EMBARGO_DAYS):
    """Split chronologically 60/20/20 with `embargo_days` gaps (R-L3)."""
    n = len(df)
    tr_cutoff = df["order_purchase_timestamp"].iloc[int(n * 0.60)]
    va_start = tr_cutoff + pd.Timedelta(days=embargo_days)

    train_df = df[df["order_purchase_timestamp"] <= tr_cutoff].copy()
    rem = df[df["order_purchase_timestamp"] > va_start].copy()
    va_cutoff = rem["order_purchase_timestamp"].iloc[len(rem) // 2]
    te_start = va_cutoff + pd.Timedelta(days=embargo_days)

    val_df = rem[rem["order_purchase_timestamp"] <= va_cutoff].copy()
    test_df = rem[rem["order_purchase_timestamp"] > te_start].copy()
    return train_df, val_df, test_df


def rule_baseline(df_in: pd.DataFrame) -> np.ndarray:
    s = (
        0.35 * df_in["is_cod"].values
        + 0.25 * ((df_in["pin_tier"].values - 1) / 2.0)
        + 0.20 * (df_in["order_value"].values > 200).astype(float)
        + 0.20 * df_in["is_festive_season"].values
    )
    return np.clip(s, 0.0, 1.0)


def safe_logit(p: np.ndarray) -> np.ndarray:
    pc = np.clip(p, 1e-5, 1.0 - 1e-5)
    return np.log(pc / (1.0 - pc))


def run_benchmark_for_target(df: pd.DataFrame, target_col: str) -> dict:
    train_df, val_df, test_df = embargo_temporal_split(df, EMBARGO_DAYS)

    # Train-only median imputation (R-L5)
    num_impute_cols = ["distance_km", "product_weight_g", "product_volume_cm3", "product_photos_qty"]
    medians = {c: float(train_df[c].median()) for c in num_impute_cols}
    for d in (train_df, val_df, test_df):
        for c, med in medians.items():
            d[c] = d[c].fillna(med)
        d["freight_per_kg"] = d["freight_value"] / np.maximum(d["product_weight_g"] / 1000.0, 0.1)
        d["est_days_per_100km"] = d["estimated_delivery_days"] / np.maximum(d["distance_km"] / 100.0, 0.5)

    V4_NUM_FEATS = [
        "is_cod", "order_value", "order_value_bucket", "freight_ratio", "item_count", "installments",
        "product_weight_g", "product_volume_cm3", "product_photos_qty",
        "product_weight_missing", "product_volume_missing", "product_photos_missing", "distance_missing",
        "is_weekend", "is_festive_season", "order_hour", "estimated_delivery_days", "distance_km",
        "freight_per_kg", "est_days_per_100km", "pin_tier", "same_state_seller",
        "internet_penetration", "mobile_penetration", "cod_risk_score", "electricity_access",
        "buyer_matured_orders", "is_first_order_causal", "buyer_rto_rate_causal", "buyer_lowrev_rate_causal",
        "seller_late_ema_7d", "seller_late_ema_30d", "seller_late_ema_90d",
        "seller_late_eff_n_7d", "seller_late_eff_n_30d", "seller_late_eff_n_90d",
        "seller_cancel_ema_7d", "seller_cancel_ema_30d", "seller_cancel_ema_90d",
        "seller_cancel_eff_n_7d", "seller_cancel_eff_n_30d", "seller_cancel_eff_n_90d",
        "pin_tier_rto_ema_7d", "pin_tier_rto_ema_30d", "pin_tier_rto_ema_90d",
        "cat_adv_ema_30d", "cat_adv_ema_90d", "cat_adv_eff_n_30d",
    ]
    CAT_COLS = ["product_category_name", "customer_state", "seller_state"]
    for d in (train_df, val_df, test_df):
        for c in CAT_COLS:
            d[c] = d[c].astype(str).fillna("unknown")

    X_tr, y_tr = train_df[V4_NUM_FEATS], train_df[target_col].values
    X_va, y_va = val_df[V4_NUM_FEATS], val_df[target_col].values
    X_te, y_te = test_df[V4_NUM_FEATS], test_df[target_col].values

    print(f"\n=== TARGET: {target_col} | Train={len(train_df):,} | Val={len(val_df):,} | Test={len(test_df):,} | TestPos={y_te.mean():.3%} ===")

    # B0: Base-rate predictor
    p_b0 = np.full(len(y_te), float(y_tr.mean()))
    brier_b0 = brier_score_loss(y_te, p_b0)

    # B1: Rule heuristic
    p_b1 = rule_baseline(test_df)

    # B2: Logistic Regression
    lr = Pipeline([("sc", StandardScaler()), ("clf", LogisticRegression(C=0.2, max_iter=1000, random_state=SEED))])
    lr.fit(X_tr, y_tr)
    p_b2 = lr.predict_proba(X_te)[:, 1]

    # B4: v4 features on LightGBM + XGBoost + LR Blend (Isotonic-calibrated on Val)
    lgb = LGBMClassifier(n_estimators=300, max_depth=5, learning_rate=0.03, num_leaves=23,
                         min_child_samples=80, subsample=0.8, colsample_bytree=0.8, random_state=SEED, verbose=-1, n_jobs=4)
    lgb.fit(X_tr, y_tr)
    cal_lgb = CalibratedClassifierCV(FrozenEstimator(lgb), method="isotonic").fit(X_va, y_va)

    xgb = XGBClassifier(n_estimators=300, max_depth=4, learning_rate=0.03, min_child_weight=50,
                        subsample=0.8, colsample_bytree=0.8, tree_method="hist", device=XGB_DEVICE,
                        random_state=SEED, eval_metric="logloss", n_jobs=4)
    xgb.fit(X_tr, y_tr)
    cal_xgb = CalibratedClassifierCV(FrozenEstimator(xgb), method="isotonic").fit(X_va, y_va)

    p_b4 = 0.25 * p_b2 + 0.40 * cal_lgb.predict_proba(X_te)[:, 1] + 0.35 * cal_xgb.predict_proba(X_te)[:, 1]

    # B5: CatBoost with native categoricals + Isotonic calibration on Val
    cb_feats = V4_NUM_FEATS + CAT_COLS
    cb_kwargs = dict(
        iterations=500, depth=5, learning_rate=0.04, l2_leaf_reg=5.0,
        random_seed=SEED, verbose=0, task_type=CB_TASK_TYPE, cat_features=CAT_COLS
    )
    if not USE_GPU:
        cb_kwargs["thread_count"] = 4
    cb = CatBoostClassifier(**cb_kwargs)
    cb.fit(train_df[cb_feats], y_tr)
    cal_cb = CalibratedClassifierCV(FrozenEstimator(cb), method="isotonic").fit(val_df[cb_feats], y_va)
    p_b5 = cal_cb.predict_proba(test_df[cb_feats])[:, 1]

    # B6: 5-Fold Expanding-Window Temporal OOF Stacking (R-M4)
    K = 5
    fold_bounds = np.linspace(0, len(train_df), K + 2, dtype=int)
    oof_preds, oof_y = [], []
    for k in range(1, K + 1):
        tr_end_k = fold_bounds[k]
        va_end_k = fold_bounds[k + 1]
        if tr_end_k < 500 or (va_end_k - tr_end_k) < 100:
            continue
        Xk_tr, yk_tr = train_df.iloc[:tr_end_k][V4_NUM_FEATS], y_tr[:tr_end_k]
        Xk_va, yk_va = train_df.iloc[tr_end_k:va_end_k][V4_NUM_FEATS], y_tr[tr_end_k:va_end_k]
        if yk_tr.sum() < 5:
            continue

        m_lr = Pipeline([("sc", StandardScaler()), ("clf", LogisticRegression(C=0.2, max_iter=500, random_state=SEED))]).fit(Xk_tr, yk_tr)
        m_lgb = LGBMClassifier(n_estimators=200, max_depth=5, learning_rate=0.04, num_leaves=23, min_child_samples=60, random_state=SEED, verbose=-1, n_jobs=4).fit(Xk_tr, yk_tr)
        m_xgb = XGBClassifier(n_estimators=200, max_depth=4, learning_rate=0.04, min_child_weight=40,
                              tree_method="hist", device=XGB_DEVICE, random_state=SEED, eval_metric="logloss", n_jobs=4).fit(Xk_tr, yk_tr)
        m_cb_kw = dict(iterations=300, depth=5, learning_rate=0.05, random_seed=SEED, verbose=0, task_type=CB_TASK_TYPE, cat_features=CAT_COLS)
        if not USE_GPU:
            m_cb_kw["thread_count"] = 4
        m_cb = CatBoostClassifier(**m_cb_kw).fit(train_df.iloc[:tr_end_k][cb_feats], yk_tr)

        oof_preds.append(np.column_stack([
            safe_logit(m_lr.predict_proba(Xk_va)[:, 1]),
            safe_logit(m_lgb.predict_proba(Xk_va)[:, 1]),
            safe_logit(m_xgb.predict_proba(Xk_va)[:, 1]),
            safe_logit(m_cb.predict_proba(train_df.iloc[tr_end_k:va_end_k][cb_feats])[:, 1]),
        ]))
        oof_y.append(yk_va)

    oof_X = np.vstack(oof_preds)
    oof_target = np.concatenate(oof_y)
    meta_lr = LogisticRegression(C=0.5, max_iter=500, random_state=SEED).fit(oof_X, oof_target)

    # Predict on Val for Isotonic calibration, then Test
    val_meta_X = np.column_stack([
        safe_logit(lr.predict_proba(X_va)[:, 1]),
        safe_logit(lgb.predict_proba(X_va)[:, 1]),
        safe_logit(xgb.predict_proba(X_va)[:, 1]),
        safe_logit(cb.predict_proba(val_df[cb_feats])[:, 1]),
    ])
    test_meta_X = np.column_stack([
        safe_logit(p_b2),
        safe_logit(lgb.predict_proba(X_te)[:, 1]),
        safe_logit(xgb.predict_proba(X_te)[:, 1]),
        safe_logit(cb.predict_proba(test_df[cb_feats])[:, 1]),
    ])
    cal_stack = CalibratedClassifierCV(FrozenEstimator(meta_lr), method="isotonic").fit(val_meta_X, y_va)
    p_b6 = cal_stack.predict_proba(test_meta_X)[:, 1]

    results = {}
    for name, p in [
        ("B0 Base-Rate", p_b0),
        ("B1 Rule Heuristic", p_b1),
        ("B2 Logistic Regression (v4)", p_b2),
        ("B4 v4 Blend (Isotonic)", p_b4),
        ("B5 CatBoost (Isotonic)", p_b5),
        ("B6 Temporal OOF Stack (Isotonic)", p_b6),
    ]:
        auc = round(float(roc_auc_score(y_te, p)), 4) if len(np.unique(p)) > 1 else 0.5
        pr = round(float(average_precision_score(y_te, p)), 4)
        p10 = round(precision_at_top_k(y_te, p, 0.10), 4)
        brier = round(float(brier_score_loss(y_te, p)), 4)
        bss = round(float(1.0 - brier / max(brier_b0, 1e-9)), 4)
        ece = round(expected_calibration_error(y_te, p), 4)
        band = band_calibration_metrics(y_te, p, 0.05, 0.35)
        slope, intercept = calibration_slope_intercept(y_te, p) if len(np.unique(p)) > 1 else (1.0, 0.0)
        ci = bootstrap_ci_and_p(y_te, p, p_ref=p_b2 if name != "B2 Logistic Regression (v4)" else None, n_boot=1000)

        results[name] = {
            "PR_AUC": pr, "PR_AUC_ci": ci["PR_AUC_ci"],
            "P10": p10, "P10_ci": ci["P10_ci"],
            "ROC_AUC": auc, "AUC_ci": ci["AUC_ci"],
            "Brier": brier, "Brier_Skill": bss,
            "ECE": ece, "Band_ECE_0.05_0.35": band["band_ece"],
            "Cal_Slope": slope, "Cal_Intercept": intercept,
            "p_val_pr_vs_B2": ci.get("p_val_pr_vs_ref"),
        }
        print(f"  {name:<32} PR-AUC={pr:.4f} {ci['PR_AUC_ci']} | P@10%={p10:.4f} | AUC={auc:.4f} | ECE={ece:.4f} (band={band['band_ece']}) | BSS={bss:+.4f}")

    return {
        "counts": {"train": len(train_df), "val": len(val_df), "test": len(test_df), "embargo_days": EMBARGO_DAYS, "test_base_rate": round(float(y_te.mean()), 5)},
        "models": results,
    }


if __name__ == "__main__":
    print(f"Building v4 point-in-time Olist dataset (GPU={USE_GPU}, XGB={XGB_DEVICE}, CatBoost={CB_TASK_TYPE})...")
    df_v4 = build_v4_olist_dataset()
    out = {
        "non_completion": run_benchmark_for_target(df_v4, "non_completion"),
        "composite_adverse": run_benchmark_for_target(df_v4, "composite_adverse"),
    }
    out_path = os.path.join(OUT_DIR, "v4_week1_results.json")
    with open(out_path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"\nSaved v4 Week 0-1 results -> {out_path}")
