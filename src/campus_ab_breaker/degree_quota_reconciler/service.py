"""Public facade for publish-time degree-tier quota reconciliation."""

from __future__ import annotations

from typing import Any, Mapping

from ..core import DegreeQuotaReconcileError
from .contracts import (
    DegreeQuotaPolicy,
    DegreeQuotaReconcileReport,
)
from .quota_reconciler import reconcile_degree_quotas


class DegreeQuotaReconcilerService:
    """Reconciles committed vs effective degree-tier quotas before an epoch publish."""

    def __init__(self, policy: DegreeQuotaPolicy | None = None) -> None:
        self.policy = policy or DegreeQuotaPolicy()

    def reconcile(
        self,
        layers: Mapping[str, Any],
        total_buckets: int,
        degree_capacities: Mapping[str, Any] | None = None,
        degree_quota_commitments: Mapping[str, Any] | None = None,
    ) -> DegreeQuotaReconcileReport:
        """Compute the full per-tier quota statement without raising on violations."""
        return reconcile_degree_quotas(
            layers=layers,
            total_buckets=total_buckets,
            degree_capacities=degree_capacities,
            degree_quota_commitments=degree_quota_commitments,
            policy=self.policy,
        )

    def reconcile_publish_request(
        self,
        layers: Mapping[str, Any],
        total_buckets: int,
        degree_capacities: Mapping[str, Any] | None = None,
        degree_quota_commitments: Mapping[str, Any] | None = None,
    ) -> DegreeQuotaReconcileReport:
        """Reconcile an epoch publish payload and reject it when any tier is breached."""
        report = self.reconcile(
            layers=layers,
            total_buckets=total_buckets,
            degree_capacities=degree_capacities,
            degree_quota_commitments=degree_quota_commitments,
        )
        if not report.reconciled_ok:
            raise DegreeQuotaReconcileError(
                "degree-tier quota reconciliation rejected the epoch publish",
                {
                    "violation_count": len(report.violations),
                    "violations": [v.to_dict() for v in report.violations],
                    "degree_quota_report": report.to_dict(),
                },
            )
        return report
