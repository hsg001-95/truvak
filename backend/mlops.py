"""
Workstream 3: Model Registry, Drift Monitoring (PSI & Calibration), and Shadow Mode.

Provides:
1. ModelRegistry: file-backed versioned registry (champion / shadow / archived)
   with atomic promote & rollback.
2. DriftMonitor: tracks live score distribution, feature means, flag rates by PIN tier,
   and Population Stability Index (PSI) against baseline distributions.
"""

from collections import deque
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional
import numpy as np


DEFAULT_REGISTRY_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "ml",
    "model_registry.json",
)


def compute_psi(expected: np.ndarray, actual: np.ndarray, bins: int = 10) -> float:
    """Compute Population Stability Index (PSI) between expected and actual 1D arrays."""
    if len(expected) == 0 or len(actual) == 0:
        return 0.0
    eps = 1e-4
    quantiles = np.linspace(0.0, 1.0, bins + 1)
    edges = np.unique(np.quantile(expected, quantiles))
    if len(edges) < 2:
        return 0.0
    edges[0] = -np.inf
    edges[-1] = np.inf
    exp_counts, _ = np.histogram(expected, bins=edges)
    act_counts, _ = np.histogram(actual, bins=edges)
    exp_pct = np.clip(exp_counts / max(len(expected), 1), eps, 1.0)
    act_pct = np.clip(act_counts / max(len(actual), 1), eps, 1.0)
    return float(np.sum((act_pct - exp_pct) * np.log(act_pct / exp_pct)))


class ModelRegistry:
    """Thread-safe JSON-backed model registry supporting promote, shadow, and rollback."""

    def __init__(self, path: str = DEFAULT_REGISTRY_PATH):
        self.path = path
        self._lock = threading.RLock()
        self._ensure_initialized()

    def _ensure_initialized(self) -> None:
        with self._lock:
            if os.path.exists(self.path):
                return
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            initial = {
                "champion": "rto_model_v2",
                "shadow": None,
                "models": {
                    "rto_model_v1": {
                        "version": "rto_model_v1",
                        "artifact_path": "ml/rto_model_v1.pkl",
                        "data_snapshot": "data/synthetic_rto.csv",
                        "status": "archived",
                        "thresholds": {"block_cod": 35.0, "warn": 52.0},
                        "metrics": {"ROC_AUC": 0.754, "PR_AUC": 0.314, "ECE": 0.319},
                        "registered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    },
                    "rto_model_v2": {
                        "version": "rto_model_v2",
                        "artifact_path": "ml/rto_model_v2.pkl",
                        "data_snapshot": "data/olist (temporal 60/20/20)",
                        "status": "champion",
                        "thresholds": {"block_cod": 35.0, "warn": 52.0},
                        "metrics": {"ROC_AUC": 0.5543, "PR_AUC": 0.1617, "ECE": 0.0506},
                        "registered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    },
                },
            }
            self._save(initial)

    def _load(self) -> Dict[str, Any]:
        with open(self.path, "r") as f:
            return json.load(f)

    def _save(self, data: Dict[str, Any]) -> None:
        with open(self.path, "w") as f:
            json.dump(data, f, indent=2)

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            return self._load()

    def register_model(
        self,
        version: str,
        artifact_path: str,
        data_snapshot: str,
        metrics: Dict[str, float],
        thresholds: Optional[Dict[str, float]] = None,
        status: str = "challenger",
    ) -> Dict[str, Any]:
        with self._lock:
            state = self._load()
            entry = {
                "version": version,
                "artifact_path": artifact_path,
                "data_snapshot": data_snapshot,
                "status": status,
                "thresholds": thresholds or {"block_cod": 35.0, "warn": 52.0},
                "metrics": metrics,
                "registered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            state["models"][version] = entry
            if status == "shadow":
                state["shadow"] = version
            self._save(state)
            return entry

    def promote(self, version: str) -> Dict[str, Any]:
        with self._lock:
            state = self._load()
            if version not in state["models"]:
                raise KeyError(f"Unknown model version: {version}")
            old_champ = state.get("champion")
            if old_champ and old_champ in state["models"] and old_champ != version:
                state["models"][old_champ]["status"] = "archived"
            if state.get("shadow") == version:
                state["shadow"] = None
            state["champion"] = version
            state["models"][version]["status"] = "champion"
            self._save(state)
            return state

    def rollback(self, target_version: str) -> Dict[str, Any]:
        return self.promote(target_version)


class DriftMonitor:
    """In-memory sliding-window monitor for score drift, feature drift, and tier flag rates."""

    def __init__(self, window_size: int = 5000, baseline_probs: Optional[np.ndarray] = None):
        self._lock = threading.RLock()
        self._events: deque = deque(maxlen=window_size)
        # Baseline score distribution (e.g. calibrated validation probs ~ Beta(1.5, 9.5))
        rng = np.random.default_rng(42)
        self.baseline_probs = baseline_probs if baseline_probs is not None else rng.beta(1.5, 9.5, size=1000)

    def record(
        self,
        *,
        order_id: str,
        model_version: str,
        rto_prob: float,
        pin_tier: int,
        is_cod: int,
        order_value: float,
        recommended_action: str,
        shadow_prob: Optional[float] = None,
    ) -> None:
        with self._lock:
            self._events.append({
                "order_id": order_id,
                "model_version": model_version,
                "rto_prob": float(rto_prob),
                "pin_tier": int(pin_tier),
                "is_cod": int(is_cod),
                "order_value": float(order_value),
                "flagged": int(recommended_action != "approve"),
                "shadow_prob": float(shadow_prob) if shadow_prob is not None else None,
            })

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            n = len(self._events)
            if n == 0:
                return {
                    "window_count": 0,
                    "score_psi": 0.0,
                    "drift_status": "NO_DATA",
                    "mean_pred_prob": 0.0,
                    "cod_share": 0.0,
                    "mean_order_value": 0.0,
                    "flag_rate_by_tier": {},
                    "shadow_comparisons": 0,
                    "shadow_mean_abs_diff": None,
                }

            probs = np.array([e["rto_prob"] for e in self._events])
            psi = compute_psi(self.baseline_probs, probs, bins=10)
            drift_status = "OK" if psi < 0.10 else ("MODERATE_DRIFT" if psi < 0.25 else "HIGH_DRIFT")

            tier_stats = {}
            for t in [1, 2, 3]:
                sub = [e for e in self._events if e["pin_tier"] == t]
                if sub:
                    tier_stats[f"tier_{t}"] = {
                        "count": len(sub),
                        "flag_rate": round(float(np.mean([x["flagged"] for x in sub])), 4),
                        "mean_prob": round(float(np.mean([x["rto_prob"] for x in sub])), 4),
                    }

            shadow_diffs = [
                abs(e["rto_prob"] - e["shadow_prob"])
                for e in self._events if e["shadow_prob"] is not None
            ]

            return {
                "window_count": n,
                "score_psi": round(psi, 4),
                "drift_status": drift_status,
                "mean_pred_prob": round(float(np.mean(probs)), 4),
                "cod_share": round(float(np.mean([e["is_cod"] for e in self._events])), 4),
                "mean_order_value": round(float(np.mean([e["order_value"] for e in self._events])), 2),
                "flag_rate_by_tier": tier_stats,
                "shadow_comparisons": len(shadow_diffs),
                "shadow_mean_abs_diff": round(float(np.mean(shadow_diffs)), 4) if shadow_diffs else None,
            }
