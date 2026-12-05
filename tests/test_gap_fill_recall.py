"""Tests for M8 demand-driven gap-fill recall (补位扩大召回).

Covers the task contract:
- whole main-cellar embargo leaves the final row short; compliant outside supply
  is expanded only on shortfall and fills the target;
- already-full queries keep the original recall depth (no extra vector scoring);
- embargoed batches never leak through replenishment (M4 re-guard + blocklist);
- replenished and original batches reconcile per-lot into M7 ledger buckets
  (recommended / overflow / embargoed) with conservation invariants.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from wine_cellar_recall.cli import CellarRecallRuntime, main as cli_main
from wine_cellar_recall.gap_fill_recall import (
    GapFillPolicy,
    build_supply_universe,
    plan_round_depth,
)
from wine_cellar_recall.server import CellarApiServer
from wine_cellar_recall.stock_freeze_sync import ThermalEmbargoRule
from wine_cellar_recall.thermal_ship_guard import RouteThermalTelemetry

DIMENSIONS = (
    "acidity", "tannin", "oak", "minerality", "red_fruit", "dark_fruit",
    "citrus", "floral", "spice", "salinity", "aging_potential", "body",
)


def aroma(**overrides: float) -> dict[str, float]:
    vector = {dim: 0.6 for dim in DIMENSIONS}
    vector.update(overrides)
    return vector


def make_lot(
    lot_id: str,
    name: str,
    zone: str,
    *,
    vintage: int = 2016,
    notes: str = "波尔多左岸 黑醋栗 单宁 橡木 陈年",
    category: str = "classified_bordeaux",
    vector: dict[str, float] | None = None,
    origin: str | None = None,
    compliance: str | None = None,
    source: str | None = None,
) -> dict:
    item = {
        "lot_id": lot_id,
        "wine_name": name,
        "estate": name.split(" ")[0],
        "appellation": f"{zone} AOC 波尔多左岸",
        "region_group": "Bordeaux Left Bank",
        "vintage": vintage,
        "varietals": ["Cabernet Sauvignon", "Merlot", "Cabernet Franc"],
        "tasting_notes": notes,
        "cellar_zone": zone,
        "sensitivity_category": category,
        "provenance_score": 0.9,
        "aroma_vector": vector or aroma(tannin=0.9, dark_fruit=0.95, aging_potential=0.95, oak=0.82),
        "exposure_history": {"avg_display_rank": 2.0, "impressions": 120, "clicks": 24, "orders": 6},
    }
    if origin is not None:
        item["supply_origin"] = origin
    if compliance is not None:
        item["compliance_status"] = compliance
    if source is not None:
        item["supply_source"] = source
    return item


def primary_catalog() -> list[dict]:
    return [
        make_lot("LOT-PRI-A1", "Chateau Primary A1 2016", "MAIN_ZONE_A"),
        make_lot("LOT-PRI-A2", "Chateau Primary A2 2016", "MAIN_ZONE_A", notes="波尔多 黑醋栗 单宁 2016"),
        make_lot("LOT-PRI-A3", "Chateau Primary A3 2015", "MAIN_ZONE_A", vintage=2015),
        make_lot("LOT-PRI-B1", "Chateau Primary B1 2016", "MAIN_ZONE_B"),
        make_lot("LOT-PRI-B2", "Chateau Primary B2 2016", "MAIN_ZONE_B", notes="波尔多左岸 黑果 香料 单宁"),
        make_lot("LOT-PRI-B3", "Chateau Primary B3 2018", "MAIN_ZONE_B", vintage=2018),
    ]


def external_catalog() -> list[dict]:
    items = [
        make_lot(
            f"LOT-EXT-OK{i}",
            f"Chateau Outside Compliant {i} 2016",
            "EXT_ZONE_OK",
            origin="external_supply",
            source="仓外合规保税仓",
            vector=aroma(tannin=0.91 + i * 0.005, dark_fruit=0.95, aging_potential=0.96, oak=0.84),
        )
        for i in range(1, 7)
    ]
    items.append(
        make_lot(
            "LOT-EXT-BLOCK",
            "Chateau Outside Held Zone 2016",
            "EXT_ZONE_HOLD",
            origin="external_supply",
            source="仓外临时禁发温区",
            vector=aroma(tannin=0.93, dark_fruit=0.96, aging_potential=0.97),
        )
    )
    items.append(
        make_lot(
            "LOT-EXT-QUAR",
            "Chateau Outside Quarantined 2016",
            "EXT_ZONE_BAD",
            origin="external_supply",
            compliance="QUARANTINED",
            source="仓外待检货源",
        )
    )
    return items


def make_telemetry() -> RouteThermalTelemetry:
    return RouteThermalTelemetry(
        route_code="T-GAP",
        destination_city="GapTest",
        ambient_temp=25.0,
        temp_unit="C",
        reefer_available=True,
        cellar_zone_temps_c={},
        transit_hours=12,
    )


def embargo_rule(rule_id: str, zone: str, priority: int, action: str = "HARD_EMBARGO") -> ThermalEmbargoRule:
    return ThermalEmbargoRule(
        rule_id=rule_id,
        scope_route="T-GAP",
        scope_zone=zone,
        action=action,
        priority=priority,
        max_ambient_c=20.0,
        reason=f"test embargo {zone}",
    )


def make_runtime(
    tmpdir: Path,
    *,
    external: list[dict] | None = None,
    gap_config: dict | None = None,
    db_name: str = "gap_test.db",
) -> CellarRecallRuntime:
    policy = {
        "bm25": {"k1": 1.35, "b": 0.72},
        "terroir_vector": {"dimensions": list(DIMENSIONS), "variance_floor": 1e-12},
        "fusion": {"rrf_k": 40, "rrf_blend": 0.55, "quantile_blend": 0.45, "cache_capacity": 128},
        "thermal_guard": {
            "default_max_ambient_c": 26.0,
            "reefer_threshold_c": 22.0,
            "hard_embargo_ambient_c": 30.0,
            "min_valid_temp_c": -30.0,
            "max_valid_temp_c": 65.0,
            "cellar_zone_limits_c": {},
            "sensitive_categories": ["grand_cru_burgundy", "vintage_champagne", "aged_barolo"],
        },
        "ips_debias": {"decay_eta": 0.85, "min_propensity": 0.12, "max_weight_cap": 6.5, "blend_alpha": 0.35},
        "gap_fill": gap_config or {
            "enabled": True,
            "max_expansion_rounds": 3,
            "depth_step": 8,
            "over_fetch_factor": 2.0,
            "max_expanded_depth": 48,
        },
        "initial_freeze_rules": [],
    }
    return CellarRecallRuntime(
        db_path=tmpdir / db_name,
        policy=policy,
        catalog_items=primary_catalog(),
        routes_by_code={"T-GAP": make_telemetry()},
        external_catalog_items=external if external is not None else external_catalog(),
    )


def commit_main_embargoes(rt: CellarRecallRuntime, *, include_external_hold: bool = True) -> None:
    version = rt.freeze_service.current_state_token().version
    for rule in (
        embargo_rule("R-MAIN-A", "MAIN_ZONE_A", 100),
        embargo_rule("R-MAIN-B", "MAIN_ZONE_B", 101),
    ):
        snap = rt.freeze_service.upsert_rule(
            expected_version=version, new_rule=rule, updated_by="test", change_reason="main embargo"
        )
        version = snap.version
    if include_external_hold:
        snap = rt.freeze_service.upsert_rule(
            expected_version=version,
            new_rule=embargo_rule("R-EXT-HOLD", "EXT_ZONE_HOLD", 110),
            updated_by="test",
            change_reason="external zone embargo",
        )


def assert_reconciliation_matches(result: dict, testcase: unittest.TestCase) -> None:
    """Every per-batch ledger row must match the three final bucket id sets."""
    rec_ids = {r["lot_id"] for r in result["recommendations"]}
    slip_ids = {s["lot_id"] for s in result["embargo_slips"]}
    rows = result["recall_reconciliation"]
    testcase.assertEqual(len(rows), result["conservation"]["unique_recalled_count"])
    bucket_counts = {"recommended": 0, "overflow": 0, "embargoed": 0}
    row_buckets: dict[str, str] = {}
    for row in rows:
        bucket = row["final_bucket"]
        bucket_counts[bucket] += 1
        row_buckets[row["lot_id"]] = bucket
    testcase.assertEqual(bucket_counts["recommended"], len(rec_ids))
    testcase.assertEqual(bucket_counts["embargoed"], len(slip_ids))
    testcase.assertEqual(
        bucket_counts["overflow"], result["conservation"]["overflow_truncated_count"]
    )
    for lot_id in rec_ids:
        testcase.assertEqual(row_buckets[lot_id], "recommended")
    for lot_id in slip_ids:
        testcase.assertEqual(row_buckets[lot_id], "embargoed")
    overflow_from_report = set()
    # Overflow ids are not directly in the top-level payload except via reconciliation;
    # verify conservation counts and disjointness instead.
    testcase.assertEqual(
        result["conservation"]["eligible_recommended_count"], len(rec_ids)
    )
    testcase.assertTrue(result["conservation"]["conservation_ok"])
    testcase.assertEqual(rec_ids & slip_ids, set())


class TestGapFillPolicyAndPlanner(unittest.TestCase):
    def test_policy_accepts_vocabulary_aliases_and_validates(self) -> None:
        policy = GapFillPolicy.from_dict(
            {
                "max_rounds": 2,
                "expand_top_k": 30,
                "step": 5,
                "timeout_seconds": 1.5,
                "auto_expand": False,
            }
        )
        self.assertEqual(policy.max_expansion_rounds, 2)
        self.assertEqual(policy.max_expanded_depth, 30)
        self.assertEqual(policy.depth_step, 5)
        self.assertEqual(policy.deadline_seconds, 1.5)
        self.assertFalse(policy.enabled)

        with self.assertRaises(ValueError):
            GapFillPolicy.from_dict({"max_expansion_rounds": 0})
        with self.assertRaises(ValueError):
            GapFillPolicy.from_dict({"max_expanded_depth": 0})

    def test_depth_plan_has_overfetch_cushion_and_hard_cap(self) -> None:
        policy = GapFillPolicy()  # step 8, factor 2.0, cap 48
        # shortfall 6 -> cushion 12 dominates step 8 -> first depth 12+12=24
        self.assertEqual(plan_round_depth(policy, base_depth=12, shortfall=6, round_index=1), 24)
        self.assertEqual(plan_round_depth(policy, base_depth=12, shortfall=6, round_index=2), 32)
        self.assertEqual(plan_round_depth(policy, base_depth=12, shortfall=6, round_index=3), 40)
        self.assertEqual(plan_round_depth(policy, base_depth=12, shortfall=6, round_index=4), 48)
        self.assertEqual(plan_round_depth(policy, base_depth=12, shortfall=6, round_index=9), 48)
        # No shortfall cushion -> pure step growth.
        self.assertEqual(plan_round_depth(policy, base_depth=12, shortfall=0, round_index=1), 20)

    def test_supply_universe_filters_non_compliant_and_dedupes(self) -> None:
        primary = [make_lot("LOT-P1", "Primary", "Z-A")]
        external = [
            make_lot("LOT-E1", "External OK", "Z-E", origin="external_supply"),
            make_lot("LOT-E2", "External Bad", "Z-BAD", compliance="REJECTED"),
            make_lot("LOT-P1", "Duplicate Of Primary", "Z-E", origin="external_supply"),
        ]
        merged, origins, sources, excluded, duplicates = build_supply_universe(primary, external)
        ids = {item["lot_id"] for item in merged}
        self.assertEqual(ids, {"LOT-P1", "LOT-E1"})
        self.assertEqual(excluded, ("LOT-E2",))
        self.assertEqual(duplicates, ("LOT-P1",))
        self.assertEqual(origins["LOT-P1"], "primary_cellar")
        self.assertEqual(origins["LOT-E1"], "external_supply")
        self.assertEqual(sources["LOT-E1"], "external_supply")


class TestGapFillRuntimeIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_gap_fill_")
        self.tmpdir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_embargo_shortfall_triggers_expansion_and_fills_target(self) -> None:
        rt = make_runtime(self.tmpdir)
        commit_main_embargoes(rt)

        result = rt.run_pipeline(
            query_id="GAP-INT-1",
            query_text="波尔多左岸 2016 黑醋栗 单宁",
            telemetry=make_telemetry(),
            aroma_vector=aroma(tannin=0.92, dark_fruit=0.96, aging_potential=0.96),
            target_vintage=2016,
            recall_top_k=8,
            final_top_k=5,
        )

        gf = result["gap_fill"]
        self.assertTrue(result["conservation"]["conservation_ok"])
        self.assertEqual(result["conservation"]["unique_recalled_count"], 13)
        self.assertEqual(result["conservation"]["eligible_recommended_count"], 5)
        self.assertEqual(result["conservation"]["overflow_truncated_count"], 1)
        self.assertEqual(result["conservation"]["embargo_intercepted_count"], 7)

        self.assertTrue(gf["triggered"])
        self.assertEqual(gf["status"], "filled")
        self.assertEqual(gf["stop_reason"], "target_met")
        self.assertEqual(gf["rounds_run"], 1)
        self.assertEqual(gf["base_recommended_count"], 0)
        self.assertEqual(gf["shortfall"], 5)
        self.assertEqual(gf["final_recommended_count"], 5)
        self.assertEqual(gf["remaining_shortfall"], 0)

        rec_ids = [r["lot_id"] for r in result["recommendations"]]
        self.assertEqual(len(rec_ids), 5)
        self.assertTrue(all(lot.startswith("LOT-EXT-OK") for lot in rec_ids), rec_ids)
        self.assertTrue(all(r["recall_origin"] == "external_supply" for r in result["recommendations"]))

        # The sixth compliant external lot lands in M5 overflow; the held-zone lot is embargoed.
        self.assertEqual(len(gf["added_recommended_lot_ids"]), 5)
        self.assertEqual(len(gf["added_overflow_lot_ids"]), 1)
        self.assertEqual(gf["added_embargoed_lot_ids"], ["LOT-EXT-BLOCK"])
        self.assertEqual(gf["excluded_noncompliant_lot_ids"], ["LOT-EXT-QUAR"])
        self.assertEqual(gf["banned_leak_lot_ids"], [])

        slip_ids = {s["lot_id"] for s in result["embargo_slips"]}
        self.assertTrue(
            {f"LOT-PRI-A{i}" for i in range(1, 4)} <= slip_ids
            and {f"LOT-PRI-B{i}" for i in range(1, 4)} <= slip_ids
        )
        self.assertIn("LOT-EXT-BLOCK", slip_ids)
        self.assertNotIn("LOT-EXT-QUAR", slip_ids)
        self.assertEqual(set(rec_ids) & slip_ids, set())

        assert_reconciliation_matches(result, self)

        # The same per-batch reconciliation is persisted in the M7 WAL ledger payload.
        recent = rt.audit_service.recent_runs(limit=5)
        self.assertEqual(len(recent), 1)
        persisted = recent[0]
        self.assertTrue(persisted["conservation"]["conservation_ok"])
        self.assertEqual(len(persisted["recall_reconciliation"]), 13)
        persisted_buckets = {}
        for row in persisted["recall_reconciliation"]:
            persisted_buckets.setdefault(row["final_bucket"], []).append(row["lot_id"])
        self.assertEqual(len(persisted_buckets["recommended"]), 5)
        self.assertEqual(len(persisted_buckets["overflow"]), 1)
        self.assertEqual(len(persisted_buckets["embargoed"]), 7)
        summary = rt.audit_service.ledger_summary()
        self.assertEqual(summary.total_recalled, 13)
        self.assertEqual(summary.total_recommended, 5)
        self.assertEqual(summary.total_embargoed, 7)
        self.assertEqual(summary.total_overflow, 1)
        self.assertAlmostEqual(summary.conservation_pass_rate, 1.0, places=6)

    def test_full_quota_query_keeps_original_depth_and_no_expansion(self) -> None:
        rt = make_runtime(self.tmpdir, db_name="full.db")
        vec_calls: list[int] = []
        lex_calls: list[int] = []
        orig_vec_recall = rt.vec_service.recall
        orig_lex_recall = rt.lex_service.recall

        def spy_vec(query):
            vec_calls.append(int(query.top_k))
            return orig_vec_recall(query)

        def spy_lex(query):
            lex_calls.append(int(query.top_k))
            return orig_lex_recall(query)

        rt.vec_service.recall = spy_vec  # type: ignore[method-assign]
        rt.lex_service.recall = spy_lex  # type: ignore[method-assign]

        result = rt.run_pipeline(
            query_id="GAP-FULL-1",
            query_text="波尔多左岸 2016 黑醋栗 单宁",
            telemetry=make_telemetry(),
            aroma_vector=aroma(tannin=0.9, dark_fruit=0.95),
            target_vintage=2016,
            recall_top_k=8,
            final_top_k=5,
        )

        self.assertEqual(vec_calls, [8])
        self.assertEqual(lex_calls, [8])
        gf = result["gap_fill"]
        self.assertFalse(gf["triggered"])
        self.assertEqual(gf["reason"], "already_full")
        self.assertEqual(gf["rounds_run"], 0)
        self.assertEqual(len(result["recommendations"]), 5)
        # Base recall is over the primary catalog only; external supply never enters a full query.
        self.assertTrue(all(r["recall_origin"] == "primary_cellar" for r in result["recommendations"]))
        self.assertTrue(result["conservation"]["conservation_ok"])

    def test_no_external_supply_does_not_expand(self) -> None:
        rt = make_runtime(self.tmpdir, external=[], db_name="noext.db")
        commit_main_embargoes(rt, include_external_hold=False)

        result = rt.run_pipeline(
            query_id="GAP-NOEXT-1",
            query_text="波尔多左岸 2016 黑醋栗",
            telemetry=make_telemetry(),
            aroma_vector=aroma(),
            recall_top_k=8,
            final_top_k=5,
        )
        gf = result["gap_fill"]
        self.assertFalse(gf["triggered"])
        self.assertEqual(gf["reason"], "no_external_supply")
        self.assertEqual(len(result["recommendations"]), 0)
        self.assertEqual(result["conservation"]["embargo_intercepted_count"], 6)
        self.assertTrue(result["conservation"]["conservation_ok"])

    def test_wildcard_embargo_blocks_every_supply_and_loop_stops_bounded(self) -> None:
        rt = make_runtime(self.tmpdir, db_name="wild.db")
        commit_main_embargoes(rt)
        version = rt.freeze_service.current_state_token().version
        snap = rt.freeze_service.upsert_rule(
            expected_version=version,
            new_rule=embargo_rule("R-WILD-ALL", "*", 300),
            updated_by="test",
            change_reason="wildcard whole route embargo",
        )
        self.assertGreaterEqual(snap.version, 4)

        result = rt.run_pipeline(
            query_id="GAP-WILD-1",
            query_text="波尔多左岸 2016 黑醋栗 单宁",
            telemetry=make_telemetry(),
            aroma_vector=aroma(tannin=0.92, dark_fruit=0.96),
            recall_top_k=8,
            final_top_k=5,
        )
        gf = result["gap_fill"]
        self.assertTrue(gf["triggered"])
        self.assertEqual(gf["status"], "shortfall_remaining")
        self.assertEqual(gf["stop_reason"], "supply_exhausted")
        self.assertGreaterEqual(gf["rounds_run"], 2)
        self.assertEqual(len(result["recommendations"]), 0)
        self.assertEqual(gf["remaining_shortfall"], 5)
        self.assertEqual(gf["banned_leak_lot_ids"], [])
        # Every merged lot (primary + compliant external) is intercepted; conservation holds.
        self.assertTrue(result["conservation"]["conservation_ok"])
        self.assertEqual(result["conservation"]["unique_recalled_count"], 13)
        self.assertEqual(result["conservation"]["embargo_intercepted_count"], 13)
        self.assertEqual(len(result["embargo_slips"]), 13)

    def test_all_external_supply_non_compliant_is_not_expanded(self) -> None:
        bad_external = [
            make_lot(
                "LOT-EXT-BAD1",
                "External Held Wine 2016",
                "EXT_ZONE_BAD",
                origin="external_supply",
                compliance="QUARANTINED",
            ),
            make_lot(
                "LOT-EXT-BAD2",
                "External Rejected Wine 2016",
                "EXT_ZONE_BAD2",
                origin="external_supply",
                compliance="REJECTED",
            ),
        ]
        rt = make_runtime(self.tmpdir, external=bad_external, db_name="badext.db")
        commit_main_embargoes(rt, include_external_hold=False)

        result = rt.run_pipeline(
            query_id="GAP-BADEXT-1",
            query_text="波尔多左岸 2016 黑醋栗",
            telemetry=make_telemetry(),
            aroma_vector=aroma(),
            recall_top_k=8,
            final_top_k=5,
        )
        gf = result["gap_fill"]
        self.assertFalse(gf["triggered"])
        self.assertEqual(gf["stop_reason"], "no_compliant_supply")
        self.assertEqual(set(gf["excluded_noncompliant_lot_ids"]), {"LOT-EXT-BAD1", "LOT-EXT-BAD2"})
        self.assertEqual(len(result["recommendations"]), 0)
        recalled_ids = {row["lot_id"] for row in result["recall_reconciliation"]}
        self.assertNotIn("LOT-EXT-BAD1", recalled_ids)
        self.assertNotIn("LOT-EXT-BAD2", recalled_ids)
        self.assertTrue(result["conservation"]["conservation_ok"])

    def test_gap_fill_can_be_disabled_per_call(self) -> None:
        rt = make_runtime(self.tmpdir, db_name="disabled.db")
        commit_main_embargoes(rt)
        result = rt.run_pipeline(
            query_id="GAP-OFF-1",
            query_text="波尔多左岸 2016 黑醋栗",
            telemetry=make_telemetry(),
            aroma_vector=aroma(),
            recall_top_k=8,
            final_top_k=5,
            gap_fill_enabled=False,
        )
        self.assertFalse(result["gap_fill"]["triggered"])
        self.assertEqual(result["gap_fill"]["reason"], "disabled")
        self.assertEqual(len(result["recommendations"]), 0)
        self.assertTrue(result["conservation"]["conservation_ok"])

    def test_per_call_inline_external_catalog_alias(self) -> None:
        rt = make_runtime(self.tmpdir, external=[], db_name="inline.db")
        commit_main_embargoes(rt, include_external_hold=False)
        inline = [
            make_lot("LOT-INLINE-1", "Inline External Wine 2016", "EXT_ZONE_OK", origin="external_supply"),
            make_lot("LOT-INLINE-2", "Inline External Wine 2016 B", "EXT_ZONE_OK", origin="external_supply"),
            make_lot("LOT-INLINE-3", "Inline External Wine 2016 C", "EXT_ZONE_OK", origin="external_supply"),
        ]
        result = rt.run_pipeline(
            query_id="GAP-INLINE-1",
            query_text="波尔多左岸 2016 黑醋栗 单宁",
            telemetry=make_telemetry(),
            aroma_vector=aroma(tannin=0.92, dark_fruit=0.96),
            recall_top_k=8,
            final_top_k=3,
            external_catalog_items=inline,
        )
        gf = result["gap_fill"]
        self.assertTrue(gf["triggered"])
        self.assertEqual(gf["status"], "filled")
        self.assertEqual(len(result["recommendations"]), 3)
        self.assertTrue(all(r["lot_id"].startswith("LOT-INLINE-") for r in result["recommendations"]))
        self.assertTrue(result["conservation"]["conservation_ok"])


class TestGapFillHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_gap_http_")
        self.tmpdir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _http_json(self, url: str, body: dict) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:  # pragma: no cover - defensive
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_http_gap_fill_route_and_full_query_no_expansion(self) -> None:
        db_path = self.tmpdir / "http_gap.db"
        server = CellarApiServer(
            ("127.0.0.1", 0),
            CellarRecallRuntime.from_sample_data(db_path=db_path),
        )
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            routes = json.loads(
                urllib.request.urlopen(f"{base}/routes", timeout=5).read().decode("utf-8")
            )
            self.assertIn("/api/pipeline/gap-fill", [r["path"] for r in routes["routes"]])

            rt = server.runtime
            version = rt.freeze_service.current_state_token().version
            for index, zone in enumerate(
                ("BURGUNDY_VAULT_A", "BORDEAUX_VAULT_B", "CHAMPAGNE_CHILL_C", "ITALY_PIEDMONT_D", "NEW_WORLD_E")
            ):
                snap = rt.freeze_service.upsert_rule(
                    expected_version=version,
                    new_rule=ThermalEmbargoRule(
                        rule_id=f"R-HTTP-GAP-{index}",
                        scope_route="SH-BJ-NORTH",
                        scope_zone=zone,
                        action="HARD_EMBARGO",
                        priority=200 + index,
                        max_ambient_c=20.0,
                        reason="http main warehouse embargo",
                    ),
                    updated_by="gap-http-test",
                    change_reason="main_embargo",
                )
                version = snap.version

            status, body = self._http_json(
                f"{base}/api/pipeline/gap-fill",
                {
                    "query_id": "HTTP-GAP-SCENARIO",
                    "query_text": "波尔多左岸 2016 黑醋栗 单宁 陈年",
                    "destination_route": "SH-BJ-NORTH",
                    "top_k": 6,
                },
            )
            self.assertEqual(status, 200)
            self.assertTrue(body["conservation"]["conservation_ok"])
            self.assertTrue(body["gap_fill"]["triggered"])
            self.assertEqual(body["gap_fill"]["status"], "filled")
            self.assertEqual(len(body["recommendations"]), 6)
            self.assertTrue(any(r["lot_id"].startswith("LOT-EXT-") for r in body["recommendations"]))
            self.assertEqual(body["gap_fill"]["banned_leak_lot_ids"], [])

            # A normal full query on an unaffected route keeps the original depth.
            status2, full = self._http_json(
                f"{base}/api/pipeline/recommend",
                {
                    "query_id": "HTTP-FULL-CHECK",
                    "query_text": "勃艮第 特级园 黑皮诺 花香 矿物 高酸",
                    "destination_route": "SH-HZ-EAST",
                    "top_k": 3,
                },
            )
            self.assertEqual(status2, 200)
            self.assertFalse(full["gap_fill"]["triggered"])
            self.assertEqual(full["gap_fill"]["reason"], "already_full")
            self.assertTrue(full["conservation"]["conservation_ok"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_gap_fill_command_reconciles(self) -> None:
        db_path = self.tmpdir / "cli_gap.db"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["gap-fill", "--db", str(db_path), "--top-k", "6"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "gap_fill")
        pipe = payload["pipeline"]
        self.assertTrue(pipe["conservation"]["conservation_ok"])
        self.assertTrue(pipe["gap_fill"]["triggered"])
        self.assertEqual(pipe["gap_fill"]["status"], "filled")
        self.assertEqual(len(pipe["recommendations"]), 6)
        self.assertTrue(any(r["lot_id"].startswith("LOT-EXT-") for r in pipe["recommendations"]))
        self.assertEqual(pipe["gap_fill"]["banned_leak_lot_ids"], [])
        # The scripted external-zone embargo must produce an added embargo slip.
        self.assertIn("LOT-EXT-BDX-2016-10", pipe["gap_fill"]["added_embargoed_lot_ids"])
        self.assertAlmostEqual(payload["ledger_summary"]["conservation_pass_rate"], 1.0, places=6)


if __name__ == "__main__":
    unittest.main()
