"""
Workstream 1: Real-Label ML Core Training Pipeline (v2).

Trains on observed Olist outcomes with strictly causal, time-aware buyer,
seller, product, and Census socioeconomic features from ml/feature_store.py.
Uses a chronological 60/20/20 (Train / Val / Test) temporal split.
Evaluates Rule Baseline, Logistic Regression, and Isotonic-Calibrated LightGBM
on PR-AUC, ROC-AUC, Precision@Top-10%, Brier Score, and ECE.
"""

import json
import os
import pickle
import sys
import warnings
import numpy as np
import pandas as pd

from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    roc_auc_score, average_precision_score, brier_score_loss
)
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import Pipeline
from lightgbm import LGBMClassifier

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.feature_store import (
    FEATURE_COLUMNS_V2,
    NATIONAL_CENSUS_FALLBACK,
    DEFAULT_PRODUCT_WEIGHT_G,
    DEFAULT_PRODUCT_VOLUME_CM3,
    compute_order_value_bucket,
    compute_freight_ratio,
    bayesian_smoothed_rate,
)

DATA_DIR = os.path.join(ROOT, "data", "olist")
OUT_DIR = os.path.join(ROOT, "ml", "revision_outputs")
os.makedirs(OUT_DIR, exist_ok=True)


def expected_calibration_error(y_true: np.ndarray, y_prob: np.ndarray, n_bins: int = 10) -> float:
    """Compute Expected Calibration Error (ECE) with uniform probability bins."""
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    n = len(y_true)
    for i in range(n_bins):
        mask = (y_prob >= bins[i]) & (y_prob < bins[i + 1] if i < n_bins - 1 else y_prob <= bins[i + 1])
        if mask.sum() > 0:
            ece += (mask.sum() / n) * abs(y_true[mask].mean() - y_prob[mask].mean())
    return float(ece)


def precision_at_top_k(y_true: np.ndarray, y_prob: np.ndarray, frac: float = 0.10) -> float:
    """Compute precision in the top `frac` highest-risk predictions."""
    k = max(1, int(len(y_true) * frac))
    idx = np.argsort(y_prob)[::-1][:k]
    return float(y_true[idx].mean())


def rule_baseline_score(df_in: pd.DataFrame) -> np.ndarray:
    """Deterministic rule-based risk score (no ML) normalized to [0, 1]."""
    score = (
        0.35 * df_in["is_cod"].values
        + 0.25 * ((df_in["pin_tier"].values - 1) / 2.0)
        + 0.20 * (df_in["order_value"].values > 200).astype(float)
        + 0.20 * df_in["is_festive_season"].values
    )
    return np.clip(score, 0.0, 1.0)


def build_real_olist_dataset() -> pd.DataFrame:
    orders = pd.read_csv(os.path.join(DATA_DIR, "olist_orders_dataset.csv"))
    payments = pd.read_csv(os.path.join(DATA_DIR, "olist_order_payments_dataset.csv"))
    items = pd.read_csv(os.path.join(DATA_DIR, "olist_order_items_dataset.csv"))
    customers = pd.read_csv(os.path.join(DATA_DIR, "olist_customers_dataset.csv"))
    reviews = pd.read_csv(os.path.join(DATA_DIR, "olist_order_reviews_dataset.csv"))
    products = pd.read_csv(os.path.join(DATA_DIR, "olist_products_dataset.csv"))
    sellers = pd.read_csv(os.path.join(DATA_DIR, "olist_sellers_dataset.csv"))

    with open(os.path.join(ROOT, "data", "pin_feature_map.json")) as f:
        pin_feature_map = json.load(f)

    # Resolved orders with complete items & payments
    df = orders[orders["order_status"].isin(["delivered", "canceled", "unavailable"])].copy()
    df["order_purchase_timestamp"] = pd.to_datetime(df["order_purchase_timestamp"])
    df["delivered_ts"] = pd.to_datetime(df["order_delivered_customer_date"], errors="coerce")
    df["estimated_ts"] = pd.to_datetime(df["order_estimated_delivery_date"], errors="coerce")

    df["is_non_completion"] = df["order_status"].isin(["canceled", "unavailable"]).astype(int)
    df["is_late_delivery"] = (
        (df["order_status"] == "delivered")
        & df["delivered_ts"].notna()
        & df["estimated_ts"].notna()
        & (df["delivered_ts"] > df["estimated_ts"])
    ).astype(int)

    # Payments
    p_agg = payments.groupby("order_id").agg(
        payment_type=("payment_type", lambda x: x.mode()[0]),
        payment_value=("payment_value", "sum"),
        installments=("payment_installments", "max"),
    ).reset_index()
    p_agg["is_cod"] = (p_agg["payment_type"] == "boleto").astype(int)
    df = df.merge(p_agg, on="order_id", how="inner")

    # Items + Products + Primary Seller
    products["product_volume_cm3"] = (
        products["product_length_cm"].fillna(20)
        * products["product_height_cm"].fillna(10)
        * products["product_width_cm"].fillna(20)
    )
    items_prod = items.merge(
        products[["product_id", "product_weight_g", "product_volume_cm3"]],
        on="product_id", how="left"
    )
    i_agg = items_prod.groupby("order_id").agg(
        order_value=("price", "sum"),
        freight_value=("freight_value", "sum"),
        item_count=("order_item_id", "count"),
        seller_id=("seller_id", "first"),
        product_weight_g=("product_weight_g", "sum"),
        product_volume_cm3=("product_volume_cm3", "sum"),
    ).reset_index()
    df = df.merge(i_agg, on="order_id", how="inner")

    df["product_weight_g"] = df["product_weight_g"].fillna(DEFAULT_PRODUCT_WEIGHT_G)
    df["product_volume_cm3"] = df["product_volume_cm3"].fillna(DEFAULT_PRODUCT_VOLUME_CM3)
    df["freight_ratio"] = [
        compute_freight_ratio(fv, ov) for fv, ov in zip(df["freight_value"], df["order_value"])
    ]
    df["order_value_bucket"] = [compute_order_value_bucket(ov) for ov in df["order_value"]]

    # Customer & Seller states
    df = df.merge(customers[["customer_id", "customer_unique_id", "customer_state"]], on="customer_id", how="left")
    df = df.merge(sellers[["seller_id", "seller_state"]], on="seller_id", how="left")
    df["same_state_seller"] = (df["customer_state"] == df["seller_state"]).astype(int)

    # Reviews (strictly used for PRIOR orders only!)
    r_agg = reviews.groupby("order_id").agg(review_score=("review_score", "mean")).reset_index()
    df = df.merge(r_agg, on="order_id", how="left")
    df["cur_low_review"] = (df["review_score"] <= 2).astype(float).fillna(0.0)

    # Composite observed adverse outcome: canceled / unavailable / late delivery / low review
    df["rto_label"] = df["is_non_completion"].astype(int)
    df["adverse_label"] = (
        (df["is_non_completion"] == 1) | (df["is_late_delivery"] == 1) | (df["cur_low_review"] == 1)
    ).astype(int)

    # Temporal & Geo/Census
    df["is_weekend"] = (df["order_purchase_timestamp"].dt.day_of_week >= 5).astype(int)
    df["is_festive_season"] = df["order_purchase_timestamp"].dt.month.isin([11, 12]).astype(int)

    tier_1 = {"SP", "RJ", "DF", "RS", "PR"}
    tier_2 = {"MG", "SC", "GO", "ES", "BA"}
    df["pin_tier"] = df["customer_state"].apply(lambda s: 1 if s in tier_1 else (2 if s in tier_2 else 3))

    state_to_pin = {
        "SP": "400001", "RJ": "110001", "DF": "560001", "RS": "400001", "PR": "110001",
        "MG": "226001", "SC": "302001", "GO": "380001", "ES": "411001", "BA": "452001",
    }
    for col in ["internet_penetration", "mobile_penetration", "cod_risk_score", "electricity_access"]:
        df[col] = df["customer_state"].apply(
            lambda s: pin_feature_map.get(state_to_pin.get(str(s).upper(), "828001"), NATIONAL_CENSUS_FALLBACK)[col]
        )

    # Sort strictly chronologically before computing ANY rolling history
    df = df.sort_values(["order_purchase_timestamp", "order_id"]).reset_index(drop=True)

    # Buyer causal history
    df["prior_order_count"] = df.groupby("customer_unique_id").cumcount()
    df["is_first_order"] = (df["prior_order_count"] == 0).astype(int)
    df["prev_rto_count"] = df.groupby("customer_unique_id")["rto_label"].transform(
        lambda s: s.shift(1, fill_value=0).cumsum()
    )
    df["prior_low_review_count"] = df.groupby("customer_unique_id")["cur_low_review"].transform(
        lambda s: s.shift(1, fill_value=0).cumsum()
    )

    # Seller causal history
    df["seller_prior_orders"] = df.groupby("seller_id").cumcount()
    seller_prior_cancels = df.groupby("seller_id")["is_non_completion"].transform(
        lambda s: s.shift(1, fill_value=0).cumsum()
    )
    seller_prior_lates = df.groupby("seller_id")["is_late_delivery"].transform(
        lambda s: s.shift(1, fill_value=0).cumsum()
    )
    global_cancel_prior = float(df["is_non_completion"].iloc[: int(len(df) * 0.60)].mean())
    global_late_prior = float(df["is_late_delivery"].iloc[: int(len(df) * 0.60)].mean())

    df["seller_prior_cancel_rate"] = [
        bayesian_smoothed_rate(c, n, global_cancel_prior, alpha=10.0)
        for c, n in zip(seller_prior_cancels, df["seller_prior_orders"])
    ]
    df["seller_prior_late_rate"] = [
        bayesian_smoothed_rate(l, n, global_late_prior, alpha=10.0)
        for l, n in zip(seller_prior_lates, df["seller_prior_orders"])
    ]

    return df


def evaluate_target(df: pd.DataFrame, target_col: str, save_model: bool = False) -> dict:
    n = len(df)
    tr_end = int(n * 0.60)
    va_end = int(n * 0.80)

    train_df = df.iloc[:tr_end]
    val_df = df.iloc[tr_end:va_end]
    test_df = df.iloc[va_end:]

    X_tr, y_tr = train_df[FEATURE_COLUMNS_V2], train_df[target_col].values
    X_va, y_va = val_df[FEATURE_COLUMNS_V2], val_df[target_col].values
    X_te, y_te = test_df[FEATURE_COLUMNS_V2], test_df[target_col].values

    print(f"\n--- Target: {target_col} | N={n:,} | Test pos rate={y_te.mean():.3%} ---")

    # 1. Rule Baseline
    p_rule = rule_baseline_score(test_df)

    # 2. Logistic Regression Baseline
    lr = Pipeline([
        ("scaler", StandardScaler()),
        ("clf", LogisticRegression(max_iter=1000, class_weight="balanced", random_state=42)),
    ])
    lr.fit(X_tr, y_tr)
    p_lr = lr.predict_proba(X_te)[:, 1]

    # 3. LightGBM (uncalibrated) + Isotonic Calibration on Validation Split
    lgbm = LGBMClassifier(
        n_estimators=250, max_depth=5, learning_rate=0.04,
        num_leaves=31, min_child_samples=50, subsample=0.8, colsample_bytree=0.8,
        class_weight="balanced", random_state=42, verbose=-1, n_jobs=4
    )
    lgbm.fit(X_tr, y_tr)
    p_lgb_raw = lgbm.predict_proba(X_te)[:, 1]

    cal_lgb = CalibratedClassifierCV(FrozenEstimator(lgbm), method="isotonic")
    cal_lgb.fit(X_va, y_va)
    p_lgb_cal = cal_lgb.predict_proba(X_te)[:, 1]

    metrics = {}
    for name, p in [
        ("Rule Baseline", p_rule),
        ("Logistic Regression", p_lr),
        ("LightGBM (Uncalibrated)", p_lgb_raw),
        ("LightGBM + Isotonic", p_lgb_cal),
    ]:
        row = {
            "ROC_AUC": round(float(roc_auc_score(y_te, p)), 4),
            "PR_AUC": round(float(average_precision_score(y_te, p)), 4),
            "Prec_at_Top10pct": round(precision_at_top_k(y_te, p, 0.10), 4),
            "Brier": round(float(brier_score_loss(y_te, p)), 4),
            "ECE": round(expected_calibration_error(y_te, p, n_bins=10), 4),
        }
        metrics[name] = row
        print(f"  {name:<25} AUC={row['ROC_AUC']:.4f} | PR-AUC={row['PR_AUC']:.4f} | P@10%={row['Prec_at_Top10pct']:.4f} | Brier={row['Brier']:.4f} | ECE={row['ECE']:.4f}")

    # Segmented evaluation for LightGBM + Isotonic
    seg = {}
    for label, mask in [
        ("COD (boleto)", test_df["is_cod"].values == 1),
        ("Prepaid", test_df["is_cod"].values == 0),
        ("Tier 1", test_df["pin_tier"].values == 1),
        ("Tier 2", test_df["pin_tier"].values == 2),
        ("Tier 3", test_df["pin_tier"].values == 3),
    ]:
        if y_te[mask].sum() > 0:
            seg[label] = {
                "N": int(mask.sum()),
                "PosRate": round(float(y_te[mask].mean()), 4),
                "ROC_AUC": round(float(roc_auc_score(y_te[mask], p_lgb_cal[mask])), 4),
                "PR_AUC": round(float(average_precision_score(y_te[mask], p_lgb_cal[mask])), 4),
            }
    metrics["segmented_lgbm_cal"] = seg

    if save_model:
        model_path = os.path.join(ROOT, "ml", "rto_model_v2.pkl")
        with open(model_path, "wb") as f:
            pickle.dump({
                "model": cal_lgb,
                "base_tree_model": lgbm,
                "features": FEATURE_COLUMNS_V2,
                "target": target_col,
                "metrics": metrics,
            }, f)
        print(f"  Saved production candidate -> {model_path}")

    return metrics


if __name__ == "__main__":
    print("Building real-label Olist dataset with strictly causal features...")
    df_real = build_real_olist_dataset()
    res_noncomp = evaluate_target(df_real, "rto_label", save_model=False)
    res_adverse = evaluate_target(df_real, "adverse_label", save_model=True)

    with open(os.path.join(OUT_DIR, "real_v2_results.json"), "w") as f:
        json.dump({"non_completion": res_noncomp, "adverse_outcome": res_adverse}, f, indent=2)
