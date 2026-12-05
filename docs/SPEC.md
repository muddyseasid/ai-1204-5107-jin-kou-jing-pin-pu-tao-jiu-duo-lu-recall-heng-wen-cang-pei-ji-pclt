# 接口契约与数据规范（SPEC）

## 1. 模块依赖拓扑（严格 DAG）

```text
M1 vintage_lex_recall ──┐
M2 terroir_vec_recall ──┼──> M3 cellar_score_fuser ──> M4 thermal_ship_guard ──> M5 ips_vintage_debias ──┐
M6 stock_freeze_sync  ──┴───────────────────────────┘                                                    ├──> M7 sommelier_eval_log
                                                                                                         └── (core/cellar_wal_db)

入口 CellarRecallRuntime.run_pipeline（HTTP /api/pipeline/recommend、/api/pipeline/gap-fill、CLI recall/gap-fill）
  原深度 M1->M2->M3->M4->M5 终排不足 target 且存在合规仓外货源时：
  M8 gap_fill_recall 有界扩大召回（合并 primary + external 目录，逐轮加深）-> 合并池重过 M4 -> M5 -> M7
```

跨模块调用仅允许经由各子包公开的 `__init__.py`、`contracts.py` 或 `service.py` 门面，禁止直接导入其他子包的私有引擎实现文件。M8 同样只经由 M1/M2/M3/M4/M5 的公开门面协作，不读取其他子包私有引擎。

## 2. 核心业务对象契约

### 2.1 酒窖酒款批次（Catalog Item）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `lot_id` | `str` | 唯一入窖批次编号（如 `LOT-BDX-2016-01`） |
| `wine_name` | `str` | 酒款全称 |
| `estate` | `str` | 酒庄/生产商名称 |
| `appellation` | `str` | 产区/分级描述（支持中英法混排） |
| `vintage` | `int` | 年份（四位数字） |
| `varietals` | `list[str]` | 葡萄品种列表 |
| `cellar_zone` | `str` | 所属恒温酒窖分区（如 `BURGUNDY_VAULT_A`、`CHAMPAGNE_CHILL_C`） |
| `sensitivity_category` | `str` | 温敏等级（如 `grand_cru_burgundy`、`vintage_champagne`） |
| `aroma_vector` | `dict[str, float]` | 12 维风味结构向量（酸度、单宁、橡木、矿物、红果、黑果、柑橘、花香、香料、咸鲜、陈年、酒体） |
| `exposure_history` | `dict` | 历史展示位次 `avg_display_rank`、曝光 `impressions`、点击 `clicks`、成单 `orders` |

### 2.2 禁发规则与版本令牌（M6 `stock_freeze_sync`）

- `ThermalEmbargoRule`: `rule_id`, `scope_route`（干线编码或 `*`）, `scope_zone`（温区编码或 `*`）, `action`（`HARD_EMBARGO` / `TEMP_LOCK` / `CONDITIONAL_REEFER` / `ALLOW`）, `priority`（整数优先级）, `max_ambient_c`（闭区间触发温度 °C）, `reason`。
- `FreezeStateToken`: `(manifest_key, version, policy_hash)`，其中 `policy_hash` 是按 `(rule_id, scope_route, scope_zone, action, priority)` 规范排序后的 SHA-256 摘要。
- 乐观锁语义：提交必须携带 `expected_version`，SQLite WAL 在 `BEGIN IMMEDIATE` 事务中检查 `WHERE manifest_key = ? AND version = ?`，不匹配时抛出 `StaleVersionConflictError`（HTTP `409 Conflict`，CLI 退出码 `2`）。

### 2.3 规则冲突裁决格序（M4 `thermal_ship_guard`）

动作严重度格序固定为：

`HARD_EMBARGO (4) > TEMP_LOCK (3) > CONDITIONAL_REEFER (2) > ALLOW (1)`

裁决排序键为 `(-severity, -priority, -specificity, rule_id)`，其中：
- `specificity`：精确线路 `+2`，精确温区 `+1`，通配符 `+0`。
- 边界规则：沿途气温与酒窖实测温度均采用 `>=` 闭区间触发；温度遥测缺失、`NaN`/`Inf` 或超出 `[-30°C, 65°C]` 物理范围时，触发故障安全拦截 `SYS-FAIL-CLOSED-TELEMETRY`。

### 2.4 守恒不变式（M7 `sommelier_eval_log`）

对单次选酒推荐与禁发联动运行，必须严格满足：

1. 集合互不相交：`embargoed_ids ∩ (recommended_ids ∪ overflow_ids) = ∅` 且 `recommended_ids ∩ overflow_ids = ∅`。
2. 集合守恒：`recalled_ids = recommended_ids ∪ overflow_ids ∪ embargoed_ids`。
3. 计数守恒：`unique_recalled_count = eligible_recommended_count + embargo_intercepted_count + overflow_truncated_count`。

### 2.5 补位扩大召回（M8 `gap_fill_recall`）契约

触发与成本纪律（由 `CellarRecallRuntime.run_pipeline` 强制执行）：

- 原召回深度（`recall_top_k`，默认 12）的 M1/M2/M3/M4/M5 全流程与既有行为完全一致；仅当 `len(debias_report.ranked_offers) < final_top_k`（终排不足目标数）**且**运行时挂载了非空仓外合规货源时才进入 M8。
- 满额查询（终排已达目标）、显式 `gap_fill_enabled=false`、或无外部货源时，`gap_fill.triggered=false`，`stop_reason` 分别为 `already_full` / `disabled` / `no_external_supply`；不构建合并目录的 M1/M2 索引、不发起任何额外向量算分（测试以 spy 断言原 `vec_service.recall`/`lex_service.recall` 仅以原 `top_k` 调用一次）。
- 合规闸门：外部酒批的 `compliance_status`（或 `compliance`/`clearance_status`/`customs_status`）命中 `NON_COMPLIANT/REJECTED/QUARANTINED/HOLD/SUSPENDED/BLOCKED/不合规/暂扣` 等，或 `compliant/customs_cleared/shippable/available` 为 `false` 时，在任何向量算分前剔除并记入 `excluded_noncompliant_lot_ids`；与主目录 `lot_id` 冲突的外部批记为 `duplicate_lot_ids`，主目录优先。

有界扩大算法（`GapFillPolicy`，配置节 `gap_fill`）：

- 第 `r` 轮通道深度 `depth(r) = min(max_expanded_depth, base_depth + max(depth_step, ceil(shortfall * over_fetch_factor)) + (r-1)*depth_step)`；默认 `max_expansion_rounds=4`、`depth_step=8`、`over_fetch_factor=2.0`、`max_expanded_depth=48`、`deadline_seconds=null`。超额缓冲避免“只补恰好缺口、补入批再被禁发/截断后永远补不满”。
- 每轮在 `primary + 合规 external` 合并目录上以 `depth` 重跑 M1/M2/M3，把**新出现的 lot** 并入以原 M3 候选为种子的合并池（原池对象与顺序保留），并用当前 M6 快照经 M4 对整个合并池做临时裁决，以 `min(target, eligible_count)` 预测终排；达到目标即 `target_met`，本轮无新增即 `supply_exhausted`，否则在轮次/深度/截止预算处停止（`max_rounds_reached` / `depth_cap_reached` / `deadline_exceeded`）。
- 循环结束后对**唯一合并池**执行一次权威 M4 → M5（`top_k=final_top_k`），M7 仅对该合并三件套记账，因此 2.4 的集合/计数守恒对“原召回池 + 全部补入批”同样严格成立。

禁发不回流：

- 原池 M4 拦截单的 `lot_id` 集合作为 `original_embargoed_lot_ids` 留痕；合并池所有批次（含扩大召回重新命中的原禁发批与仓外禁发批）都必须再次经过同一个 M4 裁决关口，M5 只消费 M4 放行候选。
- 报告输出 `banned_leak_lot_ids = original_embargoed ∩ final_recommended`，结构上必须为空；M7 `embargo_leak_lots` 守恒检查是第二道防线。仓外温区被运营追加 HARD 规则时，对应补入批进入 `added_embargoed_lot_ids` 与正式拦截单。

逐批台账对账：

- 每个合并池 lot 生成一行 `GapFillLotReconciliation`：`lot_id / recall_origin(primary_cellar|external_supply) / supply_source / in_original_pool / added_by_gap_fill / final_bucket(recommended|overflow|embargoed) / dispatch_mode / trigger_rule_id`。
- 该表同时作为响应顶层 `recall_reconciliation`、`gap_fill.reconciliation`，并经 `SommelierAuditRecord.recall_reconciliation` 写入 SQLite `sommelier_audit_runs.payload_json` 与原子 JSON 报告；三桶计数与 `conservation` 计数、`recommendations`、`overflow_lot_ids`、`embargo_slips` 逐批一致。
- `GapFillReport` 另给出 `added_recalled/added_recommended/added_overflow/added_embargoed_lot_ids` 与每轮 `GapFillRoundTrace`（深度、两路命中数、池总量、新增数、放行/拦截数、预测推荐数、耗时 ms）。

## 3. HTTP API 路由清单

| 方法 | 路径 | 所属模块 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | `core` | 健康检查，返回 WAL 模式、当前 `freeze_version` 与 `policy_hash` |
| `GET` | `/routes` | `core` | 返回全部已注册 HTTP 路由说明 |
| `GET` | `/api/freeze/state` | M6 | 查询当前 SQLite WAL 冻结清单、缓存失效统计与变更历史 |
| `POST` | `/api/freeze/commit` | M6 | 提交单条规则 upsert 或完整规则集替换（带乐观锁 `expected_version`） |
| `POST` | `/api/recall/lexical` | M1 | 执行产区/年份/酒庄 BM25 检索与 LSE 稳定校准 |
| `POST` | `/api/recall/terroir` | M2 | 执行风味香气 Welford 标准化余弦召回 |
| `POST` | `/api/recall/fuse` | M3 | 执行 RRF + 分位数多路融合并走冻结版本绑定缓存 |
| `POST` | `/api/guard/evaluate` | M4 | 执行恒温仓配多规则冲突裁决与禁发拦截 |
| `POST` | `/api/debias/rerank` | M5 | 执行截断 IPS / SNIPS 历史曝光位置纠偏 |
| `POST` | `/api/pipeline/recommend` | M1-M7+M8 | 执行完整多路召回、禁发拦截、位置纠偏与守恒落账；短缺且有仓外合规货源时自动 M8 补位 |
| `POST` | `/api/pipeline/gap-fill` | M8 | 强制开启补位的完整流水线（等价于 `recommend` 且 `gap_fill.enabled=true`），返回 `gap_fill` 与 `recall_reconciliation` |
| `GET` | `/api/audit/summary` | M7 | 查询 SQLite WAL 审计台账聚合指标与最近记录 |

## 4. SQLite WAL 表结构

- `freeze_manifests`: 当前活跃温区/干线禁发清单主表（`manifest_key` 主键、`version`、`policy_hash`、`rules_json`）。
- `freeze_change_history`: 版本推进历史表（`prev_version`、`new_version`、`policy_hash`、`change_reason`）。
- `sommelier_audit_runs`: 侍酒师选酒与禁发审计台账表（`run_id`、`freeze_version`、各阶段计数、`conservation_ok`、`payload_json`）。`payload_json` 内的 `recall_reconciliation` 保存 M8 合并池逐批三桶对账行（含 `recall_origin` 与 `added_by_gap_fill`）。
