"""
Workstream 4: Cost-Based Decision Engine, Policy Replay, and Human-in-the-Loop Queue.

Derives optimal probability thresholds directly from merchant economics:
- cost_rto: expected logistics + handling loss on an RTO order
- cost_lost_sale: lost margin when a genuine order is blocked
- cost_verification: friction/OTP/prepay-nudge cost
- verification_effectiveness: fraction of RTO risk mitigated by verification (default 0.50)
"""

from dataclasses import dataclass, asdict
import threading
import time
from typing import Any, Dict, List, Optional


@dataclass
class CostPolicy:
    merchant_id: str = "default"
    cost_rto: float = 200.0
    cost_lost_sale: float = 60.0
    cost_verification: float = 10.0
    verification_effectiveness: float = 0.50
    high_value_review_threshold: float = 3000.0

    def derived_thresholds(self) -> Dict[str, float]:
        """
        Compute Bayes-optimal RTO probability cut-offs from cost parameters.
        - Approve vs Verify: p * eta * C_rto = C_verify => p_verify = C_verify / (eta * C_rto)
        - Verify/Approve vs Block: p * C_rto = (1 - p) * C_lost => p_block = C_lost / (C_rto + C_lost)
        """
        c_rto = max(float(self.cost_rto), 1.0)
        c_lost = max(float(self.cost_lost_sale), 0.0)
        c_ver = max(float(self.cost_verification), 0.0)
        eta = min(max(float(self.verification_effectiveness), 0.05), 1.0)

        p_block = c_lost / (c_rto + c_lost)
        p_verify = min(c_ver / (eta * c_rto), p_block * 0.9)
        p_review = 0.5 * (p_verify + p_block)
        return {
            "p_verify": round(p_verify, 4),
            "p_review": round(p_review, 4),
            "p_block": round(p_block, 4),
        }

    def decide(self, rto_prob: float, is_cod: int, order_value: float) -> Dict[str, Any]:
        """Determine recommended action from calibrated RTO probability and merchant policy."""
        th = self.derived_thresholds()
        p = float(rto_prob)

        if int(is_cod) == 0:
            # Prepaid orders never get block_cod; high-value/high-risk goes to manual_review
            action = "manual_review" if (p >= th["p_block"] and order_value >= self.high_value_review_threshold) else "approve"
        elif p >= th["p_block"]:
            action = "block_cod"
        elif p >= th["p_review"] and order_value >= self.high_value_review_threshold:
            action = "manual_review"
        elif p >= th["p_verify"]:
            action = "otp_or_prepay_nudge"
        else:
            action = "approve"

        return {
            "recommended_action": action,
            "thresholds": th,
        }


class MerchantPolicyStore:
    """Thread-safe in-memory store for per-merchant CostPolicy configurations."""

    def __init__(self):
        self._lock = threading.RLock()
        self._policies: Dict[str, CostPolicy] = {"default": CostPolicy()}

    def get(self, merchant_id: str) -> CostPolicy:
        with self._lock:
            if merchant_id in self._policies:
                return self._policies[merchant_id]
            return CostPolicy(merchant_id=merchant_id)

    def upsert(self, policy: CostPolicy) -> CostPolicy:
        with self._lock:
            self._policies[policy.merchant_id] = policy
            return policy


def replay_policy(orders: List[Dict[str, Any]], policy: CostPolicy) -> Dict[str, Any]:
    """
    Replay historical orders under a candidate CostPolicy.
    Each order dict has: rto_prob, is_cod, order_value, and optional actual_rto (0/1).
    """
    action_counts = {"approve": 0, "otp_or_prepay_nudge": 0, "manual_review": 0, "block_cod": 0}
    baseline_cost = 0.0
    policy_cost = 0.0

    for o in orders:
        p = float(o.get("rto_prob", 0.1))
        is_cod = int(o.get("is_cod", 1))
        ov = float(o.get("order_value", 500.0))
        actual = o.get("actual_rto")
        risk = float(actual) if actual is not None else p

        baseline_cost += risk * policy.cost_rto
        res = policy.decide(p, is_cod, ov)
        act = res["recommended_action"]
        action_counts[act] = action_counts.get(act, 0) + 1

        if act == "approve":
            policy_cost += risk * policy.cost_rto
        elif act == "otp_or_prepay_nudge":
            policy_cost += policy.cost_verification + risk * (1.0 - policy.verification_effectiveness) * policy.cost_rto
        elif act == "manual_review":
            policy_cost += (policy.cost_verification * 2.0) + risk * (1.0 - policy.verification_effectiveness) * policy.cost_rto
        elif act == "block_cod":
            policy_cost += (1.0 - risk) * policy.cost_lost_sale

    return {
        "total_orders": len(orders),
        "thresholds": policy.derived_thresholds(),
        "action_counts": action_counts,
        "baseline_expected_cost": round(baseline_cost, 2),
        "policy_expected_cost": round(policy_cost, 2),
        "estimated_net_savings": round(baseline_cost - policy_cost, 2),
    }


class ReviewQueueManager:
    """Human-in-the-loop review queue and override audit log."""

    def __init__(self):
        self._lock = threading.RLock()
        self._queue: Dict[str, Dict[str, Any]] = {}
        self._audit_log: List[Dict[str, Any]] = []

    def enqueue_if_needed(
        self,
        *,
        order_id: str,
        merchant_id: str,
        hashed_buyer_id: str,
        rto_prob: float,
        recommended_action: str,
        reason_codes: List[dict],
    ) -> None:
        if recommended_action not in {"manual_review", "block_cod", "otp_or_prepay_nudge"}:
            return
        with self._lock:
            self._queue[order_id] = {
                "order_id": order_id,
                "merchant_id": merchant_id,
                "hashed_buyer_id": hashed_buyer_id,
                "rto_prob": round(float(rto_prob), 4),
                "recommended_action": recommended_action,
                "reason_codes": reason_codes,
                "status": "pending",
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }

    def list_queue(self, merchant_id: str, status: str = "pending") -> List[Dict[str, Any]]:
        with self._lock:
            return [
                item for item in self._queue.values()
                if item["merchant_id"] == merchant_id and (status == "all" or item["status"] == status)
            ]

    def apply_override(
        self,
        *,
        order_id: str,
        reviewer: str,
        override_action: str,
        note: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            if order_id not in self._queue:
                raise KeyError(f"Order {order_id} not found in review queue")
            item = self._queue[order_id]
            prev_action = item["recommended_action"]
            item["status"] = "overridden"
            item["override_action"] = override_action
            item["reviewed_by"] = reviewer
            audit_entry = {
                "order_id": order_id,
                "merchant_id": item["merchant_id"],
                "previous_action": prev_action,
                "override_action": override_action,
                "reviewer": reviewer,
                "note": note,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            self._audit_log.append(audit_entry)
            return {"item": item, "audit": audit_entry}

    def get_audit_log(self, merchant_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if merchant_id is None:
                return list(self._audit_log)
            return [a for a in self._audit_log if a["merchant_id"] == merchant_id]
