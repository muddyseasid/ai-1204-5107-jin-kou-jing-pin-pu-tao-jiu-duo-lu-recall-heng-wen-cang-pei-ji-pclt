"""Public facade for the demand-driven gap-fill (补位扩大召回) coordinator.

The coordinator only runs *after* the original-depth M1->M3->M4->M5 pass has
proven the final row is short of target.  It then performs bounded expansion
rounds over the merged primary + compliant outside-cellar universe, re-runs M4
guard on every merged pool (so banned lots can never re-enter), and finally
emits one authoritative merged M4/M5 result plus a per-batch reconciliation for
M7 ledger accounting.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from wine_cellar_recall.cellar_score_fuser.contracts import FusionResult
from wine_cellar_recall.gap_fill_recall.contracts import (
    ORIGIN_EXTERNAL_SUPPLY,
    STOP_DEADLINE,
    STOP_DEPTH_CAP,
    STOP_MAX_ROUNDS,
    STOP_NO_COMPLIANT_SUPPLY,
    STOP_SUPPLY_EXHAUSTED,
    STOP_TARGET_MET,
    STATUS_FILLED,
    STATUS_NOT_TRIGGERED,
    STATUS_SHORTFALL,
    GapFillPolicy,
    GapFillReport,
    GapFillRoundTrace,
)
from wine_cellar_recall.gap_fill_recall.planner import (
    build_merged_fusion,
    build_reconciliation_rows,
    build_supply_universe,
    merge_candidate_pool,
    plan_round_depth,
    summarize_added_buckets,
)
from wine_cellar_recall.ips_vintage_debias import IpsVintageDebiasService
from wine_cellar_recall.stock_freeze_sync.contracts import FreezeStateToken
from wine_cellar_recall.terroir_vec_recall import TerroirQuery, TerroirVecRecallService
from wine_cellar_recall.thermal_ship_guard.contracts import RouteThermalTelemetry, ThermalGuardReport
from wine_cellar_recall.vintage_lex_recall import LexRecallQuery, VintageLexRecallService


@dataclass(frozen=True)
class GapFillContext:
    """All inputs the coordinator needs from the runtime entry."""

    query_id: str
    query_text: str
    telemetry: RouteThermalTelemetry
    token: FreezeStateToken
    target_count: int
    base_recall_depth: int
    base_fusion: FusionResult
    base_guard: ThermalGuardReport
    base_recommended_count: int
    base_debias: Any = None
    primary_catalog: Sequence[Mapping[str, Any]] = ()
    external_catalog: Sequence[Mapping[str, Any]] = ()
    fuser: Any = None
    guard_service: Any = None
    debias_service: IpsVintageDebiasService | None = None
    bm25_policy: dict[str, Any] | None = None
    terroir_policy: dict[str, Any] | None = None
    aroma_vector: dict[str, float] | None = None
    target_vintage: int | None = None
    region_filter: str | None = None


@dataclass(frozen=True)
class GapFillOutcome:
    """Authoritative merged pipeline outputs plus the gap-fill audit report."""

    merged_fusion: FusionResult
    merged_guard: ThermalGuardReport
    merged_debias: Any
    report: GapFillReport
    origin_by_lot: dict[str, str] = field(default_factory=dict)
    source_by_lot: dict[str, str] = field(default_factory=dict)
    merged_catalog: tuple[dict[str, Any], ...] = ()


class GapFillRecallService:
    """Coordinates bounded expanded recall, safety re-guard, and ledger reconciliation."""

    def __init__(self, policy: GapFillPolicy | None = None) -> None:
        self.policy = policy or GapFillPolicy()

    @classmethod
    def from_policy(cls, policy_dict: dict[str, Any] | None = None) -> "GapFillRecallService":
        return cls(policy=GapFillPolicy.from_dict(policy_dict))

    def execute(self, ctx: GapFillContext) -> GapFillOutcome:
        """Run the expansion loop and return merged M3/M4/M5 outputs with reconciliation."""
        started = time.monotonic()
        policy = self.policy
        target = max(1, int(ctx.target_count))
        base_rec = int(ctx.base_recommended_count)
        shortfall = max(0, target - base_rec)
        base_depth = max(1, int(ctx.base_recall_depth))

        merged_items, origin_by_lot, source_by_lot, excluded_ids, duplicate_ids = build_supply_universe(
            ctx.primary_catalog,
            ctx.external_catalog,
            require_compliant=policy.require_compliant_supply,
        )
        external_total = len(list(ctx.external_catalog or ()))
        compliant_external = sum(
            1
            for item in (ctx.external_catalog or ())
            if origin_by_lot.get(str(item.get("lot_id"))) == ORIGIN_EXTERNAL_SUPPLY
        )
        original_embargoed = tuple(sorted({slip.lot_id for slip in ctx.base_guard.intercepted_slips}))

        if compliant_external <= 0:
            # No compliant outside-cellar source: do not expand scoring; keep the
            # original pool and reports as the authoritative accounting result.
            report = GapFillReport(
                triggered=False,
                status=STATUS_NOT_TRIGGERED,
                reason=STOP_NO_COMPLIANT_SUPPLY,
                stop_reason=STOP_NO_COMPLIANT_SUPPLY,
                target_count=target,
                base_recommended_count=base_rec,
                shortfall=shortfall,
                base_recall_depth=base_depth,
                external_supply_count=external_total,
                compliant_supply_count=0,
                excluded_noncompliant_lot_ids=excluded_ids,
                duplicate_lot_ids=duplicate_ids,
                original_embargoed_lot_ids=original_embargoed,
                final_recommended_count=base_rec,
                remaining_shortfall=shortfall,
                elapsed_ms=(time.monotonic() - started) * 1000.0,
            )
            return GapFillOutcome(
                merged_fusion=ctx.base_fusion,
                merged_guard=ctx.base_guard,
                merged_debias=ctx.base_debias,
                report=report,
                origin_by_lot=origin_by_lot,
                source_by_lot=source_by_lot,
                merged_catalog=tuple(merged_items),
            )

        # Expanded indices are built lazily: full-quota queries never reach here.
        merged_lex = VintageLexRecallService.from_catalog(merged_items, ctx.bm25_policy)
        merged_vec = TerroirVecRecallService.from_catalog(merged_items, ctx.terroir_policy)
        merged_categories = {
            str(item["lot_id"]): str(item.get("sensitivity_category", "standard_fine_wine"))
            for item in merged_items
        }
        merged_exposure = IpsVintageDebiasService.build_exposure_map(merged_items)

        # Preserve the original recall pool verbatim as the seed of the merged ledger pool.
        pool: dict[str, Any] = {cand.lot_id: cand for cand in ctx.base_fusion.candidates}
        original_pool_ids = tuple(cand.lot_id for cand in ctx.base_fusion.candidates)

        rounds: list[GapFillRoundTrace] = []
        added_order: list[str] = []
        max_depth_reached = base_depth
        stop_reason = STOP_MAX_ROUNDS
        deadline_at = (
            started + float(policy.deadline_seconds) if policy.deadline_seconds is not None else None
        )
        target_met = False
        supply_exhausted = False
        deadline_hit = False
        last_weights: dict[str, float] = dict(ctx.base_fusion.effective_weights)
        last_channels: tuple[str, ...] = ctx.base_fusion.active_channels
        last_fallback = ctx.base_fusion.fallback_mode

        for round_index in range(1, int(policy.max_expansion_rounds) + 1):
            if deadline_at is not None and time.monotonic() >= deadline_at:
                deadline_hit = True
                stop_reason = STOP_DEADLINE
                break

            depth = plan_round_depth(
                policy,
                base_depth=base_depth,
                shortfall=shortfall,
                round_index=round_index,
            )
            max_depth_reached = max(max_depth_reached, depth)
            round_started = time.monotonic()

            lex_summary = merged_lex.recall(
                LexRecallQuery(
                    query_id=ctx.query_id,
                    query_text=ctx.query_text,
                    target_vintage=ctx.target_vintage,
                    region_filter=ctx.region_filter,
                    top_k=depth,
                )
            )
            vec_summary = merged_vec.recall(
                TerroirQuery(
                    query_id=ctx.query_id,
                    target_vector=dict(ctx.aroma_vector or {}),
                    query_text=ctx.query_text,
                    top_k=depth,
                )
            )
            exp_fusion = ctx.fuser.fuse(
                query_id=ctx.query_id,
                lexical_hits=lex_summary.hits,
                terroir_hits=vec_summary.hits,
                freeze_token=ctx.token,
                top_k=depth,
                use_cache=True,
            )
            last_weights = dict(exp_fusion.effective_weights or last_weights)
            last_channels = exp_fusion.active_channels or last_channels
            last_fallback = exp_fusion.fallback_mode or last_fallback

            _pool_list, new_ids = merge_candidate_pool(pool, exp_fusion.candidates)
            for lot_id in new_ids:
                if lot_id not in added_order:
                    added_order.append(lot_id)

            provisional = build_merged_fusion(
                ctx.query_id,
                ctx.token.version,
                ctx.token.policy_hash,
                list(pool.values()),
                fallback_mode=last_fallback,
                active_channels=last_channels,
                effective_weights=last_weights,
            )
            round_guard = ctx.guard_service.evaluate_fusion_result(
                provisional, ctx.telemetry, merged_categories
            )
            eligible_count = len(round_guard.eligible_candidates)
            embargoed_count = len(round_guard.intercepted_slips)
            predicted_rec = min(target, eligible_count) if eligible_count > 0 else 0

            rounds.append(
                GapFillRoundTrace(
                    round_index=round_index,
                    recall_depth=depth,
                    lexical_hit_count=len(lex_summary.hits),
                    terroir_hit_count=len(vec_summary.hits),
                    fusion_candidate_count=len(exp_fusion.candidates),
                    pool_total=len(pool),
                    new_lot_count=len(new_ids),
                    eligible_count=eligible_count,
                    embargoed_count=embargoed_count,
                    predicted_recommended_count=predicted_rec,
                    elapsed_ms=(time.monotonic() - round_started) * 1000.0,
                )
            )

            if predicted_rec >= target:
                target_met = True
                stop_reason = STOP_TARGET_MET
                break
            if not new_ids:
                supply_exhausted = True
                stop_reason = STOP_SUPPLY_EXHAUSTED
                break
            if round_index >= int(policy.max_expansion_rounds):
                stop_reason = STOP_MAX_ROUNDS

        if not target_met:
            if deadline_hit:
                stop_reason = STOP_DEADLINE
            elif supply_exhausted:
                stop_reason = STOP_SUPPLY_EXHAUSTED
            elif max_depth_reached >= int(policy.max_expanded_depth):
                stop_reason = STOP_DEPTH_CAP
            else:
                stop_reason = STOP_MAX_ROUNDS

        # Authoritative final pass over the full union pool through M4 + M5.
        merged_fusion = build_merged_fusion(
            ctx.query_id,
            ctx.token.version,
            ctx.token.policy_hash,
            list(pool.values()),
            fallback_mode=last_fallback,
            active_channels=last_channels,
            effective_weights=last_weights,
        )
        merged_guard = ctx.guard_service.evaluate_fusion_result(
            merged_fusion, ctx.telemetry, merged_categories
        )
        merged_debias = ctx.debias_service.rerank(
            merged_guard, merged_exposure, top_k=target
        )

        recommended_ids = {offer.lot_id for offer in merged_debias.ranked_offers}
        overflow_ids = set(merged_debias.overflow_lot_ids)
        embargoed_ids = {slip.lot_id for slip in merged_guard.intercepted_slips}

        added_rec = tuple(added_order)
        added_recommended, added_overflow, added_embargoed = summarize_added_buckets(
            added_rec, recommended_ids, overflow_ids, embargoed_ids
        )
        banned_leak = tuple(sorted(set(original_embargoed) & recommended_ids))
        final_rec_count = len(merged_debias.ranked_offers)
        remaining_shortfall = max(0, target - final_rec_count)
        filled = remaining_shortfall == 0

        reconciliation = build_reconciliation_rows(
            merged_fusion.candidates,
            origin_by_lot=origin_by_lot,
            source_by_lot=source_by_lot,
            original_pool_ids=original_pool_ids,
            guard_report=merged_guard,
            debias_report=merged_debias,
        )

        if filled:
            status = STATUS_FILLED
            reason = (
                f"扩大召回 {len(rounds)} 轮、池内新增 {len(added_order)} 个仓外批次后，"
                f"终排达到目标 {target} 支"
            )
        else:
            status = STATUS_SHORTFALL
            reason = (
                f"扩大召回结束（{stop_reason}）：终排 {final_rec_count}/{target}，"
                f"仍缺 {remaining_shortfall} 支；已禁发批次未泄漏"
            )

        report = GapFillReport(
            triggered=True,
            status=status,
            reason=reason,
            stop_reason=stop_reason,
            target_count=target,
            base_recommended_count=base_rec,
            shortfall=shortfall,
            base_recall_depth=base_depth,
            external_supply_count=external_total,
            compliant_supply_count=compliant_external,
            excluded_noncompliant_lot_ids=excluded_ids,
            duplicate_lot_ids=duplicate_ids,
            rounds_run=len(rounds),
            max_depth_reached=max_depth_reached,
            added_recalled_lot_ids=added_rec,
            added_recommended_lot_ids=added_recommended,
            added_overflow_lot_ids=added_overflow,
            added_embargoed_lot_ids=added_embargoed,
            original_embargoed_lot_ids=original_embargoed,
            banned_leak_lot_ids=banned_leak,
            final_recommended_count=final_rec_count,
            remaining_shortfall=remaining_shortfall,
            elapsed_ms=(time.monotonic() - started) * 1000.0,
            rounds=tuple(rounds),
            reconciliation=reconciliation,
        )

        return GapFillOutcome(
            merged_fusion=merged_fusion,
            merged_guard=merged_guard,
            merged_debias=merged_debias,
            report=report,
            origin_by_lot=origin_by_lot,
            source_by_lot=source_by_lot,
            merged_catalog=tuple(merged_items),
        )


# Descriptive aliases for callers that prefer the coordinator/service vocabulary.
GapFillService = GapFillRecallService
GapFillCoordinator = GapFillRecallService
