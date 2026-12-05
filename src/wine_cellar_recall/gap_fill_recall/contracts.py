"""M8 gap-fill recall (补位扩大召回) contracts.

When the primary cellar is under a whole-warehouse thermal embargo, the original
recall depth can leave the final offer row short of the requested target.  This
subsystem coordinates *bounded, demand-driven* recall expansion over compliant
outside-cellar supply so that the entry can fill the gap without paying the
expanded vector/fusion cost on already-full queries, and without letting any
embargoed lot leak back through the replenishment path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

#: Lots originating from the primary/主力酒窖 catalog (the original recall pool).
ORIGIN_PRIMARY_CELLAR = "primary_cellar"
#: Lots originating from compliant outside-warehouse / 仓外 supply catalogs.
ORIGIN_EXTERNAL_SUPPLY = "external_supply"

#: Final ledger bucket labels shared with M7 conservation reconciliation.
BUCKET_RECOMMENDED = "recommended"
BUCKET_OVERFLOW = "overflow"
BUCKET_EMBARGOED = "embargoed"

#: Catalog compliance markers that disqualify a supply lot from expansion.
NON_COMPLIANT_STATUSES: frozenset[str] = frozenset(
    {
        "NON_COMPLIANT",
        "NONCOMPLIANT",
        "INCOMPLIANT",
        "REJECTED",
        "QUARANTINED",
        "HOLD",
        "HELD",
        "SUSPENDED",
        "BLOCKED",
        "EXPIRED",
        "禁发",
        "不合规",
        "暂扣",
    }
)

#: Machine-readable stop reasons for the bounded expansion loop.
STOP_ALREADY_FULL = "already_full"
STOP_DISABLED = "disabled"
STOP_NO_EXTERNAL_SUPPLY = "no_external_supply"
STOP_NO_COMPLIANT_SUPPLY = "no_compliant_supply"
STOP_TARGET_MET = "target_met"
STOP_SUPPLY_EXHAUSTED = "supply_exhausted"
STOP_MAX_ROUNDS = "max_rounds_reached"
STOP_DEPTH_CAP = "depth_cap_reached"
STOP_DEADLINE = "deadline_exceeded"

#: Overall report status.
STATUS_FILLED = "filled"
STATUS_SHORTFALL = "shortfall_remaining"
STATUS_NOT_TRIGGERED = "not_triggered"


def _first_mapping(raw: dict[str, Any], keys: Sequence[str], default: Any) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return default


@dataclass(frozen=True)
class GapFillPolicy:
    """Tunable bounds for demand-driven expanded recall.

    The expansion depth grows in bounded steps with an over-fetch cushion so
    that losing a few replenished lots to M4 embargo / M5 truncation does not
    make the entry loop forever filling only the exact shortfall.  Hard caps on
    rounds and depth keep M2 vector scoring and M3 fusion within budget.
    """

    enabled: bool = True
    max_expansion_rounds: int = 4
    depth_step: int = 8
    over_fetch_factor: float = 2.0
    max_expanded_depth: int = 48
    deadline_seconds: float | None = None
    require_compliant_supply: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "GapFillPolicy":
        raw = data or {}
        enabled = _first_mapping(
            raw, ("enabled", "gap_fill_enabled", "auto_expand", "auto_fill", "allow_expansion"), True
        )
        max_rounds = int(
            _first_mapping(
                raw,
                ("max_expansion_rounds", "max_rounds", "max_fill_rounds", "max_iterations", "max_loops"),
                4,
            )
        )
        depth_step = int(
            _first_mapping(raw, ("depth_step", "expansion_step", "step", "depth_increment"), 8)
        )
        over_fetch = float(
            _first_mapping(raw, ("over_fetch_factor", "fetch_factor", "attrition_factor", "overfetch"), 2.0)
        )
        max_depth = int(
            _first_mapping(
                raw,
                (
                    "max_expanded_depth",
                    "expanded_recall_top_k",
                    "expanded_top_k",
                    "max_expand_top_k",
                    "expand_top_k",
                    "recall_depth_cap",
                ),
                48,
            )
        )
        deadline = _first_mapping(
            raw, ("deadline_seconds", "timeout_seconds", "max_elapsed_seconds", "deadline_ms"), None
        )
        if isinstance(deadline, (int, float)) and deadline > 1000:
            # Tolerate a milliseconds-style configuration value.
            deadline = float(deadline) / 1000.0
        require_compliant = bool(
            _first_mapping(raw, ("require_compliant_supply", "require_compliance", "compliance_gate"), True)
        )
        if max_rounds < 1:
            raise ValueError("gap_fill.max_expansion_rounds must be >= 1")
        if depth_step < 1:
            raise ValueError("gap_fill.depth_step must be >= 1")
        if max_depth < 1:
            raise ValueError("gap_fill.max_expanded_depth must be >= 1")
        if over_fetch < 1.0:
            raise ValueError("gap_fill.over_fetch_factor must be >= 1")
        if deadline is not None and float(deadline) <= 0.0:
            deadline = None
        return cls(
            enabled=bool(enabled),
            max_expansion_rounds=max_rounds,
            depth_step=depth_step,
            over_fetch_factor=max(1.0, over_fetch),
            max_expanded_depth=max_depth,
            deadline_seconds=float(deadline) if deadline is not None else None,
            require_compliant_supply=require_compliant,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "max_expansion_rounds": self.max_expansion_rounds,
            "depth_step": self.depth_step,
            "over_fetch_factor": self.over_fetch_factor,
            "max_expanded_depth": self.max_expanded_depth,
            "deadline_seconds": self.deadline_seconds,
            "require_compliant_supply": self.require_compliant_supply,
        }


@dataclass(frozen=True)
class GapFillRoundTrace:
    """One bounded expansion round: requested depth, channel yields, and funnel."""

    round_index: int
    recall_depth: int
    lexical_hit_count: int
    terroir_hit_count: int
    fusion_candidate_count: int
    pool_total: int
    new_lot_count: int
    eligible_count: int
    embargoed_count: int
    predicted_recommended_count: int
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_index": self.round_index,
            "recall_depth": self.recall_depth,
            "lexical_hit_count": self.lexical_hit_count,
            "terroir_hit_count": self.terroir_hit_count,
            "fusion_candidate_count": self.fusion_candidate_count,
            "pool_total": self.pool_total,
            "new_lot_count": self.new_lot_count,
            "eligible_count": self.eligible_count,
            "embargoed_count": self.embargoed_count,
            "predicted_recommended_count": self.predicted_recommended_count,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


@dataclass(frozen=True)
class GapFillLotReconciliation:
    """Per-batch ledger row binding one recalled lot to its final bucket and origin."""

    lot_id: str
    recall_origin: str
    supply_source: str
    in_original_pool: bool
    added_by_gap_fill: bool
    final_bucket: str
    dispatch_mode: str | None = None
    trigger_rule_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "recall_origin": self.recall_origin,
            "supply_source": self.supply_source,
            "in_original_pool": self.in_original_pool,
            "added_by_gap_fill": self.added_by_gap_fill,
            "final_bucket": self.final_bucket,
            "dispatch_mode": self.dispatch_mode,
            "trigger_rule_id": self.trigger_rule_id,
        }


@dataclass(frozen=True)
class GapFillReport:
    """Observable outcome of the demand-driven gap-fill expansion for one run."""

    triggered: bool
    status: str
    reason: str
    target_count: int
    base_recommended_count: int
    shortfall: int
    base_recall_depth: int
    external_supply_count: int
    compliant_supply_count: int
    excluded_noncompliant_lot_ids: tuple[str, ...] = ()
    duplicate_lot_ids: tuple[str, ...] = ()
    rounds_run: int = 0
    max_depth_reached: int = 0
    added_recalled_lot_ids: tuple[str, ...] = ()
    added_recommended_lot_ids: tuple[str, ...] = ()
    added_overflow_lot_ids: tuple[str, ...] = ()
    added_embargoed_lot_ids: tuple[str, ...] = ()
    original_embargoed_lot_ids: tuple[str, ...] = ()
    banned_leak_lot_ids: tuple[str, ...] = ()
    final_recommended_count: int = 0
    remaining_shortfall: int = 0
    stop_reason: str = ""
    elapsed_ms: float = 0.0
    rounds: tuple[GapFillRoundTrace, ...] = field(default_factory=tuple)
    reconciliation: tuple[GapFillLotReconciliation, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggered": self.triggered,
            "status": self.status,
            "reason": self.reason,
            "stop_reason": self.stop_reason,
            "target_count": self.target_count,
            "base_recommended_count": self.base_recommended_count,
            "shortfall": self.shortfall,
            "base_recall_depth": self.base_recall_depth,
            "external_supply_count": self.external_supply_count,
            "compliant_supply_count": self.compliant_supply_count,
            "excluded_noncompliant_lot_ids": list(self.excluded_noncompliant_lot_ids),
            "duplicate_lot_ids": list(self.duplicate_lot_ids),
            "rounds_run": self.rounds_run,
            "max_depth_reached": self.max_depth_reached,
            "added_recalled_lot_ids": list(self.added_recalled_lot_ids),
            "added_recommended_lot_ids": list(self.added_recommended_lot_ids),
            "added_overflow_lot_ids": list(self.added_overflow_lot_ids),
            "added_embargoed_lot_ids": list(self.added_embargoed_lot_ids),
            "original_embargoed_lot_ids": list(self.original_embargoed_lot_ids),
            "banned_leak_lot_ids": list(self.banned_leak_lot_ids),
            "final_recommended_count": self.final_recommended_count,
            "remaining_shortfall": self.remaining_shortfall,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "rounds": [r.to_dict() for r in self.rounds],
            "reconciliation": [row.to_dict() for row in self.reconciliation],
        }

    @classmethod
    def not_triggered(
        cls,
        *,
        reason: str,
        target_count: int,
        base_recommended_count: int,
        base_recall_depth: int,
        external_supply_count: int = 0,
        compliant_supply_count: int = 0,
        original_embargoed_lot_ids: Sequence[str] = (),
    ) -> "GapFillReport":
        shortfall = max(0, int(target_count) - int(base_recommended_count))
        return cls(
            triggered=False,
            status=STATUS_NOT_TRIGGERED,
            reason=reason,
            stop_reason=reason,
            target_count=int(target_count),
            base_recommended_count=int(base_recommended_count),
            shortfall=shortfall,
            base_recall_depth=int(base_recall_depth),
            external_supply_count=int(external_supply_count),
            compliant_supply_count=int(compliant_supply_count),
            original_embargoed_lot_ids=tuple(original_embargoed_lot_ids),
            final_recommended_count=int(base_recommended_count),
            remaining_shortfall=shortfall,
        )
