# 沙箱语义循环与跨源脚本关联（能力地图、SDK 契约、口径方法与完整性红线）

> 本文承载跨源/大批量/多轮回查的能力地图与口径方法，供你自主组合，**不是必须照做的固定查数步骤**。
> 一切工具可用性以本轮下发的工具清单与「本轮模式与能力边界」段为准：未授权的工具绝不承诺、不调用。

## 一、能力地图（通道 × 行数边界 × 何时适用）

| 通道 | 行数与上下文边界 | 适用场景 |
|---|---|---|
| `run_semantic_query`（LLM 直调） | 预览 `limit` ≤200（超限 SQL 下发前拒 `BATCH_LIMIT_EXCEEDED`），且有 16K 字符预算 | 聚合指标、分组小样本、核对总量 |
| `run_semantic_query` 的 `intents_json` | 一次 ≤8 条、服务端并发 ≤4；每项必须是对象，多站逐项显式带 `site` 或 `datasource` 业务名 | 多站点同口径小聚合并发取数；按 `index` 对齐回显 |
| 沙箱脚本内 `adh_semantic` 语义循环（需已授权 `run_semantic_query` 且沙箱 `bash` 可用） | 单批 `limit` ≤2,000（默认 1,000），返回完整本页 `rows` **不受 200 行与 16K 预览限制、不过模型上下文** | 跨源/跨对象关联、上游键集分批回查下游、双键回退、大批量本地聚合 |
| 已授权导出工具（`export_query_file`，**仅当本轮工具清单授权且模式允许时**） | `intent_json` 自动分页完整落盘（单页 SQL `limit` ≤2,000，不撞 5,000 截断）；未传 `limit` 时拉到全量或目标预算 `max_rows`；若结果超单批且多列维度需 `page_by` 业务键名 | 把单个查询完整落成 Parquet/CSV/XLSX 文件供脚本或用户下载；已授权时可用 |
| `execute_sql` / `check_sql` 与导出工具 `sql` 参数（**仅 SOLO 且已授权 `execute_sql` 时**） | 仍须 `check_sql` 预检 → `execute_sql`、走 SQL 审批闸与治理审计 | 语义层表达不了的同引擎复杂 SQL、未建模物理表、ES 专属语法 |

- **无 SQL 能力的模式/机器人**：只能用 `run_semantic_query`（单条或 `intents_json`）、沙箱语义循环，以及**若已授权** `query_dataset` 或 `export_query_file(intent_json=...)`；严禁 `check_sql`/`execute_sql` 与导出工具的 `sql` 参数，沙箱桥也不提供任何 SQL 通道。
- **沙箱断网不变**：沙箱 IP 网络全断（不能访问任何公网/内网 IP、不能连数据库、无凭据）。脚本调语义查询走的是本次 `bash` 专属挂载的 `/run/adh-gw` Unix Domain Socket 受治理桥：桥只分发 `run_semantic_query`，每次请求都在宿主重过授权复查、资源校验、七闸门/护城河/脱敏与审计。

## 二、沙箱 SDK 接口与批预算约束

### 1. 标准 import 与三个函数

沙箱脚本开头两行固定导入（模块由平台在启动 `bash` 时预写，纯 Python 标准库实现）：

```python
import sys
sys.path.insert(0, "/workspace/.adh_sdk")
from adh_semantic import semantic_query, iter_semantic_pages, fetch_all, SemanticQueryError
```

- `semantic_query(intent: dict, site: str = "", datasource: str = "", *, strict: bool = True) -> dict`
  - `intent` 为声明式业务意图（如 `{"object": "<对象key>", "metrics": [...], "dimensions": [...], "filters": [{"dim": "<维度或属性业务名>", "op": "in", "value": [...]}], "limit": 1000}`）；`site`/`datasource` 传业务名，绝不传 `datasource_id`。
  - 返回 dict 含 `ok, columns, rows`（完整本页二维字典列表）、`row_count, rows_returned, gate_truncated, may_be_limited, time_filter, warnings, error_code, unresolved`。
  - **`strict=True`（默认）**：响应 `ok=False`、网络/超时异常或 `unresolved` 非空时直接抛 `SemanticQueryError`（携带 `error_code`/`unresolved` 属性），防止脚本忘判错把失败当空列表算出 0 人。`strict=False` 仅用于**探索档显式对比多个真实候选**并收集结果，且必须自己检查 `ok` 与 `unresolved`。
  - `intent.limit` 未传默认 1,000，硬上限 2,000；超上限桥回 `BATCH_LIMIT_EXCEEDED`（`max_limit=2000`）。
- `iter_semantic_pages(intent, page_by=None, page_size=1000, site="", datasource="", max_pages=10000)`
  - 逐页 yield 本页 `list[dict]` 行。**模型完全不手写游标、`order`、`offset`**：排序、`gt` 游标过滤与翻页全部由 SDK 生成；`page_by` 不在 `dimensions` 时自动补入。
  - `page_size` 夹在 `1..2000`（默认 1,000）。当结果超过单批且未给 `page_by`、`dimensions` 又不是唯一单列时抛 `PaginationKeyError`（`BATCH_PAGE_BY_REQUIRED`）——显式给 `page_by="<唯一业务键维度名>"`（如账号编码），绝不拿非唯一列猜游标。
  - 若游标值缺失或未严格递增，或 `gate_truncated=True`，立即抛 `PaginationKeyError`/`SemanticQueryError`，绝不死循环或静默截断。
- `fetch_all(intent, page_by=None, *, out_path, page_size=1000, site="", datasource="", max_rows=200000) -> dict`
  - 循环拉全并流式写入工作区内 `.parquet` 文件（`out_path` 限 `/workspace` 下 `.parquet` 后缀；先写临时文件，全部页拉完且回读核对行数后原子改名）。
  - 中途任一页失败或超 `max_rows` 预算时删除临时文件并抛 `SemanticQueryError`（超行预算 `error_code="ROW_BUDGET_EXCEEDED"`），**绝不留下半文件冒充全量**。
  - 返回紧凑元信息 `{path, row_count, page_count, may_be_limited, columns}`（不含明细行），适合直接落盘后交给 DuckDB/pandas 做本地关联。

### 2. 批预算硬红线（服务端 SQL 下发前硬校验）

- 直调 `run_semantic_query` 预览 `limit` ≤200；批量/脚本单批 `limit` ≤2,000（默认 1,000）；`in`/`nin` 单批键数 ≤500（推荐脚本按 100~200 键切批：`for i in range(0, len(keys), 200): batch = keys[i:i+200]` 循环调语义查询后本地合并）。
- `intents_json` ≤8 条且并发 ≤4；脚本内若用 `ThreadPoolExecutor` 并发调 `semantic_query`，`max_workers` 也不要超过 4（桥内并发闸门同为 4，底层按数据源限流排队）。
- 不要手拼游标/`offset` 或多段手动切时间窗分页：多页明细直接用 `iter_semantic_pages`/`fetch_all`（游标由 SDK 生成），或用**已授权的** `export_query_file(intent_json=..., page_by=...)` 自动分页落盘。
- **桥预算与 120s 分段续跑（checkpoint）**：单次 `bash` 内语义查询次数上限 400 次、累计返回行数上限 2,000,000 行；超预算桥回 `SCRIPT_QUERY_BUDGET_EXCEEDED`（`retryable=false`）。`bash` 单段 `timeout` ≤120 秒（硬顶）。
  - 长任务把已完成站点/键批区间、去重键集或中间结果落盘到 `/workspace/work/<task>/`（Parquet/JSON 状态文件）；单段接近预算或捕获超时时打印 `{"done": false, "progress": ...}` 并以 exit_code 0 正常退出，如实说明任务未完。
  - 下一条 `bash` 运行脚本时带 `--resume`（脚本自实现）从 checkpoint 续跑，不重复计数、不重拉已完成批次；全部完成才写 `/workspace/out/` 最终结果并打印 `done=true`。
  - 重试只对超时类（`query_timeout`）有限重试（如 1~2 次并收窄窗口）；`GOVERNANCE_BLOCKED`（权限/治理拒绝）与 `BATCH_LIMIT_EXCEEDED` **零重试**，按 `retry_hint` 改参或如实报告。
- **stdout 纪律**：中间键值与明细留在脚本内存/工作区文件，绝不 print 大批键列表；`stdout` 只打印 ≤10~20 行聚合表 + 行数/命中率/`unmatched` 数/时间窗核对摘要（或 checkpoint 进度 JSON）。`bash` 结果里附带的 `semantic_bridge` 紧凑统计可核对脚本内查询次数与拉取行数。

## 三、口径方法（自主组合的口径原则，非固定流程）

- **先收敛再关联，防一对多放大**：上游键集先在脚本内做 `set` 去重（或先预聚合到关联键粒度）再分批回查下游；关联前核对两侧键基数，关联后比较行数膨胀倍数，必要时先对两侧各自 `COUNT(DISTINCT 业务键)` 核对总量。
- **跨源 `key_map` 业务键关系**：本体关系标 `relation_kind='key_map'` 表示两侧业务键映射、**不可单 SQL JOIN**（`traverse_business_network` 的 `how_to` 与 link `key_map` 给出有序键对：首选在前、回退键在后）。
  - 按 `key_map` 顺序先拿首选属性对拉取/匹配；未匹配键集合可换下一对回退属性再补查一轮；所有轮次仍匹配不上的键单独归入 `unmatched` 桶，在结论中如实报告数量与占比，**不得丢弃未匹配键或把未匹配当 0 人**。
  - 混合编码账号（如同一账号字段混有 `U` 开头与 `A` 开头编码）不要在 SQL 里猜前缀规则硬切：先在脚本内用真实小样本核实两类前缀各自对应的目标业务键（例如 U 码对工号/用户编码属性、A 码对账户编码属性），再分别按对应业务属性回查并合并，回显映射假设与未匹配数。
- **主档快照时间轴（`time_mode="snapshot"`）**：用户/企业等主档对象的存量统计不要传默认时间窗——快照对象传了 `time_window`/`time_range`/`time_start`/`time_end` 但未显式传 `time_column` 时，服务端不自动拿「注册时间」过滤并直接拒 `TIME_FILTER_UNRESOLVED`。统计存量去掉时间窗；统计窗口内新注册时显式指定已核实的注册时间维度 `time_column` 或使用专门的「新增注册」口径指标。
- **时间右边界与 `time_start`/`time_end`**：`time_start`/`time_end` 是合法 intent 参数；非 ES 源 `time_end` 传纯日期 `YYYY-MM-DD` 时编译为 `< 次日零点`（含当天整天），传完整 datetime 保留原精度。结论里核对返回的 `time_filter`（`requested`/`applied`/`start`/`end`/`window`/`range`）与意图一致。
- **相似命名维度消歧（以字典描述/枚举为准）**：如「用户主档类型」（主档简化分类，如内部/医院/技工所）与「企业用户类型」（用户在具体企业关系中的类型，第三方集成/诊所/技工判定常看它）是不同维度——先查 `get_metrics(object=...)` 的描述与 `value_labels` 再选用；不确定属于哪种业务含义且选错会改变结论时，严谨档用 `ask_user` 问纯业务口径。
- **跨站与多模型撞名**：不同站点默认分站呈现；用户明确要合计时标注「各站之和（各站独立统计，非跨站去重）」，跨站重复主体（用户/企业）或统一台账不相加。同名对象在多模型撞车时以目标对象所属模型绑定定源（必要时显式传 `datasource` 业务名），不靠猜源名。
- **三档推测边界在脚本内同样生效**：严谨档不在脚本里拿猜测字段/枚举码试错挑非空；探索档只在 `dict_candidates`/元数据/本体关系给出的真实候选里对比验证，并回显假设与各候选命中差异；SOLO 可用 `check_sql`→`execute_sql` 经工具调用取 SQL 结果落盘/返回后交脚本本地加工，脚本内循环仍只走语义查询。

## 四、交付前完整性红线（4 项自检）

1. **无把截断/限量当全量**：核对 `may_be_limited`/`gate_truncated`/`truncated` 全为 `false`（或用分页迭代器/自动分页拉到最后一页明确未满页结束）；若已授权 `export_query_file` 且其返回 `file_written=false`/`row_budget_exceeded=true` 时文件不存在或未更新，严禁拿旧文件或半文件往下算。
2. **时间过滤真实生效**：`time_filter.requested` 为真时 `applied` 必须为 `true`（`applied=false` 服务端已拒 `TIME_FILTER_UNRESOLVED`，不要绕过或改用不匹配的时间列冒充），核对窗口起止与粒度。
3. **报错/未解析绝不当 0 或空结果**：任何 `ok=False`、`error_code`、`unresolved` 非空或 SDK 抛出的 `SemanticQueryError` 都不得用 `or []` 吞掉继续算；`row_count=None`（`null`）表示查询失败而非 0 人。`unmatched` 未匹配键数与跨源口径假设如实报数。
4. **去重与合计口径标签写清**：结论写明数据来源（语义直调/沙箱脚本循环/授权导出落盘，及 SOLO 的 SQL 通道）、关联键与回退键规则、`COUNT(DISTINCT ...)` 去重口径、分站还是合计（合计注明非跨站去重），以及脚本 stdout 摘要中的关键行数可对账。
- **`ask_user` 边界**：`ask_user` 只问纯业务口径（且选项必须是当前运行时/引擎可执行的真实业务候选），服务端对技术选路提问硬拒 `TECH_ROUTE_ASK_FORBIDDEN` 且不等待；严禁向用户提「切 SOLO 用一条 SQL 跨引擎 JOIN」「选 SQL 还是语义通道」「是否继续分页拉取」之类伪选项。用户已在最近消息给出明确关联键/路径时直接执行，不重复追问「是否继续」。
