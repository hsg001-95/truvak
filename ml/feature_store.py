"""
Shared Feature Store for Truvak Order-Completion (RTO) Risk Scoring.

Single source of truth for feature definitions, bucketization, Census lookup,
and SHAP reason-code formatting used identically in offline training and
online FastAPI serving to prevent train/serve skew.
"""

from typing import Dict, List, Optional
import numpy as np
import pandas as pd

FEATURE_COLUMNS_V2: List[str] = [
    # Order / Payment / Logistics
    "is_cod",
    "order_value",
    "order_value_bucket",
    "freight_ratio",
    "item_count",
    "installments",
    "product_weight_g",
    "product_volume_cm3",
    # Temporal
    "is_weekend",
    "is_festive_season",
    # Geography & Census Socioeconomic
    "pin_tier",
    "same_state_seller",
    "internet_penetration",
    "mobile_penetration",
    "cod_risk_score",
    "electricity_access",
    # Strictly Causal Buyer & Seller History
    "is_first_order",
    "prev_rto_count",
    "prior_low_review_count",
    "seller_prior_orders",
    "seller_prior_cancel_rate",
    "seller_prior_late_rate",
]

NATIONAL_CENSUS_FALLBACK: Dict[str, float] = {
    "rbi_tier": 2,
    "internet_penetration": 0.0083,
    "mobile_penetration": 0.3861,
    "electricity_access": 0.5105,
    "urban_ratio": 0.2098,
    "cod_risk_score": 0.7903,
}

DEFAULT_PRODUCT_WEIGHT_G = 700.0
DEFAULT_PRODUCT_VOLUME_CM3 = 4000.0
DEFAULT_SELLER_PRIOR_CANCEL_RATE = 0.005
DEFAULT_SELLER_PRIOR_LATE_RATE = 0.08
DEFAULT_ESTIMATED_DELIVERY_DAYS = 14.0
DEFAULT_DISTANCE_KM = 500.0
DEFAULT_ORDER_HOUR = 14
DEFAULT_PRODUCT_PHOTOS_QTY = 2.0
DEFAULT_CAT_RISK = 0.135
DEFAULT_STATE_RISK = 0.135

FEATURE_COLUMNS_V3: List[str] = FEATURE_COLUMNS_V2 + [
    "estimated_delivery_days",
    "order_hour",
    "distance_km",
    "freight_per_kg",
    "product_photos_qty",
    "est_days_per_100km",
    "cat_risk",
    "state_risk",
]


def compute_order_value_bucket(order_value: float) -> int:
    """Map order value into discrete buckets 1..5 consistently."""
    v = float(order_value)
    if v <= 50:
        return 1
    if v <= 100:
        return 2
    if v <= 200:
        return 3
    if v <= 500:
        return 4
    return 5


def compute_freight_ratio(freight_value: float, order_value: float) -> float:
    """Compute freight-to-order-value ratio, safely bounded."""
    denom = max(float(order_value), 1.0)
    return float(np.clip(float(freight_value) / denom, 0.0, 2.0))


def bayesian_smoothed_rate(prior_events: float, prior_total: float, global_prior: float, alpha: float = 10.0) -> float:
    """Compute Bayesian-smoothed historical rate using strictly prior counts."""
    return float((prior_events + alpha * global_prior) / (prior_total + alpha))


def build_serving_feature_row(
    *,
    is_cod: int,
    order_value: float,
    item_count: int,
    installments: int,
    is_weekend: int,
    is_festive_season: int,
    pin_tier: int,
    census_features: Optional[Dict[str, float]] = None,
    freight_ratio: Optional[float] = None,
    product_weight_g: Optional[float] = None,
    product_volume_cm3: Optional[float] = None,
    same_state_seller: int = 0,
    is_first_order: int = 1,
    prev_rto_count: int = 0,
    prior_low_review_count: int = 0,
    seller_prior_orders: int = 0,
    seller_prior_cancel_rate: float = DEFAULT_SELLER_PRIOR_CANCEL_RATE,
    seller_prior_late_rate: float = DEFAULT_SELLER_PRIOR_LATE_RATE,
) -> pd.DataFrame:
    """Construct a single-row DataFrame matching FEATURE_COLUMNS_V2 for serving."""
    cf = census_features or NATIONAL_CENSUS_FALLBACK
    fr = freight_ratio if freight_ratio is not None else float(np.clip(80.0 / max(order_value, 1.0), 0.01, 0.60))

    row = {
        "is_cod": int(is_cod),
        "order_value": float(order_value),
        "order_value_bucket": compute_order_value_bucket(order_value),
        "freight_ratio": float(fr),
        "item_count": int(max(item_count, 1)),
        "installments": int(max(installments, 1)),
        "product_weight_g": float(product_weight_g if product_weight_g is not None else DEFAULT_PRODUCT_WEIGHT_G),
        "product_volume_cm3": float(product_volume_cm3 if product_volume_cm3 is not None else DEFAULT_PRODUCT_VOLUME_CM3),
        "is_weekend": int(is_weekend),
        "is_festive_season": int(is_festive_season),
        "pin_tier": int(pin_tier),
        "same_state_seller": int(same_state_seller),
        "internet_penetration": float(cf.get("internet_penetration", NATIONAL_CENSUS_FALLBACK["internet_penetration"])),
        "mobile_penetration": float(cf.get("mobile_penetration", NATIONAL_CENSUS_FALLBACK["mobile_penetration"])),
        "cod_risk_score": float(cf.get("cod_risk_score", NATIONAL_CENSUS_FALLBACK["cod_risk_score"])),
        "electricity_access": float(cf.get("electricity_access", NATIONAL_CENSUS_FALLBACK["electricity_access"])),
        "is_first_order": int(is_first_order),
        "prev_rto_count": int(prev_rto_count),
        "prior_low_review_count": int(prior_low_review_count),
        "seller_prior_orders": int(seller_prior_orders),
        "seller_prior_cancel_rate": float(seller_prior_cancel_rate),
        "seller_prior_late_rate": float(seller_prior_late_rate),
    }
    return pd.DataFrame([row])[FEATURE_COLUMNS_V2]


def build_serving_feature_row_v3(
    *,
    is_cod: int,
    order_value: float,
    item_count: int,
    installments: int,
    is_weekend: int,
    is_festive_season: int,
    pin_tier: int,
    census_features: Optional[Dict[str, float]] = None,
    freight_ratio: Optional[float] = None,
    product_weight_g: Optional[float] = None,
    product_volume_cm3: Optional[float] = None,
    same_state_seller: int = 0,
    is_first_order: int = 1,
    prev_rto_count: int = 0,
    prior_low_review_count: int = 0,
    seller_prior_orders: int = 0,
    seller_prior_cancel_rate: float = DEFAULT_SELLER_PRIOR_CANCEL_RATE,
    seller_prior_late_rate: float = DEFAULT_SELLER_PRIOR_LATE_RATE,
    estimated_delivery_days: float = DEFAULT_ESTIMATED_DELIVERY_DAYS,
    order_hour: int = DEFAULT_ORDER_HOUR,
    distance_km: float = DEFAULT_DISTANCE_KM,
    product_photos_qty: float = DEFAULT_PRODUCT_PHOTOS_QTY,
    cat_risk: float = DEFAULT_CAT_RISK,
    state_risk: float = DEFAULT_STATE_RISK,
) -> pd.DataFrame:
    """Construct a single-row DataFrame matching FEATURE_COLUMNS_V3 for serving."""
    base = build_serving_feature_row(
        is_cod=is_cod,
        order_value=order_value,
        item_count=item_count,
        installments=installments,
        is_weekend=is_weekend,
        is_festive_season=is_festive_season,
        pin_tier=pin_tier,
        census_features=census_features,
        freight_ratio=freight_ratio,
        product_weight_g=product_weight_g,
        product_volume_cm3=product_volume_cm3,
        same_state_seller=same_state_seller,
        is_first_order=is_first_order,
        prev_rto_count=prev_rto_count,
        prior_low_review_count=prior_low_review_count,
        seller_prior_orders=seller_prior_orders,
        seller_prior_cancel_rate=seller_prior_cancel_rate,
        seller_prior_late_rate=seller_prior_late_rate,
    )
    row = base.iloc[0].to_dict()
    pw_kg = max(float(row["product_weight_g"]) / 1000.0, 0.1)
    freight_val = float(row["freight_ratio"]) * max(float(order_value), 1.0)
    dist = max(float(distance_km), 0.0)
    est_days = max(float(estimated_delivery_days), 1.0)

    row.update({
        "estimated_delivery_days": est_days,
        "order_hour": int(order_hour),
        "distance_km": dist,
        "freight_per_kg": float(freight_val / pw_kg),
        "product_photos_qty": float(product_photos_qty),
        "est_days_per_100km": float(est_days / max(dist / 100.0, 0.5)),
        "cat_risk": float(cat_risk),
        "state_risk": float(state_risk),
    })
    return pd.DataFrame([row])[FEATURE_COLUMNS_V3]


def format_shap_reason(feature: str, shap_val: float, val: float) -> str:
    """Convert a feature name, SHAP contribution, and feature value into a merchant-readable reason."""
    direction = "increases" if shap_val > 0 else "reduces"
    labels = {
        "is_cod": f"COD payment ({'yes' if val >= 1 else 'no'}) {direction} non-completion risk",
        "order_value": f"Order value ({val:,.0f}) {direction} risk",
        "order_value_bucket": f"Order value tier ({int(val)}) {direction} risk",
        "freight_ratio": f"Freight-to-value ratio ({val:.2f}) {direction} risk",
        "item_count": f"Item count ({int(val)}) {direction} risk",
        "installments": f"Installments ({int(val)}) {direction} risk",
        "product_weight_g": f"Product weight ({val:,.0f}g) {direction} risk",
        "product_volume_cm3": f"Package volume ({val:,.0f} cm³) {direction} risk",
        "is_weekend": f"Weekend order ({'yes' if val >= 1 else 'no'}) {direction} risk",
        "is_festive_season": f"Festive season ({'yes' if val >= 1 else 'no'}) {direction} risk",
        "pin_tier": f"PIN Tier {int(val)} geography {direction} risk",
        "same_state_seller": f"{'Intra-state' if val >= 1 else 'Inter-state'} shipping {direction} risk",
        "internet_penetration": f"District internet penetration ({val:.1%}) {direction} risk",
        "mobile_penetration": f"District mobile penetration ({val:.1%}) {direction} risk",
        "cod_risk_score": f"District socioeconomic COD risk ({val:.2f}) {direction} risk",
        "electricity_access": f"District electricity access ({val:.1%}) {direction} risk",
        "is_first_order": f"{'First-time' if val >= 1 else 'Repeat'} buyer {direction} risk",
        "prev_rto_count": f"Buyer prior non-completions ({int(val)}) {direction} risk",
        "prior_low_review_count": f"Buyer prior low reviews ({int(val)}) {direction} risk",
        "seller_prior_orders": f"Seller order history ({int(val)} prior) {direction} risk",
        "seller_prior_cancel_rate": f"Seller historical non-completion rate ({val:.1%}) {direction} risk",
        "seller_prior_late_rate": f"Seller historical late-delivery rate ({val:.1%}) {direction} risk",
        "estimated_delivery_days": f"Estimated delivery lead time ({val:.1f} days) {direction} risk",
        "order_hour": f"Order hour ({int(val)}:00) {direction} risk",
        "distance_km": f"Seller-to-buyer distance ({val:,.0f} km) {direction} risk",
        "freight_per_kg": f"Freight per kg ({val:.1f}) {direction} risk",
        "product_photos_qty": f"Product listing photos ({int(val)}) {direction} risk",
        "est_days_per_100km": f"Delivery SLA buffer ({val:.2f} days/100km) {direction} risk",
        "cat_risk": f"Category historical risk ({val:.1%}) {direction} risk",
        "state_risk": f"Destination state risk ({val:.1%}) {direction} risk",
    }
    return labels.get(feature, f"{feature}={val:.2f} {direction} risk")


def extract_top_shap_reasons(
    shap_values_row: np.ndarray,
    feature_row: pd.DataFrame,
    top_k: int = 3,
    positive_only: bool = False,
) -> List[Dict[str, object]]:
    """Return top-k SHAP reason codes sorted by absolute contribution (or positive risk contribution)."""
    vals = feature_row.iloc[0].to_dict()
    cols = list(feature_row.columns)
    items = []
    for idx, feat in enumerate(cols):
        sv = float(shap_values_row[idx])
        if positive_only and sv <= 0:
            continue
        items.append({
            "feature": feat,
            "shap_value": round(sv, 4),
            "feature_value": round(float(vals[feat]), 4),
            "reason": format_shap_reason(feat, sv, float(vals[feat])),
        })
    items.sort(key=lambda x: abs(x["shap_value"]), reverse=True)
    return items[:top_k]


class CalibratedBlendModel:
    """Weighted probability blend of calibrated LR, LightGBM, and XGBoost."""

    def __init__(self, models_and_weights):
        self.models_and_weights = models_and_weights

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        pos_prob = np.zeros(len(X), dtype=float)
        for model, w in self.models_and_weights:
            pos_prob += float(w) * model.predict_proba(X)[:, 1]
        pos_prob = np.clip(pos_prob, 0.0, 1.0)
        return np.column_stack([1.0 - pos_prob, pos_prob])
