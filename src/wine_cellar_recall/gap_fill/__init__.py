"""Compatibility package for the gap-fill (补位扩大召回) subsystem.

Canonical implementation lives in :mod:`wine_cellar_recall.gap_fill_recall`;
this package re-exports the same public surface under the shorter
``wine_cellar_recall.gap_fill`` import path, including the conventional
``gap_fill.service`` / ``gap_fill.contracts`` / ``gap_fill.planner`` submodules.
"""

from __future__ import annotations

from wine_cellar_recall.gap_fill_recall import *  # noqa: F401,F403
from wine_cellar_recall.gap_fill_recall import (  # noqa: F401
    GapFillContext,
    GapFillCoordinator,
    GapFillLotReconciliation,
    GapFillOutcome,
    GapFillPlanner,
    GapFillPolicy,
    GapFillRecallService,
    GapFillReport,
    GapFillRoundTrace,
    GapFillService,
    build_reconciliation_rows,
    build_supply_universe,
    plan_round_depth,
)

__all__ = [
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
    "build_reconciliation_rows",
    "build_supply_universe",
    "plan_round_depth",
]
