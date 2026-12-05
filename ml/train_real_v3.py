"""
Production v3 Training Pipeline:
Trains LR + LightGBM + XGBoost (calibrated with Isotonic regression) on
FEATURE_COLUMNS_V3 (including Haversine distance, estimated delivery lead time,
freight/kg, and train-only category/state priors), saves ml/rto_model_v3.pkl,
and registers rto_model_v3 as champion in ModelRegistry.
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
from sklearn.metrics import roc_auc_score, average_precision_score, brier_score_loss
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from lightgbm import LGBMClassifier
from xgboost import XGBClassifier

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.feature_store import FEATURE_COLUMNS_V3, CalibratedBlendModel
from ml.train_real_v2 import build_real_olist_dataset, precision_at_top_k, expected_calibration_error
from backend.mlops import ModelRegistry

DATA_DIR = os.path.join(ROOT, "data", "olist")
OUT_DIR = os.path.join(ROOT, "ml", "revision_outputs")
os.makedirs(OUT_DIR, exist_ok=True)


def haversine_vec(lat1, lon1, lat2, lon2):
    r = 6371.0
    dlat = np.radians(lat2 - lat1)
    dlon = np.radians(lon2 - lon1)
    a = np.sin(dlat / 2.0) ** 2 + np.cos(np.radians(lat1)) * np.cos(np.radians(lat2)) * np.sin(dlon / 2.0) ** 2
    return 2.0 * r * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def main():
    print("Building v3 real-label Olist dataset...")
    df = build_real_olist_dataset()

    orders = pd.read_csv(
        os.path.join(DATA_DIR, "olist_orders_dataset.csv"),
        usecols=["order_id", "order_purchase_timestamp", "order_estimated_delivery_date"],
    )
    orders["order_purchase_timestamp"] = pd.to_datetime(orders["order_purchase_timestamp"])
    orders["order_estimated_delivery_date"] = pd.to_datetime(orders["order_estimated_delivery_date"])
    orders["estimated_delivery_days"] = (
        (orders["order_estimated_delivery_date"] - orders["order_purchase_timestamp"]).dt.total_seconds() / 86400.0
    ).clip(1.0, 90.0)
    orders["order_hour"] = orders["order_purchase_timestamp"].dt.hour

    geo = pd.read_csv(
        os.path.join(DATA_DIR, "olist_geolocation_dataset.csv"),
        usecols=["geolocation_zip_code_prefix", "geolocation_lat", "geolocation_lng"],
    )
    zip_coords = geo.groupby("geolocation_zip_code_prefix").agg(
        lat=("geolocation_lat", "median"),
        lng=("geolocation_lng", "median"),
    ).to_dict("index")

    customers = pd.read_csv(os.path.join(DATA_DIR, "olist_customers_dataset.csv"), usecols=["customer_id", "customer_zip_code_prefix"])
    sellers = pd.read_csv(os.path.join(DATA_DIR, "olist_sellers_dataset.csv"), usecols=["seller_id", "seller_zip_code_prefix"])
    items = pd.read_csv(os.path.join(DATA_DIR, "olist_order_items_dataset.csv"), usecols=["order_id", "product_id"]).drop_duplicates("order_id")
    products = pd.read_csv(os.path.join(DATA_DIR, "olist_products_dataset.csv"), usecols=["product_id", "product_category_name", "product_photos_qty"])

    df = df.merge(orders[["order_id", "estimated_delivery_days", "order_hour"]], on="order_id", how="left")
    df = df.merge(customers, on="customer_id", how="left")
    df = df.merge(sellers, on="seller_id", how="left")
    df = df.merge(items, on="order_id", how="left")
    df = df.merge(products, on="product_id", how="left")

    c_lat = df["customer_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lat", np.nan))
    c_lng = df["customer_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lng", np.nan))
    s_lat = df["seller_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lat", np.nan))
    s_lng = df["seller_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lng", np.nan))
    dist = haversine_vec(c_lat.values, c_lng.values, s_lat.values, s_lng.values)

    n = len(df)
    tr_end, va_end = int(n * 0.60), int(n * 0.80)
    dist_med = float(np.nanmedian(dist[:tr_end]))
    df["distance_km"] = np.where(np.isnan(dist), dist_med, dist)
    df["freight_per_kg"] = df["freight_value"] / np.maximum(df["product_weight_g"] / 1000.0, 0.1)
    df["product_photos_qty"] = df["product_photos_qty"].fillna(1.0)
    df["est_days_per_100km"] = df["estimated_delivery_days"] / np.maximum(df["distance_km"] / 100.0, 0.5)

    target_col = "adverse_label"
    global_mean = float(df[target_col].iloc[:tr_end].mean())
    cat_stats = df.iloc[:tr_end].groupby("product_category_name")[target_col].agg(["count", "sum"])
    cat_map = ((cat_stats["sum"] + 20.0 * global_mean) / (cat_stats["count"] + 20.0)).to_dict()
    df["cat_risk"] = df["product_category_name"].map(cat_map).fillna(global_mean)

    st_stats = df.iloc[:tr_end].groupby("customer_state")[target_col].agg(["count", "sum"])
    st_map = ((st_stats["sum"] + 20.0 * global_mean) / (st_stats["count"] + 20.0)).to_dict()
    df["state_risk"] = df["customer_state"].map(st_map).fillna(global_mean)

    X_tr, y_tr = df.iloc[:tr_end][FEATURE_COLUMNS_V3], df.iloc[:tr_end][target_col].values
    X_va, y_va = df.iloc[tr_end:va_end][FEATURE_COLUMNS_V3], df.iloc[tr_end:va_end][target_col].values
    X_te, y_te = df.iloc[va_end:][FEATURE_COLUMNS_V3], df.iloc[va_end:][target_col].values

    lr = Pipeline([("sc", StandardScaler()), ("clf", LogisticRegression(C=0.2, max_iter=1000, random_state=42))])
    lr.fit(X_tr, y_tr)

    lgb = LGBMClassifier(
        n_estimators=300, max_depth=5, learning_rate=0.03, num_leaves=23,
        min_child_samples=80, subsample=0.8, colsample_bytree=0.8, random_state=42, verbose=-1, n_jobs=4,
    )
    lgb.fit(X_tr, y_tr)
    cal_lgb = CalibratedClassifierCV(FrozenEstimator(lgb), method="isotonic")
    cal_lgb.fit(X_va, y_va)

    xgb = XGBClassifier(
        n_estimators=300, max_depth=4, learning_rate=0.03, min_child_weight=50,
        subsample=0.8, colsample_bytree=0.8, random_state=42, eval_metric="logloss", n_jobs=4,
    )
    xgb.fit(X_tr, y_tr)
    cal_xgb = CalibratedClassifierCV(FrozenEstimator(xgb), method="isotonic")
    cal_xgb.fit(X_va, y_va)

    blend = CalibratedBlendModel([(lr, 0.25), (cal_lgb, 0.40), (cal_xgb, 0.35)])
    p_te = blend.predict_proba(X_te)[:, 1]

    metrics = {
        "ROC_AUC": round(float(roc_auc_score(y_te, p_te)), 4),
        "PR_AUC": round(float(average_precision_score(y_te, p_te)), 4),
        "Prec_at_Top10pct": round(precision_at_top_k(y_te, p_te, 0.10), 4),
        "Brier": round(float(brier_score_loss(y_te, p_te)), 4),
        "ECE": round(expected_calibration_error(y_te, p_te, n_bins=10), 4),
    }
    print(f"v3 Blend Test Metrics ({target_col}): {json.dumps(metrics)}")

    lgb.set_params(n_jobs=1)
    model_path = os.path.join(ROOT, "ml", "rto_model_v3.pkl")
    with open(model_path, "wb") as f:
        pickle.dump({
            "model": blend,
            "base_tree_model": lgb,
            "features": FEATURE_COLUMNS_V3,
            "target": target_col,
            "metrics": metrics,
        }, f)
    print(f"Saved -> {model_path}")

    with open(os.path.join(OUT_DIR, "real_v3_results.json"), "w") as f:
        json.dump(metrics, f, indent=2)

    reg = ModelRegistry()
    reg.register_model(
        version="rto_model_v3",
        artifact_path="ml/rto_model_v3.pkl",
        data_snapshot="data/olist v3 (distance, est_delivery, category/state priors)",
        metrics={"ROC_AUC": metrics["ROC_AUC"], "PR_AUC": metrics["PR_AUC"], "ECE": metrics["ECE"]},
        status="challenger",
    )
    reg.promote("rto_model_v3")
    print("Promoted rto_model_v3 as champion in ModelRegistry.")


if __name__ == "__main__":
    main()
