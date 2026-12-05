"""Pure planning and per-batch reconciliation helpers for gap-fill expansion."""

from __future__ import annotations

import math
from collections import OrderedDict
from typing import Any, Mapping, Sequence

from wine_cellar_recall.cellar_score_fuser.contracts import FusedWineCandidate, FusionResult
from wine_cellar_recall.gap_fill_recall.contracts import (
    BUCKET_EMBARGOED,
    BUCKET_OVERFLOW,
    BUCKET_RECOMMENDED,
    NON_COMPLIANT_STATUSES,
    ORIGIN_EXTERNAL_SUPPLY,
    ORIGIN_PRIMARY_CELLAR,
    GapFillLotReconciliation,
    GapFillPolicy,
)
from wine_cellar_recall.ips_vintage_debias.contracts import IpsDebiasReport
from wine_cellar_recall.thermal_ship_guard.contracts import ThermalGuardReport

#: Catalog fields that may carry the outside-warehouse source label.
SOURCE_FIELDS: tuple[str, ...] = (
    "supply_source",
    "warehouse_name",
    "warehouse_id",
    "source_name",
    "supplier",
    "origin_warehouse",
)
ORIGIN_FIELDS: tuple[str, ...] = ("recall_origin", "supply_origin", "catalog_origin", "origin_scope")
COMPLIANCE_FIELDS: tuple[str, ...] = ("compliance_status", "compliance", "clearance_status", "customs_status")


def normalize_status(value: Any) -> str:
    """Normalize a compliance/status label for deterministic comparison."""
    if value is None:
        return "COMPLIANT"
    text = str(value).strip().upper().replace("-", "_").replace(" ", "_")
    return text or "COMPLIANT"


def is_compliant_supply_item(item: Mapping[str, Any], *, require_gate: bool = True) -> bool:
    """Return False only when an explicit non-compliant/hold status is present."""
    if not require_gate:
        return True
    for field_name in COMPLIANCE_FIELDS:
        if field_name in item and item.get(field_name) is not None:
            if normalize_status(item[field_name]) in NON_COMPLIANT_STATUSES:
                return False
    # Explicit boolean gates.
    if item.get("compliant") is False or item.get("customs_cleared") is False:
        return False
    if item.get("shippable") is False or item.get("available") is False:
        return False
    return True


def supply_source_label(item: Mapping[str, Any], default: str) -> str:
    """Extract a human/ledger-friendly warehouse/source label from a catalog item."""
    for field_name in SOURCE_FIELDS:
        value = item.get(field_name)
        if value not in (None, ""):
            return str(value)
    for field_name in ORIGIN_FIELDS:
        value = item.get(field_name)
        if value not in (None, ""):
            return str(value)
    return default


def item_origin(item: Mapping[str, Any], *, external: bool) -> str:
    """Determine the recall origin tag for one catalog item."""
    for field_name in ORIGIN_FIELDS:
        value = item.get(field_name)
        if value not in (None, ""):
            tag = str(value).strip().lower()
            if tag in ("external_supply", "external", "outside_cellar", "outside_warehouse", "仓外", "外部货源"):
                return ORIGIN_EXTERNAL_SUPPLY
            if tag in ("primary_cellar", "primary", "main_cellar", "主力酒窖", "主仓"):
                return ORIGIN_PRIMARY_CELLAR
    return ORIGIN_EXTERNAL_SUPPLY if external else ORIGIN_PRIMARY_CELLAR


def build_supply_universe(
    primary_items: Sequence[Mapping[str, Any]],
    external_items: Sequence[Mapping[str, Any]],
    *,
    require_compliant: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str], tuple[str, ...], tuple[str, ...]]:
    """Merge primary + compliant external catalogs into one recall universe.

    Returns ``(merged_items, origin_by_lot, source_by_lot, excluded_ids, duplicate_ids)``.
    Primary lot ids always win; external lots sharing a primary id are recorded as
    duplicates and never double-indexed.  Non-compliant external lots are excluded
    before any vector/lexical scoring.
    """
    merged: list[dict[str, Any]] = []
    origin_by_lot: dict[str, str] = {}
    source_by_lot: dict[str, str] = {}
    seen: set[str] = set()
    excluded: list[str] = []
    duplicates: list[str] = []

    for item in primary_items:
        lot_id = str(item["lot_id"])
        if lot_id in seen:
            duplicates.append(lot_id)
            continue
        seen.add(lot_id)
        merged.append(dict(item))
        origin_by_lot[lot_id] = item_origin(item, external=False)
        source_by_lot[lot_id] = supply_source_label(item, "primary_cellar")

    for item in external_items:
        lot_id = str(item["lot_id"])
        if lot_id in seen:
            duplicates.append(lot_id)
            continue
        if not is_compliant_supply_item(item, require_gate=require_compliant):
            excluded.append(lot_id)
            continue
        seen.add(lot_id)
        merged.append(dict(item))
        origin_by_lot[lot_id] = item_origin(item, external=True)
        source_by_lot[lot_id] = supply_source_label(item, "external_supply")

    return merged, origin_by_lot, source_by_lot, tuple(excluded), tuple(duplicates)


def plan_round_depth(
    policy: GapFillPolicy,
    *,
    base_depth: int,
    shortfall: int,
    round_index: int,  # 1-based
) -> int:
    """Compute the bounded channel depth for one expansion round.

    The first jump carries an over-fetch cushion ``ceil(shortfall * factor)`` so
    that embargo/truncation attrition does not force a one-lot-at-a-time loop;
    later rounds deepen by ``depth_step`` up to the hard cap.
    """
    base = max(1, int(base_depth))
    r = max(1, int(round_index))
    cushion = math.ceil(max(0, int(shortfall)) * max(1.0, float(policy.over_fetch_factor)))
    first_jump = max(int(policy.depth_step), cushion)
    depth = base + first_jump + (r - 1) * int(policy.depth_step)
    return max(1, min(int(policy.max_expanded_depth), depth))


def merge_candidate_pool(
    pool: "OrderedDict[str, FusedWineCandidate] | dict[str, FusedWineCandidate]",
    additions: Sequence[FusedWineCandidate],
) -> tuple[list[FusedWineCandidate], list[str]]:
    """Append newly seen lots to the preserved original pool; return ordered pool + new ids."""
    new_ids: list[str] = []
    for candidate in additions:
        if candidate.lot_id not in pool:
            pool[candidate.lot_id] = candidate
            new_ids.append(candidate.lot_id)
    return list(pool.values()), new_ids


def order_candidates(candidates: Sequence[FusedWineCandidate]) -> tuple[FusedWineCandidate, ...]:
    """Deterministic final pool ordering: fused score desc, lot id asc."""
    return tuple(sorted(candidates, key=lambda c: (-float(c.fused_score), c.lot_id)))


def build_merged_fusion(
    query_id: str,
    token_version: int,
    token_policy_hash: str,
    candidates: Sequence[FusedWineCandidate],
    *,
    fallback_mode: str,
    active_channels: Sequence[str],
    effective_weights: Mapping[str, float],
) -> FusionResult:
    """Assemble the authoritative merged-pool FusionResult for M4/M5/M7."""
    ordered = order_candidates(candidates)
    return FusionResult(
        query_id=query_id,
        freeze_version=token_version,
        policy_hash=token_policy_hash,
        candidates=ordered,
        active_channels=tuple(active_channels),
        effective_weights=dict(effective_weights),
        fallback_mode=fallback_mode,
        cache_hit=False,
    )


def bucket_maps(
    guard_report: ThermalGuardReport,
    debias_report: IpsDebiasReport,
) -> tuple[dict[str, str], dict[str, str], set[str], set[str], set[str]]:
    """Return per-lot bucket + trigger-rule maps and the three disjoint id sets."""
    recommended = {offer.lot_id for offer in debias_report.ranked_offers}
    overflow = set(debias_report.overflow_lot_ids)
    embargoed = {slip.lot_id for slip in guard_report.intercepted_slips}
    dispatch_by_lot: dict[str, str] = {
        cand.lot_id: cand.dispatch_mode for cand in guard_report.eligible_candidates
    }
    rule_by_lot: dict[str, str] = {
        slip.lot_id: slip.trigger_rule_id for slip in guard_report.intercepted_slips
    }
    bucket_by_lot: dict[str, str] = {}
    for lot_id in recommended:
        bucket_by_lot[lot_id] = BUCKET_RECOMMENDED
    for lot_id in overflow:
        bucket_by_lot[lot_id] = BUCKET_OVERFLOW
    for lot_id in embargoed:
        bucket_by_lot[lot_id] = BUCKET_EMBARGOED
    return bucket_by_lot, rule_by_lot, recommended, overflow, embargoed


def build_reconciliation_rows(
    merged_candidates: Sequence[FusedWineCandidate],
    *,
    origin_by_lot: Mapping[str, str],
    source_by_lot: Mapping[str, str],
    original_pool_ids: Sequence[str],
    guard_report: ThermalGuardReport,
    debias_report: IpsDebiasReport,
) -> tuple[GapFillLotReconciliation, ...]:
    """Build one ledger reconciliation row per recalled lot (orders/overflow/embargo)."""
    bucket_by_lot, rule_by_lot, _rec, _ov, _em = bucket_maps(guard_report, debias_report)
    dispatch_by_lot = {c.lot_id: c.dispatch_mode for c in guard_report.eligible_candidates}
    original_set = set(original_pool_ids)
    rows: list[GapFillLotReconciliation] = []
    for cand in merged_candidates:
        lot_id = cand.lot_id
        bucket = bucket_by_lot.get(lot_id)
        if bucket is None:
            # Conservation should never leave a recalled lot unbucketed; keep it visible.
            bucket = "unaccounted"
        rows.append(
            GapFillLotReconciliation(
                lot_id=lot_id,
                recall_origin=origin_by_lot.get(lot_id, ORIGIN_PRIMARY_CELLAR),
                supply_source=source_by_lot.get(lot_id, "primary_cellar"),
                in_original_pool=lot_id in original_set,
                added_by_gap_fill=lot_id not in original_set,
                final_bucket=bucket,
                dispatch_mode=dispatch_by_lot.get(lot_id),
                trigger_rule_id=rule_by_lot.get(lot_id),
            )
        )
    rows.sort(key=lambda row: (row.final_bucket, row.recall_origin, row.lot_id))
    return tuple(rows)


def summarize_added_buckets(
    added_ids: Sequence[str],
    recommended: set[str],
    overflow: set[str],
    embargoed: set[str],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Partition replenished lot ids into final recommended/overflow/embargo buckets."""
    added_set = set(added_ids)
    rec = tuple(sorted(added_set & recommended))
    ovf = tuple(sorted(added_set & overflow))
    emb = tuple(sorted(added_set & embargoed))
    return rec, ovf, emb


class GapFillPlanner:
    """Namespace facade exposing the pure gap-fill planning/reconciliation functions."""

    build_supply_universe = staticmethod(build_supply_universe)
    plan_round_depth = staticmethod(plan_round_depth)
    merge_candidate_pool = staticmethod(merge_candidate_pool)
    build_merged_fusion = staticmethod(build_merged_fusion)
    build_reconciliation_rows = staticmethod(build_reconciliation_rows)
    summarize_added_buckets = staticmethod(summarize_added_buckets)
    is_compliant_supply_item = staticmethod(is_compliant_supply_item)
