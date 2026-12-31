"""SQL 数据集编译（L1）—— 参数渲染 + 方言正文 + 输出列聚合 + 静态提表。

放在 semantics 层（而非 modules/viz）的原因：语义层 planner 与数据集服务都要消费
同一份编译结果，而 `backend/semantics` 是 L1、不得反向依赖 `backend/modules/*`。
两处共用一份实现，避免"看板能查、AI 查出来的形状不一样"的口径漂移。

编译形状（两级）::

    SELECT <维度列>, <度量聚合>          ← 外层：按 field_config 声明的维度/度量聚合
    FROM (
        <数据集正文：参数已渲染，含两级聚合/窗口函数/自关联>
    ) AS _ds_base
    WHERE <字段过滤>
    GROUP BY <维度列> ORDER BY ... LIMIT ...

分工与 `no-silent-degradation` 一致：
- 人（建模者）负责 SQL 形状 —— 语义层编译不出来的两级聚合由正文自己完成；
- 机器负责确定性：未声明的参数键/缺参/类型不符/无本方言实现/未声明的输出列
  **一律显式拒绝或回抛候选**，不猜列、不回退别的方言正文、不用默认值凑一条能跑的 SQL。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field as _dc_field
from typing import Any, Optional

from backend.semantics import dialect as sem_dialect
from backend.semantics.batch_limits import SEMANTIC_IN_FILTER_MAX_KEYS
from backend.semantics.sql_params import (
    declared_names, literal, parse_json_obj, parse_variables, placeholder_names,
    pick_body, render_body,
)

# 内层保底 LIMIT：外层过滤/聚合前不拉回过多行（与数据集服务同口径）
INNER_LIMIT = 5000
DEFAULT_LIMIT = 200
MAX_LIMIT = 2000
# 物化（数据工程通道）上限：交互式取数的 200/2000 是"给人看"的预算，物化是"给表写"的预算。
# 两者不得互相借用：物化必须由调用方显式给出行数预算，本模块只做硬上界防呆。
MATERIALIZE_MAX_LIMIT = 5_000_000

# 过滤算子白名单（与语义层 intent filters 对齐）：比较类走符号表，其余单独渲染
_FILTER_SYMBOLS = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_FILTER_OPS = set(_FILTER_SYMBOLS) | {"in", "nin", "like", "between", "is_null", "is_not_null"}
_AGG_FNS = {"SUM", "COUNT", "COUNT_DISTINCT", "MAX", "MIN", "AVG", "NONE"}

# 聚合函数调用：用于判定度量表达式**自己是否已经聚合**。`agg=NONE` 的预聚合列与跨列派生
# `expr` 都是裸列/裸表达式，有分组键时它们必须并入 GROUP BY（SQL 标准要求），否则
# Presto/SLS 报 `must be an aggregate expression or appear in GROUP BY clause`、
# MySQL 严格模式报 1140（only_full_group_by）。
_AGG_CALL_RE = re.compile(
    r"\b(SUM|COUNT|COUNT_DISTINCT|MAX|MIN|AVG|GROUP_CONCAT|ARRAY_AGG|APPROX_DISTINCT"
    r"|APPROX_PERCENTILE|STDDEV|STDDEV_POP|STDDEV_SAMP|VAR_POP|VAR_SAMP)\s*\(",
    re.IGNORECASE)

# 时间粒度模板（与 planner 同一张表：MySQL 族 DATE_FORMAT / PG 族 to_char）
_GRAIN_MYSQL = {"second": "%Y-%m-%d %H:%i:%s", "minute": "%Y-%m-%d %H:%i",
                "hour": "%Y-%m-%d %H", "day": "%Y-%m-%d", "week": "%x-%v",
                "month": "%Y-%m", "quarter": "%Y-Q%q", "year": "%Y"}
_GRAIN_PG = {"second": "YYYY-MM-DD HH24:MI:SS", "minute": "YYYY-MM-DD HH24:MI",
             "hour": "YYYY-MM-DD HH24", "day": "YYYY-MM-DD", "week": "IYYY-IW",
             "month": "YYYY-MM", "quarter": 'YYYY-"Q"Q', "year": "YYYY"}

# 正文尾部行数上限（flat 形态下要把外层 limit 合进正文自身的 LIMIT）
_TRAILING_LIMIT_RE = re.compile(r"\bLIMIT\s+(\d+)(\s+OFFSET\s+\d+)?\s*$", re.IGNORECASE)

# CTE 名（可带引号/反引号/方括号）与 CTE 头关键字，用于顶层 WITH 拆分（见 _split_top_level_with）
_CTE_NAME_RE = re.compile(r'"[^"]*"|`[^`]*`|\[[^\]]*\]|[A-Za-z_][\w$]*')
_RECURSIVE_RE = re.compile(r"RECURSIVE\b", re.IGNORECASE)
_AS_RE = re.compile(r"AS\b", re.IGNORECASE)
_MATERIALIZED_RE = re.compile(r"(?:NOT\s+)?MATERIALIZED\b", re.IGNORECASE)
_MAIN_QUERY_RE = re.compile(r"(?:SELECT|\()", re.IGNORECASE)


def _skip_noise(sql: str, i: int) -> int:
    """跳过空白与注释，返回下一个有效字符下标（越界则返回 len(sql)）。"""
    n = len(sql)
    while i < n:
        if sql[i].isspace():
            i += 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            break
    return i


def _match_paren(sql: str, i: int) -> int:
    """`sql[i]` 是 `(`，返回配对 `)` 的下标；配不上返回 -1。

    只做词法扫描（引号/反引号/注释/嵌套括号），**不解析不重渲染**：
    护栏 §7 明确不得对探针 tuned 的语义 SQL 做整句 AST 重渲染（SLS 不认同义改写）。
    """
    n = len(sql)
    if i >= n or sql[i] != "(":
        return -1
    depth = 0
    while i < n:
        ch = sql[i]
        if ch in "'\"`":
            quote = ch
            i += 1
            while i < n:
                if sql[i] == "\\" and quote != "`":
                    i += 2
                    continue
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:   # 转义的同种引号
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level_with(body: str) -> Optional[tuple[str, str]]:
    """把正文顶层 `WITH a AS (...), b AS (...) <主查询>` 拆成 `(WITH 前缀, 主查询)`。

    SLS/Presto 端点拒绝**子查询里**带 WITH 的正文（实测报 `logstore <cte> does not exist`），
    而平台内可信任预制 SQL 的典型形状（漏斗/两级聚合）恰好都是 WITH 开头；外层要投影/过滤/
    排序时又必须包裹正文。拆开就能两头满足：CTE 前缀留在语句最前，外层只包裹主查询。

    认不出的形状（不是顶层 WITH / CTE 头不认 / 主查询不是 SELECT）→ 返回 None：
    调用方保持原包裹形态，**不猜不改写**（能跑通的通道不重接，报错就让它报错）。
    """
    s = body.lstrip()
    head = re.match(r"WITH\b", s, re.IGNORECASE)
    if not head:
        return None
    i = head.end()
    j = _skip_noise(s, i)
    m = _RECURSIVE_RE.match(s, j)
    if m:
        i = m.end()          # 注意：match(s, pos) 的 end() 已是绝对下标，不能再 + j
    while True:
        i = _skip_noise(s, i)
        nm = _CTE_NAME_RE.match(s, i)
        if not nm:
            return None
        i = nm.end()
        j = _skip_noise(s, i)
        if j < len(s) and s[j] == "(":          # CTE 列清单 name (c1, c2)
            k = _match_paren(s, j)
            if k < 0:
                return None
            i = k + 1
            j = _skip_noise(s, i)
        m = _AS_RE.match(s, j)
        if not m:
            return None
        i = m.end()
        j = _skip_noise(s, i)
        m = _MATERIALIZED_RE.match(s, j)
        if m:
            i = m.end()
            j = _skip_noise(s, i)
        if j >= len(s) or s[j] != "(":
            return None
        k = _match_paren(s, j)
        if k < 0:
            return None
        i = k + 1
        j = _skip_noise(s, i)
        if j < len(s) and s[j] == ",":
            i = j + 1
            continue
        prefix = s[:j].rstrip()
        main = s[j:].strip().rstrip(";").rstrip()
        if not prefix or not _MAIN_QUERY_RE.match(main):
            return None
        return prefix, main


class DatasetCompileError(ValueError):
    """数据集编译拒绝（参数非法/无本方言正文/缺 SQL）。调用方必须原样暴露给用户。"""


@dataclass
class CompiledDataset:
    """编译产物：可执行 SQL + 治理消费件（触及物理表、告警）。"""

    sql: str = ""
    resolved_tables: list[str] = _dc_field(default_factory=list)
    warnings: list[str] = _dc_field(default_factory=list)
    fields: list[dict] = _dc_field(default_factory=list)
    # SQL 输出别名 -> 请求业务名（仅 SLS/Presto 这类拒非 ASCII 标识符的引擎需要）。
    header_map: dict[str, str] = _dc_field(default_factory=dict)
    # 归因：请求名 → 解析来源（供评测按档位分桶，不对外暴露物理细节）
    resolution_sources: dict[str, str] = _dc_field(default_factory=dict)
    unresolved: list[dict] = _dc_field(default_factory=list)


def _alias(name: str) -> str:
    """投影别名：与语义层同规则（非法字符换成 _），保证 ORDER BY/结果列名可预期。"""
    s = str(name or "").strip()
    return s or "col"


class _FieldMDL:
    """数据集输出列声明（`field_config` 的 config 项）= SQL 结果的 mini-MDL。

    每项：{field: SQL 输出列名, label: 业务名, role: dimension|measure, is_time?, agg?, expr?}
    度量优先 expr（跨列派生，如层间转化率），其次 agg（缺省 SUM）。
    只认声明列：未声明的名字回抛候选（unresolved），绝不猜成物理列。
    """

    def __init__(self, columns: Any, family: str):
        self.family = family
        self.by_key: dict[str, dict] = {}
        self.labels: list[str] = []
        for c in (parse_json_obj(columns, []) or []):
            if not isinstance(c, dict):
                continue
            if str(c.get("from") or "") == "semantic":
                continue          # 语义字典项描述的是本体字段，不是 SQL 输出列
            col = str(c.get("sql_column") or c.get("field") or "").strip()
            label = str(c.get("label") or c.get("field") or col).strip()
            if not col:
                continue
            role = str(c.get("role") or "dimension").strip().lower()
            if c.get("is_time") and role == "dimension":
                role = "time"
            decl = {
                "column": col, "label": label, "role": role,
                "agg": str(c.get("agg") or "").strip().upper(),
                "expr": str(c.get("expr") or c.get("calculation") or "").strip(),
                "unit": str(c.get("unit") or ""),
            }
            if decl["agg"] and decl["agg"] not in _AGG_FNS:
                decl["agg"] = "SUM"
            for key in (label, col, str(c.get("field") or "")):
                if key:
                    self.by_key.setdefault(str(key).strip().casefold(), decl)
            # 别名同样可解析：字典（get_metrics）向用户广告的是业务名+别名，数据集对象必须
            # 与之一致，否则出现“广告的名字一查就 unresolved”的空承诺（no-silent-degradation）。
            for al in (c.get("aliases") or []):
                akey = str(al).strip().casefold()
                if akey:
                    self.by_key.setdefault(akey, decl)
            self.labels.append(label)

    @property
    def empty(self) -> bool:
        return not self.by_key

    def lookup(self, name: str) -> Optional[dict]:
        return self.by_key.get(str(name or "").strip().casefold())

    def ref(self, decl: dict) -> str:
        return sem_dialect.quote_ident(decl["column"], self.family)

    def dimension(self, name: str, time_grain: Optional[str] = None):
        """维度/时间列 → (表达式, 角色)；未声明或其实是度量 → (None, None)。"""
        decl = self.lookup(name)
        if not decl or decl["role"] == "measure":
            return None, None
        ref = self.ref(decl)
        if decl["role"] == "time" and time_grain:
            fmt = (_GRAIN_PG if self.family == "postgres" else _GRAIN_MYSQL).get(time_grain)
            if fmt:
                fn = "to_char" if self.family == "postgres" else "DATE_FORMAT"
                return f"{fn}({ref}, '{fmt}')", "time"
        return ref, ("time" if decl["role"] == "time" else "dimension")

    def measure(self, name: str) -> Optional[str]:
        decl = self.lookup(name)
        if not decl or decl["role"] != "measure":
            return None
        if decl["expr"]:
            return decl["expr"]
        ref = self.ref(decl)
        agg = decl["agg"] or "SUM"
        if agg == "NONE":
            return ref
        if agg == "COUNT_DISTINCT":
            return f"COUNT(DISTINCT {ref})"
        return f"{agg}({ref})"

    def filter(self, spec: dict) -> Optional[str]:
        name = str(spec.get("field") or spec.get("dim") or "").strip()
        decl = self.lookup(name)
        if not decl or decl["role"] == "measure":
            return None
        return _render_condition(self.ref(decl), str(spec.get("op") or "eq"),
                                 spec.get("value"), spec.get("values"))


def _render_condition(lhs: str, op: str, value: Any, values: Any) -> Optional[str]:
    if op == "is_null":
        return f"{lhs} IS NULL"
    if op == "is_not_null":
        return f"{lhs} IS NOT NULL"
    if op in ("in", "nin"):
        arr = values if isinstance(values, list) else (value if isinstance(value, list) else [])
        if not arr:
            return None
        if len(arr) > SEMANTIC_IN_FILTER_MAX_KEYS:
            raise DatasetCompileError(
                f"IN_FILTER_TOO_MANY_KEYS: 本批传了 {len(arr)} 个键，in/nin 单批上限 "
                f"{SEMANTIC_IN_FILTER_MAX_KEYS}；请在脚本中按 ≤{SEMANTIC_IN_FILTER_MAX_KEYS}"
                "（建议 100~200）切分 keys[i:i+batch] 循环调用后本地合并，不要一次传全部键。")
        joined = ", ".join(literal(v) for v in arr)
        return f"{lhs} {'IN' if op == 'in' else 'NOT IN'} ({joined})"
    if op == "between":
        arr = values if isinstance(values, list) else (value if isinstance(value, list) else [])
        if len(arr) < 2:
            return None
        return f"{lhs} BETWEEN {literal(arr[0])} AND {literal(arr[1])}"
    if op == "like":
        # 子串匹配：调用方已给通配符(如 '%direct-ip%')按原样用,否则自动包一层 %…%
        # （历史缺陷：like 放在符号表判定之后，‘like’ 不在 _FILTER_SYMBOLS →
        #  永远返回 None，表现为"无法解析过滤字段"，而字段明明可解析）
        pat = "" if value is None else str(value)
        return f"{lhs} LIKE {literal(pat if '%' in pat else '%' + pat + '%')}"
    sym = _FILTER_SYMBOLS.get(op)
    if not sym:
        return None
    return f"{lhs} {sym} {literal(value)}"


def _clamp_limit(raw: Any, upper: int = MAX_LIMIT) -> int:
    try:
        n = int(raw) if raw not in (None, "") else DEFAULT_LIMIT
    except (TypeError, ValueError):
        n = DEFAULT_LIMIT
    return max(1, min(n, max(1, int(upper))))


def _is_aggregate_expr(expr: Any) -> bool:
    """表达式是否自带聚合函数（决定它能否留在“有 GROUP BY 却不分组”的 SELECT 位置）。"""
    return bool(_AGG_CALL_RE.search(str(expr or "")))


def _flat_detail_sql(rendered: str, limit: Any, upper: int = MAX_LIMIT) -> str:
    """明细形状且不套子查询时的正文 + 行数上限。

    包裹形态 `SELECT * FROM (body) LIMIT n` 在 Presto 类端点上对 `WITH` 开头的正文
    不合法，所以这里不套壳：把外层 limit 与正文自带的尾部 LIMIT 取小值合一，
    与包裹版的行数上限语义完全一致（不会多给也不会少给）。
    """
    n = _clamp_limit(limit, upper)
    body = rendered.rstrip().rstrip(";").rstrip()
    m = _TRAILING_LIMIT_RE.search(body)
    if not m:
        return f"{body} LIMIT {n}"
    merged = f"LIMIT {min(int(m.group(1)), n)}{(m.group(2) or '').strip()}".rstrip()
    return f"{body[:m.start()].rstrip()} {merged}"


def hoist_top_level_with(sql: str) -> tuple[str, str]:
    """供上层**二次包裹**时复用：`(WITH 前缀, 主查询)`；不是顶层 WITH 时返回 `("", sql)`。

    `dataset_service._query_sql` 叠加数据集行范围 scope 时要把编译产物再包一层子查询，
    对 SLS/Presto 而言同样不能让 WITH 掉进子查询（同一限制，见 `_split_top_level_with`）。
    """
    parts = _split_top_level_with(sql)
    return parts if parts else ("", sql)


def compile_dataset(
    ds: dict,
    *,
    args: Optional[dict] = None,
    dimensions: Optional[list] = None,
    measures: Optional[list] = None,
    filters: Optional[list] = None,
    order: Optional[list] = None,
    limit: Any = None,
    time_grain: Optional[str] = None,
    db_type: str = "mysql",
    inner_limit: Optional[int] = None,
    max_limit: Optional[int] = None,
) -> CompiledDataset:
    """把 SQL 数据集编译成一条可执行查询。非法输入抛 `DatasetCompileError`（fail-loud）。

    ds: adh_datasets 行（需含 sql_query / variables / sql_bodies / field_config）。

    inner_limit / max_limit 只服务**物化（数据工程通道）**：
    - `inner_limit` 覆盖内层保底 LIMIT（`0` = 不补，由外层预算 LIMIT 兜）；
    - `max_limit` 覆盖交互式 MAX_LIMIT 上界（物化按调用方显式预算，硬上界
      MATERIALIZE_MAX_LIMIT 防呆）。
    交互式调用方不传这两个参数，行为完全不变（200 默认 / 2000 上限）。
    """
    upper = max(1, min(int(max_limit), MATERIALIZE_MAX_LIMIT)) if max_limit else MAX_LIMIT
    family = sem_dialect.family_of(db_type)
    engine = sem_dialect.engine_of(db_type)
    out = CompiledDataset(fields=[])

    body, err = pick_body(ds.get("sql_bodies"), ds.get("sql_query") or "", engine, family)
    if err:
        raise DatasetCompileError(f"数据集「{ds.get('name')}」{err}")
    if not body:
        raise DatasetCompileError(f"数据集「{ds.get('name')}」缺少执行 SQL")

    variables = parse_variables(ds.get("variables"))
    known = declared_names(body, variables)
    args = dict(args or {})
    unknown = [k for k in args if k not in known]
    if unknown:
        raise DatasetCompileError(
            f"参数 {sorted(unknown)} 未在数据集声明（可用参数: "
            f"{sorted(placeholder_names(body)) or '无'}）")
    rendered, errors = render_body(body, variables, args)
    if errors:
        raise DatasetCompileError("；".join(errors[:5]))

    # 内层保底 LIMIT（正文自己没写 LIMIT 时补，避免外层聚合前拉全表）。
    # 物化通道显式传 inner_limit=0 表示"按外层预算取全量"——不补保底，绝不能让
    # 5000 行保底把物化结果静默截断（那是错数，不是限流）。
    effective_inner = INNER_LIMIT if inner_limit is None else int(inner_limit)
    if effective_inner > 0 and "limit" not in rendered.lower():
        rendered = f"{rendered.rstrip().rstrip(';')} LIMIT {effective_inner}"

    mdl = _FieldMDL(ds.get("field_config"), family)
    inner = f"(\n{rendered}\n) AS _ds_base"
    # SLS/Presto 端点拒绝任何非 ASCII 标识符（中文别名直接语法错），且这一层无法在正文
    # 规避（外层投影别名由请求的业务名决定）。因此本引擎下外层投影用稳定 ASCII 槽位
    # (o0/o1..)，并把 ASCII 别名 -> 业务名记进 header_map，由执行层 `_to_result` 映回；
    # 其他方言（MySQL/PG/Doris 支持非 ASCII 标识符）行为完全不变（no-silent-degradation：
    # 不改能跑通的通道，只为确实不兼容的引擎加一条显式映射）。
    ascii_out = engine == "sls"
    # SLS 的 Presto 端点拒绝子查询里带 WITH 的正文（实测报 `logstore <cte> does not exist`），
    # 而平台内可信任预制 SQL 的典型形状（漏斗/两级聚合）恰好都是 WITH 开头。
    # 因此本引擎下、且外层不需要投影/过滤/排序（明细形状）时直接把正文当查询发出：
    # 行数上限与包裹版同义。其他引擎维持包裹不动（能跑通的通道不重接，与上面
    # ascii_out 同一处置纪律）。需要外层投影/过滤/排序时仍需包裹正文，但子查询内不能带 WITH
    # —— 2026-12-15 现网实测（数据集 #4 的下钻形状）：这种组合原本 100% 报
    # `logstore <cte> does not exist`，带 field_config 的 SLS 数据集因此永远只能看明细、
    # 一传维度就取不到数；改为把顶层 WITH 提到语句最前（见下），而不是默默改口径。
    flat_detail = ascii_out
    # 顶层 WITH 上提：外层要投影/过滤/排序时必须包裹正文，而 SLS/Presto 拒子查询内的 WITH。
    # 能拆则把 CTE 前缀提到语句最前、外层只包裹主查询；拆不出（非顶层 WITH / 形状不认 / 非 SLS）
    # 则保持整段包裹——行为与改前完全一致，不猜不改写。
    hoisted = _split_top_level_with(rendered) if flat_detail else None
    with_head = hoisted[0] if hoisted else ""
    if hoisted:
        inner = f"(\n{hoisted[1]}\n) AS _ds_base"
    alias_of: dict[str, str] = {}
    _slot = [0]

    def _proj_alias(name: str) -> str:
        disp = _alias(name)
        if not ascii_out:
            alias_of[disp] = disp
            return disp
        alias = f"o{_slot[0]}"; _slot[0] += 1
        alias_of[disp] = alias
        out.header_map[alias] = disp
        return alias

    if not mdl.empty and (dimensions or measures):
        select_items: list[tuple[str, str]] = []
        group_by: list[str] = []
        for d in dimensions or []:
            expr, role = mdl.dimension(d, time_grain)
            if expr is None:
                out.warnings.append(
                    f"无法解析维度「{d}」, 已跳过。数据集可用字段: {mdl.labels}")
                out.unresolved.append({"term": d, "type": "dimension",
                                       "reason": "dataset_field_unresolved"})
                continue
            alias = _proj_alias(d)
            select_items.append((expr, alias))
            group_by.append(expr)
            out.resolution_sources[str(d)] = "dataset_field"
        for m in measures or []:
            expr = mdl.measure(m)
            if expr is None:
                out.warnings.append(
                    f"无法解析指标「{m}」, 已跳过。数据集可用字段: {mdl.labels}")
                out.unresolved.append({"term": m, "type": "metric",
                                       "reason": "dataset_field_unresolved"})
                continue
            alias = _proj_alias(m)
            select_items.append((expr, alias))
            out.resolution_sources[str(m)] = "dataset_field"
        if select_items:
            where = _where_from(mdl, filters, out)
            # 有分组键时，非聚合的投影列必须一起进 GROUP BY。度量的两种形态返回的是裸表达式：
            # `agg=NONE`（正文已预聚合，图表直接取列绘图）与跨列派生 `expr`。旧写法只把维度
            # 放进 group_by，于是编出 `SELECT dim, 裸列 … GROUP BY dim` —— 在 Presto/SLS 与
            # MySQL 严格模式下都是非法 SQL（2026-11-13 现网：数据集预览页默认全选维度+度量
            # 必失败，`'"checks"' must be an aggregate expression or appear in GROUP BY clause`，
            # 还被通用文案掩成“连接/凭据不可用，稍后重试”）。
            # 并入分组不造数：正文已按同一粒度聚合时行数与取值完全不变；正文粒度更细时如实
            # 出行，不静默套一层 SUM/MAX 凑个看起来对的聚合（no-silent-degradation）。
            # 无分组键（只要度量、不要维度）时不进这里 —— 裸列投影本就合法，行为零变化。
            if group_by:
                for _expr, _proj in select_items:
                    if _expr not in group_by and not _is_aggregate_expr(_expr):
                        group_by.append(_expr)
            order_by = _order_from(order, select_items, family, alias_of)
            # 别名必须始终包引号：业务名可能含 ()/% 等字符（如「层间转化率(%)」）
            parts = [f"SELECT {', '.join(f'{e} AS {sem_dialect.quote_alias(a, family)}' for e, a in select_items)}",
                     f"FROM {inner}"]
            if where:
                parts.append(f"WHERE {where}")
            if group_by:
                parts.append(f"GROUP BY {', '.join(group_by)}")
            if order_by:
                parts.append(f"ORDER BY {order_by}")
            parts.append(f"LIMIT {_clamp_limit(limit, upper)}")
            out.sql = "\n".join(([with_head] if with_head else []) + parts)
        else:
            out.warnings.append("数据集字段声明上未解析出任何维度/度量, 回落明细形状")
            out.sql = (_flat_detail_sql(rendered, limit, upper) if flat_detail
                       else f"SELECT * FROM {inner}" + f" LIMIT {_clamp_limit(limit, upper)}")
    else:
        if not mdl.empty and not (dimensions or measures):
            out.warnings.append("数据集未声明维度/度量, 返回明细行（要聚合请传 dimensions/measures）")
        elif mdl.empty and (dimensions or measures):
            out.warnings.append(
                "数据集未声明字段定义(field_config), 忽略 dimensions/measures: "
                "聚合形状由正文决定, 请在字段定义里声明维度/度量")
        where = _where_from(mdl, filters, out) if not mdl.empty else None
        # 2026-12-15 现网缺陷（数据集 #4「用户近3个月关键路径转换率」）：
        # `_where_from` 在"没有可渲染的过滤条件"时返回空串而不是 None，于是带 field_config 的
        # SLS 数据集即使本次不传任何过滤也被判成"需要外层 WHERE"→ 走包裹形态 →
        # 正文里的 WITH 被塞进子查询 → SLS/Presto 报 `logstore <cte> does not exist`，
        # 数据集明明能跑（#31 同正文形状实测 8 行）却 100% 取不到数，还被认证成了假背书。
        # 空串与 None 在这里同义（都表示"外层无 WHERE"），用真值判据统一两处口径。
        if flat_detail and not where and not order:
            out.sql = _flat_detail_sql(rendered, limit, upper)
        else:
            out.sql = f"SELECT * FROM {inner}" + (f"\nWHERE {where}" if where else "") \
                + f"\nLIMIT {_clamp_limit(limit, upper)}"
            if with_head:
                out.sql = f"{with_head}\n{out.sql}"

    out.resolved_tables = _touched(rendered, family, out)
    return out


def _where_from(mdl: _FieldMDL, filters: Optional[list], out: CompiledDataset) -> str:
    parts: list[str] = []
    for f in filters or []:
        if not isinstance(f, dict):
            continue
        cond = mdl.filter(f)
        if cond:
            parts.append(cond)
        else:
            name = str(f.get("field") or f.get("dim") or "")
            decl = mdl.lookup(name)
            # 字段能解析而条件渲染不出来时，错因是算子/取值，不是"字段未解析"——
            # 报错要说清真因（no-silent-degradation：可诊断，不误导）
            if decl and decl.get("role") != "measure":
                out.warnings.append(
                    f"过滤字段「{name}」已识别，但过滤条件无法渲染："
                    f"op={f.get('op')!r} 不受支持或取值为空/不合法")
            else:
                out.warnings.append(f"无法解析过滤字段「{name}」。数据集可用字段: {mdl.labels}")
            out.unresolved.append({"term": name, "type": "dimension",
                                   "reason": "dataset_field_unresolved"})
    return " AND ".join(parts)


def _order_from(order: Optional[list], select_items: list[tuple[str, str]], family: str,
                alias_of: Optional[dict[str, str]] = None) -> str:
    aliases = {a for _e, a in select_items}
    alias_of = alias_of or {}
    parts: list[str] = []
    for o in order or []:
        if not isinstance(o, dict):
            continue
        by = str(o.get("by") or o.get("field") or "").strip()
        # 优先用投影时记录的 业务名->别名 映射（SLS 下别名为 ASCII 槽位 o{i}）；
        # 未命中时回落旧逻辑（非 SLS 下 alias_of 为恒等映射，行为不变）。
        alias = alias_of.get(_alias(by)) or (by if by in aliases else _alias(by))
        if alias in aliases:
            parts.append(f"{sem_dialect.quote_alias(alias, family)} "
                         f"{'DESC' if o.get('desc') else 'ASC'}")
    return ", ".join(parts)


def _touched(rendered_sql: str, family: str, out: CompiledDataset) -> list[str]:
    """静态提取正文触及的物理表：供 RLS/敏感策略加载（护栏 §4/§10）。

    提不动时显式告警而不是当作"没有表"——语义层不得谎称已施加行级策略。
    """
    try:
        from backend.semantics.sql_guard import extract_tables

        return extract_tables(rendered_sql, family)
    except Exception as e:  # noqa: BLE001
        out.warnings.append(f"数据集正文表引用无法静态解析(行级策略未在语义层施加, 由 Harness 治理兜底): {e}")
        return []
