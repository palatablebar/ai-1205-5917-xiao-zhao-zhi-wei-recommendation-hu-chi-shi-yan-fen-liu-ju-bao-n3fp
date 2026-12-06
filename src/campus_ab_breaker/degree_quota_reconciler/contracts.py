"""Data contracts for publish-time degree-tier traffic quota reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..grad_bucket_assigner.contracts import VALID_DEGREE_LEVELS


# Concrete degree tiers that receive dedicated traffic quotas; "all" is a
# targeting wildcard shared by every tier, not a tier of its own.
CONCRETE_DEGREE_TIERS: tuple[str, ...] = tuple(sorted(VALID_DEGREE_LEVELS - {"all"}))

# Violation codes emitted by the reconciler (blocking publish when present).
DEGREE_CAPACITY_EXCEEDED = "DEGREE_CAPACITY_EXCEEDED"
ALL_DEGREE_COVERAGE_LOST = "ALL_DEGREE_COVERAGE_LOST"
TARGETED_SAMPLE_INSUFFICIENT = "TARGETED_SAMPLE_INSUFFICIENT"


@dataclass(frozen=True)
class DegreeQuotaPolicy:
    """Governance thresholds applied while reconciling degree-tier quotas."""

    min_all_degree_coverage_buckets: int = 1
    min_targeted_sample_buckets: int = 30

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> DegreeQuotaPolicy:
        payload = raw or {}
        return cls(
            min_all_degree_coverage_buckets=int(
                payload.get("min_all_degree_coverage_buckets", 1)
            ),
            min_targeted_sample_buckets=int(
                payload.get("min_targeted_sample_buckets", 30)
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_all_degree_coverage_buckets": self.min_all_degree_coverage_buckets,
            "min_targeted_sample_buckets": self.min_targeted_sample_buckets,
        }


@dataclass(frozen=True)
class DegreeTierQuotaLedger:
    """Per-layer, per-degree-tier committed vs effective bucket quota statement."""

    layer_id: str
    degree_level: str
    capacity_buckets: int
    committed_buckets: int
    committed_ok: bool
    effective_by_experiment: dict[str, int]
    all_degree_coverage_buckets: int
    targeted_effective_buckets: dict[str, int]
    declared_commitments: dict[str, int] = field(default_factory=dict)
    commitment_shortfalls: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "degree_level": self.degree_level,
            "capacity_buckets": self.capacity_buckets,
            "committed_buckets": self.committed_buckets,
            "committed_ok": self.committed_ok,
            "effective_by_experiment": dict(sorted(self.effective_by_experiment.items())),
            "all_degree_coverage_buckets": self.all_degree_coverage_buckets,
            "targeted_effective_buckets": dict(sorted(self.targeted_effective_buckets.items())),
            "declared_commitments": dict(sorted(self.declared_commitments.items())),
            "commitment_shortfalls": dict(sorted(self.commitment_shortfalls.items())),
        }


@dataclass(frozen=True)
class DegreeQuotaViolation:
    """Single blocking reconciliation finding bound to a layer and degree tier."""

    code: str
    message: str
    layer_id: str
    degree_level: str
    experiment_id: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "layer_id": self.layer_id,
            "degree_level": self.degree_level,
            "experiment_id": self.experiment_id,
            "details": self.details,
        }


@dataclass(frozen=True)
class DegreeQuotaReconcileReport:
    """Full publish-time reconciliation statement across layers and degree tiers."""

    total_buckets: int
    degree_capacities: dict[str, int]
    policy: DegreeQuotaPolicy
    tier_ledgers: list[DegreeTierQuotaLedger] = field(default_factory=list)
    violations: list[DegreeQuotaViolation] = field(default_factory=list)
    reconciled_ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_buckets": self.total_buckets,
            "degree_capacities": dict(sorted(self.degree_capacities.items())),
            "policy": self.policy.to_dict(),
            "tier_ledgers": [ledger.to_dict() for ledger in self.tier_ledgers],
            "violations": [violation.to_dict() for violation in self.violations],
            "reconciled_ok": self.reconciled_ok,
        }
