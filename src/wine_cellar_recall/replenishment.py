"""Compatibility entry point for replenishment / 仓外补位 recall.

Canonical implementation: :mod:`wine_cellar_recall.gap_fill_recall`.
"""

from __future__ import annotations

from wine_cellar_recall.gap_fill_recall import (
    GapFillContext as ReplenishmentContext,
    GapFillLotReconciliation as ReplenishmentLotRow,
    GapFillOutcome as ReplenishmentOutcome,
    GapFillPolicy as ReplenishmentPolicy,
    GapFillRecallService as ReplenishmentService,
    GapFillReport as ReplenishmentReport,
    GapFillRoundTrace as ReplenishmentRoundTrace,
    build_reconciliation_rows as build_replenishment_reconciliation,
    build_supply_universe as build_replenishment_universe,
    plan_round_depth as plan_replenishment_depth,
)

__all__ = [
    "ReplenishmentContext",
    "ReplenishmentLotRow",
    "ReplenishmentOutcome",
    "ReplenishmentPolicy",
    "ReplenishmentRoundTrace",
    "ReplenishmentReport",
    "ReplenishmentService",
    "build_replenishment_reconciliation",
    "build_replenishment_universe",
    "plan_replenishment_depth",
]
