"""
Truvak v4 Checkout-Intent Features (C-01..C-04) & Brazil-to-India Domain Adaptation.

Implements:
- C-01..C-04: prepaid_failed_then_cod, payment_attempt_count, checkout_dwell_seconds
  (winsorized), cart_edit_count, with explicit missingness indicator (R-F3)
- Olist -> India Domain Adaptation:
  Reports Olist-trained zero-shot vs India-adapted (prior-score feature + residual CatBoost)
  separately (per Methodology & R-E6).
"""

import json
import os
import sys
import warnings
import numpy as np
import pandas as pd

from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator
from sklearn.metrics import roc_auc_score, average_precision_score
from catboost import CatBoostClassifier

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ml.train_real_v4 import OUT_DIR, SEED, USE_GPU, CB_TASK_TYPE, expected_calibration_error


def extract_checkout_intent_features(events: list = None) -> dict:
    """
    Compute C-01..C-04 from checkout event sequence for a single order.
    If events are missing/empty, sets `checkout_events_missing = 1` (R-F3).
    """
    if not events:
        return {
            "prepaid_failed_then_cod": 0,
            "payment_attempt_count": 1,
            "checkout_dwell_seconds": 0.0,
            "cart_edit_count": 0,
            "checkout_events_missing": 1,
        }

    failed_prepaid = False
    cod_after_fail = False
    attempts = 0
    edits = 0
    timestamps = []

    for ev in events:
        etype = str(ev.get("event_type", "")).lower()
        method = str(ev.get("payment_method", "")).lower()
        ts = ev.get("event_at_sec")
        if ts is not None:
            timestamps.append(float(ts))
        if etype in {"payment_attempt", "payment_failed"}:
            attempts += 1
        if etype == "payment_failed" and method not in {"cod", "cash", "boleto"}:
            failed_prepaid = True
        if etype == "cod_selected" and failed_prepaid:
            cod_after_fail = True
        if etype == "cart_edit":
            edits += 1

    dwell = (max(timestamps) - min(timestamps)) if len(timestamps) >= 2 else 0.0
    dwell_winsorized = float(np.clip(dwell, 0.0, 1800.0))

    return {
        "prepaid_failed_then_cod": int(cod_after_fail),
        "payment_attempt_count": max(attempts, 1),
        "checkout_dwell_seconds": round(dwell_winsorized, 2),
        "cart_edit_count": edits,
        "checkout_events_missing": 0,
    }


def adapt_olist_to_india(
    X_olist_tr: pd.DataFrame,
    y_olist_tr: np.ndarray,
    X_india_tr: pd.DataFrame,
    y_india_tr: np.ndarray,
    X_india_va: pd.DataFrame,
    y_india_va: np.ndarray,
    X_india_te: pd.DataFrame,
    y_india_te: np.ndarray,
) -> dict:
    """
    Compare Olist zero-shot vs India-adapted (prior-score + CatBoost) on shared features.
    """
    shared_cols = [c for c in X_olist_tr.columns if c in X_india_tr.columns]
    cb_kw = dict(iterations=300, depth=5, learning_rate=0.04, random_seed=SEED, verbose=0, task_type=CB_TASK_TYPE)
    if not USE_GPU:
        cb_kw["thread_count"] = 4

    olist_model = CatBoostClassifier(**cb_kw).fit(X_olist_tr[shared_cols], y_olist_tr)
    p_zero = olist_model.predict_proba(X_india_te[shared_cols])[:, 1]

    # Prior-logit domain adaptation on India train/val
    def add_prior(X_in):
        p = np.clip(olist_model.predict_proba(X_in[shared_cols])[:, 1], 1e-5, 1.0 - 1e-5)
        out = X_in.copy()
        out["olist_prior_logit"] = np.log(p / (1.0 - p))
        return out

    X_ind_tr_p = add_prior(X_india_tr)
    X_ind_va_p = add_prior(X_india_va)
    X_ind_te_p = add_prior(X_india_te)

    adapted_model = CatBoostClassifier(**cb_kw).fit(X_ind_tr_p, y_india_tr)
    cal_adapted = CalibratedClassifierCV(FrozenEstimator(adapted_model), method="isotonic").fit(X_ind_va_p, y_india_va)
    p_adapt = cal_adapted.predict_proba(X_ind_te_p)[:, 1]

    return {
        "olist_zero_shot": {
            "ROC_AUC": round(float(roc_auc_score(y_india_te, p_zero)), 4),
            "PR_AUC": round(float(average_precision_score(y_india_te, p_zero)), 4),
            "ECE": round(expected_calibration_error(y_india_te, p_zero), 4),
        },
        "india_adapted": {
            "ROC_AUC": round(float(roc_auc_score(y_india_te, p_adapt)), 4),
            "PR_AUC": round(float(average_precision_score(y_india_te, p_adapt)), 4),
            "ECE": round(expected_calibration_error(y_india_te, p_adapt), 4),
        },
    }
