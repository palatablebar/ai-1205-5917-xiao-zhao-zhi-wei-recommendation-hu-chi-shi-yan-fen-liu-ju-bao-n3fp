"""Pure publish-time degree-tier quota reconciliation over mutex layer topologies."""

from __future__ import annotations

from collections import Counter
from typing import Any, Mapping, Sequence

from ..core import InvalidTrafficSpecError
from ..mutex_slot_arbiter import MutexSlotRule, rule_priority_sort_key
from .contracts import (
    ALL_DEGREE_COVERAGE_LOST,
    CONCRETE_DEGREE_TIERS,
    DEGREE_CAPACITY_EXCEEDED,
    TARGETED_SAMPLE_INSUFFICIENT,
    DegreeQuotaPolicy,
    DegreeQuotaReconcileReport,
    DegreeQuotaViolation,
    DegreeTierQuotaLedger,
)


def _validate_rule_bounds(rule: MutexSlotRule, total_buckets: int) -> None:
    """Enforce the same half-open interval contract the arbiter applies at sync time."""
    if not rule.rule_id.strip() or not rule.experiment_id.strip():
        raise InvalidTrafficSpecError(
            "rule_id and experiment_id must be non-empty",
            {"rule_id": rule.rule_id, "experiment_id": rule.experiment_id},
        )
    if rule.start_bucket < 0 or rule.end_bucket > total_buckets or rule.start_bucket >= rule.end_bucket:
        raise InvalidTrafficSpecError(
            "slot rule must satisfy 0 <= start_bucket < end_bucket <= total_buckets",
            {
                "rule_id": rule.rule_id,
                "start_bucket": rule.start_bucket,
                "end_bucket": rule.end_bucket,
                "total_buckets": total_buckets,
            },
        )
    if rule.target_degree != "all" and rule.target_degree not in CONCRETE_DEGREE_TIERS:
        raise InvalidTrafficSpecError(
            "target_degree must be 'all' or a concrete degree tier",
            {"rule_id": rule.rule_id, "target_degree": rule.target_degree},
        )


def parse_layer_rules(layers: Mapping[str, Any], total_buckets: int) -> dict[str, list[MutexSlotRule]]:
    """Parse raw epoch layer payloads into validated MutexSlotRule lists."""
    if total_buckets <= 0:
        raise InvalidTrafficSpecError(
            "total_buckets must be positive",
            {"total_buckets": total_buckets},
        )
    parsed: dict[str, list[MutexSlotRule]] = {}
    for layer_id in sorted(layers.keys()):
        layer_cfg = layers[layer_id] or {}
        raw_slots = layer_cfg.get("slots", []) or []
        rules = [MutexSlotRule.from_dict(slot, default_layer=layer_id) for slot in raw_slots]
        for rule in rules:
            _validate_rule_bounds(rule, total_buckets)
        parsed[layer_id] = rules
    return parsed


def _require_integral_buckets(raw_value: Any, field: str) -> int:
    """Coerce a JSON quota value into a non-negative integral bucket count."""
    try:
        numeric = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise InvalidTrafficSpecError(
            "quota bucket counts must be numeric",
            {"field": field, "value": str(raw_value)},
        ) from exc
    if not numeric.is_integer() or numeric < 0:
        raise InvalidTrafficSpecError(
            "quota bucket counts must be non-negative integers",
            {"field": field, "value": str(raw_value)},
        )
    return int(numeric)


def resolve_degree_capacities(
    raw_capacities: Mapping[str, Any] | None,
    total_buckets: int,
) -> dict[str, int]:
    """Expand optional per-tier capacity overrides; every tier defaults to total_buckets."""
    capacities = {tier: int(total_buckets) for tier in CONCRETE_DEGREE_TIERS}
    for tier, raw_value in (raw_capacities or {}).items():
        key = str(tier).lower().strip()
        if key not in capacities:
            raise InvalidTrafficSpecError(
                "degree_capacities keys must be concrete degree tiers",
                {"degree_level": str(tier), "allowed": list(CONCRETE_DEGREE_TIERS)},
            )
        capacity = _require_integral_buckets(raw_value, f"degree_capacities.{key}")
        if capacity <= 0:
            raise InvalidTrafficSpecError(
                "degree tier capacity must be a positive bucket count",
                {"degree_level": key, "capacity": capacity},
            )
        capacities[key] = capacity
    return capacities


def normalize_commitments(
    raw_commitments: Mapping[str, Any] | None,
    known_experiment_ids: set[str],
) -> dict[str, dict[str, int]]:
    """Validate declared per-experiment quotas and expand the 'all' wildcard per tier."""
    normalized: dict[str, dict[str, int]] = {}
    for experiment_id, per_degree in (raw_commitments or {}).items():
        exp_id = str(experiment_id).strip()
        if exp_id not in known_experiment_ids:
            raise InvalidTrafficSpecError(
                "degree_quota_commitments reference an experiment absent from the topology",
                {"experiment_id": exp_id},
            )
        if not isinstance(per_degree, Mapping) or not per_degree:
            raise InvalidTrafficSpecError(
                "degree_quota_commitments values must be non-empty degree->buckets maps",
                {"experiment_id": exp_id},
            )
        expanded: dict[str, int] = {}
        for degree_key, raw_value in per_degree.items():
            deg = str(degree_key).lower().strip()
            targets = CONCRETE_DEGREE_TIERS if deg == "all" else (deg,)
            for tier in targets:
                if tier not in CONCRETE_DEGREE_TIERS:
                    raise InvalidTrafficSpecError(
                        "degree_quota_commitments degrees must be concrete tiers or 'all'",
                        {"experiment_id": exp_id, "degree_level": str(degree_key)},
                    )
                buckets = _require_integral_buckets(
                    raw_value, f"degree_quota_commitments.{exp_id}.{degree_key}"
                )
                expanded[tier] = buckets
        normalized[exp_id] = expanded
    return normalized


def compute_effective_winners(
    rules: Sequence[MutexSlotRule],
    total_buckets: int,
    degree_level: str,
) -> tuple[list[MutexSlotRule], list[int]]:
    """Return priority-ordered eligible rules and the winner rule index per bucket.

    The arbitration order reuses the canonical mutex sort key, and each bucket is
    won by exactly one rule, mirroring the one-experiment-per-layer mutex guarantee.
    """
    eligible = [
        rule
        for rule in rules
        if rule.target_degree == "all" or rule.target_degree == degree_level
    ]
    ordered = sorted(eligible, key=rule_priority_sort_key)
    winners = [-1] * total_buckets
    for idx, rule in enumerate(ordered):
        for bucket in range(rule.start_bucket, rule.end_bucket):
            if winners[bucket] == -1:
                winners[bucket] = idx
    return ordered, winners


def reconcile_layer_degree_quotas(
    layer_id: str,
    rules: Sequence[MutexSlotRule],
    total_buckets: int,
    capacities: Mapping[str, int],
    commitments: Mapping[str, Mapping[str, int]],
    policy: DegreeQuotaPolicy,
) -> tuple[list[DegreeTierQuotaLedger], list[DegreeQuotaViolation]]:
    """Build the per-tier quota statement of a single layer and its blocking violations."""
    ledgers: list[DegreeTierQuotaLedger] = []
    violations: list[DegreeQuotaViolation] = []
    for degree in CONCRETE_DEGREE_TIERS:
        ordered, winner_idx = compute_effective_winners(rules, total_buckets, degree)
        eligible = list(ordered)

        effective_counts: Counter[str] = Counter()
        all_coverage = 0
        for idx in winner_idx:
            if idx == -1:
                continue
            winner = ordered[idx]
            effective_counts[winner.experiment_id] += 1
            if winner.target_degree == "all":
                all_coverage += 1
        effective_by_experiment = dict(effective_counts)

        all_degree_experiments = sorted(
            {rule.experiment_id for rule in eligible if rule.target_degree == "all"}
        )
        targeted_experiments = sorted(
            {rule.experiment_id for rule in eligible if rule.target_degree == degree}
        )
        targeted_effective = {
            exp_id: effective_by_experiment.get(exp_id, 0) for exp_id in targeted_experiments
        }

        declared = {
            exp_id: int(commitments[exp_id][degree])
            for exp_id in sorted({rule.experiment_id for rule in eligible})
            if exp_id in commitments and degree in commitments[exp_id]
        }
        committed = 0
        for exp_id in sorted({rule.experiment_id for rule in eligible}):
            committed += declared.get(exp_id, effective_by_experiment.get(exp_id, 0))
        shortfalls = {
            exp_id: declared[exp_id] - effective_by_experiment.get(exp_id, 0)
            for exp_id in declared
            if declared[exp_id] > effective_by_experiment.get(exp_id, 0)
        }

        capacity = int(capacities[degree])
        committed_ok = committed <= capacity
        if not committed_ok:
            violations.append(
                DegreeQuotaViolation(
                    code=DEGREE_CAPACITY_EXCEEDED,
                    message=(
                        f"committed quota {committed} exceeds capacity {capacity} "
                        f"for degree tier '{degree}' in layer '{layer_id}'"
                    ),
                    layer_id=layer_id,
                    degree_level=degree,
                    details={
                        "committed_buckets": committed,
                        "capacity_buckets": capacity,
                        "declared_commitments": declared,
                    },
                )
            )
        for exp_id in all_degree_experiments:
            effective = effective_by_experiment.get(exp_id, 0)
            if effective < policy.min_all_degree_coverage_buckets:
                violations.append(
                    DegreeQuotaViolation(
                        code=ALL_DEGREE_COVERAGE_LOST,
                        message=(
                            f"all-degree experiment '{exp_id}' keeps only {effective} bucket(s) "
                            f"in degree tier '{degree}' of layer '{layer_id}'"
                        ),
                        layer_id=layer_id,
                        degree_level=degree,
                        experiment_id=exp_id,
                        details={
                            "effective_buckets": effective,
                            "min_all_degree_coverage_buckets": policy.min_all_degree_coverage_buckets,
                        },
                    )
                )
        for exp_id in targeted_experiments:
            effective = targeted_effective.get(exp_id, 0)
            if effective < policy.min_targeted_sample_buckets:
                violations.append(
                    DegreeQuotaViolation(
                        code=TARGETED_SAMPLE_INSUFFICIENT,
                        message=(
                            f"targeted experiment '{exp_id}' receives only {effective} bucket(s) "
                            f"in its degree tier '{degree}' of layer '{layer_id}', "
                            f"below the minimum comparable sample"
                        ),
                        layer_id=layer_id,
                        degree_level=degree,
                        experiment_id=exp_id,
                        details={
                            "effective_buckets": effective,
                            "min_targeted_sample_buckets": policy.min_targeted_sample_buckets,
                        },
                    )
                )

        ledgers.append(
            DegreeTierQuotaLedger(
                layer_id=layer_id,
                degree_level=degree,
                capacity_buckets=capacity,
                committed_buckets=committed,
                committed_ok=committed_ok,
                effective_by_experiment=effective_by_experiment,
                all_degree_coverage_buckets=all_coverage,
                targeted_effective_buckets=targeted_effective,
                declared_commitments=declared,
                commitment_shortfalls=shortfalls,
            )
        )
    return ledgers, violations


def reconcile_degree_quotas(
    layers: Mapping[str, Any],
    total_buckets: int,
    degree_capacities: Mapping[str, Any] | None = None,
    degree_quota_commitments: Mapping[str, Any] | None = None,
    policy: DegreeQuotaPolicy | None = None,
) -> DegreeQuotaReconcileReport:
    """Reconcile committed vs effective degree-tier quotas for an epoch topology."""
    resolved_policy = policy or DegreeQuotaPolicy()
    parsed = parse_layer_rules(layers, total_buckets)
    capacities = resolve_degree_capacities(degree_capacities, total_buckets)
    known_experiments = {
        rule.experiment_id for rules in parsed.values() for rule in rules
    }
    commitments = normalize_commitments(degree_quota_commitments, known_experiments)

    tier_ledgers: list[DegreeTierQuotaLedger] = []
    violations: list[DegreeQuotaViolation] = []
    for layer_id in sorted(parsed.keys()):
        layer_ledgers, layer_violations = reconcile_layer_degree_quotas(
            layer_id=layer_id,
            rules=parsed[layer_id],
            total_buckets=total_buckets,
            capacities=capacities,
            commitments=commitments,
            policy=resolved_policy,
        )
        tier_ledgers.extend(layer_ledgers)
        violations.extend(layer_violations)

    return DegreeQuotaReconcileReport(
        total_buckets=int(total_buckets),
        degree_capacities=capacities,
        policy=resolved_policy,
        tier_ledgers=tier_ledgers,
        violations=violations,
        reconciled_ok=not violations,
    )
