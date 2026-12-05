"""
Workstream 5: Fairness Audit, DPDP Privacy Controls, Privacy-Preserving Cross-Seller Signals,
and Customer Appeal Flow.

Language standard: All descriptions refer strictly to Order-Completion (RTO) Risk,
never customer trustworthiness.
"""

import hashlib
import threading
import time
from typing import Any, Dict, List, Optional
import numpy as np


class FairnessAuditor:
    """Computes live PIN-tier flag rates, demographic parity gap, and threshold mitigations."""

    def __init__(self, max_dp_gap: float = 0.20):
        self.max_dp_gap = float(max_dp_gap)

    def audit_from_drift(self, drift_summary: Dict[str, Any]) -> Dict[str, Any]:
        tier_stats = drift_summary.get("flag_rate_by_tier", {})
        if not tier_stats:
            return {
                "status": "NO_DATA",
                "demographic_parity_gap": 0.0,
                "max_allowed_gap": self.max_dp_gap,
                "mitigation_recommended": False,
                "tier_stats": {},
            }

        rates = [v["flag_rate"] for v in tier_stats.values()]
        dp_gap = round(float(max(rates) - min(rates)), 4) if len(rates) >= 2 else 0.0
        mitigation = dp_gap > self.max_dp_gap
        return {
            "status": "ALERT_DP_GAP" if mitigation else "OK",
            "demographic_parity_gap": dp_gap,
            "max_allowed_gap": self.max_dp_gap,
            "mitigation_recommended": mitigation,
            "recommended_action": (
                "Apply per-tier calibration or relax Tier-3 p_verify threshold by +0.05"
                if mitigation else "No threshold adjustment required"
            ),
            "tier_stats": tier_stats,
        }


class CrossSellerPrivacySignal:
    """
    Privacy-preserving cross-seller risk signal.
    Never exposes raw identifiers or single-merchant counts:
    - Requires k >= min_merchants distinct merchants before releasing any signal
    - Adds calibrated Laplace noise (epsilon-DP) to aggregate counts
    - Returns coarse risk band ("INSUFFICIENT_DATA", "LOW", "ELEVATED")
    """

    def __init__(self, min_merchants: int = 3, epsilon: float = 1.0, seed: int = 42):
        self.min_merchants = int(min_merchants)
        self.epsilon = float(epsilon)
        self._rng = np.random.default_rng(seed)
        self._lock = threading.RLock()
        # global_token -> {merchant_id: rto_count}
        self._records: Dict[str, Dict[str, int]] = {}

    @staticmethod
    def global_token(raw_buyer_id: str, pepper: str = "truvak-cross-seller-v1") -> str:
        norm = str(raw_buyer_id).strip().lower()
        return hashlib.sha256(f"{pepper}:{norm}".encode("utf-8")).hexdigest()

    def record_outcome(self, raw_buyer_id: str, merchant_id: str, is_rto: int) -> None:
        tok = self.global_token(raw_buyer_id)
        with self._lock:
            m_map = self._records.setdefault(tok, {})
            m_map[merchant_id] = m_map.get(merchant_id, 0) + int(is_rto)

    def query_signal(self, raw_buyer_id: str) -> Dict[str, Any]:
        tok = self.global_token(raw_buyer_id)
        with self._lock:
            m_map = self._records.get(tok, {})
            n_merchants = len(m_map)
            if n_merchants < self.min_merchants:
                return {
                    "suppressed": True,
                    "reason": f"k-anonymity threshold not met (merchants={n_merchants} < {self.min_merchants})",
                    "risk_band": "INSUFFICIENT_DATA",
                }
            true_total = float(sum(m_map.values()))
            noisy_total = max(0.0, true_total + float(self._rng.laplace(0.0, 1.0 / self.epsilon)))
            band = "ELEVATED" if noisy_total >= 2.0 else "LOW"
            return {
                "suppressed": False,
                "distinct_merchants_bucket": f">={self.min_merchants}",
                "noisy_rto_signal": round(noisy_total, 2),
                "risk_band": band,
            }


class PurposeLogger:
    """DPDP Act purpose-limitation and retention-metadata logger."""

    def __init__(self, retention_days: int = 90):
        self.retention_days = int(retention_days)
        self._lock = threading.RLock()
        self._logs: List[Dict[str, Any]] = []

    def log(self, *, purpose: str, subject_hash: str, merchant_id: str, legal_basis: str = "legitimate_fulfillment_risk") -> None:
        with self._lock:
            self._logs.append({
                "purpose": purpose,
                "subject_hash": subject_hash[:16] + "...",
                "merchant_id": merchant_id,
                "legal_basis": legal_basis,
                "retention_days": self.retention_days,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
            if len(self._logs) > 10000:
                self._logs = self._logs[-5000:]

    def recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._logs[-limit:])


class AppealManager:
    """Customer appeal / dispute flow for flagged orders."""

    def __init__(self):
        self._lock = threading.RLock()
        self._appeals: Dict[str, Dict[str, Any]] = {}

    def submit(self, *, order_id: str, merchant_id: str, customer_note: str) -> Dict[str, Any]:
        with self._lock:
            entry = {
                "order_id": order_id,
                "merchant_id": merchant_id,
                "customer_note": customer_note,
                "status": "open",
                "explanation": (
                    "Order-completion verification is based on delivery logistics, payment mode, "
                    "and historical fulfillment patterns — never personal trustworthiness."
                ),
                "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            self._appeals[order_id] = entry
            return entry

    def get(self, order_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._appeals.get(order_id)

    def resolve(self, *, order_id: str, resolution: str, reviewer: str) -> Dict[str, Any]:
        with self._lock:
            if order_id not in self._appeals:
                raise KeyError(f"Appeal for order {order_id} not found")
            entry = self._appeals[order_id]
            entry["status"] = "resolved"
            entry["resolution"] = resolution
            entry["resolved_by"] = reviewer
            entry["resolved_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return entry
