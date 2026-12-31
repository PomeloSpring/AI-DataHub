"""Semantic Layer shared models (Phase 1).

BI/ChatBI 与 dataviz 大屏共用的**声明式**契约 (JSON-over-REST DSL),
不上 GraphQL;字段设计为 GraphQL-subset 兼容(将来对外可门面化)。

- SemanticQuery: 用户/LLM/大屏 -> 语义层 的"意图"
- SemanticResult: 语义层 -> 调用方 的"结果 + 溯源 + 已生效 RLS/护栏"
- ResolvedBinding / Guardrail / AccessControl: 语义层内部解析产物, 与
  `adh_ontology_bindings` / `adh_table_info` 扩列一一对齐。
- PlannedExecution: planner 输出的执行方案 (选路 + sidecar)。

约定:所有模型 `extra="forbid"` 保证契约稳定, 上游字段漂移时显式失败。
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from backend.semantics.batch_limits import SEMANTIC_BATCH_MAX_ROWS

QueryMode = Literal["materialized", "federated", "raw_source"]
SizeClass = Literal["small", "large", "huge"]
BindKind = Literal["primary", "lateral", "bridge", "metric_source", "dataset"]
FilterOp = Literal[
    "eq", "ne", "gt", "gte", "lt", "lte",
    "in", "nin", "like", "between", "is_null", "is_not_null",
]
TimeGrain = Literal["second", "minute", "hour", "day", "week", "month", "quarter", "year"]
# 日历时间区间 token(受控枚举): LLM 只声明自然语言日历档位, 绝对日期由服务端确定性编译
TimeRange = Literal[
    "today", "yesterday", "this_week", "last_week",
    "this_month", "last_month", "this_quarter", "last_quarter",
    "this_year", "last_year",
]


# ── 意图 (LLM 与大屏共用) ─────────────────────────────────────────

class SemanticFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dim: str = Field(..., description="维度名: 对象属性 / dimension.name / 物理列名")
    op: FilterOp = "eq"
    value: Any = None
    values: Optional[list[Any]] = None        # in / nin / between 用
    grain: Optional[TimeGrain] = None        # 时间维度可选粒度


class SemanticOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    by: str
    desc: bool = False


class SemanticWindow(BaseModel):
    """结构化窗口模式（由 planner 确定性编译为窗口函数/两层结构，禁止自由窗口表达式）。

    partition←dimensions、order←order[]；窗口表达式仅进 SELECT 投影层，
    与 GROUP BY 不同层（内层聚合 + 外层窗口）。
    """
    model_config = ConfigDict(extra="forbid")

    type: Literal["rank", "rolling", "period_compare", "share"]
    metric: Optional[str] = Field(
        None, description="目标指标名（可含 对象名.指标名 限定；rank 可省省，默认按 order[]）")
    params: dict[str, Any] = Field(
        default_factory=dict,
        description='附加参数: rolling 用 {"preceding": N}; period_compare 用 {"lag": N}')


class SemanticComputedMetric(BaseModel):
    """以已声明指标为操作数的受控派生指标。表达式只允许 {指标名} 与算术符号。"""
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=128)
    expr: str = Field(..., min_length=1, max_length=256)
    operands: list[str] = Field(default_factory=list)


class SemanticNestedMetric(BaseModel):
    """嵌套聚合的外层指标定义。"""
    model_config = ConfigDict(extra="forbid")

    of: str = Field(..., min_length=1, max_length=128)
    agg: Literal["SUM", "COUNT", "AVG", "MIN", "MAX", "COUNT_DISTINCT"]
    name: str = Field(..., min_length=1, max_length=128)


class SemanticNestedInner(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metrics: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    filters: list[SemanticFilter] = Field(default_factory=list)


class SemanticNestedOuter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metrics: list[SemanticNestedMetric] = Field(default_factory=list)
    filters: list[SemanticFilter] = Field(default_factory=list)
    having: list[SemanticFilter] = Field(default_factory=list)


class SemanticNestedQuery(BaseModel):
    """受控两层聚合声明；不接受自由 SQL 子查询。"""
    model_config = ConfigDict(extra="forbid")

    inner: SemanticNestedInner
    outer: SemanticNestedOuter


class SemanticQuery(BaseModel):
    """LLM/大屏对语义层的唯一入口契约。

    注意:**不含 SQL**,只声明"要什么"。SQL 由语义层编译。
    """
    model_config = ConfigDict(extra="forbid")

    object: str = Field(..., description="本体对象 IRI 或 object_key, e.g. 'Patient' / 'obj:Patient'")
    metrics: list[str] = Field(
        default_factory=list,
        description="指标名列表(adh_metrics.name 或其别名)；跨对象引用用限定业务名 '对象名.指标名'，"
                    "join 路径由语义层从 links 解出（LLM 不指定 join 表达式）")
    dimensions: list[str] = Field(
        default_factory=list,
        description="分组维度(adh_dimensions.name 或对象属性)；跨对象引用用限定业务名 '对象名.维度名'")
    filters: list[SemanticFilter] = Field(default_factory=list)
    having: list[SemanticFilter] = Field(
        default_factory=list,
        description="聚合后过滤；dim 必须引用已解析的指标或派生指标")
    computed_metrics: list[SemanticComputedMetric] = Field(
        default_factory=list,
        description="受控算术派生指标；expr 仅引用已声明的 {指标名}，不接受物理列或 SQL")
    nest: Optional[SemanticNestedQuery] = Field(
        None, description="受控的内层分组 + 外层聚合，不接受自由子查询 SQL")
    order: list[SemanticOrder] = Field(default_factory=list)
    limit: Optional[int] = Field(
        None, ge=1, le=SEMANTIC_BATCH_MAX_ROWS,
        description=(f"单批行数硬上限 {SEMANTIC_BATCH_MAX_ROWS}（>2000 请用唯一业务键游标分页接口"
                     " iter_semantic_pages / 自动分页导出逐批取，由分页器自动生成游标）"))
    time_grain: Optional[TimeGrain] = None
    time_window: Optional[str] = Field(
        None, pattern=r"^\d{1,4}[smhdwMy]$",
        description="相对时间窗(滚动窗口), 形如 '7d'/'24h'/'30m'/'2w'/'1M'; "
                    "编译为 源库方言 的 now()-interval 谓词, 与 filters AND 叠加",
    )
    time_column: Optional[str] = Field(
        None, description="time_window/time_range 作用的事件时间列(维度名/物理列); 缺省回落 category='时间' 的首个维度",
    )
    time_range: Optional[TimeRange] = Field(
        None,
        description="日历时间区间(上周/本月/本季度等自然语言档位), 编译为 BETWEEN 起止谓词; "
                    "与 time_window 同时给时 time_range 优先(记 warning)。相对滚动窗口仍用 time_window。",
    )
    time_start: Optional[str] = Field(
        None, description="绝对区间起(ISO 日期/时间, 服务端 UTC); 仅 time_range/time_window 无法表达时兜底",
    )
    time_end: Optional[str] = Field(
        None, description="绝对区间止(ISO 日期/时间, 服务端 UTC); 与 time_start 成对使用",
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="数据集对象的具名参数(仅 bind_kind='dataset' 接受); "
                    "键必须在数据集 variables 声明内, 值按声明类型校验后渲染",
    )
    window: Optional[SemanticWindow] = Field(
        None,
        description="结构化窗口模式(rank/rolling/period_compare/share)，由编译层生成窗口函数；"
                    "不接受自由窗口表达式文本",
    )
    datasource: str = Field(
        default="",
        description="目标数据源业务名(如 'prd-en', 与 list_datasources 显示一致); 缺省=会话数据源。"
                    "多站点问题优先用 site(站点业务名)而不是猜源名; 未命中授权集会回抛候选名, 不要猜",
    )
    site: str = Field(
        default="",
        description="目标站点业务名或代码(如 '中国'/'中国站'/'cn'), 服务端在角色授权集内解析为数据源; "
                    "缺省=会话站点。会话站点为「全部站点」时必须逐站各调一次并带 site; "
                    "站点不是 SQL 维度, 不要放进 dimensions/filters; 未命中可查站点会回抛候选, 不要猜",
    )
    datasource_id: int = 0
    workspace_id: int = 0
    user_id: int = 0
    dry_run: bool = Field(False, description="只编译不执行, 供 Playground/审计预演")
    confirm_unbounded_join: bool = Field(
        False,
        description="已探量并确认可以在本次范围上跑跨对象关联（LLM 通道专用）。"
                    "未收窄（无 time_window/time_range/绝对区间，且谓词不在主对象自身维度上）"
                    "的跨对象 JOIN 在 run_semantic_query 会被回抛 needs_probe："
                    "先调 probe_object_scale 拿真实量级；量级可接受再带本字段=true 重试。"
                    "看板/报表等非 LLM 通道不读本字段（形状由人或配置定义）。",
    )


# ── 解析产物 ────────────────────────────────────────────────────

class Guardrail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query_mode: QueryMode = "materialized"
    size_class: Optional[SizeClass] = None
    allow_full_scan: bool = True
    max_rows: Optional[int] = None
    timeout_sec: Optional[int] = None
    force_limit: bool = Field(False, description="raw_source 或 huge 时强制 LIMIT")


class AccessControl(BaseModel):
    model_config = ConfigDict(extra="forbid")

    permission_tokens: list[str] = Field(default_factory=list)
    rls_policy_refs: list[str] = Field(default_factory=list)
    masked_columns: list[str] = Field(default_factory=list)


class ResolvedBinding(BaseModel):
    """一个对象 -> 物理表 (catalog.db.table) 的绑定视图, 由 binding_resolver 产出。"""
    model_config = ConfigDict(extra="forbid")

    object_key: str
    model_id: Optional[int] = None
    datasource_id: int
    time_mode: str = Field(
        "event", description="对象时间轴模式: event(事件时间轴, 默认) | snapshot(主档快照, 不自动套注册时间)")
    datasource_name: str = Field(
        "", description="数据源名(全局唯一标识); 解析时用它映射到当前有效 datasource_id, 删除重建后仍可关联",
    )
    catalog_name: str = "adh"
    db_name: str = ""
    physical_table: str
    catalog_ref: str = Field("", description="catalog.db.table 三段式")
    bind_kind: BindKind = "primary"
    dataset_ref: str = Field(
        "", description="bind_kind='dataset' 时指向 adh_datasets.name(全局唯一, 可跨 id 重建存活)")
    db_type: str = Field("mysql", description="数据源协议/方言族: mysql|doris -> mysql 方言; postgres|postgresql|pg|sls -> PG 方言")
    join_expr: str = ""
    column_map: dict[str, str] = Field(default_factory=dict)
    guardrail: Guardrail = Field(default_factory=Guardrail)
    access: AccessControl = Field(default_factory=AccessControl)
    sync_state: Literal["bound", "drifted", "orphaned", "unbound"] = "bound"
    source: Literal["adh_ontology_bindings", "adh_table_info", "adh_ontology_objects.execution_binding"] = \
        "adh_ontology_bindings"
    # ── 数据产品身份（L1）：本体只绑数据产品的目标态所需 ──────────────
    # product_ref 是平台级稳定身份（如 `test-alb.t_case_records`，不含内部 id）；
    # 解析时仍以 physical_table 执行，但身份/契约/责任跟随 product_ref。
    product_ref: str = Field("", description="数据产品名（稳定身份）；空 = 该表未登记为数据产品")
    product_status: str = Field("", description="数据产品状态 draft|certified|deprecated|retired")
    product_class: str = Field("", description="产品类：同构多站点共享的 schema 契约名（一份契约 × N 个物理部署）")
    site: str = Field("", description="站点业务名；空 = 非站点化部署。多站点下同一对象有 N 条绑定，按会话站点路由")
    site_routed: bool = Field(
        False,
        description="是否经模型级 deploy_sites 站点路由得到（契约行在主源、生效源改写到请求站）；"
                    "评测/审计可据此区分「逐站登记命中」与「一份契约展开命中」",
    )
    resolution_source: str = Field(
        "", description="解析档位: product|bindings|execution_binding|canonical|table_fallback，供 eval 分桶归因")


# ── 计划 ────────────────────────────────────────────────────────

class PlannedExecution(BaseModel):
    """planner 输出:选路 + 基线 SQL + 元数据, 交给执行层。"""
    model_config = ConfigDict(extra="forbid")

    sql: str = Field("", description="基线 SQL (未经 RLS 改写)")
    secured_sql: str = Field("", description="经语义层 RLS sqlglot 改写后的最终 SQL")
    dialect: str = "mysql"
    route: QueryMode = "materialized"
    datasource_id: int = 0
    resolved_tables: list[str] = Field(default_factory=list)
    guardrail: Guardrail = Field(default_factory=Guardrail)
    access: AccessControl = Field(default_factory=AccessControl)
    provenance: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    # 结果列名映射(SQL 输出别名 -> 请求的业务名)。仅对**拒绝非 ASCII 标识符的引擎**(SLS/Presto)
    # 生效: 编译器把中文业务名别名换成稳定 ASCII 槽位(o0/o1..), 执行后由 `_to_result` 按本表
    # 映回业务名, 使角色标注/展示与其他方言一致。非 SLS 恒为空 -> 行为不变。
    output_header_map: dict[str, str] = Field(default_factory=dict)


# ── 结果 ────────────────────────────────────────────────────────

class ResultColumn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    role: Literal["measure", "dimension", "time", "key", "fk", "plain"] = "plain"
    data_type: str = ""
    unit: str = ""


class SemanticResult(BaseModel):
    """语义层对外的统一响应。ChatBI 与 dataviz 共用, 支持同源一致性。"""
    model_config = ConfigDict(extra="forbid")

    columns: list[ResultColumn] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    applied_rls: list[str] = Field(default_factory=list)
    masked_columns: list[str] = Field(default_factory=list)
    resolved_tables: list[str] = Field(default_factory=list)
    provenance: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    elapsed_ms: int = 0
    # dry_run / Playground 专用: 展示语义层编译管线的每一环
    debug: Optional[dict[str, Any]] = None


# ── 便捷 ────────────────────────────────────────────────────────

def normalize_object_ref(obj: str) -> str:
    """把 'obj:Patient' / 'http://.../obj:Patient' / 'Patient' 归一为 object_key。"""
    if not obj:
        return ""
    s = obj.strip()
    if "/obj:" in s:
        return s.split("/obj:", 1)[1]
    if s.startswith("obj:"):
        return s[4:]
    if ":" in s and not s.startswith("http"):
        # 'ns:Key' 型 prefix, 只取 Key
        return s.split(":", 1)[1]
    return s
