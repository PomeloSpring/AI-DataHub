"""RLS rewriter (Phase 4 · 详设 F) — 语义层内 baseSql -> securedSql 的唯一改写点。

设计:
- 行级权限(RLS)的**可见改写**只发生在这里:输入 planner 编译出的 baseSql +
  每张物理表的 row_filter 谓词, 用 sqlglot 做 AST 级"表 -> 过滤子查询"包裹,
  产出 securedSql(所见即所执行)。
- 谓词来源复用既有策略事实源(`permission_enforcer.check_access` ->
  `rls_service.get_effective_policies`), 不重造策略, 避免与执行层 DataFusion
  的 `rls_policy` 定义漂移。
- DataFusion `SecureTableProvider` 仍会在 plan 期二次并一次 rls_filter(纵深防御);
  两处共用同一策略, 若二次校验结果与 securedSql 不一致由上层告警(Phase 6 Playground)。

只处理 SELECT/WITH;解析失败时**保守返回原 SQL + 标记**, 由调用方(gates)决定拒绝。
"""

from __future__ import annotations

import logging
import re
from typing import Iterable, NamedTuple, Optional

logger = logging.getLogger(__name__)

try:  # sqlglot 是 Phase4 硬依赖; 缺失时降级为"不改写"(secured=base)并由 gate 记录
    import sqlglot
    from sqlglot import exp

    _HAS_SQLGLOT = True
except Exception:  # pragma: no cover
    _HAS_SQLGLOT = False


def _bare_table(ref: str) -> str:
    """限定表引用 -> 裸表名（策略匹配用，与 enforcer._resolve_table_ref 同口径）。

    `db.t` / `catalog.db.t` 的限定段只用于"表属于哪个源"的判定，行策略/敏感基线
    在元库里按裸表名登记；拿限定名去查策略会**静默查不到**（看起来已施加实则未过滤）。
    """
    return str(ref or "").strip().rsplit(".", 1)[-1]


def resolve_table_filters(
    user_id: int,
    workspace_id: int,
    datasource_id: int,
    tables: Iterable[str],
) -> tuple[dict[str, str], dict[str, list[str]], list[str]]:
    """用 permission_enforcer 解析每张表的 RLS 谓词与列限制。

    Returns:
        ({table: row_filter}, {table: {"hidden":[...], "masked":{...}}}, policies_applied)

    入参可以是限定名（模板正文里写 `db.t`）：先经 `enforcer._resolve_table_ref` 解析为
    (策略键 table_name, 所属源 id)——Doris 湖表/跨库保留限定策略键（如 `catalog.db.table`），
    普通跨源联邦回落裸表名；谓词映射同时以策略键和原始引用为键，使 `inject_filters` 命中。
    含 `.` 的策略键**不额外塞裸表名键**，防止跨 catalog/跨库同裸表被裸名回落误套谓词。
    """
    tables = [t for t in tables if t]
    filters: dict[str, str] = {}
    column_restriction: dict[str, dict[str, object]] = {}
    applied: list[str] = []
    if not tables:
        return filters, column_restriction, applied

    from backend.core.enforcer import permission_enforcer

    variants: dict[tuple[str, int], list[str]] = {}
    for ref in tables:
        try:
            ptable, pds = permission_enforcer._resolve_table_ref(ref, int(datasource_id or 0))
        except Exception:  # noqa: BLE001 — 限定源不可解析时回落裸表名，权限仍由 check_access 裁决
            ptable, pds = _bare_table(ref), int(datasource_id or 0)
        if not ptable:
            continue
        variants.setdefault((ptable.strip(), int(pds or datasource_id or 0)), []).append(ref)

    for (ptable, pds), refs in variants.items():
        res = permission_enforcer.check_access(
            user_id=user_id,
            workspace_id=workspace_id,
            datasource_id=pds,
            table_name=ptable,
        )
        if res.row_filter:
            keys = {ptable, *refs}
            if "." not in ptable and refs:
                keys.add(_bare_table(refs[0]))
            for key in keys:     # 策略键与原始引用映射到同一谓词
                if key:
                    filters[key] = res.row_filter
        column_restriction[ptable] = {
            "hidden": list(res.hidden_columns or []),
            "masked": dict(res.masked_columns or {}),
        }
        applied.extend(res.policies_applied or [])

    return filters, column_restriction, applied


def apply_rls(
    sql: str,
    table_filters: dict[str, str],
    dialect: str = "mysql",
    engine: str = "",
) -> tuple[str, list[str], Optional[str]]:
    """把 baseSql 按 {table: predicate} 改写为 securedSql。

    `engine` 决定注入形态：ES 不认包裹子查询（派生表）形态，必须走「AND 进顶层
    WHERE」专支（`sql_guard._inject_filters_es`）；漏传 engine 会生成派生表 -> ES 直接
    400（或更坏：包上去后 .keyword 子字段不透传）。dialect="es" 时自动补 engine，
    使唯一调用口径（方言）足以推导形态，不靠每个调用点各自记得传。

    Returns:
        (secured_sql, applied_tables, error) — error 非空表示改写失败(调用方应拒绝执行,
        不得静默回退到未过滤的 baseSql)。
    """
    if not sql:
        return sql, [], None
    table_filters = {k: v for k, v in (table_filters or {}).items() if v}
    if not table_filters:
        return sql, [], None
    if not _HAS_SQLGLOT:  # pragma: no cover
        return "", [], "sqlglot unavailable; refusing to run RLS-guarded query unfiltered"

    try:
        from backend.semantics.sql_guard import inject_filters
        secured, applied = inject_filters(sql, table_filters, dialect,
                                          engine or ("es" if dialect == "es" else ""))
        return secured, applied, None
    except Exception:
        logger.exception("[rls] 无法安全应用行策略")
        return "", [], "行级策略无法安全应用，已拒绝执行"


def masked_columns(column_restriction: dict[str, dict[str, object]]) -> list[str]:
    """汇总所有表的受掩码/隐藏列, 供 SemanticResult 展示。"""
    out: list[str] = []
    for spec in (column_restriction or {}).values():
        for col in spec.get("hidden", []) or []:
            if col not in out:
                out.append(col)
        for col in (spec.get("masked", {}) or {}).keys():
            if col not in out:
                out.append(col)
    return out


def column_policies(
    *, user_id: int, workspace_id: int, datasource_id: int, table_names: Iterable[str],
) -> dict[str, str]:
    """列级脱敏策略（敏感基线 ∪ RLS 列策略）-> {物理列名(小写): mask 类型}。

    供 planner 把策略**编译进下推 SQL**（护栏 §7：业务敏感列能否下发由数据权限裁决，
    不在出站层 hardcode 内容形态规则）。为什么必须在编译期：语义投影别名是业务名/SLS
    ASCII 槽位（`o0/o1…`），执行后按 DataFrame 列名匹配的 `apply_post_processing`
    根对不上名 → 静默不脱敏（历史缺陷）。

    多表（主对象 + 关联对象）按**列名**合并：表达式文本只能按列名匹配，同名列取
    遇到的策略 —— 宁可多脱敏不可漏脱敏。表级无权不在此报错（由执行层裁决），
    但策略加载失败（敏感基线读不到）一律上抛 PermissionError，不得当“无策略”放行。
    """
    from backend.core.enforcer import permission_enforcer

    out: dict[str, str] = {}
    for bare in {_bare_table(t) for t in (table_names or []) if t}:
        res = permission_enforcer.check_access(
            user_id=user_id or 0, workspace_id=workspace_id or 0,
            datasource_id=datasource_id or 0, table_name=bare,
        )
        for col, mask_type in (getattr(res, "masked_columns", None) or {}).items():
            key = str(col or "").strip().lower()
            if key and mask_type and key not in out:
                out[key] = str(mask_type)
    return out


# ── 列级限制的 SQL 可见改写（语义主路编译期 + Playground 展示共用）──────────────
# 语义与 permission_enforcer 结果侧处理对齐: hidden=drop 列, masked=null/hash/partial。
# 为什么不能只靠结果侧按列名脱敏：语义投影别名是业务名/SLS ASCII 槽位（`o0/o1…`），
# DataFrame 列名与物理列名对不上 → 静默不脱敏（护栏 §7）。表达式统一由
# `security/masking.mask_expr` 生成（按方言族 + 引擎分支，不在本层另写一份）。

def _mask_sql_expr(col_sql: str, mask_type: str, dialect: str = "mysql",
                   engine: str | None = None) -> str:
    """单列掩码的 SQL 表达式 —— 实现在 `security/masking.py`（唯一口径，fail-loud）。"""
    from backend.semantics.security.masking import mask_expr

    return mask_expr(col_sql, mask_type, dialect, engine)


def _as_masked(inner_sql: str, mask_type: str, out_name: str,
               dialect: str, engine: str | None):
    """脱敏表达式 + **输出列名**（带引号标识符）。

    输出名必须显式包引号：带点列（SLS 的 `net.ip`）拼成 `AS net.ip` 会直接语法错。
    """
    expr = sqlglot.parse_one(
        f"SELECT {_mask_sql_expr(inner_sql, mask_type, dialect, engine)}", dialect=dialect,
    ).expressions[0]
    return exp.Alias(this=expr, alias=exp.to_identifier(str(out_name), quoted=True))


# 装饰性空白：括号/逗号/分号是定界符，两侧空白不携带语义。归一后
# `FROM (\n正文\n)` ≡ `FROM (正文)`、`a , b` ≡ `a,b`。
_DECORATION_WS_RE = re.compile(r"\s*([(),;])\s*")


def _canonical_sql(sql: str) -> str:
    """归一化口径：折叠空白 + 小写 + 去掉定界符两侧空白。"""
    s = re.sub(r"\s+", " ", str(sql or "")).strip().lower()
    return _DECORATION_WS_RE.sub(r"\1", s)


def renderer_faithful(sql: str, dialect: str = "mysql") -> bool:
    """sqlglot 将 SQL 原样重渲染后是否仍等价（只容忍装饰差异）。

    AST 改写必然整句重渲染，而渲染器会把同义写法改成目标引擎不认的形式
    （实测 SLS：`to_unixtime(now() - INTERVAL '7 days')` 被渲染成
    `TO_UNIXTIME(CURRENT_TIMESTAMP - INTERVAL '7 DAYS')` 后报 UndefinedFunction）。
    不保真就不能进 AST 改写（执行口与 Playground 展示同一口径），而不是赌解析器。

    “装饰差异”的边界（`_canonical_sql`）：大小写、连续空白、以及定界符 `(` `)` `,` `;`
    两侧的空白。**必须容忍这一档**：数据集编译器自身的包裹形状就是
    `SELECT * FROM (\n正文\n) AS _ds_base`，渲染回来是 `FROM (正文)`，只差括号后那个换行；
    把它当“不保真”会让**每一条**包装型数据集的列级 mask 都退化到结果侧兜底（弱化，
    护栏 §7 要的是源头脱敏）。真正的语义改写是标识符/结构变化（函数名替换、限定条件
    重排），归一化后依旧不等，仍被拦在 AST 改写之外。
    """
    if not sql or not _HAS_SQLGLOT:
        return False
    try:
        return _canonical_sql(sqlglot.parse_one(sql, dialect=dialect).sql(dialect=dialect)) == _canonical_sql(sql)
    except Exception:  # noqa: BLE001 — 解不动即不保真
        return False


class _ScopeTable(NamedTuple):
    """单个 SELECT 作用域内的一张物理来源表。"""

    pkey: Optional[str]          # restr 中命中的策略键（小写），无列策略为 None
    ref_sql: str                 # 物理表完整点分引用（如 catalog.db.t），供 get_columns 取列
    disp: str                    # 当前 SELECT 内引用名（别名或外层子查询别名，小写）
    bare: str                    # 物理裸表名（小写）
    inner_select: object = None  # RLS 包裹等简单单表子查询的内层 Select（用于防二次脱敏）


def _table_ref_sql(tb) -> str:
    return ".".join(p.name for p in tb.parts if p.name)


def _simple_subquery_source(subq):
    """RLS 包裹形态 `(SELECT ... FROM t) AS alias` -> (内层 Select, 内层 Table)。

    只认单表无 JOIN 的简单子查询；复杂派生表的外层列是内层投影别名，不能硬映射回物理表。
    """
    inner = getattr(subq, "this", None)
    if not isinstance(subq, exp.Subquery) or not isinstance(inner, exp.Select):
        return None
    if inner.args.get("joins"):
        return None
    frm = inner.args.get("from_") or inner.args.get("from")
    src = frm.this if frm is not None else None
    if isinstance(src, exp.Table) and src.name:
        return inner, src
    return None


def _already_masked_in(inner_select, col_l: str) -> bool:
    """内层 Select 是否已把该列投影为非纯列引用的脱敏表达式（避免外层再包一层 mask）。"""
    if inner_select is None:
        return False
    for proj in inner_select.expressions or []:
        if isinstance(proj, exp.Alias) and str(proj.alias_or_name or "").lower() == col_l:
            return not isinstance(proj.this, exp.Column)
    return False


def apply_column_restriction(
    sql: str,
    column_restriction: dict[str, dict[str, object]],
    get_columns,
    dialect: str = "mysql",
    engine: str | None = None,
) -> tuple[str, list[str], Optional[str], set[str]]:
    """把列级权限(hidden/masked)改写进 SQL: 展开 * / 剔除隐藏列 / 掩码列换表达式。

    Args:
        column_restriction: resolve_table_filters 的 {table: {"hidden":[], "masked":{col:type}}}
            键可为裸表名或限定表名（Doris 湖表 `catalog.db.table` / `db.table`）。
        get_columns: table -> 有序列名列表 | None(拿不到列清单时 * 无法展开 -> error)
        dialect/engine: 目方言族与引擎（sls 的函数系与 mysql/pg 不同，mask 表达式据此生成）
    Returns:
        (secured_sql, restricted_tables, error, handled_output_columns) —
        error 非空时调用方必须拒绝执行或回退结果侧脱敏，不得静默放行未屏蔽 SQL；
        `handled_output_columns` = 已在 SQL 层处理完的**输出列名**（小写），调用方据此跳过
        结果侧同列处理（否则已脱敏值会被再脱敏一次，静默改数）。
    """
    if not sql or not column_restriction:
        return sql, [], None, set()
    if not _HAS_SQLGLOT:  # pragma: no cover
        return "", [], "sqlglot unavailable; refusing to run column-restricted query unfiltered", set()
    restr: dict[str, dict[str, object]] = {}
    for t, spec in column_restriction.items():
        hidden = {str(c).lower() for c in (spec or {}).get("hidden") or []}
        masked = {str(k).lower(): str(v) for k, v in ((spec or {}).get("masked") or {}).items()}
        if hidden or masked:
            restr[t.lower()] = {"hidden": hidden, "masked": masked}
    if not restr:
        return sql, [], None, set()

    try:
        tree = sqlglot.parse_one(sql, dialect=dialect)
    except Exception as e:  # noqa: BLE001
        return "", [], f"column restriction parse error: {e}", set()

    applied: list[str] = []
    marked: set[str] = set()
    handled: set[str] = set()      # 已在 SQL 层处理完的输出列名（结果侧据此跳过，免二次脱敏）

    def _mark(tl: str):
        if tl and tl not in marked:
            marked.add(tl)
            applied.append(tl)

    def _scope(select) -> list[_ScopeTable]:
        """作用域表：物理表用 (ref_sql, 别名, 裸名)；RLS 简单子查询保留外层别名与内层 Select。"""
        out: list[_ScopeTable] = []
        seen: set[tuple[str, str]] = set()

        def _push(ref_sql: str, disp: str, bare: str, inner_select=None):
            key = (ref_sql.lower(), disp)
            if key in seen or not bare:
                return
            seen.add(key)
            ref_l = ref_sql.lower()
            pkey = ref_l if ref_l in restr else (bare if bare in restr else None)
            out.append(_ScopeTable(pkey, ref_sql, disp, bare, inner_select))

        frm = select.args.get("from_") or select.args.get("from")
        joins = select.args.get("joins") or []
        nodes = ([frm] if frm else []) + list(joins)
        for node in nodes:
            src = node.this if isinstance(node, (exp.From, exp.Join)) else node
            if isinstance(src, exp.Table) and src.name:
                _push(_table_ref_sql(src), (src.alias or src.name).lower(), src.name.lower())
                continue
            if isinstance(src, exp.Subquery):
                simple = _simple_subquery_source(src)
                if simple is not None:
                    inner_sel, inner_tb = simple
                    _push(_table_ref_sql(inner_tb), (src.alias or inner_tb.name).lower(),
                          inner_tb.name.lower(), inner_sel)
                    continue
            # 复杂子查询/其他形态回落旧口径：收集其中的物理表引用
            for tb in node.find_all(exp.Table):
                if tb.name:
                    _push(_table_ref_sql(tb), (tb.alias or tb.name).lower(), tb.name.lower())
        return out

    def _match_tables(col, scope: list[_ScopeTable]) -> Optional[list[_ScopeTable]]:
        """按限定级别精确匹配作用域表；裸列返回 None，未命中返回 []。"""
        tbl = (col.table or "").strip().lower()
        if not tbl:
            return None
        db = (col.db or "").strip().lower()
        cat = (col.catalog or "").strip().lower()
        matched: list[_ScopeTable] = []
        if cat and db:
            full = f"{cat}.{db}.{tbl}"
            matched = [s for s in scope if s.ref_sql.lower() == full]
        if not matched and db:
            matched = [s for s in scope
                       if s.ref_sql.lower() == f"{db}.{tbl}" or s.ref_sql.lower().endswith(f".{db}.{tbl}")]
        if not matched:
            matched = [s for s in scope if s.disp == tbl]
        if not matched:
            matched = [s for s in scope if s.bare == tbl]
        return matched

    def _col_cand(col, scope: list[_ScopeTable]) -> list[str]:
        matched = _match_tables(col, scope)
        if matched is None:   # 裸列名：按作用域内各表策略检查（同名列宁可多脱敏）
            cands = [s.pkey for s in scope if s.pkey]
        elif matched:         # 明确匹配到表：只取这些表的策略（未配策略表不串别的表规则）
            cands = [s.pkey for s in matched if s.pkey]
        else:                 # 相关子查询外层引用等未在本层作用域出现的限定名
            cands = [(col.table or "").strip().lower()]
        out: list[str] = []
        for c in cands:
            if c and c not in out:
                out.append(c)
        return out

    def _star_targets(item, scope: list[_ScopeTable]) -> list[_ScopeTable]:
        cat = (item.catalog or "").strip().lower()
        db = (item.db or "").strip().lower()
        tbl = (item.table or "").strip().lower()
        if not tbl:
            return list(scope)
        matched: list[_ScopeTable] = []
        if cat and db:
            full = f"{cat}.{db}.{tbl}"
            matched = [s for s in scope if s.ref_sql.lower() == full]
        if not matched and db:
            matched = [s for s in scope
                       if s.ref_sql.lower() == f"{db}.{tbl}" or s.ref_sql.lower().endswith(f".{db}.{tbl}")]
        if not matched:
            matched = [s for s in scope if s.disp == tbl]
        if not matched:
            matched = [s for s in scope if s.bare == tbl]
        return matched

    def _expand_star(targets: list[_ScopeTable]) -> Optional[list]:
        """把目标表的 * 展开为显式列（剔除 hidden、替换 masked）；列清单缺失返回 None。"""
        items: list = []
        for s in targets:
            spec = restr.get(s.pkey) if s.pkey else None
            hidden = spec.get("hidden", set()) if spec else set()
            masked = spec.get("masked", {}) if spec else {}
            cols = get_columns(s.ref_sql)
            # 仅裸表策略键才允许回落裸名取列；限定湖表/跨库表绝不拿默认库同裸表列清单顶替
            if cols is None and s.pkey and "." not in s.pkey and s.ref_sql.lower() != s.bare:
                cols = get_columns(s.bare)
            if cols is None:
                return None
            for c in cols:
                c_l = str(c).lower()
                ref = exp.column(str(c), table=s.disp)
                if c_l in hidden:
                    if s.pkey:
                        _mark(s.pkey)
                    handled.add(c_l)
                    continue
                if _already_masked_in(s.inner_select, c_l):
                    items.append(ref)
                    handled.add(c_l)
                    continue
                if c_l in masked:
                    if s.pkey:
                        _mark(s.pkey)
                    handled.add(c_l)
                    items.append(_as_masked(ref.sql(dialect=dialect), masked[c_l], str(c), dialect, engine))
                else:
                    items.append(ref)
        return items

    # 自底向上处理：find_all 先序（外层在前）反转后内层先改，外层才能识别内层已脱敏列
    raw_selects = list(tree.find_all(exp.Select))
    selects: list = []
    for s in reversed(raw_selects):
        if not any(x is s for x in selects):
            selects.append(s)

    for select in selects:
        scope = _scope(select)
        if not scope:
            continue
        new_items: list = []
        changed = False
        for item in select.expressions:
            # 裸 * 或 t.*/u.*: 仅当作用域内有受限制表才展开(其余保持原样)
            is_bare_star = isinstance(item, exp.Star)
            is_tbl_star = isinstance(item, exp.Column) and item.is_star
            if (is_bare_star or is_tbl_star) and any(s.pkey for s in scope):
                targets = list(scope) if is_bare_star else _star_targets(item, scope)
                if not targets:
                    # 找不到限定目标表时不静默丢列，原样保留
                    new_items.append(item)
                    continue
                expanded = _expand_star(targets)
                if expanded is None:
                    need = ",".join(dict.fromkeys(
                        (s.pkey or s.ref_sql or s.bare) for s in targets)) or ",".join(s.bare for s in scope)
                    return "", [], f"无法展开 *(表 {need} 列清单不可用: 请选择可连的数据源或先做元数据同步)", set()
                new_items.extend(expanded)
                changed = True
                continue
            # 显式列引用（含 `col AS alias` 形式）: hidden 剔除 / masked 替换
            # 别名必须原样保留：结果集列名不变，只是值从源头就是脱敏的
            carrier = item.this if isinstance(item, exp.Alias) else item
            if isinstance(carrier, exp.Column) and carrier.name:
                col_l = carrier.name.lower()
                cand = _col_cand(carrier, scope)
                hit_hidden = any(t in restr and col_l in restr[t]["hidden"] for t in cand if t)
                hit_mask = next(((t, restr[t]["masked"][col_l]) for t in cand
                                 if t in restr and col_l in restr[t]["masked"]), None)
                out_name = item.alias_or_name or carrier.name
                if hit_hidden:
                    for t in cand:
                        if t in restr and col_l in restr[t]["hidden"]:
                            _mark(t)
                    handled.add(str(out_name).lower())
                    changed = True
                    continue
                if hit_mask:
                    t_src, m_type = hit_mask
                    _mark(t_src)
                    handled.add(str(out_name).lower())
                    matched_tables = _match_tables(carrier, scope) or []
                    if matched_tables and all(_already_masked_in(s.inner_select, col_l) for s in matched_tables):
                        new_items.append(item)   # 内层已脱敏，直接透传不重复包 mask
                    else:
                        new_items.append(_as_masked(carrier.sql(dialect=dialect), m_type,
                                                    out_name, dialect, engine))
                    changed = True
                    continue
            new_items.append(item)
        if changed:
            if not new_items:
                return "", [], "所有选择列均被权限屏蔽, 查询无可用列", set()
            select.set("expressions", new_items)
        _restrict_group_by(select, restr, scope, _col_cand, _match_tables, dialect, engine, _mark)

    if not marked:
        return sql, [], None, set()
    return tree.sql(dialect=dialect), applied, None, handled


def _restrict_group_by(select, restr, scope, col_cand, match_tables, dialect, engine, mark) -> None:
    """GROUP BY 里被脱敏的列同步换成脱敏表达式（与语义主路 planner 同口径）。

    只把展示值打星、仍按原值分组，会把 distinct 个数泄露出去（行数与原值一一对应）；
    换成同一份脱敏表达式才是“按脱敏值分组”。
    """
    group = select.args.get("group")
    if group is None:
        return
    new_keys: list = []
    changed = False
    for key in group.expressions:
        col = key if isinstance(key, exp.Column) else (
            key.this if isinstance(key, exp.Alias) and isinstance(key.this, exp.Column) else None)
        hit = None
        if col is not None and col.name:
            col_l = col.name.lower()
            cand = col_cand(col, scope)
            hit = next(((t, restr[t]["masked"][col_l]) for t in cand
                        if t in restr and col_l in restr[t]["masked"]), None)
        if hit is None:
            new_keys.append(key)
            continue
        mark(hit[0])
        matched_tables = match_tables(col, scope) or []
        if matched_tables and all(_already_masked_in(s.inner_select, col_l) for s in matched_tables):
            new_keys.append(key)   # 内层已按脱敏表达式分组，外层 GROUP BY 引用输出列即可
            continue
        new_keys.append(sqlglot.parse_one(
            f"SELECT {_mask_sql_expr(col.sql(dialect=dialect), hit[1], dialect, engine)}",
            dialect=dialect,
        ).expressions[0])
        changed = True
    if changed:
        group.set("expressions", new_keys)
