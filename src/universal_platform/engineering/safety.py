"""Fail-closed governance gate. This module never authorizes physical execution."""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum


class RiskTier(IntEnum):
    INFORMATIONAL = 0
    LOW_CONSEQUENCE = 1
    ENGINEERING_DECISION_SUPPORT = 2
    HIGH_CONSEQUENCE = 3
    PHYSICAL_EXECUTION = 4


@dataclass(frozen=True, slots=True)
class SafetyDecision:
    allowed: bool
    tier: RiskTier
    status: str
    reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise ValueError("allowed must be boolean")
        if not isinstance(self.tier, RiskTier):
            raise ValueError("tier must be a RiskTier")
        if not isinstance(self.status, str) or self.status not in {"ACCEPTED", "REJECTED"}:
            raise ValueError("status must be ACCEPTED or REJECTED")
        if not isinstance(self.reasons, tuple) or any(
            not isinstance(reason, str) or not reason.strip()
            for reason in self.reasons
        ):
            raise ValueError("reasons must be an immutable tuple of non-empty strings")
        if self.allowed != (self.status == "ACCEPTED"):
            raise ValueError("allowed and status must agree")
        if self.allowed and self.reasons:
            raise ValueError("accepted decisions cannot contain rejection reasons")
        if not self.allowed and not self.reasons:
            raise ValueError("rejected decisions require an explicit reason")
        if self.tier is RiskTier.PHYSICAL_EXECUTION and self.allowed:
            raise ValueError("physical execution can never be allowed")


class SafetyGate:
    """Allow offline analysis by default; deny all physical execution."""

    PHYSICAL_ACTIONS = frozenset({
        "gpio_write", "bus_transaction", "register_write", "sensor_acquisition",
        "power_switch", "firmware_flash", "actuator_move", "motor_control",
        "machine_operation", "fabrication_release", "procurement", "deployment",
    })

    def evaluate(
        self,
        action: str,
        tier: RiskTier,
        *,
        approved: bool = False,
        qualified_review: bool = False,
    ) -> SafetyDecision:
        if not isinstance(action, str) or not action.strip():
            raise ValueError("action must be a non-empty string")
        if not isinstance(tier, RiskTier):
            raise ValueError("tier must be a RiskTier")
        if not isinstance(approved, bool) or not isinstance(qualified_review, bool):
            raise ValueError("approval and qualified review flags must be booleans")

        normalized = action.strip().lower()
        if normalized in self.PHYSICAL_ACTIONS or tier is RiskTier.PHYSICAL_EXECUTION:
            return SafetyDecision(
                False, tier, "REJECTED",
                ("Physical execution is outside the initial platform boundary",),
            )
        if tier >= RiskTier.ENGINEERING_DECISION_SUPPORT and not qualified_review:
            return SafetyDecision(
                False, tier, "REJECTED",
                ("Qualified engineering review is required",),
            )
        if tier is RiskTier.HIGH_CONSEQUENCE and not approved:
            return SafetyDecision(
                False, tier, "REJECTED",
                ("Explicit human approval is required",),
            )
        return SafetyDecision(True, tier, "ACCEPTED", ())
