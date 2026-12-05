"""
Experiment: Richer Checkout-Observable Features + Regularized Boosting + Stacking Ensemble
on Real Olist Outcomes (N=96,944, chronological 60/20/20 temporal split).
"""

import os
import sys
import warnings
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import Pipeline
from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator
from sklearn.metrics import roc_auc_score, average_precision_score, f1_score, accuracy_score, brier_score_loss
from lightgbm import LGBMClassifier
from xgboost import XGBClassifier

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.train_real_v2 import build_real_olist_dataset, precision_at_top_k, expected_calibration_error

DATA_DIR = os.path.join(ROOT, "data", "olist")

# Load base clean dataset (already sorted chronologically)
df = build_real_olist_dataset()

# Add richer checkout-observable Olist features:
orders = pd.read_csv(os.path.join(DATA_DIR, "olist_orders_dataset.csv"),
                     usecols=["order_id", "order_purchase_timestamp", "order_estimated_delivery_date"])
orders["order_purchase_timestamp"] = pd.to_datetime(orders["order_purchase_timestamp"])
orders["order_estimated_delivery_date"] = pd.to_datetime(orders["order_estimated_delivery_date"])
orders["estimated_delivery_days"] = (
    (orders["order_estimated_delivery_date"] - orders["order_purchase_timestamp"]).dt.total_seconds() / 86400.0
).clip(1.0, 90.0)
orders["order_hour"] = orders["order_purchase_timestamp"].dt.hour

# Geolocation zip centroids -> Haversine distance
geo = pd.read_csv(os.path.join(DATA_DIR, "olist_geolocation_dataset.csv"),
                  usecols=["geolocation_zip_code_prefix", "geolocation_lat", "geolocation_lng"])
zip_coords = geo.groupby("geolocation_zip_code_prefix").agg(
    lat=("geolocation_lat", "median"),
    lng=("geolocation_lng", "median"),
).to_dict("index")

customers = pd.read_csv(os.path.join(DATA_DIR, "olist_customers_dataset.csv"),
                        usecols=["customer_id", "customer_zip_code_prefix"])
sellers = pd.read_csv(os.path.join(DATA_DIR, "olist_sellers_dataset.csv"),
                      usecols=["seller_id", "seller_zip_code_prefix"])
items = pd.read_csv(os.path.join(DATA_DIR, "olist_order_items_dataset.csv"),
                    usecols=["order_id", "product_id"]).drop_duplicates("order_id")
products = pd.read_csv(os.path.join(DATA_DIR, "olist_products_dataset.csv"),
                       usecols=["product_id", "product_category_name", "product_photos_qty"])

df = df.merge(orders[["order_id", "estimated_delivery_days", "order_hour"]], on="order_id", how="left")
df = df.merge(customers, on="customer_id", how="left")
df = df.merge(sellers, on="seller_id", how="left")
df = df.merge(items, on="order_id", how="left")
df = df.merge(products, on="product_id", how="left")

# Haversine distance (km)
def haversine_vec(lat1, lon1, lat2, lon2):
    r = 6371.0
    dlat = np.radians(lat2 - lat1)
    dlon = np.radians(lon2 - lon1)
    a = np.sin(dlat / 2.0) ** 2 + np.cos(np.radians(lat1)) * np.cos(np.radians(lat2)) * np.sin(dlon / 2.0) ** 2
    return 2.0 * r * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))

c_lat = df["customer_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lat", np.nan))
c_lng = df["customer_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lng", np.nan))
s_lat = df["seller_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lat", np.nan))
s_lng = df["seller_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lng", np.nan))
dist = haversine_vec(c_lat.values, c_lng.values, s_lat.values, s_lng.values)

# Train/Val/Test chronological split
n = len(df)
tr_end, va_end = int(n * 0.60), int(n * 0.80)
dist_med = np.nanmedian(dist[:tr_end])
df["distance_km"] = np.where(np.isnan(dist), dist_med, dist)
df["freight_per_kg"] = df["freight_value"] / np.maximum(df["product_weight_g"] / 1000.0, 0.1)
df["product_photos_qty"] = df["product_photos_qty"].fillna(1.0)
df["est_days_per_100km"] = df["estimated_delivery_days"] / np.maximum(df["distance_km"] / 100.0, 0.5)

# Train-only smoothed target encoding for product_category_name & customer_state
for target_col in ["rto_label", "adverse_label"]:
    global_mean = df[target_col].iloc[:tr_end].mean()
    cat_stats = df.iloc[:tr_end].groupby("product_category_name")[target_col].agg(["count", "sum"])
    cat_map = ((cat_stats["sum"] + 20.0 * global_mean) / (cat_stats["count"] + 20.0)).to_dict()
    df[f"cat_risk_{target_col}"] = df["product_category_name"].map(cat_map).fillna(global_mean)

    st_stats = df.iloc[:tr_end].groupby("customer_state")[target_col].agg(["count", "sum"])
    st_map = ((st_stats["sum"] + 20.0 * global_mean) / (st_stats["count"] + 20.0)).to_dict()
    df[f"state_risk_{target_col}"] = df["customer_state"].map(st_map).fillna(global_mean)

BASE_FEATS = [
    "is_cod", "order_value", "order_value_bucket", "freight_ratio", "item_count", "installments",
    "product_weight_g", "product_volume_cm3", "is_weekend", "is_festive_season", "pin_tier",
    "same_state_seller", "internet_penetration", "mobile_penetration", "cod_risk_score",
    "electricity_access", "is_first_order", "prev_rto_count", "prior_low_review_count",
    "seller_prior_orders", "seller_prior_cancel_rate", "seller_prior_late_rate",
]

for target_col in ["rto_label", "adverse_label"]:
    feats = BASE_FEATS + [
        "estimated_delivery_days", "order_hour", "distance_km", "freight_per_kg",
        "product_photos_qty", "est_days_per_100km", f"cat_risk_{target_col}", f"state_risk_{target_col}",
    ]
    X_tr, y_tr = df.iloc[:tr_end][feats], df.iloc[:tr_end][target_col].values
    X_va, y_va = df.iloc[tr_end:va_end][feats], df.iloc[tr_end:va_end][target_col].values
    X_te, y_te = df.iloc[va_end:][feats], df.iloc[va_end:][target_col].values

    lr = Pipeline([("sc", StandardScaler()), ("clf", LogisticRegression(C=0.2, max_iter=1000, random_state=42))])
    lr.fit(X_tr, y_tr)
    p_lr = lr.predict_proba(X_te)[:, 1]

    # Unweighted (no 220x overfitting!) LightGBM + XGBoost + Isotonic calibration
    lgb = LGBMClassifier(n_estimators=300, max_depth=5, learning_rate=0.03, num_leaves=23,
                         min_child_samples=80, subsample=0.8, colsample_bytree=0.8, random_state=42, verbose=-1, n_jobs=4)
    lgb.fit(X_tr, y_tr)
    cal_lgb = CalibratedClassifierCV(FrozenEstimator(lgb), method="isotonic")
    cal_lgb.fit(X_va, y_va)
    p_lgb = cal_lgb.predict_proba(X_te)[:, 1]

    xgb = XGBClassifier(n_estimators=300, max_depth=4, learning_rate=0.03, min_child_weight=50,
                        subsample=0.8, colsample_bytree=0.8, random_state=42, eval_metric="logloss", n_jobs=4)
    xgb.fit(X_tr, y_tr)
    cal_xgb = CalibratedClassifierCV(FrozenEstimator(xgb), method="isotonic")
    cal_xgb.fit(X_va, y_va)
    p_xgb = cal_xgb.predict_proba(X_te)[:, 1]

    p_ens = 0.25 * p_lr + 0.40 * p_lgb + 0.35 * p_xgb

    print(f"\n=== RICHER PIPELINE: {target_col} (Test pos={y_te.mean():.3%}) ===")
    for name, p in [("LR (L2, C=0.2)", p_lr), ("LightGBM + Isotonic", p_lgb), ("XGBoost + Isotonic", p_xgb), ("Blend (LR+LGB+XGB)", p_ens)]:
        auc = roc_auc_score(y_te, p)
        pr = average_precision_score(y_te, p)
        p10 = precision_at_top_k(y_te, p, 0.10)
        ece = expected_calibration_error(y_te, p)
        print(f"  {name:<22} AUC={auc:.4f} | PR-AUC={pr:.4f} | P@10%={p10:.4f} | ECE={ece:.4f}")
