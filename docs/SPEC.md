# 船用闸阀密封圈别名检索接口与数据契约规范

## 1. 服务定位

- **包名**：`valvealias`
- **使用角色**：船厂轮机备件员
- **主业务对象**：船用闸阀维修领料询单
- **主业务结果**：按现行词典生效并保留原字符区间的密封圈代用件清单
- **核心指标字段**：`seal_pressure_bar`（标准单位 `bar`，兼容辅助单位 `kPa`，换算倍率 `0.01`）
- **业务分区字段**：`hull_system`

## 2. SQLite WAL 数据表清单

| 表名 | 角色 | 主键 / 唯一约束 |
| --- | --- | --- |
| `vlv_edition_ledger` | 四维世代台账（lexicon/catalog/restriction/telemetry） | `PRIMARY KEY (vlv_domain_slot)` |
| `vlv_lexicon_rules` | 词典映射与生效时间窗规则 | `PRIMARY KEY (vlv_rule_id)` |
| `vlv_active_gaskets` | 在线主目录记录 | `PRIMARY KEY (gasket_id)` |
| `vlv_staged_gaskets` | 暂存待发布批次（坏行已隔离） | `PRIMARY KEY (vlv_batch_id, gasket_id)` |
| `vlv_catalog_snapshots` | 历史目录世代全量快照 | `PRIMARY KEY (vlv_generation)` |
| `vlv_restriction_rules` | 禁售/停权独立约束表（不随目录回滚覆盖） | `PRIMARY KEY (gasket_id, vlv_win_start)` |
| `vlv_telemetry_feed` | 双时点（采样/到达）遥测与实验观测流水 | 索引 `(gasket_id, vlv_sampled_at)` |
| `vlv_issued_receipts` | 已签发回执与四维世代摘要台账 | `PRIMARY KEY (vlv_receipt_id)` |
| `vlv_runtime_state` | 授权凭据、Schema 版本与熔断开关状态 | `PRIMARY KEY (vlv_state_key)` |

## 3. HTTP API 端点与状态码

- `GET /healthz` → `200 OK`：返回 WAL 模式、各表计数、四维世代与熔断状态。
- `GET /routes` → `200 OK`：返回全部已注册路由清单。
- `GET /api/v1/editions` → `200 OK`：返回当前四维世代号与有效 Schema。
- `GET|POST /api/v1/gaskets` → `200 OK`：执行主查询，返回 `gasket_matches`、词典解析、可见性决策、召回轨迹、遥测摘要及绑定世代的 `receipt`。
- `POST /api/v1/lexicon` → `200 OK` / `400 Bad Request`：写入或更新词典规则并递增 `lexicon` 世代。
- `POST /api/v1/catalog/stage` → `200 OK`：校验待发布批次，合法行写入暂存表，非法行原样返回至 `rejected`。
- `POST /api/v1/catalog/publish` → `200 OK` / `409 Conflict`：校验 `expected_generation` 乐观锁后签发新世代。
- `POST /api/v1/catalog/restore` → `200 OK` / `409 Conflict`：按历史快照恢复主目录并继续递增目录世代号，保留独立禁售约束。
- `POST /api/v1/restrictions` / `POST /api/v1/grants` / `POST /api/v1/telemetry` → `200 OK`：分别推进 `restriction` / `telemetry` 世代。
- `GET /api/v1/grants` → `200 OK`：列出授权凭据，可用 `?user_id=` 过滤。
- `GET /api/v1/receipts/<receipt_id>` → `200 OK`（有效） / `403 Forbidden`（持有人不一致 `VLV_RECEIPT_OWNER_MISMATCH`、授权撤销 `VLV_GRANT_REVOKED`、过期 `VLV_GRANT_EXPIRED`、未生效 `VLV_GRANT_NOT_YET_ACTIVE`） / `409 Conflict`（世代已漂移） / `404 Not Found`。核验人身份取 `?user_id=`、JSON/表单 `user_id` 或 `X-User-Id` / `X-Operator-Id` 头；核验时点取 `?at=`，缺省为当前 UTC。
- `POST /api/v1/receipts/<receipt_id>/feedback` → `200 OK` / `403 Forbidden`（越权或授权失效） / `409 Conflict`（陈旧回执拦截）；请求体可带 `user_id`。

## 3.1 多轮会话上下文契约（燃油管系 → 补口径 / 改查压载水系）

- `POST /api/v1/gaskets` 请求体与 `GET /api/v1/gaskets` 的重复 `history` 参数接受历史轮次；元素为查询字符串，或 `{"text": "...", "zone": "燃油管系"}` 结构化轮次。CLI 用可重复的 `--history` 传入。
- 上下文按维度合并并在 `query_analysis.dialog_context` 输出轨迹：
  - **规格槽位继承**：当前轮未显式给出的 `DN<口径>` / `PN<压力>` 从历史补齐；当前轮显式给出的值覆盖旧值。历史中的口语别名同样经生效词典改写为规范材料/类型词（如 `大闸皮圈` → `氟橡胶阀座密封圈`），作为主召回词补召回（`query_analysis.expanded_terms`）。
  - **同用途线程**：历史用途/工况词（`耐油` 等）进入 `context_soft_terms`，以折减权重参与加分，不构成硬过滤；当前轮未带分区时可继承历史 `hull_system` 作为召回分区（零命中时沿用既有“去分区放宽”轨迹）。
  - **换系隔离**：当前轮显式分区与历史分区不同、文本识别到新管系、或历史用途/材料词只与目录中另一分区词表亲和时，判定 `switched_system=true`；旧分区、旧用途词与旧系统绑定材料进入 `released_usage`，既不进主召回词也不进软词、不作为过滤条件，确保本次合用件（如压载水系 `VLV-103`）不会被旧用途挤出 `gasket_matches`。
- 回执 `receipt` 增加 `owner_id`（与 `user_id` 同值）与 `grant_snapshot`；绑定操作员的回执号种子包含 `owner_id`，因此两人对同一清单、同一评估时刻查询也得到不同 `receipt_id`。无 `user_id` 的匿名回执保持旧回执号算法与仅世代核验语义。

## 3.2 回执授权闸门契约

- 回执签发时绑定签发人 `user_id` 与当时授权快照（`vlv_issued_receipts.vlv_owner_id`、`vlv_grant_snapshot_json`，旧库启动时自动 `ALTER TABLE` 补列）。
- 核验顺序：回执存在性 → 持有人/授权闸门 → 四维世代校对。授权窗口与禁售窗口一致按左闭右开 `[win_start, win_end)` 判定；`revoked=true` 立即拒绝。
- 授权变更（`POST /api/v1/grants`）会推进 `restriction` 世代，因此撤销后旧回执同时存在世代漂移；授权闸门优先返回 `403` 原因码，校验体仍携带 `mismatched_slots` 与 bound/live 世代对照。

## 4. CLI 子命令约定

- `python3 -m valvealias init-db [--force]`：建表并幂等装载 `sample_data/baseline_seed.json`。
- `python3 -m valvealias status`：打印当前数据库状态与四维世代。
- `python3 -m valvealias lookup-gasket --query "..." [--at ...] [--zone ...] [--user-id ...] [--history ...] [--export-receipt ...]`：执行单次查询并输出结构化 JSON；`--history` 可重复传入多轮上下文。
- `python3 -m valvealias demo-dirty`：一键演示脏查询退化、零结果轨迹与坏行隔离。
- `python3 -m valvealias stage / publish / restore / verify-receipt / feedback`：直接从终端验证目录发布、回滚与回执防漂移；`verify-receipt` 与 `feedback` 支持 `--user-id`（核验人须为回执持有人），`verify-receipt` 支持 `--at` 核验时点；授权类拒绝退出码为 `3`，世代/缺参类失败为 `2`。
