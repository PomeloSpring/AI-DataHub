# 计划 B：AI-DataHub（平台侧）— remote_http 数据源全功能打通

> 目标：让 `connection_mode=remote_http` 的 MySQL 数据源（如 `local_us_test`，
> site_code=us）在仅有 HTTP 网关时完成：元数据同步、目录浏览、单源查询/Playground。
> 对端计划见 mysql-mcp 仓库 `docs/partner-metadata-api-plan.md`（计划 A），
> 两侧共用下文 §2 契约。**联调前置条件：计划 A 已部署且
> `PARTNER_METADATA_DATASOURCES` 含目标源。**

## 1. 现状盘点（代码位置均已核实）

| 拦截点 | 位置 | 现状 |
|---|---|---|
| 元数据同步 | `backend/modules/catalog/services/metadata_sync.py:131-132`（`require_direct_source(row, "元数据同步")`） | 直接 raise；`MetadataService.sync_metadata/sync_table_columns`（`metadata_service.py:40,62`）委托到此，模块头的 `[DEPRECATED]` 是漂移注释，实为活路径 |
| 目录浏览 | `backend/modules/catalog/services/datasource_service.py:991`（"目录浏览"） | 直接 raise |
| Playground 直连 | `backend/modules/semhub/api/playground.py:176-177` | 直接 raise |
| 直接连接执行 | `backend/core/query_executor.py:110-114` | 直接 raise；但 `query_executor.py:403` 已有 `remote = not federated and is_remote_http(row)` 的 pushdown 分支——语义查询主链路已通 |
| 联邦/EXPLAIN/写入 | `query_executor.py:456,706`、`backend/modules/flow/dag/target_writer.py:37`、`backend/semantics/execution/shadow.py:83` | **保持禁止**（设计使然，见 §6） |
| HTTP 客户端 | `backend/semantics/execution/connectors/remote_http.py`（`RemoteHttpConnector.execute_pushdown`）、`backend/common/partner_query.py`（`gateway_url/validate_gateway_token/gateway_response_limit/PartnerQueryError`） | 只有查询通道，无 metadata 请求实现 |

## 2. 网关契约（与计划 A §2 逐字一致，本侧只做客户端）

`POST {gateway_url}`，Bearer token（数据源 password 字段，AES-GCM 加密存储）：

```json
{"request_id":"<uuid hex>","datasource":"test_alb","operation":"metadata","action":"list_tables"}
{"request_id":"<uuid hex>","datasource":"test_alb","operation":"metadata","action":"list_columns","table":"t_order_record"}
```

成功响应（JSON，`X-Request-ID` 回显必须与 request_id 一致，否则视为协议损坏）：
```json
{"request_id":"...","action":"list_tables","tables":[{"name":"...","comment":"..."}]}
{"request_id":"...","action":"list_columns","table":"...","columns":[{"name":"...","type":"...","comment":"...","key":"...","nullable":true}]}
```
错误响应沿用现有 `{request_id, code, message}` 形状；新增码 `METADATA_UNAVAILABLE`(503)。

## 3. 改动清单（按文件）

### 3.1 metadata HTTP 客户端（新增）
- **`backend/common/partner_query.py`**：新增
  `partner_metadata_request(extra_config, token, action, table=None, timeout_sec=None) -> dict`：
  复用 `gateway_url`/`validate_gateway_token`/`resolve_timeouts` 解析口径；
  httpx POST，`Accept: application/json`，响应上限 8 MiB（元数据全集可能较大），
  校验 `X-Request-ID` 回显与错误 JSON 的 `request_id` 匹配（对齐
  `remote_http.py:_read_response` 的防串包逻辑）；
  错误映射到 `PartnerQueryError`（业务码透传，message 截断 1000 字符、隐藏 token）。
- 不放 `RemoteHttpConnector`（那个类契约是"执行 SQL 返回 Arrow"），
  元数据客户端独立，供 catalog 侧与 sync 侧共用。

### 3.2 元数据同步（核心）
- **`backend/modules/catalog/services/metadata_sync.py`**：
  - `_get_datasource_config`（:118-148）：删除对 remote 的
    `require_direct_source(row, "元数据同步")`，改为返回带 `connection_mode`
    的配置；direct 分支行为逐字不变；
  - 新增 `_RemoteSchemaSource` 适配器：以 `partner_metadata_request` 为后端，
    提供与 `_fetch_tables(conn, schema)` / `_fetch_columns(conn, table, schema)`
    **相同返回形状**（list[dict]，键名对齐现有消费方），
    `_apply_sync` 的 diff/回写/血缘收敛逻辑零改动复用；
  - `sync_metadata` / `sync_table_columns` 入口按 `is_remote_http(row)` 分派通道；
  - 失败语义：网关未开 metadata 授权（403 SOURCE_FORBIDDEN）或不可达 →
    **fail-loud 抛错并带可诊断文案**（"网关未开启元数据授权，请在 mysql-mcp 侧配置
    PARTNER_METADATA_DATASOURCES"），禁止静默回退直连或假成功
    （`no-silent-degradation.md` §11 / `security-guardrails.md` §11 口径）；
  - 逐表 list_columns 为 N+1 请求：串行即可（286 表 × ~50ms ≈ 15s），
    如超时预算不够再引入并发≤4 与单表失败跳过汇总（汇总里显式列失败表，不吞错）；
  - **注释同步**（`comment-sync.md` §1/§3 案例就出自本模块）：模块头 `[DEPRECATED]`
    字样、`require_direct_source` 相关 docstring、`datasource_db.py:77` 的
    "无法执行元数据同步"文案，随本批一并修正为"联邦/写入仍禁止，同步走网关 metadata 通道"。

### 3.3 目录浏览（表/字段选择器）
- **`backend/modules/catalog/services/datasource_service.py:991`**：
  `require_direct_source(ds, "目录浏览")` 改为分派：remote →
  `partner_metadata_request(list_tables / list_columns)` 并映射为现有返回结构；
  direct → 原路径。API 层（`/datasources/{id}/tables`、`.../columns`）不动。

### 3.4 Playground / 直连执行
- **`backend/modules/semhub/api/playground.py:176-177`** 与
  **`backend/core/query_executor.py:110-114`**：单源只读 SQL 改走
  `RemoteHttpConnector.execute_pushdown`（`query_executor.py:403` 的既有 remote
  分支已具备该能力，收敛为同一入口即可）；
  行数/超时预算沿用数据源 extra_config；EXPLAIN 网关已支持（普通 EXPLAIN）。

### 3.5 守卫与文案
- **`backend/common/db/datasource_db.py:75-77`**：`require_direct_source` 保留，
  但报错文案改为面向剩余真实受限场景："远程 MySQL 数据源仅支持单源只读查询，
  无法执行{operation}"（operation 今后只会是 联邦查询/联邦 EXPLAIN/目标写入）。

## 4. 测试与门禁

- 新增 `tests/test_partner_metadata_client.py`：httpx 假响应（respx/mock，
  参照现有 remote_http 测试写法）——成功解析、request_id 不匹配、403/503 映射、
  token 不出现在错误 message。
- 新增 `tests/test_metadata_sync_remote.py`：mock `partner_metadata_request`，
  验证 remote 源走新通道、`_apply_sync` 产物与 direct 源同形、
  网关拒绝时 fail-loud（无回退分支被触发）。
- 存量回归必过：`tests/test_execute_sql_sites_fanout.py`、`test_site_scope.py`、
  `test_dict_consistency_guard.py`、护城河三件套
  （`test_data_moat_enforcement.py`/`test_permission_enforcer.py`/`test_permission_e2e.py`）、
  联邦与写入禁止用例（确认未被顺手放开）。
- 按 `fde-evolution.md` §1：本体/字典无关，但同步产物影响 planner 解析——
  合入前跑 `venv/bin/python -m backend.eval.runner --suite compile` 对比基线不低于改前。
- 前端无改动（同步按钮/表选择器接口形状不变）；若目录浏览返回结构有微调，
  同步更新 `AdminDatasourceGate.test.tsx`。

## 5. 配置与运维

- 数据源 `local_us_test` 的 `gateway_url` 当前为 `http://127.0.0.1:8899/v1/open/partner`：
  确认后端进程与网关同机可达（WSL 后端 → Windows 侧网关时 127.0.0.1 不通，
  需改 host 或网关监听面）；
- 改配置后无需重启：`datasource_cache` TTL 5min + 写路径主动失效已覆盖；
- 联调验收序列：测试连接 → 同步元数据（adh2 库 `adh_table_info` 出现
  `datasource_id=1795847083445` 的行）→ 表选择器可见 → 本体绑定 +
  `deploy_sites` 加 `{"site_code":"us","datasource":"local_us_test"}` →
  角色授权 `adh_role_datasource_access` → 聊天选"美国站点"出数。

## 6. 明确不做（保持 fail-loud 禁令）

- 联邦查询 / 联邦 EXPLAIN（`query_executor.py:456,706`）：单源契约；
- DAG/同步目标写入（`target_writer.py:37`）：网关只读事务；
- shadow 对比（`shadow.py:83`）：跳过 remote 的现状不变；
- 任何"网关 metadata 失败 → 尝试直连"的回退路径：禁止（护城河 §11）。

## 7. 交付顺序与并行边界

1. §3.1 客户端 + §4 客户端单测（可先行，不依赖计划 A 合入，用 mock）；
2. §3.2 同步分派 + 注释同步；3. §3.3 目录浏览；4. §3.4 Playground；
5. §4 全量回归 + eval compile 基线；6. 与计划 A 联调 §5 验收序列。
- 与计划 A 的唯一耦合面是 §2 契约；契约如需变更（字段名/错误码），
  必须先改本文件与计划 A §2 并同批评审，不得单侧先改代码。
