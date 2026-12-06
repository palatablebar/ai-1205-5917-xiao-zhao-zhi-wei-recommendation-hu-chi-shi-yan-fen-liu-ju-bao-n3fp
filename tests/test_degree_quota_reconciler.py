"""Unit tests for degree_quota_reconciler and its publish-entry integration."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from campus_ab_breaker.core import (
    DegreeQuotaReconcileError,
    InvalidTrafficSpecError,
    load_json_file,
)
from campus_ab_breaker.degree_quota_reconciler import (
    ALL_DEGREE_COVERAGE_LOST,
    DEGREE_CAPACITY_EXCEEDED,
    TARGETED_SAMPLE_INSUFFICIENT,
    DegreeQuotaPolicy,
    DegreeQuotaReconcilerService,
)
from campus_ab_breaker.server import CampusAbRuntime, default_project_root


def _layer_with_slots(slots: list[dict]) -> dict:
    return {"salt": "reconcile_salt", "slots": slots}


def _slot(
    rule_id: str,
    experiment_id: str,
    start: int,
    end: int,
    target_degree: str = "all",
    priority_tier: int = 300,
) -> dict:
    return {
        "rule_id": rule_id,
        "experiment_id": experiment_id,
        "start_bucket": start,
        "end_bucket": end,
        "priority_tier": priority_tier,
        "is_breaker_shield": False,
        "target_degree": target_degree,
    }


class TestDegreeQuotaReconciler(unittest.TestCase):
    """Committed vs effective degree-tier quota reconciliation at publish time."""

    def test_bootstrap_topology_reconciles_clean(self) -> None:
        """Bundled campus_mutex_slots.json passes reconciliation with exact per-tier statements."""
        slots_cfg = load_json_file(
            default_project_root() / "sample_data" / "campus_mutex_slots.json"
        )
        reconciler = DegreeQuotaReconcilerService()
        report = reconciler.reconcile(
            layers=slots_cfg["layers"],
            total_buckets=int(slots_cfg["total_buckets"]),
        )
        self.assertTrue(report.reconciled_ok)
        self.assertEqual(report.violations, [])
        self.assertEqual(len(report.tier_ledgers), 3 * 4)

        rerank_bachelor = next(
            ledger
            for ledger in report.tier_ledgers
            if ledger.layer_id == "rerank_layer" and ledger.degree_level == "bachelor"
        )
        self.assertEqual(rerank_bachelor.capacity_buckets, 1000)
        self.assertEqual(rerank_bachelor.committed_buckets, 1000)
        self.assertTrue(rerank_bachelor.committed_ok)
        self.assertEqual(
            rerank_bachelor.effective_by_experiment,
            {
                "exp_cold_boost_v2": 300,
                "exp_salary_debias_v1": 400,
                "exp_campus_control_baseline": 300,
            },
        )
        self.assertEqual(rerank_bachelor.all_degree_coverage_buckets, 700)
        self.assertEqual(
            rerank_bachelor.targeted_effective_buckets, {"exp_cold_boost_v2": 300}
        )

        rerank_master = next(
            ledger
            for ledger in report.tier_ledgers
            if ledger.layer_id == "rerank_layer" and ledger.degree_level == "master"
        )
        # The bachelor-targeted rule is invisible to the master tier.
        self.assertNotIn("exp_cold_boost_v2", rerank_master.effective_by_experiment)
        self.assertEqual(rerank_master.committed_buckets, 700)

    def test_cross_degree_targeted_experiments_may_share_buckets(self) -> None:
        """Bachelor-only and master-only rules may overlap; neither tier is over-committed."""
        layers = {
            "rerank_layer": _layer_with_slots(
                [
                    _slot("r_bach", "exp_bach", 0, 300, target_degree="bachelor", priority_tier=400),
                    _slot("r_mast", "exp_mast", 0, 300, target_degree="master", priority_tier=400),
                    _slot("r_ctrl", "exp_ctrl", 300, 1000, target_degree="all", priority_tier=100),
                ]
            )
        }
        report = DegreeQuotaReconcilerService().reconcile(layers=layers, total_buckets=1000)
        self.assertTrue(report.reconciled_ok, [v.to_dict() for v in report.violations])
        by_tier = {ledger.degree_level: ledger for ledger in report.tier_ledgers}
        self.assertEqual(by_tier["bachelor"].effective_by_experiment.get("exp_bach"), 300)
        self.assertNotIn("exp_mast", by_tier["bachelor"].effective_by_experiment)
        self.assertEqual(by_tier["master"].effective_by_experiment.get("exp_mast"), 300)
        self.assertNotIn("exp_bach", by_tier["master"].effective_by_experiment)
        self.assertEqual(by_tier["phd"].committed_buckets, 700)

    def test_declared_commitments_exceeding_capacity_are_blocking(self) -> None:
        """Sum of declared per-tier quotas above the tier capacity rejects the publish."""
        layers = {
            "recall_layer": _layer_with_slots(
                [
                    _slot("r_a", "exp_a", 0, 500),
                    _slot("r_b", "exp_b", 500, 1000),
                ]
            )
        }
        reconciler = DegreeQuotaReconcilerService()
        report = reconciler.reconcile(
            layers=layers,
            total_buckets=1000,
            degree_quota_commitments={"exp_a": {"bachelor": 700}, "exp_b": {"bachelor": 400}},
        )
        self.assertFalse(report.reconciled_ok)
        capacity_hits = [v for v in report.violations if v.code == DEGREE_CAPACITY_EXCEEDED]
        self.assertEqual(len(capacity_hits), 1)
        self.assertEqual(capacity_hits[0].degree_level, "bachelor")
        self.assertEqual(capacity_hits[0].details["committed_buckets"], 1100)
        with self.assertRaises(DegreeQuotaReconcileError) as ctx:
            reconciler.reconcile_publish_request(
                layers=layers,
                total_buckets=1000,
                degree_quota_commitments={
                    "exp_a": {"bachelor": 700},
                    "exp_b": {"bachelor": 400},
                },
            )
        self.assertEqual(ctx.exception.code, "DEGREE_QUOTA_RECONCILE_FAILED")
        self.assertIn("degree_quota_report", ctx.exception.details)

    def test_configured_smaller_capacity_triggers_topology_only_overcommit(self) -> None:
        """With a configured tier capacity below total_buckets, implicit commitments can breach it."""
        layers = {
            "recall_layer": _layer_with_slots(
                [
                    _slot("r_a", "exp_a", 0, 500),
                    _slot("r_b", "exp_b", 500, 1000),
                ]
            )
        }
        report = DegreeQuotaReconcilerService().reconcile(
            layers=layers,
            total_buckets=1000,
            degree_capacities={"bachelor": 400},
        )
        self.assertFalse(report.reconciled_ok)
        hits = [v for v in report.violations if v.code == DEGREE_CAPACITY_EXCEEDED]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].details["committed_buckets"], 1000)
        self.assertEqual(hits[0].details["capacity_buckets"], 400)

    def test_all_degree_coverage_lost_is_blocking(self) -> None:
        """An all-degree experiment fully suppressed in one tier fails reconciliation."""
        layers = {
            "rerank_layer": _layer_with_slots(
                [
                    _slot("r_bach", "exp_bach", 0, 400, target_degree="bachelor", priority_tier=400),
                    _slot("r_all_small", "exp_all_small", 0, 400, priority_tier=300),
                    _slot("r_ctrl", "exp_ctrl", 400, 1000, priority_tier=100),
                ]
            )
        }
        report = DegreeQuotaReconcilerService().reconcile(layers=layers, total_buckets=1000)
        self.assertFalse(report.reconciled_ok)
        coverage_hits = [v for v in report.violations if v.code == ALL_DEGREE_COVERAGE_LOST]
        self.assertEqual(len(coverage_hits), 1)
        self.assertEqual(coverage_hits[0].experiment_id, "exp_all_small")
        self.assertEqual(coverage_hits[0].degree_level, "bachelor")

    def test_targeted_sample_insufficient_is_blocking(self) -> None:
        """A targeted experiment below the minimum comparable sample fails reconciliation."""
        layers = {
            "rerank_layer": _layer_with_slots(
                [
                    _slot("r_bach", "exp_bach", 0, 20, target_degree="bachelor", priority_tier=400),
                    _slot("r_ctrl", "exp_ctrl", 20, 1000, priority_tier=100),
                ]
            )
        }
        report = DegreeQuotaReconcilerService().reconcile(layers=layers, total_buckets=1000)
        self.assertFalse(report.reconciled_ok)
        sample_hits = [v for v in report.violations if v.code == TARGETED_SAMPLE_INSUFFICIENT]
        self.assertEqual(len(sample_hits), 1)
        self.assertEqual(sample_hits[0].experiment_id, "exp_bach")
        self.assertEqual(sample_hits[0].details["effective_buckets"], 20)

    def test_commitment_shortfall_is_reported_not_blocking(self) -> None:
        """Declared quota above the effective topology yield surfaces as a non-blocking shortfall."""
        layers = {
            "recall_layer": _layer_with_slots(
                [
                    _slot("r_a", "exp_a", 0, 300),
                    _slot("r_b", "exp_b", 300, 600),
                ]
            )
        }
        report = DegreeQuotaReconcilerService().reconcile(
            layers=layers,
            total_buckets=1000,
            degree_quota_commitments={"exp_a": {"master": 500}},
        )
        self.assertTrue(report.reconciled_ok, [v.to_dict() for v in report.violations])
        master_ledger = next(
            ledger for ledger in report.tier_ledgers if ledger.degree_level == "master"
        )
        self.assertEqual(master_ledger.declared_commitments, {"exp_a": 500})
        self.assertEqual(master_ledger.commitment_shortfalls, {"exp_a": 200})
        # 500 declared for exp_a + 300 effective for exp_b stays within capacity.
        self.assertEqual(master_ledger.committed_buckets, 800)
        self.assertTrue(master_ledger.committed_ok)

    def test_all_wildcard_commitment_expands_to_every_tier(self) -> None:
        """A commitment declared under 'all' counts toward each concrete degree tier."""
        layers = {
            "recall_layer": _layer_with_slots(
                [
                    _slot("r_a", "exp_a", 0, 500),
                    _slot("r_b", "exp_b", 500, 1000),
                ]
            )
        }
        report = DegreeQuotaReconcilerService().reconcile(
            layers=layers,
            total_buckets=1000,
            degree_quota_commitments={"exp_a": {"all": 900}, "exp_b": {"all": 200}},
        )
        self.assertFalse(report.reconciled_ok)
        hits = [v for v in report.violations if v.code == DEGREE_CAPACITY_EXCEEDED]
        self.assertEqual(len(hits), 4)
        self.assertEqual({v.details["committed_buckets"] for v in hits}, {1100})

    def test_unknown_commitment_experiment_and_tier_rejected(self) -> None:
        """Commitments referencing unknown experiments or tiers fail fast with 400-class errors."""
        layers = {"recall_layer": _layer_with_slots([_slot("r_a", "exp_a", 0, 1000)])}
        reconciler = DegreeQuotaReconcilerService()
        with self.assertRaises(InvalidTrafficSpecError):
            reconciler.reconcile(
                layers=layers,
                total_buckets=1000,
                degree_quota_commitments={"exp_ghost": {"bachelor": 10}},
            )
        with self.assertRaises(InvalidTrafficSpecError):
            reconciler.reconcile(
                layers=layers,
                total_buckets=1000,
                degree_quota_commitments={"exp_a": {"freshman": 10}},
            )
        with self.assertRaises(InvalidTrafficSpecError):
            reconciler.reconcile(
                layers=layers,
                total_buckets=1000,
                degree_capacities={"freshman": 500},
            )
        with self.assertRaises(InvalidTrafficSpecError):
            reconciler.reconcile(
                layers=layers,
                total_buckets=1000,
                degree_capacities={"bachelor": 0},
            )

    def test_invalid_rule_bounds_and_target_degree_rejected(self) -> None:
        """Malformed slot intervals or unknown target_degree are caught before persistence."""
        reconciler = DegreeQuotaReconcilerService()
        with self.assertRaises(InvalidTrafficSpecError):
            reconciler.reconcile(
                layers={"l": _layer_with_slots([_slot("r", "exp_x", 500, 500)])},
                total_buckets=1000,
            )
        with self.assertRaises(InvalidTrafficSpecError):
            reconciler.reconcile(
                layers={"l": _layer_with_slots([_slot("r", "exp_x", 0, 100, target_degree="freshman")])},
                total_buckets=1000,
            )

    def test_custom_policy_thresholds_are_respected(self) -> None:
        """Policy overrides tune both coverage and targeted-sample minima."""
        layers = {
            "rerank_layer": _layer_with_slots(
                [
                    _slot("r_bach", "exp_bach", 0, 40, target_degree="bachelor", priority_tier=400),
                    _slot("r_ctrl", "exp_ctrl", 40, 1000, priority_tier=100),
                ]
            )
        }
        strict = DegreeQuotaReconcilerService(
            policy=DegreeQuotaPolicy(min_all_degree_coverage_buckets=1, min_targeted_sample_buckets=50)
        )
        report = strict.reconcile(layers=layers, total_buckets=1000)
        self.assertFalse(report.reconciled_ok)
        self.assertEqual(report.violations[0].code, TARGETED_SAMPLE_INSUFFICIENT)

        lenient = DegreeQuotaReconcilerService(
            policy=DegreeQuotaPolicy(min_all_degree_coverage_buckets=1, min_targeted_sample_buckets=40)
        )
        self.assertTrue(lenient.reconcile(layers=layers, total_buckets=1000).reconciled_ok)


class TestDegreeQuotaPublishEntry(unittest.TestCase):
    """Existing publish entry reconciles degree quotas and rejects breached epochs."""

    def test_runtime_publish_returns_degree_quota_report(self) -> None:
        """Successful publish via the existing entry carries the per-tier reconciliation report."""
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "pub.db")
            result = runtime.publish_epoch(
                {
                    "expected_version": 1,
                    "epoch_label": "wave_05_quota_checked",
                    "degree_quota_commitments": {"exp_cold_boost_v2": {"bachelor": 250}},
                }
            )
            self.assertEqual(result["new_version"], 2)
            report = result["degree_quota_report"]
            self.assertTrue(report["reconciled_ok"])
            self.assertEqual(report["violations"], [])
            rerank_bachelor = next(
                ledger
                for ledger in report["tier_ledgers"]
                if ledger["layer_id"] == "rerank_layer" and ledger["degree_level"] == "bachelor"
            )
            self.assertEqual(rerank_bachelor["declared_commitments"], {"exp_cold_boost_v2": 250})
            self.assertEqual(rerank_bachelor["commitment_shortfalls"], {})
            self.assertEqual(rerank_bachelor["committed_buckets"], 950)

    def test_runtime_publish_rejected_when_tier_capacity_exceeded(self) -> None:
        """Over-committed tier rejects the publish and leaves every module on the old epoch."""
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "rej.db")
            before_hash = runtime.arbiter.active_config_hash
            with self.assertRaises(DegreeQuotaReconcileError) as ctx:
                runtime.publish_epoch(
                    {
                        "expected_version": 1,
                        "epoch_label": "over_committed_wave",
                        "degree_quota_commitments": {
                            "exp_recall_dual_tower_v3": {"bachelor": 600},
                            "exp_recall_major_kg_v2": {"bachelor": 600},
                        },
                    }
                )
            self.assertEqual(ctx.exception.code, "DEGREE_QUOTA_RECONCILE_FAILED")
            violations = ctx.exception.details["violations"]
            self.assertTrue(any(v["code"] == DEGREE_CAPACITY_EXCEEDED for v in violations))
            current = runtime.epoch_db.current_epoch()
            assert current is not None
            self.assertEqual(current.epoch_version, 1)
            self.assertEqual(runtime.arbiter.active_config_hash, before_hash)
            self.assertEqual(runtime.breaker.active_config_hash, before_hash)
            self.assertEqual(runtime.chronicle.active_config_hash, before_hash)

    def test_runtime_publish_rejected_when_all_degree_coverage_lost(self) -> None:
        """A topology stripping an all-degree experiment from one tier cannot be published."""
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "cov.db")
            layers = {
                "rerank_layer": {
                    "salt": "cov_salt",
                    "slots": [
                        {
                            "rule_id": "r_bach",
                            "experiment_id": "exp_bach",
                            "start_bucket": 0,
                            "end_bucket": 1000,
                            "priority_tier": 400,
                            "is_breaker_shield": False,
                            "target_degree": "bachelor",
                        },
                        {
                            "rule_id": "r_all",
                            "experiment_id": "exp_all",
                            "start_bucket": 0,
                            "end_bucket": 1000,
                            "priority_tier": 300,
                            "is_breaker_shield": False,
                            "target_degree": "all",
                        },
                    ],
                }
            }
            with self.assertRaises(DegreeQuotaReconcileError) as ctx:
                runtime.publish_epoch(
                    {"expected_version": 1, "epoch_label": "coverage_loss", "layers": layers}
                )
            codes = {v["code"] for v in ctx.exception.details["violations"]}
            self.assertIn(ALL_DEGREE_COVERAGE_LOST, codes)
            current = runtime.epoch_db.current_epoch()
            assert current is not None
            self.assertEqual(current.epoch_version, 1)


if __name__ == "__main__":
    unittest.main()
