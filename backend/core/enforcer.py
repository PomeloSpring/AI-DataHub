"""Permission Enforcement Layer — unified data access control.

Integrates role_service (RBAC) and rls_service (row/column security)
into the query execution pipeline WITHOUT external dependencies (no Ranger/LDAP/Kerberos).

Permission model:
  1. Datasource access — role_service.get_user_allowed_datasources()
  2. Table visibility — rls_service.get_role_table_whitelist()（policy_type='table' 白名单）
  3. Row-level security — rls_service.get_effective_policies()（policy_type='row'|'both'）
  4. Column restrictions — rls_service.get_effective_policies()（policy_type='column'|'both'）
  5. Sensitive field marks — datagov adh_sensitive_fields（对所有用户生效，含管理员）
"""

import re
import hashlib
import logging
import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Optional, Callable

import pandas as pd

logger = logging.getLogger(__name__)

# ── check_access TTL 缓存 (30s) ─────────────────────────────────────
# 同一用户/数据源/表的权限在短时间内不会变化，缓存避免重复 DB 查询。
# 主要受益方: check_sql 预检、多表 SQL 的逐表 check_access 调用。
_ACCESS_CACHE_TTL = 30  # seconds
_access_cache: dict[str, tuple[float, "PermissionResult"]] = {}


def invalidate_access_cache():
    """清空权限缓存（权限策略变更后调用）。"""
    _access_cache.clear()

# datagov adh_sensitive_fields.mask_type → enforcer 脱敏方式
_SENSITIVE_MASK_MAP = {
    "full": "null",      # 完全遮蔽 → 置空
    "partial": "partial",
    "hash": "hash",
    # "none" → 不脱敏
}


@dataclass
class PermissionResult:
    """Result of permission check."""
    allowed: bool = True
    reason: str = ""
    row_filter: str = ""
    hidden_columns: list = field(default_factory=list)
    masked_columns: dict = field(default_factory=dict)  # {col: mask_type}
    policies_applied: list = field(default_factory=list)


def _table_columns_snapshot(datasource_id: int, table: str) -> Optional[list]:
    """列清单（元数据库同步快照）—— 只用于 `SELECT *` 的列级策略展开。

    拿不到（源未同步元数据/表不存在/跨源表不属主源）返回 None，由调用方回退结果侧脱敏；
    不猜列、也不把未展开的 `*` 当“已屏蔽”放行。
    """
    if not datasource_id or not table:
        return None
    from backend.common.db.metadata_db import get_metadata_conn
    try:
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT column_name FROM adh_column_metadata "
                    "WHERE datasource_id=%s AND table_name=%s AND is_active=1 ORDER BY id",
                    (int(datasource_id), str(table)),
                )
                cols = [list(r.values())[0] for r in (cur.fetchall() or [])]
        finally:
            conn.close()
        return cols or None
    except Exception as e:  # noqa: BLE001
        logger.warning("[enforcer] 列清单读取失败(%s/%s): %s", datasource_id, table, e)
        return None


def _es_table_columns(datasource_id: int, table: str) -> Optional[list]:
    """ES 型数据源的**根字段**清单：先按正文里的实际引用取，再按归一别名取。

    同一个索引目标有两种等价写法（`t-别名*` 模式与裸别名），而元数据快照按**别名**登记
    （`datasource_service.es_table_list` 的表清单就是去重后的别名）。只查一种写法会
    拿不到列清单 → `*` 展不开 → 本函数调用方必须拒执行，故两种写法都试一次。

    列清单里要剔掉 `.keyword` 子字段：ES 的 `SELECT *` 只返回根字段（实机比对过列名），
    把它们当普通列展开会凭空多出一批输出列（改写前后结果形状不同）；子字段写法的策略
    命中靠 `_restrict_columns_in_es_sql` 里的键展开，不依赖列清单。
    两者都拿不到时返回 None，由调用方显式拒绝（不猜列）。
    """
    from backend.core.es_client import es_alias_of, es_field_of

    def _roots(cols):
        out, seen = [], set()
        for c in cols or []:
            name = str(c or "")
            if es_field_of(name) != name.lower() or name.lower() in seen:
                continue      # 子字段（尾部 .keyword）/ 重复项：不进 `*` 展开清单
            seen.add(name.lower())
            out.append(name)
        return out or None

    cols = _roots(_table_columns_snapshot(datasource_id, table))
    if cols:
        return cols
    alias = es_alias_of(table)
    return _roots(_table_columns_snapshot(datasource_id, alias)) if alias != table else None


def _ds_deny_reason(datasource_id) -> str:
    """数据源拒绝文案：显示 name 不裸显 id（ui-resource-display）。

    datasource_id 缺省/0 的真实原因是“未选择目标数据源”（而非无权），
    给可操作提示；查不到 name 时给可读标注 + 原 id 供排查。
    """
    if not datasource_id:
        return "未选择目标数据源，已拒绝执行（请指定查询数据源后重试）"
    name = ""
    try:
        from backend.common.db.datasource_db import get_datasource_by_id
        name = (get_datasource_by_id(datasource_id) or {}).get("name") or ""
    except Exception:
        pass  # 名称解析失败不影响拒绝决定本身，仅影响文案丰富度
    if name:
        return f"无权访问数据源「{name}」"
    return f"无权访问数据源（已删除或不可见，原 ID: {datasource_id}）"


class PermissionEnforcer:
    """Unified permission enforcement for query execution.

    Uses role_service and rls_service for policy evaluation.
    No external dependencies — all policies stored in MySQL.
    """

    def check_access(
        self,
        user_id: int,
        workspace_id: int,
        datasource_id: int,
        table_name: str = "",
        columns: list = None,
        sensitive_only: bool = False,
    ) -> PermissionResult:
        """Check user access to a datasource/table/columns.

        Args:
            user_id: User ID from JWT token.
            workspace_id: Workspace context.
            datasource_id: Target datasource.
            table_name: Target table (empty = datasource-level check only).
            columns: Columns being accessed (empty = all).
            sensitive_only: 仅应用治理敏感基线(block/mask), 跳过 RBAC/RLS。
                用于无身份(user_id=0)的系统/内部调用: 行级/越权控制不适用,
                但敏感列屏蔽基线必须生效(护城河不可绕过)。

        Returns:
            PermissionResult with allowed, row_filter, hidden/masked columns.
        """
        # TTL 缓存: 同一 (绑定角色, user, ws, ds, table, sensitive_only) 30s 内不重复查 DB
        # 必须带绑定角色维度：嵌入按角色绑定时 user_id 可能是 0（planner 列策略）或合成负数，
        # 不带角色维度会让不同角色在 30s 窗口内串权限。
        from backend.core.role_service import current_bound_role_id
        cache_key = f"{current_bound_role_id() or 0}:{user_id}:{workspace_id}:{datasource_id}:{table_name}:{sensitive_only}"
        now = time.time()
        if cache_key in _access_cache:
            cached_at, cached_result = _access_cache[cache_key]
            if now - cached_at < _ACCESS_CACHE_TTL:
                return deepcopy(cached_result)

        result = self._check_access_impl(
            user_id, workspace_id, datasource_id, table_name, columns, sensitive_only
        )
        _access_cache[cache_key] = (now, result)
        return deepcopy(result)

    def _check_access_impl(
        self,
        user_id: int,
        workspace_id: int,
        datasource_id: int,
        table_name: str = "",
        columns: list = None,
        sensitive_only: bool = False,
    ) -> PermissionResult:
        """check_access 实际实现（不含缓存逻辑）。"""
        from backend.core.role_service import role_service
        from backend.core.rls_service import rls_service

        result = PermissionResult()

        # 敏感字段标记（datagov）— 治理基线，对所有用户生效（含管理员）
        #   mask(full/partial/hash) -> 脱敏返回; block -> 不能查询出来(并入 hidden_columns)
        sensitive_masked = {}
        sensitive_blocked: list = []
        if table_name:
            sensitive_masked, sensitive_blocked = self._get_sensitive_policies(
                workspace_id, datasource_id, table_name
            )
            if sensitive_masked:
                result.masked_columns.update(sensitive_masked)
                result.policies_applied.append(
                    f"sensitive_fields:{','.join(sorted(sensitive_masked))}"
                )
            for col in sensitive_blocked:
                if col not in result.hidden_columns:
                    result.hidden_columns.append(col)
            if sensitive_blocked:
                result.policies_applied.append(
                    f"sensitive_block:{','.join(sorted(sensitive_blocked))}"
                )

        # 无身份调用: 只套治理敏感基线(已并入), 不做 RBAC/RLS 行级过滤
        if sensitive_only:
            return result

        # RLS/RBAC 完全按用户角色权限配置生效，不做 admin 旁路
        # 敏感字段脱敏已在上方并入，对所有角色（含 admin）强制生效

        # Step 1: Check datasource access（fail-closed：空授权=无权，不得解释为全量）
        # waker-datasource-domain §1：admin 同样纯角色裁决不 bypass；与 resource_guard 同口径。
        # 历史缺陷：曾写 `if allowed_ds and datasource_id not in allowed_ds`——空授权时
        # 跳过检查（fail-open），无任何角色授权的用户数据源步直接放行。
        allowed_ds = role_service.get_user_allowed_datasources(user_id, workspace_id)
        if datasource_id and datasource_id not in allowed_ds:
            result.allowed = False
            result.reason = _ds_deny_reason(datasource_id)
            return result

        # Step 2: 表级可见性 (if table specified)
        if table_name:
            # 表策略白名单 (policy_type='table', 角色绑定任一即启用)。
            # None = 未绑定表策略不限制; 集合 = 仅清单内表可访问。
            table_wl = rls_service.get_role_table_whitelist(user_id, workspace_id, datasource_id)
            if table_wl is not None and str(table_name).strip().lower() not in {
                    str(t).strip().lower() for t in table_wl}:
                result.allowed = False
                result.reason = f"表 {table_name} 不在角色绑定的表级白名单内"
                return result
            if table_wl is not None:
                result.policies_applied.append("table_whitelist")

            # Step 3: Get RLS row filter
            rls_policies = rls_service.get_effective_policies(
                user_id, workspace_id, datasource_id, table_name
            )
            result.row_filter = rls_policies.get("row_filter", "")
            for pid in rls_policies.get("policies_applied", []):
                if pid not in result.policies_applied:
                    result.policies_applied.append(pid)

            # Merge RLS column policies (RLS overrides role-level, but never weakens sensitive baseline)
            rls_hidden = rls_policies.get("hidden_columns", [])
            rls_masked = rls_policies.get("masked_columns", {})
            for col in rls_hidden:
                if col not in result.hidden_columns:
                    result.hidden_columns.append(col)
            for col, mask in rls_masked.items():
                if col not in sensitive_masked:
                    result.masked_columns[col] = mask

        return result

    def enforce_sql(
        self,
        sql: str,
        user_id: int,
        workspace_id: int,
        datasource_id: int,
        tables: list = None,
    ) -> tuple[str, PermissionResult]:
        """Enforce permissions on a SQL query.

        Modifies SQL to inject row-level filters and returns post-execution
        column restrictions.

        Args:
            sql: Original SQL query.
            user_id: User ID.
            workspace_id: Workspace context.
            datasource_id: Target datasource.
            tables: Table names extracted from SQL (auto-detected if None).

        Returns:
            (modified_sql, PermissionResult)
        """
        from backend.semantics.sql_guard import extract_tables, inject_filters, dialect_of_db_type
        # 目标源方言（一次解析，供表提取/投影保护/RLS 注入统一使用）：sls→postgres 等，未知回 mysql。
        # engine 另记一份：同族不同实现的函数系不同（SLS 走 PG 协议但函数是 Presto 子集），
        # 列级 mask 表达式必须按引擎生成（取证见 ops/probe_sls_mask_functions.py）。
        ds_dialect, ds_engine = "mysql", ""
        if datasource_id:
            from backend.common.db import get_datasource_by_id
            _src = get_datasource_by_id(int(datasource_id)) or {}
            ds_dialect = dialect_of_db_type(_src.get("db_type") or "mysql")
            from backend.semantics.dialect import engine_of
            ds_engine = engine_of(_src.get("db_type") or "")
        # ES 目标的“策略键”与“注入键”不是同一个名字（详见下面循环里的注释），先标出来。
        is_es_source = (ds_engine or "").strip().lower() == "es"
        # 列名归一：ES 正文里 text 字段一律写成子字段 `"appCode.keyword"`，策略却按物理列名
        # `appCode` 登记（敏感数据页/RLS 列策略都是按字段配的），不归一到同一逻辑字段就会
        # 两条护栏同时miss；非 ES 保持原有“仅小写”口径不变。
        if is_es_source:
            from backend.core.es_client import es_field_of, normalize_es_sql

            # 归一（幂等）：剥注释、反引号→双引号、`LIMIT 0, n`→`LIMIT n`（仅 offset=0），
            # 让 `es` 方言解析/RLS 注入/列级改写拿到一致的标识符形态，不把模型按 MySQL
            # 习惯写的反引号炸成带 SQL 片段的 ParseError。
            sql = normalize_es_sql(sql)
            col_norm = es_field_of
        else:
            col_norm = None
        # 总是解析真实查询，调用方传入的表清单不能省略 JOIN 或 CTE 内的表。
        tables = extract_tables(sql, ds_dialect)

        # 无身份(user_id 缺省/0): 仅套治理敏感基线, 不做 RBAC/RLS
        only_sensitive = not user_id

        if not tables:
            # No tables found, check datasource-level only
            result = self.check_access(
                user_id, workspace_id, datasource_id, sensitive_only=only_sensitive)
            if not result.allowed:
                raise PermissionError(result.reason)
            return sql, result

        # 批量校验: #2(datasource access) 和 #3(table access) 提到循环外只查一次
        # 避免 N 张表重复查 2 次 DB（原来 3 表 = 15~21 次查询 → 现在 8~11 次）
        combined_result = PermissionResult()
        modified_sql = sql
        table_filters = {}
        col_restr_by_table: dict = {}   # 裸表名 -> {"hidden":[], "masked":{col:type}}

        if not only_sensitive:
            from backend.core.role_service import role_service
            from backend.core.rls_service import rls_service
            # 数据源级访问 — 只查一次（fail-closed：空授权=无权，与 check_access 同口径）
            allowed_ds = role_service.get_user_allowed_datasources(user_id, workspace_id)
            if datasource_id and datasource_id not in allowed_ds:
                raise PermissionError(_ds_deny_reason(datasource_id))
            # 表策略白名单按源缓存（None=未启用, set=仅清单内表可访问）
            table_whitelist_cache: dict = {}

        for table in tables:
            policy_table, table_ds_id = self._resolve_table_ref(table, datasource_id)
            if is_es_source:
                # ES 的 FROM 目标是**索引别名**或其 `t-别名*` 模式写法（同一份数据的两种写法，
                # 实机验证覆盖集合与计数完全相等），而行级策略/敏感字段在元库按裸表名登记。
                # 所以查策略用归一后的别名，注入键仍用正文里的实际引用（`table_filters[table]`）：
                # 两者混用会命不中，而命不中在通用路径是“原句不动”，在 ES 专支是显式拒。
                from backend.core.es_client import es_alias_of

                policy_table = es_alias_of(policy_table)

            if not only_sensitive:
                # 跨源表所属源同样必须逐个在授权集内（限定名不得绕过数据源授权）。
                # fail-closed 同口径：空授权=无权；历史缺陷 `if allowed_ds and` 会在
                # 空授权时跳过本步（跨源 SQL 的旁路）。无源可解析的裸表跟随主源（已校验）。
                if table_ds_id and table_ds_id not in allowed_ds:
                    raise PermissionError(_ds_deny_reason(table_ds_id))
                # 表策略白名单: 角色绑定任一表策略即启用, 仅清单内表可访问
                if table_ds_id not in table_whitelist_cache:
                    table_whitelist_cache[table_ds_id] = rls_service.get_role_table_whitelist(
                        user_id, workspace_id, table_ds_id)
                table_wl = table_whitelist_cache[table_ds_id]
                if table_wl is not None and policy_table.strip().lower() not in {
                        str(t).strip().lower() for t in table_wl}:
                    raise PermissionError(f"表 {table} 不在角色绑定的表级白名单内")

            # 仅做表级专属查询: #1 敏感字段 + #4 列限制 + #5 RLS
            # 按表所属源加载策略（跨源不串味）
            result = self._check_table_permissions(
                user_id, workspace_id, table_ds_id, policy_table,
                sensitive_only=only_sensitive,
            )

            # Inject row filter
            if result.row_filter:
                table_filters[table] = result.row_filter

            # Merge column restrictions
            for col in result.hidden_columns:
                if col not in combined_result.hidden_columns:
                    combined_result.hidden_columns.append(col)
            for col, mask in result.masked_columns.items():
                previous = combined_result.masked_columns.get(col)
                combined_result.masked_columns[col] = mask if previous in (None, mask) else "null"
            if result.hidden_columns or result.masked_columns:
                # 列级限制的作用域键 = 正文里的完整表引用（如 `catalog.db.table` / `t`）：
                # `apply_column_restriction` 先按完整 `table_key` 命中、再按裸表名兼容回落，
                # 用完整引用做键可避免同 SQL 里两个 catalog/库下的同名表互相覆盖策略；
                # ES 同样必须用实际引用而不是归一别名（否则策略加载到但改写零命中）。
                spec = {
                    "hidden": list(result.hidden_columns or []),
                    "masked": dict(result.masked_columns or {}),
                }
                prev = col_restr_by_table.get(table)
                if prev is None:
                    col_restr_by_table[table] = spec
                else:
                    for col in spec["hidden"]:
                        if col not in prev["hidden"]:
                            prev["hidden"].append(col)
                    for col, mask in spec["masked"].items():
                        old = prev["masked"].get(col)
                        prev["masked"][col] = mask if old in (None, mask) else "null"
            combined_result.policies_applied.extend(result.policies_applied)

        self._protect_projection(sql, combined_result, ds_dialect, normalize=col_norm)
        # RLS 注入会整条重写 SQL，必须用目标源方言（已在上方按 db_type 解析，sls 属 postgres 族）；
        # 硬编码 mysql 会把 `"quoted_id"` 变字符串字面量、ARRAY[] 变 ARRAY() → 目标源报语法错。
        modified_sql, applied = inject_filters(sql, table_filters, dialect=ds_dialect, engine=ds_engine)
        # fail-loud: 行策略必须全部落到表引用上。键与引用不匹配时宁拒绝勿旁路，
        # 杜绝未来重构（如提取键与注入键口径不一致）导致 RLS 静默失效。
        missing = set(table_filters) - set(applied)
        if missing:
            raise PermissionError("行级策略未能应用到查询，已拒绝执行")
        combined_result.row_filter = modified_sql != sql
        # 列级安全策略同样改写进 SQL（护栏 §7：源头脱敏，明文不出数据源）；
        # 结果侧 apply_post_processing 退为纵深兜底（如 `SELECT *` 拿不到列清单时）。
        modified_sql = self._restrict_columns_in_sql(
            modified_sql, col_restr_by_table, datasource_id, ds_dialect, ds_engine,
            combined_result)
        return modified_sql, combined_result

    def _restrict_columns_in_sql(
        self, sql: str, col_restr: dict, datasource_id: int,
        dialect: str, engine: str, result: "PermissionResult",
    ) -> str:
        """把 hidden/masked 列级策略改写进待执行 SQL（无策略时零开销直接返回）。

        改写不成（解析不了 / `*` 拿不到列清单 / sqlglot 缺失）或**渲染不保真**时
        **不拒绝也不静默**：保留结果侧 `apply_post_processing` 兜底（它对 `*` 和别名同样能
        按名命中，因为 `_protect_projection` 已把策略传播到输出列名并拒了派生/位置重命名），
        并把事实写进 `policies_applied` 供审计区分两条路径。
        改写成功时把已落 SQL 的输出列从 `masked_columns` 里拿掉，避免二次脱敏改数。

        渲染保真门（必留）：AST 改写会整句重渲染，sqlglot 会把同义写法改成目标引擎
        不认的形式（实测 SLS 上 `now()` → `CURRENT_TIMESTAMP` 后
        `to_unixtime(...)` 报 UndefinedFunction）。故先比对“原样重渲染 ≡ 原 SQL”
       （归一化空白与大小写），不等价则不进 AST 改写，而不是赌解析器。
        """
        if not col_restr:
            return sql
        from backend.semantics.rls import apply_column_restriction, renderer_faithful

        if (engine or "").strip().lower() == "es":
            # ES 有两个与其他源不同的口径（都是实机取证定的，不是保守）：
            # 1) 不用“渲染保真门”判：严格字符串往返对 ES 太脆（存量 24 条正文只 3 条能过，
            #    差异全是 `<>`→`!=`、逗号补空格这类装饰性改写），拿它当门会把合法查询误拒；
            #    改判“产物里有没有 ES 不认的函数/语法形态”（`es_dialect.es_rejection`）。
            # 2) 改写不成时**直接拒绝执行**，不能像其他源那样回退结果侧脱敏：ES 正文的输出列
            #    是业务别名（`AS app`）或带 `.keyword` 的字段路径，结果侧按物理列名匹配根本
            #    对不上 → 兜底等于静默不脱敏（护栏 §7 明确禁止的失效模式）。
            return self._restrict_columns_in_es_sql(
                sql, col_restr, datasource_id, dialect, engine, result)

        if not renderer_faithful(sql, dialect):
            result.policies_applied.append("column_restriction:result_side_fallback(renderer_unfaithful)")
            logger.info(
                "[enforcer] AST 重渲染不保真（整句文本往返有差异，非引擎拒绝），列级策略改走结果侧脱敏: dialect=%s engine=%s",
                dialect, engine)
            return sql

        cache: dict = {}

        def get_columns(table: str):
            key = str(table or "").lower()
            if key not in cache:
                cache[key] = self._lookup_columns_for_expansion(
                    str(table or ""), datasource_id, engine)
            return cache[key]

        secured, applied, err, handled = apply_column_restriction(
            sql, col_restr, get_columns, dialect=dialect, engine=engine)
        if err:
            # 不把 err[:120] 拼进 policies_applied：它可能含 sqlglot ParseError 的 SQL 行片段，
            # 经 safe_governance_notes 原样下发给 LLM（护栏 §7）。审计/治理说明只留类别码。
            fallback_code = (
                "parse_failed" if "parse error" in err.lower()
                else "columns_unavailable" if "无法展开" in err
                else "unclassified")
            result.policies_applied.append(f"column_restriction:result_side_fallback({fallback_code})")
            logger.warning("[enforcer] 列级策略未能改写进 SQL，已回退结果侧脱敏: %s", err)
            return sql
        if not applied:
            return sql          # 本条 SQL 没引用受控列：无需标注，也没做任何改写
        for name in handled:
            result.masked_columns.pop(name, None)
        result.policies_applied.append(
            "column_restriction:in_sql(" + ",".join(sorted(handled)) + ")")
        return secured

    def _restrict_columns_in_es_sql(
        self, sql: str, col_restr: dict, datasource_id: int,
        dialect: str, engine: str, result: "PermissionResult",
    ) -> str:
        """ES 型数据源的列级策略改写：产物过形态门，改写不成即拒（不回退结果侧）。

        与通用支路的三处不同（每一处都有实机取证支撑，见 `semantics/es_dialect.py` 头）：
        1) 方言固定用 `es`（Presto 骨架 + ES 函数渲染），绝不落到 mysql 生成器 ——
           那会把 `"appCode.keyword"` 变成字符串字面量，语法能过、结果全错；
        2) 不用 `renderer_faithful` 判（严格往返对 ES 会误拒合法正文），改判产物里有没有
           ES 不认的函数/语法形态（`es_rejection`）；
        3) `err`（解析不了 / `*` 拿不到列清单 / sqlglot 缺失）**必须拒**：ES 输出列是业务别名
           或 `.keyword` 字段路径，结果侧按物理列名匹配对不上，兜底等于静默不脱敏。
        """
        from backend.semantics.es_dialect import ES_DIALECT, es_rejection
        from backend.core.es_client import es_field_variants
        from backend.semantics.rls import apply_column_restriction

        # 策略键展开成 ES 正文的两种写法（`appCode` / `appCode.keyword`）：同一逻辑字段，
        # 不能因为管理员按物理列名配了、而正文写了子字段就静默不脱敏。
        restr: dict = {}
        for tbl, spec in (col_restr or {}).items():
            hidden = {v for c in (spec or {}).get("hidden") or [] for v in es_field_variants(c)}
            masked: dict = {}
            for col, kind in ((spec or {}).get("masked") or {}).items():
                for v in es_field_variants(col):
                    masked[v] = kind
            restr[tbl] = {"hidden": sorted(hidden), "masked": masked}

        cache: dict = {}

        def get_columns(table: str):
            key = str(table or "").lower()
            if key not in cache:
                cache[key] = _es_table_columns(datasource_id, table)
            return cache[key]

        secured, applied, err, handled = apply_column_restriction(
            sql, restr, get_columns, dialect=ES_DIALECT, engine=engine)
        if err:
            # err 常是 sqlglot ParseError（含整行 SQL / RLS 谓词片段与行列号），绝不能原样拼进
            # PermissionError —— semantics.execute 会把 str(e) 原样下发给 LLM。
            # 原始 err 只进服务端日志，对外按类别给可操作的固定文案；拒绝语义不变（不回退结果侧）。
            logger.warning("[enforcer] ES 列级策略未能改写进 SQL，已拒绝执行: %s", err)
            low = err.lower()
            if "parse error" in low:
                detail = ("查询语法无法按 ES 方言安全改写（请用双引号包裹标识符，"
                          "不要使用子查询/JOIN/OFFSET，函数按 ES SQL 形态书写）")
            elif "无法展开" in err:
                detail = "SELECT * 无法安全展开（字段清单未同步或不可用），请显式列出需要查询的非受控字段名"
            elif "所有选择列均被权限屏蔽" in err:
                detail = "查询的选择列均被权限策略屏蔽，无可用输出列"
            elif "unavailable" in low:
                detail = "SQL 解析组件不可用，无法编译列级安全策略"
            else:
                detail = "查询形状不受列级安全策略支持"
            raise PermissionError(
                f"列级安全策略无法改写进 ES 查询（{detail}），已拒绝执行："
                "ES 侧结果按业务别名输出，无法在结果侧按物理列名兜底脱敏")
        if not applied:
            return sql          # 本条 SQL 没引用受控列：无需标注，也没做任何改写
        reason = es_rejection(secured)
        if reason:
            raise PermissionError(
                f"列级策略改写后的 ES 查询不被引擎接受（{reason}），已拒绝执行")
        for name in handled:
            result.masked_columns.pop(name, None)
        result.policies_applied.append(
            "column_restriction:in_sql(" + ",".join(sorted(handled)) + ")")
        return secured

    def _check_table_permissions(
        self,
        user_id: int,
        workspace_id: int,
        datasource_id: int,
        table_name: str,
        sensitive_only: bool = False,
    ) -> PermissionResult:
        """单表权限校验（表级专属查询: 敏感字段 + RLS 行/列策略）。

        与 check_access 的区别: 调用方已提前校验过数据源授权与表级白名单，
        这里不重复裁决，只做表级专属的 2 项检查。
        旧的 `skip_datasource_check` / `skip_table_access_check` 形参已随
        `adh_role_table_access`（fail-open 表级）退役而移除——表级只认 RLS 白名单
        一个真值源，签名里不留第二套口径的痕迹。
        """
        from backend.core.rls_service import rls_service

        result = PermissionResult()

        # #1 敏感字段标记
        sensitive_masked, sensitive_blocked = self._get_sensitive_policies(
            workspace_id, datasource_id, table_name
        )
        if sensitive_masked:
            result.masked_columns.update(sensitive_masked)
            result.policies_applied.append(
                f"sensitive_fields:{','.join(sorted(sensitive_masked))}"
            )
        for col in sensitive_blocked:
            if col not in result.hidden_columns:
                result.hidden_columns.append(col)
        if sensitive_blocked:
            result.policies_applied.append(
                f"sensitive_block:{','.join(sorted(sensitive_blocked))}"
            )

        if sensitive_only:
            return result

        # #4 RLS 行级 + 列级
        rls_policies = rls_service.get_effective_policies(
            user_id, workspace_id, datasource_id, table_name
        )
        result.row_filter = rls_policies.get("row_filter", "")
        for pid in rls_policies.get("policies_applied", []):
            if pid not in result.policies_applied:
                result.policies_applied.append(pid)
        for col in rls_policies.get("hidden_columns", []):
            if col not in result.hidden_columns:
                result.hidden_columns.append(col)
        for col, mask in rls_policies.get("masked_columns", {}).items():
            if col not in sensitive_masked:
                result.masked_columns[col] = mask

        return result

    def apply_post_processing(
        self,
        df: pd.DataFrame,
        result: PermissionResult,
    ) -> pd.DataFrame:
        """Apply column hiding and masking after query execution.

        Args:
            df: Query result DataFrame.
            result: PermissionResult from enforce_sql().

        Returns:
            Processed DataFrame with hidden columns removed and masked columns obfuscated.
        """
        if df is None:
            return df

        hidden = {str(c).lower() for c in result.hidden_columns}
        masks = {str(c).lower(): m for c, m in result.masked_columns.items()}
        df = df.iloc[:, [i for i, c in enumerate(df.columns) if str(c).lower() not in hidden]].copy()
        for index, column in enumerate(df.columns):
            mask_type = masks.get(str(column).lower())
            if mask_type:
                values = df.iloc[:, index].map(lambda value: self._mask_value(value, mask_type))
                df.isetitem(index, values)
        return df

    # ── Internal helpers ───────────────────────────────────────────

    def _get_sensitive_policies(
        self, workspace_id: int, datasource_id: int, table_name: str
    ) -> tuple[dict, list]:
        """从 datagov 敏感字段标记加载 (masks, blocks)。

        取"全局(datasource_id=0 / table_name='') ∪ 指定数据源/表"并集:
        table_name='' 的规则视为跨所有表按列名生效。mask_type='block' 归入
        blocks(不能查询出来), 其余按 _SENSITIVE_MASK_MAP 归入 masks。失败不阻断。
        """
        try:
            from backend.common.db import execute_query
            rows = execute_query(
                """SELECT column_name, mask_type FROM adh_sensitive_fields
                   WHERE datasource_id IN (%s, 0) AND table_name IN (%s, '')
                     AND workspace_id IN (%s, 0)""",
                (datasource_id, table_name, workspace_id),
            )
            masks: dict = {}
            blocks: list = []
            for row in rows:
                col = row.get("column_name")
                if not col:
                    continue
                mt = (row.get("mask_type") or "").lower()
                if mt == "block":
                    if col not in blocks:
                        blocks.append(col)
                else:
                    mask = _SENSITIVE_MASK_MAP.get(mt)
                    if mask:
                        masks[col] = mask
            return masks, blocks
        except Exception as e:
            logger.warning("敏感策略加载失败，拒绝执行: %s", e)
            raise PermissionError("敏感数据策略暂不可用") from e

    def _get_sensitive_masks(
        self, workspace_id: int, datasource_id: int, table_name: str
    ) -> dict:
        """兼容旧签名: 仅返回脱敏映射(不含 block)。"""
        masks, _ = self._get_sensitive_policies(workspace_id, datasource_id, table_name)
        return masks

    def get_blocked_columns(
        self, workspace_id: int, datasource_id: int, table_name: str = ""
    ) -> list:
        """返回该(数据源/表)生效的合规屏蔽列名(全局 ∪ 指定), 供语义层精确拒绝。"""
        _, blocks = self._get_sensitive_policies(workspace_id, datasource_id, table_name)
        return blocks

    @staticmethod
    def _references_blocked(sql: str, blocked: list) -> list:
        """保守检测 SQL 是否显式点名了被屏蔽列(词边界, 大小写不敏感)。

        SELECT * 不含具体列名 -> 不算点名(由执行层后置丢弃兜底); 命中的列名返回。
        """
        hits: list = []
        for col in blocked or []:
            if col and re.search(rf"\b{re.escape(str(col))}\b", sql or "", re.IGNORECASE):
                hits.append(col)
        return hits

    def _extract_tables(self, sql: str) -> list:
        from backend.semantics.sql_guard import extract_tables
        return extract_tables(sql)

    @staticmethod
    def _lookup_columns_for_expansion(table: str, datasource_id: int, engine: str):
        """`SELECT *` 列级策略展开用的列清单：非 Doris 查同步快照裸表，Doris 湖表实查 Doris。

        Doris 三段 `catalog.db.table` 只走实时 `SHOW FULL COLUMNS`，绝不拿默认库同裸表快照
        冒充（列形状不同会把敏感列展开错）；两段非默认库也走实时实查。返回 None 时由
        `apply_column_restriction` 显式报错，外层再按护栏回退结果侧脱敏并记审计标记。
        """
        ref = str(table or "").strip()
        if not ref:
            return None
        parts = [p.strip('`"') for p in ref.split(".")]
        if (engine or "").strip().lower() == "doris":
            from backend.common.db import get_datasource_by_id
            from backend.core import lake_catalog
            if len(parts) == 3:
                return lake_catalog.get_column_names(datasource_id, ".".join(parts))
            if len(parts) == 2:
                ns = str((get_datasource_by_id(int(datasource_id or 0)) or {}).get("database_name") or "").lower()
                if parts[0].lower() != ns:
                    return lake_catalog.get_column_names(datasource_id, ref)
                return (_table_columns_snapshot(datasource_id, parts[1])
                        or lake_catalog.get_column_names(datasource_id, ref))
            return (_table_columns_snapshot(datasource_id, parts[0])
                    or lake_catalog.get_column_names(datasource_id, ref))
        # 非 Doris 源快照表名存的是裸表名（与旧 policy_table 口径一致）
        return _table_columns_snapshot(datasource_id, parts[-1])

    def _resolve_table_ref(self, table: str, datasource_id: int) -> tuple[str, int]:
        """限定表引用归一 → (策略匹配用 table_name, 表所属数据源 id)。

        - 裸表 `t`：属于当前会话源，策略键 `t`；
        - 非 Doris 源双段 `db.t`：db 必须等于当前源 namespace，策略键裸表 `t`；
        - 非 Doris 源三段 `ds.db.t`（跨源联邦）：catalog 段按 adh_datasources.name 解析所属源，
          db 段校验为该源 namespace，策略键裸表 `t`；
        - Doris 源三段 `catalog.db.table` 且 `catalog` 是该 Doris 的真实 Catalog：归属**当前 Doris 源**
          （SQL 在 Doris 本地执行，不能按同名外部数据源路由权限），策略键 `catalog.db.table` 小写；
        - Doris 源两段 `db.t`：默认库内给裸表键 `t`（兼容存量），非默认库给 `db.table` 小写键。
        数据源名无法解析或 namespace 不匹配一律拒绝（fail-closed，不猜源）。
        跨源 SQL 中每张表按所属源加载敏感/RLS 策略，杜绝跨库同名串味（护栏 §10）。
        """
        from backend.core.table_ref import resolve_table_ref
        return resolve_table_ref(table, datasource_id)

    def _policy_table(self, table: str, datasource_id: int) -> str:
        """兼容旧签名: 仅返回策略匹配用 table_name（湖表为 catalog.db.table，普通表为裸表名）。"""
        return self._resolve_table_ref(table, datasource_id)[0]

    @staticmethod
    def _protect_projection(sql: str, result: PermissionResult, dialect: str = "mysql",
                            normalize=None):
        """避免通过列别名或计算表达式绕过结果侧隐藏和脱敏。

        `normalize`：引擎特定的列名归一（只在 ES 分支传入）。ES 对 text 字段的精确比较/分组
        必须写子字段 `"appCode.keyword"`（存量正文几乎全这样写），而 sqlglot 把双引号标识符
        解成**单个**名字 `appCode.keyword`，与策略登记的物理列名 `appCode` 对不上——不归一就会
        让“禁止访问字段”/“派生计算”两道护栏整体miss（配了也不拦，属静默失效）。
        """
        from sqlglot import exp
        from backend.semantics.sql_guard import parse_readonly
        if not result.hidden_columns and not result.masked_columns:
            return
        # 宽容解析（优先目标源方言）：SLS/Presto 形状在 mysql 下解不动，不得因此误拒合法只读查询。
        tree = parse_readonly(sql, dialect)
        norm = normalize or (lambda c: str(c or "").lower())
        hidden = {norm(c) for c in result.hidden_columns}
        masks = {norm(c): m for c, m in result.masked_columns.items()}
        if any(norm(c.name) in hidden for c in tree.find_all(exp.Column)):
            raise PermissionError("查询引用了禁止访问的字段")
        # 显式位置列重命名无法用名称可靠传播，保守拒绝。
        # 例外：给“表生成函数”输出列命名的语法不是物理列位置重命名，按名传播仍成立：
        #   - Hive/Spark `LATERAL VIEW udtf(...) t AS c` → 父节点 exp.Lateral
        #   - Presto/Trino `CROSS JOIN UNNEST(expr) AS t(c)` → 父节点 exp.Unnest
        # 此处的 c 是给 UDTF/UNNEST 展开出的虚拟列命名，不涉及物理列位置，不得误拦。
        # 而 `FROM tbl AS x(a,b)` / `FROM (子查询) AS d(a,b)` 父节点为 exp.Table/exp.Subquery，
        # 属真正按位重命名物理列，仍走拒绝分支（fail-closed 不变）。
        if any(
            a.args.get("columns")
            and not isinstance(a.parent, (exp.Lateral, exp.Unnest))
            for a in tree.find_all(exp.TableAlias)
        ):
            raise PermissionError("受保护字段不支持位置重命名")
        for _ in range(len(list(tree.find_all(exp.Select))) + 1):
            for select in tree.find_all(exp.Select):
                for item in select.expressions:
                    hits = [masks[norm(c.name)] for c in item.find_all(exp.Column) if norm(c.name) in masks]
                    if not hits:
                        continue
                    value = item.this if isinstance(item, exp.Alias) else item
                    if not isinstance(value, exp.Column):
                        raise PermissionError("受保护字段不支持派生计算")
                    alias = item.alias_or_name
                    mask = hits[0] if len(set(hits)) == 1 else "null"
                    masks[norm(alias)] = mask
                    result.masked_columns[alias] = mask

    # FROM/JOIN 后的下一词若是这些关键字, 说明表没有别名(而是子句边界), 不得误当作别名
    _SQL_RESERVED_AFTER_TABLE = {
        "where", "group", "by", "order", "limit", "having", "join", "inner", "left",
        "right", "full", "cross", "outer", "natural", "on", "using", "union", "minus",
        "intersect", "except", "set", "and", "or", "not", "as", "when", "then", "else",
        "end", "into", "for", "window", "semi", "anti", "straight_join", "asc", "desc", "with",
    }

    def _inject_row_filter(self, sql: str, table: str, row_filter: str) -> str:
        """注入行级过滤: 把 FROM/JOIN 引用的表包成带过滤的子查询。

        - 保留原表别名: `FROM t t1` -> `FROM (SELECT * FROM t WHERE f) AS t1` (不会退成非法的 `AS t t1`)
        - 同时覆盖 JOIN 表(而非只 FROM 首表), 避免关联查询对 JOIN 侧表的 RLS 旁路
        - 无别名时回退用表名作别名: `FROM t` -> `FROM (SELECT * FROM t WHERE f) AS t`
        """
        if not row_filter:
            return sql

        from backend.semantics.sql_guard import inject_filters
        return inject_filters(sql, {table: row_filter})[0]

    def _mask_value(self, value, mask_type: str):
        """Apply masking to a single value."""
        if value is None:
            return None

        value_str = str(value)

        if mask_type == "null":
            return None
        elif mask_type == "hash":
            return hashlib.sha256(value_str.encode()).hexdigest()[:16]
        elif mask_type == "partial":
            return self._partial_mask(value_str)
        else:
            # Default: partial masking
            return self._partial_mask(value_str)

    def _partial_mask(self, value: str) -> str:
        """Partial mask: keep first 2 and last 2 chars, mask middle."""
        if len(value) <= 4:
            return "*" * len(value)
        return value[:2] + "*" * (len(value) - 4) + value[-2:]


# Singleton instance
permission_enforcer = PermissionEnforcer()
