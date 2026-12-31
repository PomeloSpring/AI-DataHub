"""限定表引用 → (策略键 table_name, 所属数据源 id) 的唯一解析口径。

供 `enforcer._resolve_table_ref`、`rls_loader._resolve_table_refs`、`rls.resolve_table_filters`
与 RLS 策略保存校验共用，避免多处各写一套 `split('.')` 导致跨库/跨 catalog 策略串味或 miss（护栏 §10）。

策略键规则（与元库 `adh_rls_policies.table_name` / `adh_sensitive_fields.table_name` 精确对应）：
- 裸表 `t`：``t``（当前会话源）；
- 非 Doris 源 `db.t` / `ds.db.t`：维持原有跨源联邦口径 —— `ds` 必须是已登记数据源业务名、
  `db` 必须等于该源 namespace（PG/SLS 为 `public`），策略键为裸表名 `t`；
- Doris 源上的三段 ``catalog.db.table``：
  - 第一段命中 Doris 实时 Catalog（`SHOW CATALOGS` ∪ `adh_catalogs` ∪ `internal`，小写比较）→
    它是 **Doris 本地可执行的湖表/外部表引用**，不是跨数据源联邦！归属源 = 当前 Doris 源，
    策略键 = ``catalog.db.table``（小写点分）。这一点至关重要：若把它当跨源查
    `adh_datasources.name = 'paimon_catalog'`，权限层必拒（或更糟：数据源里恰好有同名配置
    就把权限解析到别的源，而 SQL 却下推到 Doris 本地执行 —— 权限与执行目标错配）。
  - 第一段不是 Doris Catalog → 回落既有 `adh_datasources.name` 跨源解析（查不到即 fail-closed 拒绝）。
- Doris 源上的两段 ``db.t``：默认库（`database_name`）内 → 裸表名 `t`（兼容默认库既有单表策略）；
  非默认库 → ``db.table`` 小写（策略键区分库，杜绝跨库同裸表串策略；连接 catalog 为当前 Doris catalog）。
"""
from __future__ import annotations

from backend.core.lake_catalog import clean_ident_part


def _clean_parts(table: str) -> list[str]:
    return [clean_ident_part(p) for p in str(table or "").split(".")]


def resolve_table_ref(
    table: str,
    datasource_id: int,
    *,
    strict_namespace: bool = True,
) -> tuple[str, int]:
    """解析表引用为 ``(policy_table, table_datasource_id)``，无法建立可信绑定时抛 PermissionError。"""
    parts = _clean_parts(table)
    if not all(parts) or len(parts) not in (1, 2, 3):
        raise PermissionError("限定表引用尚未建立可信数据源绑定")
    cur_ds_id = int(datasource_id or 0)
    if len(parts) == 1:
        return parts[0], cur_ds_id

    from backend.common.db import get_datasource_by_id, get_datasource_by_name

    cur = get_datasource_by_id(cur_ds_id) if cur_ds_id else None
    is_doris = bool(cur and str(cur.get("db_type") or "").strip().lower() == "doris")

    if len(parts) == 3:
        if is_doris:
            from backend.core import lake_catalog
            cat = parts[0].lower()
            if cat in lake_catalog.catalog_names(cur_ds_id):
                return f"{cat}.{parts[1].lower()}.{parts[2].lower()}", int(cur.get("id") or cur_ds_id)
        # 非 Doris 当前源，或 Doris 三段首段不是它的 Catalog → 既有跨源数据源名解析
        source = get_datasource_by_name(parts[0])
        if not source:
            raise PermissionError("限定表引用的数据源无法解析，已拒绝执行")
        namespace = str(source.get("database_name") or "")
        if source.get("db_type") in ("postgres", "postgresql", "pg", "sls"):
            namespace = "public"
        if strict_namespace and parts[-2].lower() != namespace.lower():
            raise PermissionError("跨库表引用尚未建立独立治理绑定")
        return parts[-1], int(source.get("id") or cur_ds_id or 0)

    # 两段 db.t
    if is_doris:
        namespace = str(cur.get("database_name") or "")
        owner_id = int(cur.get("id") or cur_ds_id)
        if parts[0].lower() == namespace.lower():
            return parts[1], owner_id
        return f"{parts[0].lower()}.{parts[1].lower()}", owner_id

    source = cur
    if not source:
        raise PermissionError("限定表引用尚未建立可信数据源绑定")
    namespace = str(source.get("database_name") or "")
    if source.get("db_type") in ("postgres", "postgresql", "pg", "sls"):
        namespace = "public"
    if strict_namespace and parts[0].lower() != namespace.lower():
        raise PermissionError("跨库表引用尚未建立独立治理绑定")
    return parts[1], int(source.get("id") or cur_ds_id or 0)
