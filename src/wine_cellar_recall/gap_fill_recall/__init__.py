"""M8 gap-fill recall (补位扩大召回): bounded expanded recall for embargo-short final rows.

Public facade for the demand-driven replenishment coordinator, its policy and
per-batch reconciliation contracts.  The subsystem is invoked by the multi-channel
selection entry (``CellarRecallRuntime.run_pipeline``) only when the original
depth leaves the final row below target and compliant outside-cellar supply exists.
"""

from wine_cellar_recall.gap_fill_recall.contracts import (
    BUCKET_EMBARGOED,
    BUCKET_OVERFLOW,
    BUCKET_RECOMMENDED,
    NON_COMPLIANT_STATUSES,
    ORIGIN_EXTERNAL_SUPPLY,
    ORIGIN_PRIMARY_CELLAR,
    STOP_DEADLINE,
    STOP_DEPTH_CAP,
    STOP_DISABLED,
    STOP_MAX_ROUNDS,
    STOP_NO_COMPLIANT_SUPPLY,
    STOP_NO_EXTERNAL_SUPPLY,
    STOP_ALREADY_FULL,
    STOP_SUPPLY_EXHAUSTED,
    STOP_TARGET_MET,
    STATUS_FILLED,
    STATUS_NOT_TRIGGERED,
    STATUS_SHORTFALL,
    GapFillLotReconciliation,
    GapFillPolicy,
    GapFillReport,
    GapFillRoundTrace,
)
from wine_cellar_recall.gap_fill_recall.planner import (
    GapFillPlanner,
    build_reconciliation_rows,
    build_supply_universe,
    plan_round_depth,
)
from wine_cellar_recall.gap_fill_recall.service import (
    GapFillContext,
    GapFillCoordinator,
    GapFillOutcome,
    GapFillRecallService,
    GapFillService,
)

# Descriptive aliases for callers that prefer the "replenishment / slot-fill" vocabulary.
ReplenishmentPolicy = GapFillPolicy
ReplenishmentReport = GapFillReport
ReplenishmentCoordinator = GapFillRecallService
SlotFillPlanner = GapFillRecallService

__all__ = [
    "BUCKET_EMBARGOED",
    "BUCKET_OVERFLOW",
    "BUCKET_RECOMMENDED",
    "NON_COMPLIANT_STATUSES",
    "ORIGIN_EXTERNAL_SUPPLY",
    "ORIGIN_PRIMARY_CELLAR",
    "STOP_ALREADY_FULL",
    "STOP_DEADLINE",
    "STOP_DEPTH_CAP",
    "STOP_DISABLED",
    "STOP_MAX_ROUNDS",
    "STOP_NO_COMPLIANT_SUPPLY",
    "STOP_NO_EXTERNAL_SUPPLY",
    "STOP_SUPPLY_EXHAUSTED",
    "STOP_TARGET_MET",
    "STATUS_FILLED",
    "STATUS_NOT_TRIGGERED",
    "STATUS_SHORTFALL",
    "GapFillContext",
    "GapFillCoordinator",
    "GapFillLotReconciliation",
    "GapFillOutcome",
    "GapFillPlanner",
    "GapFillPolicy",
    "GapFillRecallService",
    "GapFillReport",
    "GapFillRoundTrace",
    "GapFillService",
    "ReplenishmentCoordinator",
    "ReplenishmentPolicy",
    "ReplenishmentReport",
    "SlotFillPlanner",
    "build_reconciliation_rows",
    "build_supply_universe",
    "plan_round_depth",
]
