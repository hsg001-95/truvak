"""
Truvak v4 Point-in-Time (As-Of) Feature Engine.

Implements:
- R-L2: Outcome maturity (only outcomes with outcome_at <= t contribute)
- FR-1 / H-01..H-05: 7/30/90-day Exponential Moving Average (EMA) rates
  with parent-prior shrinkage and effective sample size (*_eff_n)
- R-F3: Explicit missingness indicators (no silent zero-filling)
"""

import heapq
import json
import os
from typing import Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("TRUVAK_DATA_DIR", os.path.join(ROOT, "data", "olist"))

HALF_LIVES_DAYS = (7.0, 30.0, 90.0)


def compute_asof_ema_features(
    timestamps_sec: np.ndarray,
    outcome_at_sec: np.ndarray,
    entities: np.ndarray,
    targets: np.ndarray,
    half_lives: Tuple[float, ...] = (7.0, 30.0, 90.0),
    prior_rate: float = 0.05,
    shrinkage_k: float = 20.0,
    prefix: str = "entity",
) -> pd.DataFrame:
    """
    Compute exact point-in-time EMA rates and effective sample sizes (*_eff_n)
    using a min-heap of matured outcomes (outcome_at_sec <= timestamps_sec[i]).

    Inputs MUST be sorted in non-decreasing order of `timestamps_sec`.
    """
    n = len(timestamps_sec)
    hl_sec = [h * 86400.0 for h in half_lives]
    num_h = len(half_lives)

    # State per entity: {entity: [last_t, [sum_w_0, ...], [sum_wy_0, ...]]}
    state: Dict[object, List] = {}
    # Min-heap of (outcome_at_sec, entity, target_val)
    pending_heap: List[Tuple[float, object, float]] = []

    out_rates = {h: np.full(n, prior_rate, dtype=float) for h in half_lives}
    out_eff_n = {h: np.zeros(n, dtype=float) for h in half_lives}

    for i in range(n):
        t_now = float(timestamps_sec[i])

        # Pop all outcomes that have matured by t_now
        while pending_heap and pending_heap[0][0] <= t_now:
            t_mat, ent, y_val = heapq.heappop(pending_heap)
            if ent not in state:
                state[ent] = [t_mat, [1.0] * num_h, [float(y_val)] * num_h]
            else:
                st = state[ent]
                dt = max(t_mat - st[0], 0.0)
                for j in range(num_h):
                    decay = 0.5 ** (dt / hl_sec[j])
                    st[1][j] = st[1][j] * decay + 1.0
                    st[2][j] = st[2][j] * decay + float(y_val)
                st[0] = t_mat

        # Query as-of state at t_now for current entity
        ent_cur = entities[i]
        if ent_cur in state:
            st = state[ent_cur]
            dt_now = max(t_now - st[0], 0.0)
            for j, h in enumerate(half_lives):
                decay = 0.5 ** (dt_now / hl_sec[j])
                w_eff = st[1][j] * decay
                wy_eff = st[2][j] * decay
                out_eff_n[h][i] = w_eff
                out_rates[h][i] = (wy_eff + shrinkage_k * prior_rate) / (w_eff + shrinkage_k)

        # Push current order's outcome into pending heap (only if valid outcome_at)
        t_out = float(outcome_at_sec[i])
        if np.isfinite(t_out) and t_out >= t_now:
            heapq.heappush(pending_heap, (t_out, ent_cur, float(targets[i])))

    cols = {}
    for h in half_lives:
        h_int = int(h)
        cols[f"{prefix}_ema_{h_int}d"] = out_rates[h]
        cols[f"{prefix}_eff_n_{h_int}d"] = out_eff_n[h]
    return pd.DataFrame(cols)


def haversine_vec(lat1, lon1, lat2, lon2):
    r = 6371.0
    dlat = np.radians(lat2 - lat1)
    dlon = np.radians(lon2 - lon1)
    a = np.sin(dlat / 2.0) ** 2 + np.cos(np.radians(lat1)) * np.cos(np.radians(lat2)) * np.sin(dlon / 2.0) ** 2
    return 2.0 * r * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def build_v4_olist_dataset() -> pd.DataFrame:
    """
    Build the v4 Olist dataset with:
    - Maturity timestamps (outcome_at, review_matured_at)
    - Explicit missingness indicators (R-F3)
    - 7/30/90d EMA features for seller, PIN tier, and category (H-01..H-05)
    - Strictly causal buyer history (matured outcomes only)
    """
    orders = pd.read_csv(os.path.join(DATA_DIR, "olist_orders_dataset.csv"))
    payments = pd.read_csv(os.path.join(DATA_DIR, "olist_order_payments_dataset.csv"))
    items = pd.read_csv(os.path.join(DATA_DIR, "olist_order_items_dataset.csv"))
    customers = pd.read_csv(os.path.join(DATA_DIR, "olist_customers_dataset.csv"))
    reviews = pd.read_csv(os.path.join(DATA_DIR, "olist_order_reviews_dataset.csv"))
    products = pd.read_csv(os.path.join(DATA_DIR, "olist_products_dataset.csv"))
    sellers = pd.read_csv(os.path.join(DATA_DIR, "olist_sellers_dataset.csv"))
    geo = pd.read_csv(
        os.path.join(DATA_DIR, "olist_geolocation_dataset.csv"),
        usecols=["geolocation_zip_code_prefix", "geolocation_lat", "geolocation_lng"],
    )

    with open(os.path.join(ROOT, "data", "pin_feature_map.json")) as f:
        pin_feature_map = json.load(f)

    # Resolved statuses only (R-D5)
    df = orders[orders["order_status"].isin(["delivered", "canceled", "unavailable"])].copy()
    df["order_purchase_timestamp"] = pd.to_datetime(df["order_purchase_timestamp"])
    df["delivered_ts"] = pd.to_datetime(df["order_delivered_customer_date"], errors="coerce")
    df["estimated_ts"] = pd.to_datetime(df["order_estimated_delivery_date"], errors="coerce")

    df["non_completion"] = df["order_status"].isin(["canceled", "unavailable"]).astype(int)
    df["is_late_delivery"] = (
        (df["order_status"] == "delivered")
        & df["delivered_ts"].notna()
        & df["estimated_ts"].notna()
        & (df["delivered_ts"] > df["estimated_ts"])
    ).astype(int)

    # Outcome maturity timestamp: delivery date for delivered, else purchase + 14d (conservative bound)
    fallback_mat = df["order_purchase_timestamp"] + pd.Timedelta(days=14)
    df["outcome_at"] = df["delivered_ts"].fillna(fallback_mat)
    # Ensure outcome_at >= order_purchase_timestamp
    df["outcome_at"] = df[["outcome_at", "order_purchase_timestamp"]].max(axis=1)

    df["estimated_delivery_days"] = (
        (df["estimated_ts"] - df["order_purchase_timestamp"]).dt.total_seconds() / 86400.0
    ).clip(1.0, 90.0)
    df["order_hour"] = df["order_purchase_timestamp"].dt.hour
    df["is_weekend"] = (df["order_purchase_timestamp"].dt.day_of_week >= 5).astype(int)
    df["is_festive_season"] = df["order_purchase_timestamp"].dt.month.isin([11, 12]).astype(int)

    # Payments
    p_agg = payments.groupby("order_id").agg(
        payment_type=("payment_type", lambda x: x.mode()[0]),
        payment_value=("payment_value", "sum"),
        installments=("payment_installments", "max"),
    ).reset_index()
    p_agg["is_cod"] = (p_agg["payment_type"] == "boleto").astype(int)
    df = df.merge(p_agg, on="order_id", how="inner")

    # Items + Products
    products["product_volume_cm3"] = (
        products["product_length_cm"] * products["product_height_cm"] * products["product_width_cm"]
    )
    items_prod = items.merge(
        products[["product_id", "product_category_name", "product_weight_g", "product_volume_cm3", "product_photos_qty"]],
        on="product_id", how="left",
    )
    i_agg = items_prod.groupby("order_id").agg(
        order_value=("price", "sum"),
        freight_value=("freight_value", "sum"),
        item_count=("order_item_id", "count"),
        seller_id=("seller_id", "first"),
        product_category_name=("product_category_name", "first"),
        product_weight_g=("product_weight_g", "sum"),
        product_volume_cm3=("product_volume_cm3", "sum"),
        product_photos_qty=("product_photos_qty", "first"),
    ).reset_index()
    df = df.merge(i_agg, on="order_id", how="inner")

    # Explicit missingness indicators (R-F3)
    df["product_weight_missing"] = (df["product_weight_g"] <= 0).astype(int)
    df["product_volume_missing"] = (df["product_volume_cm3"] <= 0).astype(int)
    df["product_photos_missing"] = df["product_photos_qty"].isna().astype(int)
    df["product_category_name"] = df["product_category_name"].fillna("unknown")
    df["freight_ratio"] = (df["freight_value"] / df["order_value"].clip(lower=1.0)).clip(0.0, 2.0)
    df["order_value_bucket"] = pd.cut(
        df["order_value"], bins=[-1, 50, 100, 200, 500, 999999], labels=[1, 2, 3, 4, 5]
    ).astype(int)

    # Customers + Sellers + Geo distance
    df = df.merge(customers[["customer_id", "customer_unique_id", "customer_state", "customer_zip_code_prefix"]], on="customer_id", how="left")
    df = df.merge(sellers[["seller_id", "seller_state", "seller_zip_code_prefix"]], on="seller_id", how="left")
    df["same_state_seller"] = (df["customer_state"] == df["seller_state"]).astype(int)

    zip_coords = geo.groupby("geolocation_zip_code_prefix").agg(
        lat=("geolocation_lat", "median"), lng=("geolocation_lng", "median")
    ).to_dict("index")
    c_lat = df["customer_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lat", np.nan))
    c_lng = df["customer_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lng", np.nan))
    s_lat = df["seller_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lat", np.nan))
    s_lng = df["seller_zip_code_prefix"].map(lambda z: zip_coords.get(z, {}).get("lng", np.nan))
    dist = haversine_vec(c_lat.values, c_lng.values, s_lat.values, s_lng.values)
    df["distance_missing"] = np.isnan(dist).astype(int)
    df["distance_km"] = dist

    # PIN tier & Census features
    tier_1 = {"SP", "RJ", "DF", "RS", "PR"}
    tier_2 = {"MG", "SC", "GO", "ES", "BA"}
    df["pin_tier"] = df["customer_state"].apply(lambda s: 1 if s in tier_1 else (2 if s in tier_2 else 3))
    fallback = {"internet_penetration": 0.0083, "mobile_penetration": 0.3861, "cod_risk_score": 0.7903, "electricity_access": 0.5105}
    state_to_pin = {
        "SP": "400001", "RJ": "110001", "DF": "560001", "RS": "400001", "PR": "110001",
        "MG": "226001", "SC": "302001", "GO": "380001", "ES": "411001", "BA": "452001",
    }
    for col in ["internet_penetration", "mobile_penetration", "cod_risk_score", "electricity_access"]:
        df[col] = df["customer_state"].apply(lambda s: pin_feature_map.get(state_to_pin.get(str(s).upper(), "828001"), fallback)[col])

    # Reviews (strictly matured at review_creation_date for causal history only)
    r_agg = reviews.groupby("order_id").agg(
        review_score=("review_score", "mean"),
        review_creation_date=("review_creation_date", "min"),
    ).reset_index()
    df = df.merge(r_agg, on="order_id", how="left")
    df["cur_low_review"] = (df["review_score"] <= 2).astype(float).fillna(0.0)
    df["review_matured_at"] = pd.to_datetime(df["review_creation_date"], errors="coerce").fillna(df["outcome_at"])

    df["composite_adverse"] = (
        (df["non_completion"] == 1) | (df["is_late_delivery"] == 1) | (df["cur_low_review"] == 1)
    ).astype(int)

    # Sort strictly chronologically by purchase timestamp
    df = df.sort_values(["order_purchase_timestamp", "order_id"]).reset_index(drop=True)
    t_sec = df["order_purchase_timestamp"].astype("int64").values / 1e9
    out_sec = df["outcome_at"].astype("int64").values / 1e9
    rev_sec = df["review_matured_at"].astype("int64").values / 1e9

    # Priors from earliest 50% (safe rough prior for EMA shrinkage)
    p_cancel = float(df["non_completion"].iloc[: len(df) // 2].mean())
    p_late = float(df["is_late_delivery"].iloc[: len(df) // 2].mean())
    p_adv = float(df["composite_adverse"].iloc[: len(df) // 2].mean())

    # H-01..H-05: Point-in-time EMA features
    ema_seller_late = compute_asof_ema_features(
        t_sec, out_sec, df["seller_id"].values, df["is_late_delivery"].values,
        half_lives=(7.0, 30.0, 90.0), prior_rate=p_late, shrinkage_k=20.0, prefix="seller_late"
    )
    ema_seller_cancel = compute_asof_ema_features(
        t_sec, out_sec, df["seller_id"].values, df["non_completion"].values,
        half_lives=(7.0, 30.0, 90.0), prior_rate=p_cancel, shrinkage_k=20.0, prefix="seller_cancel"
    )
    ema_pin_tier = compute_asof_ema_features(
        t_sec, out_sec, df["pin_tier"].values, df["non_completion"].values,
        half_lives=(7.0, 30.0, 90.0), prior_rate=p_cancel, shrinkage_k=50.0, prefix="pin_tier_rto"
    )
    ema_cat_adv = compute_asof_ema_features(
        t_sec, out_sec, df["product_category_name"].values, df["composite_adverse"].values,
        half_lives=(30.0, 90.0), prior_rate=p_adv, shrinkage_k=20.0, prefix="cat_adv"
    )

    # B-01..B-03: Strictly causal matured buyer history
    buyer_rto_hist = compute_asof_ema_features(
        t_sec, out_sec, df["customer_unique_id"].values, df["non_completion"].values,
        half_lives=(3650.0,), prior_rate=p_cancel, shrinkage_k=1.0, prefix="buyer_rto"
    )
    buyer_rev_hist = compute_asof_ema_features(
        t_sec, rev_sec, df["customer_unique_id"].values, df["cur_low_review"].values,
        half_lives=(3650.0,), prior_rate=0.10, shrinkage_k=1.0, prefix="buyer_lowrev"
    )
    df["buyer_matured_orders"] = buyer_rto_hist["buyer_rto_eff_n_3650d"]
    df["is_first_order_causal"] = (df["buyer_matured_orders"] < 0.5).astype(int)
    df["buyer_rto_rate_causal"] = buyer_rto_hist["buyer_rto_ema_3650d"]
    df["buyer_lowrev_rate_causal"] = buyer_rev_hist["buyer_lowrev_ema_3650d"]

    df = pd.concat([df, ema_seller_late, ema_seller_cancel, ema_pin_tier, ema_cat_adv], axis=1)
    return df
