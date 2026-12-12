# AI-DataHub 项目概览

AI-DataHub 提供 Agent 问数、数据集、看板、数据工程和数据治理。服务端基于 Python、FastAPI、MySQL、DataFusion 和 Arrow，前端使用 React、TypeScript 和 Vite。身份、源表权限、行级策略、列隐藏和脱敏由 DataHub 在查询链路中处理。平台分层和各业务模块见[架构概览](docs/ARCHITECTURE_OVERVIEW.md)。

## 代码结构

| 位置 | 职责 |
| --- | --- |
| `backend/app/`、`backend/processes/` | 装配 Web 应用、路由及后台进程 |
| `backend/common/`、`backend/core/` | 配置、数据库访问、身份、查询治理及审计 |
| `backend/semantics/` | 编译查询、执行治理规则、选择连接器并处理 Arrow 结果 |
| `backend/modules/auth/`、`catalog/`、`gov/`、`semhub/` | 工作空间和角色、数据源与目录、治理和语义服务 |
| `backend/modules/mind/`、`viz/`、`flow/`、`decision/`、`platform/` | Agent、数据集与看板、任务编排、决策和平台管理 |
| `frontend/src/`、`frontend/sdk/` | 管理界面、交互式查询和嵌入组件 |
| `docker/`、`runtime/`、`tests/` | 数据库初始化与运行容器、执行工具运行时、后端回归测试 |

## 远程 MySQL 单源查询

管理员在「数据平台 → 数据源」选择 MySQL 和「HTTP/HTTPS 查询网关」，填写完整请求地址、Bearer Token、网关中的数据源名及业务库名。例如，网关实际监听 `http://127.0.0.1:8899/custom/query` 时，填写包含 `/custom/query` 的整个地址。该地址须从后端可达。HTTP 会明文传输令牌、SQL 和查询结果。可在表单调整响应字节上限，默认为 64 MiB。保存后即可测试连接。

服务端在 `adh_datasources.extra_config` 保存端点及源名，Token 仅在提交时通过 `gateway_token` 字段传入，复用 `password` 列加密保存。编辑同一网关时留空保留原令牌，填写新值即可轮换。更换协议、主机或端口时须填写对应网关的令牌。

升级已有环境时，在元数据库执行[凭据列扩容迁移](docker/mysql/datasource_gateway_token_migration.sql)。更早版本若缺少 `extra_config` 列，先执行[建列迁移](docker/mysql/es_datasource_rls_migration.sql)。使用旧 `gateway_ref` 的记录须在原记录上补填完整地址及 Token，再恢复查询。原数据源 ID 及关联的数据集、看板继续有效。

连接器向配置的完整 URL 发起 Bearer 认证的 POST，提交 `request_id`、`datasource`、`sql`、`timeout_ms` 以及调用方指定的 `max_rows`。测连执行 `SELECT 1 LIMIT 1`。成功响应是 Arrow IPC 流，允许具有列定义的零行结果。网关错误响应使用 HTTP 错误状态和 JSON 字段 `code`、`message`、`request_id`。DataHub 的数据源 SQL API 沿用原有业务结果格式，并返回网关的错误状态及上述三个字段。

| 文件与入口 | 职责 |
| --- | --- |
| `backend/common/partner_query.py` | `gateway_url()`、`validate_gateway_token()`、`gateway_response_limit()` 校验完整请求地址、令牌与响应预算，`PartnerQueryError` 保存可返回给调用方的错误信息 |
| `backend/common/db/datasource_db.py` | `source_extra()`、`is_remote_http()`、`resolve_timeouts()` 解析连接模式和超时，`require_direct_source()` 约束需要直接连接的操作 |
| `backend/semantics/execution/connectors/__init__.py`、`remote_http.py`、`backend/semantics/execution/cache.py` | `get_connector()` 选择传输方式，`RemoteHttpConnector.execute_pushdown()` 提交 SQL，`_read_response()` 验证响应，`from_ipc()` 解码 Arrow |
| `backend/core/query_executor.py`、`backend/semantics/execution/engine.py` | `execute_query_with_permission()`、`explain_query_with_permission()` 在服务端治理后执行，`_resolve_federated_sources()` 和 `execute_federated()` 检查联邦源 |
| `backend/core/enforcer.py`、`backend/common/df_serialize.py`、`backend/semantics/execution/shadow.py` | `apply_post_processing()` 对空结果同样隐藏受限列，`df_to_columns_rows()` 输出 JSON 时将远端 DECIMAL 保留为精确十进制字符串、二进制字段编码为 Base64，`shadow_check()` 对远程源跳过原始 SQL 重放 |
| `backend/modules/catalog/services/datasource_service.py` | `_validated_sql_extra()`、`create_datasource()`、`update_datasource()` 校验和持久化，`test_connection()` 沿用查询连接器，`get_datasource_conn_from_dict()` 约束目录探查 |
| `backend/semantics/gates.py`、`backend/semantics/execute.py`、`backend/core/governed_query.py` | `execute_semantic()`、`execute_plan()`、`execute_sql()`、`governed_execute()` 处理治理、审计和错误传递 |
| `backend/modules/catalog/api/datasources.py`、`backend/modules/viz/services/dataset_service.py`、`backend/modules/mind/execution/sdk_tools/semantic_query.py` | API 的 `execute_sql()` 返回网关错误响应，`_exec_fail_text()` 和 `_sanitize_execute_error()` 在看板和 Agent 中展示错误 |
| `backend/modules/catalog/services/metadata_sync.py`、`backend/modules/semhub/api/playground.py`、`backend/modules/flow/dag/target_writer.py` | `_get_datasource_config()` 和 `_open_datasource()` 限制远程只读源的同步和目录实连；`_resolve_target()` 在申请写入锁和建立目标连接前拒绝向 HTTP 数据源写入 |
| `frontend/src/pages/Admin.tsx`、`frontend/src/api/client.ts`、`frontend/src/i18n/locales/` | `DatasourceTab` 的 `openCreate`、`openEdit`、`buildPayload` 和 `handleSave` 管理表单，`sameGatewayOrigin()` 判定能否保留令牌。响应拦截器区分登录失效和网关鉴权失败，中英文词条用于显示连接方式与字段 |
| `tests/test_mysql_partner_query.py`、前端 `AdminDatasourceGate.test.tsx` 和 `clientAuthRedirect.test.ts` | 验证查询协议、错误透传、数据源持久化、表单回显和网关 401 对登录状态的影响 |
