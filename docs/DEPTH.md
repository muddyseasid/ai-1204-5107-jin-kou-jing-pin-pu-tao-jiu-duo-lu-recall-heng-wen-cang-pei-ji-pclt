# 进口精品葡萄酒多路召回与恒温仓配禁运联动 — 技术深度与架构登记

- **领域方向**：`AI/ML - 搜索与推荐`
- **交付形态**：纯 Python 3.11 标准库后端（CLI + `ThreadingHTTPServer` HTTP API + SQLite WAL）
- **核心业务流**：侍酒师选酒检索意图 + 酒窖温区高温停发清单 → 校准多路融合选酒候选池 + 超温禁发批次拦截单

## 功能模块

| 编号 | 模块子包 | 核心职责与状态联动 | 核心文件 | 独立测试 |
| --- | --- | --- | --- | --- |
| M1 | `vintage_lex_recall` | 产区/年份/酒庄双语 BM25Okapi 文本召回、重音折叠、同义扩展与 Log-Sum-Exp 极端分值稳定归一 | `src/wine_cellar_recall/vintage_lex_recall/contracts.py`, `src/wine_cellar_recall/vintage_lex_recall/bm25_scorer.py`, `src/wine_cellar_recall/vintage_lex_recall/service.py` | `tests/test_vintage_lex_recall.py` |
| M2 | `terroir_vec_recall` | 12 维风味香气向量余弦检索、单趟 Welford 在线均值方差标准化、零方差维防除零与零范数安全余弦 | `src/wine_cellar_recall/terroir_vec_recall/contracts.py`, `src/wine_cellar_recall/terroir_vec_recall/aroma_index.py`, `src/wine_cellar_recall/terroir_vec_recall/service.py` | `tests/test_terroir_vec_recall.py` |
| M3 | `cellar_score_fuser` | 多路异构分数 RRF + 经验分位数秩融合、正仿射尺度不变性、空命中/单路失效降级与冻结版本绑定缓存 | `src/wine_cellar_recall/cellar_score_fuser/contracts.py`, `src/wine_cellar_recall/cellar_score_fuser/rank_calibrator.py`, `src/wine_cellar_recall/cellar_score_fuser/service.py` | `tests/test_cellar_score_fuser.py` |
| M4 | `thermal_ship_guard` | 恒温酒窖温区限值、沿途高温季停发路线、华氏/摄氏换算、多规则优先级冲突裁决与故障安全拦截单生成 | `src/wine_cellar_recall/thermal_ship_guard/contracts.py`, `src/wine_cellar_recall/thermal_ship_guard/embargo_arbiter.py`, `src/wine_cellar_recall/thermal_ship_guard/service.py` | `tests/test_thermal_ship_guard.py` |
| M5 | `ips_vintage_debias` | 历史曝光位置偏置 IPS / SNIPS 逆倾向加权纠偏、截断权重防方差爆炸、Kish 有效样本量监控与溢出批次追踪 | `src/wine_cellar_recall/ips_vintage_debias/contracts.py`, `src/wine_cellar_recall/ips_vintage_debias/propensity_adjuster.py`, `src/wine_cellar_recall/ips_vintage_debias/service.py` | `tests/test_ips_vintage_debias.py` |
| M6 | `stock_freeze_sync` | SQLite WAL 禁发温区清单持久化、`BEGIN IMMEDIATE` 乐观锁 CAS 版本推进与规范化 SHA-256 策略哈希计算 | `src/wine_cellar_recall/stock_freeze_sync/contracts.py`, `src/wine_cellar_recall/stock_freeze_sync/wal_registry.py`, `src/wine_cellar_recall/stock_freeze_sync/service.py` | `tests/test_stock_freeze_sync.py` |
| M7 | `sommelier_eval_log` | 多路召回与履约拦截全量审计台账、批次数量与集合守恒核验（禁止禁发泄漏）与原子 JSON 报告落盘 | `src/wine_cellar_recall/sommelier_eval_log/contracts.py`, `src/wine_cellar_recall/sommelier_eval_log/ledger_auditor.py`, `src/wine_cellar_recall/sommelier_eval_log/service.py` | `tests/test_sommelier_eval_log.py` |
| M8 | `gap_fill_recall` | 主力酒窖整仓禁发致终排短缺时的需求驱动有界扩大召回：仓外合规货源合并、步进+超额缓冲深度规划、多轮 M1/M2/M3 扩池、合并池重过 M4/M5、`GapFillReport` 与逐批三桶对账（`GapFillLotReconciliation`），并提供 `gap_fill`/`replenishment`/`slot_fill`/`backfill` 兼容门面 | `src/wine_cellar_recall/gap_fill_recall/contracts.py`, `src/wine_cellar_recall/gap_fill_recall/planner.py`, `src/wine_cellar_recall/gap_fill_recall/service.py`, 编排接入 `src/wine_cellar_recall/cli.py:CellarRecallRuntime.run_pipeline` | `tests/test_gap_fill_recall.py` |

## 状态与版本跨模块联动

1. `stock_freeze_sync`（M6）在 SQLite WAL 中以 `BEGIN IMMEDIATE` 乐观锁提交温区/干线停发清单版本 `version` 与规范化 `policy_hash`。
2. `FreezeStateToken(manifest_key, version, policy_hash)` 传递至 `cellar_score_fuser`（M3），任何版本或策略哈希变化立即触发 `VersionedFusionCache` 失效并重算融合候选池。
3. `thermal_ship_guard`（M4）实时读取 M6 最新提交的 `FreezeManifestSnapshot`，对融合候选池执行多规则冲突裁决，拆分出可发运候选与正式拦截单。
4. `ips_vintage_debias`（M5）仅在 M4 放行候选内做截断 IPS/SNIPS 位置纠偏，绝不复活已被禁发的酒款批次，并记录被 Top-K 截断的 `overflow_lot_ids`。
5. `sommelier_eval_log`（M7）校验 `recalled == recommended ∪ overflow ∪ embargoed` 守恒不变式，并在 SQLite WAL 中落账。
6. `CellarRecallRuntime.run_pipeline` 在原深度 M1→M5 完成后判定终排缺口：仅当 `recommended < top_k` 且存在合规仓外货源时，M8 `GapFillRecallService` 才构建合并目录索引并按有界深度多轮扩池；合并池经权威 M4/M5 后复用 M7 同一守恒台账，`recall_reconciliation` 逐批标注 `primary_cellar/external_supply` 与 `recommended/overflow/embargoed`。满额查询与无货源查询走 `already_full/no_external_supply` 短路，原召回深度与算分调用次数不变。

## 陷阱登记

| 陷阱编号 | 工程风险与防线设计 | 处理位置 | 验证测试 |
| --- | --- | --- | --- |
| TRAP-19 | 多规则优先级冲突裁决：当 VIP 放行（`ALLOW`）、仓检暂扣（`TEMP_LOCK`）与高温硬停发（`HARD_EMBARGO`）同时命中时，按安全严格度格序与优先级确定性裁决，消除列表顺序依赖 | `src/wine_cellar_recall/thermal_ship_guard/embargo_arbiter.py:198` | `tests/test_thermal_ship_guard.py::TestThermalShipGuard::test_trap_19_priority_conflict_arbitration` |
| TRAP-25 | 温度边界闭区间与缺失遥测故障安全拦截：沿途气温与酒窖温区采用 `>=` 闭区间触发阈值，校验 °F/°C 转换，缺失/NaN/超物理范围遥测一律故障安全拦截 | `src/wine_cellar_recall/thermal_ship_guard/embargo_arbiter.py:40` | `tests/test_thermal_ship_guard.py::TestThermalShipGuard::test_trap_25_exact_closed_interval_ambient_boundary`, `tests/test_thermal_ship_guard.py::TestThermalShipGuard::test_trap_25_missing_and_impossible_telemetry_fail_closed` |
| TRAP-26 | SQLite WAL 乐观锁并发写保护：使用 `BEGIN IMMEDIATE` 与 `WHERE manifest_key = ? AND version = ?` CAS 更新，过期版本写请求显式抛出 `StaleVersionConflictError`（HTTP 409 / CLI exit 2） | `src/wine_cellar_recall/stock_freeze_sync/wal_registry.py:107` | `tests/test_stock_freeze_sync.py::TestStockFreezeSync::test_trap_26_optimistic_lock_conflict` |
| TRAP-31 | 极端 BM25 分值数值稳定归一：采用最大值平移 Log-Sum-Exp Softmax 与 `log1p` 有界校准，防止 `+1e4` / `-1e4` 分值导致 `math.exp` 上溢或 `0/0` NaN | `src/wine_cellar_recall/vintage_lex_recall/bm25_scorer.py:83` | `tests/test_vintage_lex_recall.py::TestVintageLexRecall::test_trap_31_extreme_score_lse_stability` |
| TRAP-32 | Welford 单趟在线统计与零方差防除零：单趟递推均值方差避免大偏移量相消误差，对常量/零方差风味维直接置 0.0 标准化值，杜绝 `ZeroDivisionError` 与 NaN 传播 | `src/wine_cellar_recall/terroir_vec_recall/aroma_index.py:15`, `src/wine_cellar_recall/terroir_vec_recall/aroma_index.py:136` | `tests/test_terroir_vec_recall.py::TestTerroirVecRecall::test_trap_32_welford_zero_variance_guard`, `tests/test_terroir_vec_recall.py::TestTerroirVecRecall::test_trap_32_welford_large_offset_precision` |
| TRAP-43 | 异构多路分数融合尺度不变性：摒弃裸分数线性加权，改用并列感知的经验分位数与 RRF 秩融合，单路分值正仿射缩放 1000 倍仍保持排序与融合分完全不变 | `src/wine_cellar_recall/cellar_score_fuser/rank_calibrator.py:20` | `tests/test_cellar_score_fuser.py::TestCellarScoreFuser::test_trap_43_heterogeneous_scale_invariance`, `tests/test_cellar_score_fuser.py::TestCellarScoreFuser::test_trap_43_anti_naive_counterexample_linear_breaks_on_scale_shift` |
| TRAP-50 | 空命中与单路失效降级保护：当文本或风味某一路无命中、全为 NaN 或全部为空时，动态对存活通道重归一权重或返回结构化 `EMPTY_ALL_CHANNELS` 结果 | `src/wine_cellar_recall/cellar_score_fuser/rank_calibrator.py:63` | `tests/test_cellar_score_fuser.py::TestCellarScoreFuser::test_trap_50_empty_channel_fallback_protection` |
| TRAP-54 | 策略配置规范哈希与缓存失效联动：对排序后的禁发规则集生成确定性 SHA-256 哈希并与版本号组成 `FreezeStateToken`，配置变更立即清空 M3 旧缓存 | `src/wine_cellar_recall/stock_freeze_sync/wal_registry.py:22`, `src/wine_cellar_recall/cellar_score_fuser/rank_calibrator.py:215` | `tests/test_stock_freeze_sync.py::TestStockFreezeSync::test_trap_54_policy_hash_cache_invalidation`, `tests/test_cellar_score_fuser.py::TestCellarScoreFuser::test_trap_54_cache_hit_and_invalidation_on_freeze_token_drift` |
| TRAP-55 | 整仓禁发下的补位召回成本与触发纪律：终排满额时严禁扩大深度/多算向量分（spy 断言原通道仅以 `recall_top_k` 调用一次）；仅短缺且有合规仓外货源才启动 M8；深度按 `base + max(step, ceil(gap*factor))` 步进并受轮次/深度/截止硬预算约束，避免“只补缺口→再被拦→永远补不满”和融合超时截断 | `src/wine_cellar_recall/gap_fill_recall/planner.py:plan_round_depth`, `src/wine_cellar_recall/gap_fill_recall/service.py:GapFillRecallService.execute`, `src/wine_cellar_recall/cli.py:CellarRecallRuntime.run_pipeline` | `tests/test_gap_fill_recall.py::TestGapFillPolicyAndPlanner::test_depth_plan_has_overfetch_cushion_and_hard_cap`, `tests/test_gap_fill_recall.py::TestGapFillRuntimeIntegration::test_full_quota_query_keeps_original_depth_and_no_expansion`, `tests/test_gap_fill_recall.py::TestGapFillRuntimeIntegration::test_wildcard_embargo_blocks_every_supply_and_loop_stops_bounded` |
| TRAP-56 | 补位批次禁发不回流与逐批台账对账：扩大召回池（含被重新命中的原禁发批）必须重过 M4 裁决，`original_embargoed ∩ recommended` 必须为空；合并池三件套仍满足 M7 集合/计数守恒，每批 origin 与三桶归属写入 `recall_reconciliation` 并随 SQLite payload / 原子 JSON 落账 | `src/wine_cellar_recall/gap_fill_recall/service.py`, `src/wine_cellar_recall/gap_fill_recall/planner.py:build_reconciliation_rows`, `src/wine_cellar_recall/sommelier_eval_log/ledger_auditor.py:build_audit_record` | `tests/test_gap_fill_recall.py::TestGapFillRuntimeIntegration::test_embargo_shortfall_triggers_expansion_and_fills_target`, `tests/test_gap_fill_recall.py::TestGapFillHttpAndCli::test_cli_gap_fill_command_reconciles` |
