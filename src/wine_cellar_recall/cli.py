"""Command-line interface and runtime orchestrator for wine cellar recall & thermal embargo."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from wine_cellar_recall.cellar_score_fuser import CellarScoreFuserService
from wine_cellar_recall.core import CellarWalStore, load_cellar_policy
from wine_cellar_recall.gap_fill_recall import (
    ORIGIN_PRIMARY_CELLAR,
    GapFillContext,
    GapFillPolicy,
    GapFillRecallService,
    GapFillReport,
    build_reconciliation_rows,
)
from wine_cellar_recall.ips_vintage_debias import IpsVintageDebiasService
from wine_cellar_recall.sommelier_eval_log import SommelierEvalLogService
from wine_cellar_recall.stock_freeze_sync import (
    StaleVersionConflictError,
    StockFreezeSyncService,
    ThermalEmbargoRule,
)
from wine_cellar_recall.terroir_vec_recall import TerroirQuery, TerroirVecRecallService
from wine_cellar_recall.thermal_ship_guard import (
    RouteThermalTelemetry,
    ThermalShipGuardService,
)
from wine_cellar_recall.vintage_lex_recall import LexRecallQuery, VintageLexRecallService


def project_root_dir() -> Path:
    """Resolve repository root directory relative to this module."""
    return Path(__file__).resolve().parents[2]


def load_json_file(path: Path | str) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _resolve_external_catalog_path(
    root: Path,
    external_catalog_path: Path | str | bool | None,
    *,
    auto_default: bool = True,
) -> Path | None:
    """Resolve the compliant outside-cellar supply catalog path.

    ``None`` means auto-discover the shipped sample supply file (and the
    ``CELLAR_EXTERNAL_CATALOG_PATH`` env override); ``False`` explicitly disables
    loading; a string/Path is an explicit location.  When ``auto_default`` is
    False (e.g. the caller replaced the primary catalog with a custom fixture),
    only an explicit path or env override is honored.
    """
    if external_catalog_path is False:
        return None
    if isinstance(external_catalog_path, (str, Path)):
        return Path(external_catalog_path)
    env_path = os.environ.get("CELLAR_EXTERNAL_CATALOG_PATH")
    if env_path:
        return Path(env_path)
    if not auto_default:
        return None
    default_file = root / "sample_data" / "cellar_external_supply_normal.json"
    return default_file if default_file.is_file() else None


class CellarRecallRuntime:
    """Wires M1..M7 services over a shared SQLite WAL database and cellar catalog."""

    def __init__(
        self,
        db_path: Path | str,
        policy: dict[str, Any],
        catalog_items: list[dict[str, Any]],
        routes_by_code: dict[str, RouteThermalTelemetry] | None = None,
        external_catalog_items: list[dict[str, Any]] | None = None,
    ) -> None:
        self.policy = policy
        self.catalog_items = list(catalog_items)
        # Compliant 仓外 / outside-cellar supply pool used only by gap-fill expansion.
        self.external_catalog_items = list(external_catalog_items or [])
        self.routes_by_code = dict(routes_by_code or {})
        self.lot_categories = {
            str(item["lot_id"]): str(item.get("sensitivity_category", "standard_fine_wine"))
            for item in self.catalog_items
        }
        self.external_lot_categories = {
            str(item["lot_id"]): str(item.get("sensitivity_category", "standard_fine_wine"))
            for item in self.external_catalog_items
        }

        self.store = CellarWalStore(db_path)
        self.lex_service = VintageLexRecallService.from_catalog(
            self.catalog_items, policy.get("bm25")
        )
        self.vec_service = TerroirVecRecallService.from_catalog(
            self.catalog_items, policy.get("terroir_vector")
        )
        self.freeze_service = StockFreezeSyncService.from_policy(self.store, policy)
        self.fuser_service = CellarScoreFuserService.from_policy(policy)
        self.guard_service = ThermalShipGuardService.from_policy(self.freeze_service, policy)
        self.debias_service = IpsVintageDebiasService.from_policy(policy)
        self.exposure_map = self.debias_service.build_exposure_map(self.catalog_items)
        self.audit_service = SommelierEvalLogService(self.store)
        self.gap_fill_policy = GapFillPolicy.from_dict(policy.get("gap_fill"))

    @classmethod
    def from_sample_data(
        cls,
        db_path: Path | str,
        policy_path: Path | str | None = None,
        catalog_path: Path | str | None = None,
        routes_path: Path | str | None = None,
        external_catalog_path: Path | str | bool | None = None,
    ) -> "CellarRecallRuntime":
        root = project_root_dir()
        policy = load_cellar_policy(policy_path)
        cat_file = Path(catalog_path) if catalog_path else (root / "sample_data" / "cellar_catalog_normal.json")
        route_file = Path(routes_path) if routes_path else (root / "sample_data" / "thermal_routes_normal.json")
        catalog_doc = load_json_file(cat_file)
        routes_doc = load_json_file(route_file)
        routes_map = {
            r["route_code"]: RouteThermalTelemetry.from_dict(r)
            for r in (routes_doc.get("routes") or [])
        }

        external_items: list[dict[str, Any]] = []
        ext_path = _resolve_external_catalog_path(
            root,
            external_catalog_path,
            auto_default=(catalog_path is None),
        )
        if ext_path is not None and ext_path.is_file():
            external_doc = load_json_file(ext_path)
            external_items = list(external_doc.get("wines") or external_doc.get("supply_wines") or [])

        return cls(
            db_path=db_path,
            policy=policy,
            catalog_items=list(catalog_doc.get("wines") or []),
            routes_by_code=routes_map,
            external_catalog_items=external_items,
        )

    def run_pipeline(
        self,
        query_id: str,
        query_text: str,
        telemetry: RouteThermalTelemetry,
        aroma_vector: dict[str, float] | None = None,
        target_vintage: int | None = None,
        region_filter: str | None = None,
        recall_top_k: int = 12,
        final_top_k: int = 6,
        export_json_path: Path | str | None = None,
        gap_fill_enabled: bool | None = None,
        external_catalog_items: list[dict[str, Any]] | None = None,
        gap_fill_config: dict[str, Any] | None = None,
        **_aliases: Any,
    ) -> dict[str, Any]:
        """Execute M1+M2 recall -> M6 token -> M3 fusion -> M4 guard -> M5 debias -> M7 audit.

        Demand-driven gap-fill (M8): if the original-depth final row is short of
        ``final_top_k`` and compliant outside-cellar supply is configured, bounded
        expanded recall merges replenished lots into the original pool and the
        merged pool goes through one authoritative M4/M5/M7 accounting pass.
        Full-quota queries keep the original recall depth and never build the
        expanded indices or run extra vector scoring.
        """
        gap_enabled, gap_config, ext_items = self._resolve_gap_fill_options(
            gap_fill_enabled=gap_fill_enabled,
            gap_fill_config=gap_fill_config,
            external_catalog_items=external_catalog_items,
            aliases=_aliases,
        )
        if ext_items is None:
            # Per-call override absent -> use the supply pool wired into the runtime.
            ext_items = self.external_catalog_items
        gap_policy = GapFillPolicy.from_dict({**(self.policy.get("gap_fill") or {}), **(gap_config or {})})
        if gap_enabled is not None:
            gap_policy = GapFillPolicy(**{**gap_policy.to_dict(), "enabled": bool(gap_enabled)})

        token = self.freeze_service.current_state_token()
        # ---- Original recall depth: untouched for every query (no extra compute). ----
        lex_summary = self.lex_service.recall(
            LexRecallQuery(
                query_id=query_id,
                query_text=query_text,
                target_vintage=target_vintage,
                region_filter=region_filter,
                top_k=recall_top_k,
            )
        )
        vec_summary = self.vec_service.recall(
            TerroirQuery(
                query_id=query_id,
                target_vector=aroma_vector or {},
                query_text=query_text,
                top_k=recall_top_k,
            )
        )
        fusion_res = self.fuser_service.fuse(
            query_id=query_id,
            lexical_hits=lex_summary.hits,
            terroir_hits=vec_summary.hits,
            freeze_token=token,
            top_k=recall_top_k,
            use_cache=True,
        )
        guard_rep = self.guard_service.evaluate_fusion_result(
            fusion_result=fusion_res,
            telemetry=telemetry,
            lot_categories=self.lot_categories,
        )
        debias_rep = self.debias_service.rerank(
            guard_report=guard_rep,
            exposure_by_lot=self.exposure_map,
            top_k=final_top_k,
        )

        target_count = max(1, int(final_top_k))
        base_recommended_count = len(debias_rep.ranked_offers)
        shortfall = max(0, target_count - base_recommended_count)
        origin_by_lot: dict[str, str] = {
            str(item["lot_id"]): ORIGIN_PRIMARY_CELLAR for item in self.catalog_items
        }
        source_by_lot: dict[str, str] = {
            str(item["lot_id"]): str(item.get("warehouse_id") or item.get("supply_source") or "primary_cellar")
            for item in self.catalog_items
        }

        gap_report: GapFillReport
        if not gap_policy.enabled:
            gap_report = GapFillReport.not_triggered(
                reason="disabled",
                target_count=target_count,
                base_recommended_count=base_recommended_count,
                base_recall_depth=recall_top_k,
                external_supply_count=len(ext_items or []),
                original_embargoed_lot_ids=(s.lot_id for s in guard_rep.intercepted_slips),
            )
        elif shortfall <= 0:
            # 满额查询：保持原召回深度，不触发扩大召回、不构建扩展索引。
            gap_report = GapFillReport.not_triggered(
                reason="already_full",
                target_count=target_count,
                base_recommended_count=base_recommended_count,
                base_recall_depth=recall_top_k,
                external_supply_count=len(ext_items or []),
                original_embargoed_lot_ids=(s.lot_id for s in guard_rep.intercepted_slips),
            )
        elif not ext_items:
            gap_report = GapFillReport.not_triggered(
                reason="no_external_supply",
                target_count=target_count,
                base_recommended_count=base_recommended_count,
                base_recall_depth=recall_top_k,
                external_supply_count=0,
                original_embargoed_lot_ids=(s.lot_id for s in guard_rep.intercepted_slips),
            )
        else:
            coordinator = GapFillRecallService(gap_policy)
            outcome = coordinator.execute(
                GapFillContext(
                    query_id=query_id,
                    query_text=query_text,
                    telemetry=telemetry,
                    token=token,
                    target_count=target_count,
                    base_recall_depth=int(recall_top_k),
                    base_fusion=fusion_res,
                    base_guard=guard_rep,
                    base_debias=debias_rep,
                    base_recommended_count=base_recommended_count,
                    primary_catalog=self.catalog_items,
                    external_catalog=list(ext_items),
                    fuser=self.fuser_service,
                    guard_service=self.guard_service,
                    debias_service=self.debias_service,
                    bm25_policy=self.policy.get("bm25"),
                    terroir_policy=self.policy.get("terroir_vector"),
                    aroma_vector=aroma_vector,
                    target_vintage=target_vintage,
                    region_filter=region_filter,
                )
            )
            fusion_res = outcome.merged_fusion
            guard_rep = outcome.merged_guard
            debias_rep = outcome.merged_debias
            gap_report = outcome.report
            origin_by_lot = dict(outcome.origin_by_lot)
            source_by_lot = dict(outcome.source_by_lot)

        # Per-batch reconciliation for the M7 ledger (orders / overflow / embargo).
        if gap_report.triggered and gap_report.reconciliation:
            reconciliation_dicts = [row.to_dict() for row in gap_report.reconciliation]
        else:
            rows = build_reconciliation_rows(
                fusion_res.candidates,
                origin_by_lot=origin_by_lot,
                source_by_lot=source_by_lot,
                original_pool_ids=tuple(cand.lot_id for cand in fusion_res.candidates),
                guard_report=guard_rep,
                debias_report=debias_rep,
            )
            reconciliation_dicts = [row.to_dict() for row in rows]

        audit_rec = self.audit_service.record_run(
            fusion_result=fusion_res,
            guard_report=guard_rep,
            debias_report=debias_rep,
            expected_token=token,
            export_json_path=export_json_path,
            recall_reconciliation=reconciliation_dicts,
        )

        recommendations = []
        for offer_dict in audit_rec.recommendations:
            enriched = dict(offer_dict)
            enriched["recall_origin"] = origin_by_lot.get(str(enriched.get("lot_id")), ORIGIN_PRIMARY_CELLAR)
            recommendations.append(enriched)
        embargo_slips = []
        for slip_dict in audit_rec.embargo_slips:
            enriched = dict(slip_dict)
            enriched["recall_origin"] = origin_by_lot.get(str(enriched.get("lot_id")), ORIGIN_PRIMARY_CELLAR)
            embargo_slips.append(enriched)

        return {
            "run_id": audit_rec.run_id,
            "query_id": query_id,
            "freeze_state": token.to_dict(),
            "lexical_recall": {
                "hit_count": len(lex_summary.hits),
                "max_raw_score": round(lex_summary.max_raw_score, 6),
                "overflow_guarded": lex_summary.overflow_guarded,
            },
            "terroir_recall": {
                "hit_count": len(vec_summary.hits),
                "zero_variance_axes": list(vec_summary.zero_variance_axes),
                "sanitized_nonfinite_count": vec_summary.sanitized_nonfinite_count,
            },
            "fusion": {
                "candidate_count": len(fusion_res.candidates),
                "fallback_mode": fusion_res.fallback_mode,
                "cache_hit": fusion_res.cache_hit,
                "active_channels": list(fusion_res.active_channels),
                "effective_weights": {k: round(v, 4) for k, v in fusion_res.effective_weights.items()},
            },
            "thermal_guard": {
                "route_code": guard_rep.route_code,
                "eligible_count": len(guard_rep.eligible_candidates),
                "intercepted_count": len(guard_rep.intercepted_slips),
                "conflict_count": guard_rep.conflict_count,
                "telemetry_quarantined": guard_rep.telemetry_quarantined,
            },
            "ips_debias": {
                "recommended_count": len(debias_rep.ranked_offers),
                "overflow_count": len(debias_rep.overflow_lot_ids),
                "clipped_weight_count": debias_rep.clipped_weight_count,
                "effective_sample_size": round(debias_rep.effective_sample_size, 4),
            },
            "gap_fill": gap_report.to_dict(),
            "recall_reconciliation": reconciliation_dicts,
            "conservation": audit_rec.conservation.to_dict(),
            "recommendations": recommendations,
            "embargo_slips": embargo_slips,
        }

    @staticmethod
    def _resolve_gap_fill_options(
        *,
        gap_fill_enabled: bool | None,
        gap_fill_config: dict[str, Any] | None,
        external_catalog_items: list[dict[str, Any]] | None,
        aliases: dict[str, Any],
    ) -> tuple[bool | None, dict[str, Any], list[dict[str, Any]] | None]:
        """Normalize the many caller-facing spellings of gap-fill options."""
        config = dict(gap_fill_config or {})
        enabled = gap_fill_enabled

        raw_gap = aliases.get("gap_fill")
        if enabled is None:
            if isinstance(raw_gap, bool):
                enabled = raw_gap
            elif isinstance(raw_gap, dict):
                config.update(raw_gap)
                enabled = raw_gap.get("enabled", enabled)
            else:
                for alias_key in ("enable_gap_fill", "auto_expand_recall", "expand_on_shortfall"):
                    if alias_key in aliases:
                        enabled = bool(aliases[alias_key])
                        break

        ext_items = external_catalog_items
        if ext_items is None:
            for alias_key in (
                "external_supply_items",
                "supply_catalog_items",
                "replenishment_catalog_items",
                "external_catalog_items",
                "supply_wines",
            ):
                value = aliases.get(alias_key)
                if isinstance(value, list):
                    ext_items = [dict(item) for item in value if isinstance(item, dict)]
                    break
            if ext_items is None:
                inline = aliases.get("external_catalog")
                if isinstance(inline, list):
                    ext_items = [dict(item) for item in inline if isinstance(item, dict)]
                elif isinstance(inline, (str, Path)):
                    doc = load_json_file(inline)
                    ext_items = list(doc.get("wines") or doc.get("supply_wines") or [])

        return enabled, config, ext_items



def run_demo_scenario(db_path: Path | str | None = None) -> dict[str, Any]:
    """Run full normal sommelier recall + WAL freeze version propagation demo."""
    root = project_root_dir()
    queries_doc = load_json_file(root / "sample_data" / "sommelier_queries_normal.json")
    queries = list(queries_doc.get("queries") or [])

    if db_path is not None:
        return _execute_demo_with_db(Path(db_path), queries)

    with tempfile.TemporaryDirectory(prefix="wine_cellar_demo_") as tmpdir:
        return _execute_demo_with_db(Path(tmpdir) / "demo_cellar.db", queries)


def _execute_demo_with_db(db_file: Path, queries: list[dict[str, Any]]) -> dict[str, Any]:
    runtime = CellarRecallRuntime.from_sample_data(db_path=db_file)
    initial_token = runtime.freeze_service.current_state_token()

    runs: list[dict[str, Any]] = []
    for item in queries:
        route_code = str(item["destination_route"])
        telemetry = runtime.routes_by_code[route_code]
        runs.append(
            runtime.run_pipeline(
                query_id=str(item["query_id"]),
                query_text=str(item["query_text"]),
                telemetry=telemetry,
                aroma_vector=item.get("aroma_vector"),
                target_vintage=item.get("target_vintage"),
                final_top_k=int(item.get("top_k", 5)),
            )
        )

    # Demonstrate M6 WAL version bump propagating to M3 cache invalidation & M4 hard embargo.
    heatwave_rule = ThermalEmbargoRule(
        rule_id="R-EMERGENCY-NORTH-HEAT",
        scope_route="SH-BJ-NORTH",
        scope_zone="BORDEAUX_VAULT_B",
        action="HARD_EMBARGO",
        priority=120,
        max_ambient_c=23.0,
        reason="华北干线突发高温预警，波尔多仓暂停发运",
    )
    updated_snap = runtime.freeze_service.upsert_rule(
        expected_version=initial_token.version,
        new_rule=heatwave_rule,
        updated_by="sommelier-ops-cli",
        change_reason="summer_heatwave_escalation",
    )
    first_query = queries[0]
    post_update_run = runtime.run_pipeline(
        query_id=str(first_query["query_id"]),
        query_text=str(first_query["query_text"]),
        telemetry=runtime.routes_by_code[str(first_query["destination_route"])],
        aroma_vector=first_query.get("aroma_vector"),
        target_vintage=first_query.get("target_vintage"),
        final_top_k=int(first_query.get("top_k", 5)),
    )
    cache_stats = runtime.fuser_service.cache_stats()
    summary = runtime.audit_service.ledger_summary()
    return {
        "mode": "demo",
        "wal_journal_mode": runtime.freeze_service.wal_journal_mode(),
        "initial_freeze_state": initial_token.to_dict(),
        "updated_freeze_state": updated_snap.state_token().to_dict(),
        "cache_stats": cache_stats.to_dict(),
        "initial_runs": runs,
        "post_freeze_update_run": post_update_run,
        "ledger_summary": summary.to_dict(),
    }


def run_degraded_scenario(db_path: Path | str | None = None) -> dict[str, Any]:
    """Run dirty/degraded data resilience suite covering all registered traps."""
    root = project_root_dir()
    policy = load_cellar_policy()
    degraded_doc = load_json_file(root / "sample_data" / "cellar_degraded_batch.json")

    if db_path is not None:
        return _execute_degraded_with_db(Path(db_path), policy, degraded_doc)

    with tempfile.TemporaryDirectory(prefix="wine_cellar_degraded_") as tmpdir:
        return _execute_degraded_with_db(Path(tmpdir) / "degraded_cellar.db", policy, degraded_doc)


def _execute_degraded_with_db(
    db_file: Path,
    policy: dict[str, Any],
    degraded_doc: dict[str, Any],
) -> dict[str, Any]:
    runtime = CellarRecallRuntime(
        db_path=db_file,
        policy=policy,
        catalog_items=list(degraded_doc.get("wines") or []),
    )
    cases = degraded_doc.get("degraded_cases") or {}
    results: dict[str, Any] = {}

    for case_name, payload in cases.items():
        telemetry = RouteThermalTelemetry.from_dict(payload)
        results[case_name] = runtime.run_pipeline(
            query_id=str(payload["query_id"]),
            query_text=str(payload["query_text"]),
            telemetry=telemetry,
            aroma_vector=payload.get("aroma_vector"),
            final_top_k=5,
        )

    # Verify TRAP-26 optimistic lock conflict on stale version write.
    snap = runtime.freeze_service.current_snapshot()
    stale_conflict_caught = False
    conflict_detail = ""
    try:
        runtime.freeze_service.commit_rules(
            expected_version=snap.version + 99,
            rules=snap.rules,
            updated_by="stale-writer",
            change_reason="intentional_stale_check",
        )
    except StaleVersionConflictError as exc:
        stale_conflict_caught = True
        conflict_detail = str(exc)

    return {
        "mode": "degraded",
        "scenario_id": degraded_doc.get("scenario_id"),
        "wal_journal_mode": runtime.freeze_service.wal_journal_mode(),
        "cases": results,
        "optimistic_lock_guard": {
            "stale_conflict_caught": stale_conflict_caught,
            "detail": conflict_detail,
        },
        "ledger_summary": runtime.audit_service.ledger_summary().to_dict(),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wine-cellar-cli",
        description="Fine wine multi-channel sommelier recall and cold-chain thermal embargo CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run full normal recall + WAL embargo propagation demo")
    p_demo.add_argument("--db", default=None, help="Optional SQLite WAL database path")

    p_deg = sub.add_parser("degraded", help="Run degraded/dirty data resilience verification")
    p_deg.add_argument("--db", default=None, help="Optional SQLite WAL database path")

    p_rec = sub.add_parser("recall", help="Execute a custom sommelier selection query")
    p_rec.add_argument("--query", required=True, help="Sommelier free-text query")
    p_rec.add_argument("--destination", default="SH-BJ-NORTH", help="Shipping route code")
    p_rec.add_argument("--ambient-c", type=float, default=None, help="Override ambient temp in C")
    p_rec.add_argument("--no-reefer", action="store_true", help="Disable reefer cold-chain availability")
    p_rec.add_argument("--vintage", type=int, default=None, help="Target wine vintage year")
    p_rec.add_argument("--top-k", type=int, default=5, help="Maximum recommendations to return")
    p_rec.add_argument("--db", default=None, help="Optional SQLite WAL database path")
    p_rec.add_argument("--export-json", default=None, help="Optional atomic JSON audit output path")
    p_rec.add_argument(
        "--external-catalog",
        default=None,
        help="Optional JSON catalog of compliant outside-cellar supply (defaults to shipped sample)",
    )
    p_rec.add_argument(
        "--no-gap-fill",
        action="store_true",
        help="Disable demand-driven expanded recall even when the final row is short",
    )
    p_rec.add_argument(
        "--gap-max-rounds",
        type=int,
        default=None,
        help="Bounded maximum gap-fill expansion rounds (policy override)",
    )

    p_gap = sub.add_parser(
        "gap-fill",
        help="Scripted whole-main-cellar embargo scenario with compliant outside supply replenishment",
    )
    p_gap.add_argument("--query", default="波尔多左岸 2016 黑醋栗 单宁 陈年 配战斧牛排", help="Sommelier query")
    p_gap.add_argument("--destination", default="SH-BJ-NORTH", help="Shipping route code")
    p_gap.add_argument("--top-k", type=int, default=6, help="Target final recommendation count")
    p_gap.add_argument("--db", default=None, help="Optional SQLite WAL database path")
    p_gap.add_argument("--external-catalog", default=None, help="Override external supply catalog JSON")
    p_gap.add_argument(
        "--block-external-zone",
        default="OUTER_XIAMEN_BONDED_J",
        help="External supply zone to additionally hard-embargo (proves no replenishment leak); empty disables",
    )
    p_gap.add_argument("--embargo-max-temp-c", type=float, default=20.0, help="Trigger cutoff for scripted embargo rules")
    p_gap.add_argument("--export-json", default=None, help="Optional atomic JSON audit output path")

    p_frz = sub.add_parser("freeze-route", help="Commit a new thermal embargo rule to SQLite WAL")
    p_frz.add_argument("--db", required=True, help="SQLite WAL database path")
    p_frz.add_argument("--rule-id", required=True, help="Unique embargo rule identifier")
    p_frz.add_argument("--route", default="*", help="Route code or *")
    p_frz.add_argument("--zone", default="*", help="Cellar zone or *")
    p_frz.add_argument(
        "--action",
        choices=["HARD_EMBARGO", "TEMP_LOCK", "CONDITIONAL_REEFER", "ALLOW"],
        default="HARD_EMBARGO",
    )
    p_frz.add_argument("--priority", type=int, default=110, help="Rule priority integer")
    p_frz.add_argument("--max-temp-c", type=float, default=26.0, help="Trigger temperature cutoff (C)")
    p_frz.add_argument("--expected-version", type=int, required=True, help="Expected CAS version")
    p_frz.add_argument("--reason", default="manual_thermal_freeze", help="Audit reason")
    p_frz.add_argument("--updated-by", default="ops-cli", help="Operator identity")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        payload = run_demo_scenario(db_path=args.db)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        payload = run_degraded_scenario(db_path=args.db)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "recall":
        if args.db:
            payload = _run_custom_recall(Path(args.db), args)
        else:
            with tempfile.TemporaryDirectory(prefix="wine_cellar_rec_") as tmpdir:
                payload = _run_custom_recall(Path(tmpdir) / "recall.db", args)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "gap-fill":
        if args.db:
            payload = run_gap_fill_scenario(db_path=Path(args.db), args=args)
        else:
            with tempfile.TemporaryDirectory(prefix="wine_cellar_gap_") as tmpdir:
                payload = run_gap_fill_scenario(db_path=Path(tmpdir) / "gapfill.db", args=args)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "freeze-route":
        runtime = CellarRecallRuntime.from_sample_data(db_path=args.db)
        rule = ThermalEmbargoRule(
            rule_id=args.rule_id,
            scope_route=args.route,
            scope_zone=args.zone,
            action=args.action,
            priority=args.priority,
            max_ambient_c=args.max_temp_c,
            reason=args.reason,
        )
        try:
            snap = runtime.freeze_service.upsert_rule(
                expected_version=args.expected_version,
                new_rule=rule,
                updated_by=args.updated_by,
                change_reason=args.reason,
            )
        except StaleVersionConflictError as exc:
            err = {
                "error": "stale_version_conflict",
                "message": str(exc),
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
            }
            print(json.dumps(err, ensure_ascii=False, indent=2))
            return 2
        print(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return 0

    return 1


def _run_custom_recall(db_file: Path, args: argparse.Namespace) -> dict[str, Any]:
    runtime = CellarRecallRuntime.from_sample_data(
        db_path=db_file,
        external_catalog_path=getattr(args, "external_catalog", None),
    )
    base_tel = runtime.routes_by_code.get(
        args.destination,
        RouteThermalTelemetry(
            route_code=args.destination,
            destination_city=args.destination,
            ambient_temp=22.0,
            temp_unit="C",
            reefer_available=True,
        ),
    )
    telemetry = RouteThermalTelemetry(
        route_code=base_tel.route_code,
        destination_city=base_tel.destination_city,
        ambient_temp=args.ambient_c if args.ambient_c is not None else base_tel.ambient_temp,
        temp_unit=base_tel.temp_unit,
        reefer_available=(not args.no_reefer) and base_tel.reefer_available,
        cellar_zone_temps_c=base_tel.cellar_zone_temps_c,
        transit_hours=base_tel.transit_hours,
    )
    gap_config = None
    if getattr(args, "gap_max_rounds", None) is not None:
        gap_config = {"max_expansion_rounds": int(args.gap_max_rounds)}
    return runtime.run_pipeline(
        query_id="CLI-CUSTOM-RECALL",
        query_text=args.query,
        telemetry=telemetry,
        target_vintage=args.vintage,
        final_top_k=args.top_k,
        export_json_path=args.export_json,
        gap_fill_enabled=not bool(getattr(args, "no_gap_fill", False)),
        gap_fill_config=gap_config,
    )


#: The five registered primary cellar zones that constitute the 主力酒窖 warehouse.
MAIN_CELLAR_ZONES: tuple[str, ...] = (
    "BURGUNDY_VAULT_A",
    "BORDEAUX_VAULT_B",
    "CHAMPAGNE_CHILL_C",
    "ITALY_PIEDMONT_D",
    "NEW_WORLD_E",
)


def run_gap_fill_scenario(db_path: Path | str, args: argparse.Namespace | None = None) -> dict[str, Any]:
    """Scripted scenario: main cellar whole-warehouse embargo -> bounded external补位 -> ledger对账."""
    if args is None:
        args = argparse.Namespace(
            query="波尔多左岸 2016 黑醋栗 单宁 陈年 配战斧牛排",
            destination="SH-BJ-NORTH",
            top_k=6,
            external_catalog=None,
            block_external_zone="OUTER_XIAMEN_BONDED_J",
            embargo_max_temp_c=20.0,
            export_json=None,
        )

    runtime = CellarRecallRuntime.from_sample_data(
        db_path=db_path,
        external_catalog_path=getattr(args, "external_catalog", None),
    )
    route_code = str(getattr(args, "destination", "SH-BJ-NORTH"))
    telemetry = runtime.routes_by_code.get(route_code)
    if telemetry is None:
        telemetry = RouteThermalTelemetry(
            route_code=route_code,
            destination_city=route_code,
            ambient_temp=23.5,
            temp_unit="C",
            reefer_available=True,
            cellar_zone_temps_c={},
        )

    initial_version = runtime.freeze_service.current_state_token().version
    committed_rules: list[dict[str, Any]] = []
    version = initial_version
    cutoff = float(getattr(args, "embargo_max_temp_c", 20.0))

    # 1) 主力酒窖整仓禁发：对五个主温区在该干线逐区提交 HARD_EMBARGO（CAS 版本推进）。
    for index, zone in enumerate(MAIN_CELLAR_ZONES):
        rule = ThermalEmbargoRule(
            rule_id=f"R-GAP-MAIN-{zone}",
            scope_route=route_code,
            scope_zone=zone,
            action="HARD_EMBARGO",
            priority=200 + index,
            max_ambient_c=cutoff,
            reason=f"主力酒窖 {zone} 整仓高温/维保禁发，前排批次全部拦截",
        )
        snap = runtime.freeze_service.upsert_rule(
            expected_version=version,
            new_rule=rule,
            updated_by="gap-fill-scenario",
            change_reason="main_cellar_whole_warehouse_embargo",
        )
        version = snap.version
        committed_rules.append(rule.to_dict())

    # 2) 追加一条仓外货源温区禁发，验证补位批次同样过 M4、禁发批次不得借补位漏出。
    blocked_zone = str(getattr(args, "block_external_zone", "") or "").strip()
    if blocked_zone:
        ext_rule = ThermalEmbargoRule(
            rule_id=f"R-GAP-EXT-{blocked_zone}",
            scope_route=route_code,
            scope_zone=blocked_zone,
            action="HARD_EMBARGO",
            priority=260,
            max_ambient_c=cutoff,
            reason=f"仓外合规货源温区 {blocked_zone} 临时抽检禁发，补位批次同步拦截",
        )
        snap = runtime.freeze_service.upsert_rule(
            expected_version=version,
            new_rule=ext_rule,
            updated_by="gap-fill-scenario",
            change_reason="external_supply_zone_embargo",
        )
        version = snap.version
        committed_rules.append(ext_rule.to_dict())

    result = runtime.run_pipeline(
        query_id="GAP-FILL-SCENARIO-001",
        query_text=str(getattr(args, "query", "")),
        telemetry=telemetry,
        target_vintage=2016 if "2016" in str(getattr(args, "query", "")) else None,
        final_top_k=int(getattr(args, "top_k", 6)),
        export_json_path=getattr(args, "export_json", None),
    )
    summary = runtime.audit_service.ledger_summary()
    return {
        "mode": "gap_fill",
        "scenario": "main_cellar_whole_warehouse_embargo_with_external_supply",
        "route_code": route_code,
        "committed_embargo_rules": committed_rules,
        "final_freeze_version": version,
        "external_supply_lots_loaded": len(runtime.external_catalog_items),
        "pipeline": result,
        "ledger_summary": summary.to_dict(),
    }


if __name__ == "__main__":
    sys.exit(main())
