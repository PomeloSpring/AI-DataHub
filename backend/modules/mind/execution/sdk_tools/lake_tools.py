"""explore_lakehouse — Doris 湖仓/外部 Catalog 实时元数据浏览工具（仅 Chat 开放）。

定位（用户口径：「应该在 doris 里面做文章」，湖仓写入本期不做）：
湖表（如 Paimon Catalog 的表）的真源在 Doris 的 Catalog 体系里，平台不把它复制进
`adh_table_info`，也不建湖表业务主表。本工具按层级直读 Doris 实时元数据：
  catalogs → databases → tables → columns
每一层都先过角色数据源授权裁决（fail-closed），表字段层另过 `permission_enforcer.check_access`
（表级白名单/RBAC 无权时连列清单也不返回），并标注每个字段的敏感基线/列策略效果
（`visible` / `masked:<类型>` / `hidden`）与是否有行级过滤，让模型在写 SQL 前就知道边界。

硬约束（security-guardrails / waker-datasource-domain / no-silent-degradation）：
- 分域：只对已授权 `execute_sql` 或 `system` 组的 AS-BOT 返回物理元数据（与
  `compat._as_bot_can_read_physical_metadata` 同判据）；语义层 AS-BOT 显式拒绝并指路业务本体工具。
- schema 只暴露 `datasource`（业务名）/`site`（站点名），**绝不**暴露 `datasource_id`；
  返回体不含数据源 id/host/port/账号/连接属性/CatalogId/ErrorMsg。
- 不使用外部 Catalog 的 `information_schema`（Doris 4.0.3 实测会返回 Doris 自身系统表）。
- 单库 `SHOW TABLES` 失败（如外部库含坏元数据表 `$null`）显式报错，**绝不**回空表清单冒充正常。
- 先只 Chat 开放：拒绝 `external_mcp`；不登记进 `GATEWAY_TOOLS`。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Optional

from backend.modules.mind.execution.sdk_tools.catalog_tools import (
    MAX_TOOL_PAYLOAD_CHARS, _text,
)
from backend.core.lake_catalog import LakeCatalogError

logger = logging.getLogger(__name__)

TOOL_NAME = "explore_lakehouse"

ANNOTATED_SITE_LAKE = Annotated[
    Optional[str],
    "Target site business name or code (from session '数据源拓扑'); resolved within your authorized sources. Optional.",
]

EXPLORE_TOOL_SPEC = {
    "name": TOOL_NAME,
    "description": (
        "Browse Doris lakehouse / external catalog metadata LIVE from Doris itself (NOT the synced "
        "platform table catalog). Use this FIRST when a user asks about lakehouse tables (e.g. Paimon "
        "catalogs on Doris) or tables not found by search_metadata / get_table_schema on a Doris source. "
        "Hierarchy drill-down via optional arguments: omit all -> list catalogs; pass 'catalog' -> "
        "list databases in that catalog; pass 'catalog'+'database' -> list tables in that ONE database; "
        "pass 'table' (with 'catalog' and optionally 'database', else datasource default database) -> "
        "list columns with types, comments and governance policy labels (visible / masked:<type> / hidden). "
        "'keyword' filters names at the CURRENT level only (substring, case-insensitive). "
        "'datasource' is the Doris datasource business name (see list_datasources); 'site' also accepted. "
        "For data queries on lakehouse tables use three-part backtick-quoted `catalog`.`db`.`table` "
        "identifiers in check_sql -> execute_sql (or export_query_file with 'format'='parquet' preferred "
        "for analysis per data-analysis skill), always passing the same Doris 'datasource' business name. "
        "Row-level security and column masking are applied automatically on query execution. "
        "Only available to AS-BOTs authorized for physical metadata (execute_sql or system group), in Chat only."
    ),
    "schema": {
        "datasource": Annotated[Optional[str], "Doris datasource business name (from list_datasources). Omit to use session-selected datasource. Never a numeric id."],
        "site": ANNOTATED_SITE_LAKE,
        "catalog": Annotated[Optional[str], "Catalog name (e.g. 'paimon_catalog' or 'internal'); omit to list catalogs"],
        "database": Annotated[Optional[str], "Database name inside catalog; omit to list databases. Required (or defaults to datasource default db) when 'table' is given"],
        "table": Annotated[Optional[str], "Table name inside database; provide to get its columns and policy labels"],
        "keyword": Annotated[Optional[str], "Optional case-insensitive substring filter applied ONLY to names at the current level (catalog/db/table/column names)"],
        "limit": Annotated[Optional[int], "Max items to return at this level (default 100, max 500). 'total' and 'truncated' always report full match count so nothing is silently dropped."],
    },
}


def _resolve_target_ds(args: dict, ctx) -> tuple[int, str, dict]:
    """解析并校验目标 Doris 源授权；返回 (ds_id, ds_name, row)，失败抛 ValueError/LakeCatalogError。"""
    from backend.common.db import get_datasource_by_id
    from backend.core.role_service import role_service
    from backend.modules.mind.execution.sdk_tools import query_tools as qt

    ds_id = qt._resolve_datasource_arg(args, ctx)
    if not ds_id or int(ds_id) <= 0:
        raise ValueError(
            "未确定目标 Doris 数据源：请用 datasource 参数传 Doris 数据源的业务名（可先用 list_datasources 查看可选源），"
            "或先在会话中选定数据源。"
        )
    ds_id = int(ds_id)
    allowed_ds = role_service.get_user_allowed_datasources(int(ctx.user_id or 0), int(ctx.workspace_id or 0))
    if ds_id not in allowed_ds:
        raise PermissionError("当前用户角色未授权该数据源，无法浏览其湖仓目录")
    avail = (ctx.extra or {}).get("available_datasource_ids") if getattr(ctx, "extra", None) is not None else None
    if avail is not None and ds_id not in set(avail or []):
        raise PermissionError("当前会话可用数据源集合不包含目标源，已拒绝访问")

    row = get_datasource_by_id(ds_id) or {}
    if not row or str(row.get("db_type") or "").strip().lower() != "doris":
        raise LakeCatalogError(
            "explore_lakehouse 仅支持 Doris 数据源；其他类型数据源请用 search_metadata / get_table_schema 查看元数据。",
            code="NOT_DORIS",
        )
    return ds_id, str(row.get("name") or "").strip(), row


def _filter_page(items: list, keyword: str, limit: int, key_fn) -> tuple[list, int, bool]:
    kw = (keyword or "").strip().lower()
    matched = [x for x in items if not kw or kw in str(key_fn(x)).lower()]
    total = len(matched)
    page = matched[:limit]
    return page, total, total > len(page)


async def explore_lakehouse(args):
    """工具入口：按层级实时浏览 Doris 湖仓/外部 Catalog 元数据。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    args = dict(args or {})
    ctx = get_execution_context()
    extra = getattr(ctx, "extra", None) or {}
    if extra.get("external_mcp"):
        return _text({"error": "explore_lakehouse 仅在 Chat 会话内开放，外部 MCP 通道不可调用。"}, is_error=True)

    from backend.modules.mind.execution.sdk_tools.compat import _as_bot_can_read_physical_metadata
    runtime = extra.get("secure_runtime")
    if not _as_bot_can_read_physical_metadata(runtime):
        return _text({
            "error": "当前 AS-BOT 属于语义层授权（未开放 execute_sql 或 system 组），不返回物理湖表结构；"
                     "请改用 search_metadata / get_table_schema / run_semantic_query 走已治理的业务本体对象。",
        }, is_error=True)

    limit_raw = args.get("limit")
    limit = 100
    if limit_raw is not None and limit_raw != "":
        if isinstance(limit_raw, bool):
            return _text({"error": "limit 必须是 1~500 的整数"}, is_error=True)
        try:
            limit = int(limit_raw)
        except (TypeError, ValueError):
            return _text({"error": "limit 必须是 1~500 的整数"}, is_error=True)
        if limit < 1 or limit > 500:
            return _text({"error": "limit 须在 1 ~ 500 之间"}, is_error=True)

    cat = str(args.get("catalog") or "").strip()
    db = str(args.get("database") or "").strip()
    tbl = str(args.get("table") or "").strip()
    kw = str(args.get("keyword") or "").strip()

    try:
        ds_id, ds_name, ds_row = await asyncio.to_thread(_resolve_target_ds, args, ctx)
    except LakeCatalogError as exc:
        return _text({"error": str(exc), "code": exc.code}, is_error=True)
    except PermissionError as exc:
        return _text({"error": str(exc), "code": "DATASOURCE_ACCESS_DENIED"}, is_error=True)
    except ValueError as exc:
        return _text({"error": str(exc)}, is_error=True)
    except Exception as exc:  # noqa: BLE001
        logger.error("[explore_lakehouse] 数据源解析异常: %s", exc)
        return _text({"error": "目标数据源解析失败（业务名或站点不在你的可用数据源内），请先用 list_datasources 核对业务名。"},
                     is_error=True)

    from backend.core import lake_catalog
    base_meta = {"datasource": ds_name, "dialect": "doris"}

    try:
        if tbl:
            if not db:
                db = str(ds_row.get("database_name") or "").strip()
                if not db:
                    return _text({"error": "未指定 database，且该 Doris 数据源未配置默认库：请显式传 database。"}, is_error=True)
            return await _explore_columns(ctx, ds_id, base_meta, cat, db, tbl, kw, limit)

        if db and not cat:
            return _text({"error": "传 database 列库内表时请同时传 catalog（如 internal 或 paimon_catalog）。"}, is_error=True)

        if cat and db:
            tables = await asyncio.to_thread(lake_catalog.list_tables, ds_id, cat, db)
            page, total, truncated = _filter_page(tables, kw, limit, lambda x: x)
            payload = {
                **base_meta, "level": "tables", "catalog": cat, "database": db,
                "tables": page, "total": total, "truncated": truncated,
                "next_step": "继续传 catalog + database + table 查看某张表的字段、类型与脱敏/屏蔽标签。",
            }
            if truncated:
                payload["notice"] = f"库「{cat}.{db}」共匹配 {total} 张表，本次只返回前 {len(page)} 张；请用 keyword 收窄或调大 limit。"
            return _text(payload, compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS, tool_name=TOOL_NAME)

        if cat:
            dbs = await asyncio.to_thread(lake_catalog.list_databases, ds_id, cat)
            page, total, truncated = _filter_page(dbs, kw, limit, lambda x: x)
            payload = {
                **base_meta, "level": "databases", "catalog": cat,
                "databases": page, "total": total, "truncated": truncated,
                "next_step": "继续传 catalog + database 查看某库下的表清单（keyword 只过滤当前层级名称）。",
            }
            if truncated:
                payload["notice"] = f"共匹配 {total} 个库，本次只返回前 {len(page)} 个；请用 keyword 收窄或调大 limit。"
            return _text(payload, compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS, tool_name=TOOL_NAME)

        catalogs = await asyncio.to_thread(lake_catalog.list_catalogs, ds_id)
        page, total, truncated = _filter_page(catalogs, kw, limit, lambda x: x["catalog"])
        payload = {
            **base_meta, "level": "catalogs", "catalogs": page,
            "total": total, "truncated": truncated,
            "next_step": "内部库表用 catalog='internal' 下钻；湖表（如 Paimon）用外部 catalog 名下钻：传 catalog 列库 → 传 catalog+database 列表 → 传 table 列字段。",
        }
        if truncated:
            payload["notice"] = f"共匹配 {total} 个 Catalog，本次只返回前 {len(page)} 个；请用 keyword 收窄或调大 limit。"
        return _text(payload, compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS, tool_name=TOOL_NAME)

    except LakeCatalogError as exc:
        return _text({"error": str(exc), "code": exc.code, **base_meta,
                      **({"catalog": cat} if cat else {}),
                      **({"database": db} if db else {})}, is_error=True)
    except ValueError as exc:
        return _text({"error": str(exc), **base_meta}, is_error=True)
    except Exception as exc:  # noqa: BLE001 — 原始异常只进日志（§7）
        logger.error("[explore_lakehouse] 元数据浏览异常: %s", exc)
        return _text({"error": "湖仓元数据读取异常，未返回不完整结果；请稍后重试或联系管理员查看服务端日志。", **base_meta},
                     is_error=True)


async def _explore_columns(ctx, ds_id: int, base_meta: dict, cat: str, db: str, tbl: str,
                           kw: str, limit: int) -> dict:
    from backend.core import lake_catalog
    from backend.core.enforcer import permission_enforcer

    ref = f"{cat}.{db}.{tbl}" if cat else f"{db}.{tbl}"
    try:
        policy_table, table_ds = permission_enforcer._resolve_table_ref(ref, ds_id)
    except PermissionError as exc:
        return _text({"error": str(exc), "code": "TABLE_REF_UNRESOLVED"}, is_error=True)

    # 表级权限先于列清单下发：无权表连字段名也不暴露（与查询侧 check_access 同一裁决）
    res = permission_enforcer.check_access(
        user_id=int(ctx.user_id or 0), workspace_id=int(ctx.workspace_id or 0),
        datasource_id=int(table_ds or ds_id), table_name=policy_table,
        sensitive_only=not bool(ctx.user_id),
    )
    if not res.allowed:
        return _text({
            "error": res.reason or f"当前角色无权访问表 {policy_table}",
            "code": "TABLE_ACCESS_DENIED", "allowed": False, "table": tbl,
        }, is_error=True)

    cols = await asyncio.to_thread(lake_catalog.list_columns, ds_id, db, tbl, catalog=cat or None)
    hidden_l = {str(c).strip().lower() for c in (res.hidden_columns or [])}
    masked_l = {str(k).strip().lower(): str(v) for k, v in (res.masked_columns or {}).items()}
    decorated = []
    for c in cols:
        cl = c["name"].lower()
        policy_label = f"masked:{masked_l[cl]}" if cl in masked_l else ("hidden" if cl in hidden_l else "visible")
        decorated.append({**c, "policy": policy_label})

    page, total, truncated = _filter_page(decorated, kw, limit, lambda x: x["name"])
    full_ref = f"{cat}.{db}.{tbl}" if cat else f"{db}.{tbl}"
    payload = {
        **base_meta,
        "level": "columns",
        "catalog": cat or None,
        "database": db,
        "table": tbl,
        "table_ref": full_ref,
        "policy_key": policy_table,
        "allowed": True,
        "row_filter_applied": bool(res.row_filter),
        "columns": page,
        "total": total,
        "truncated": truncated,
        "policy_note": "policy 为 visible 可直接投影；masked:<类型> 会在取数时自动脱敏（仍建议避免无意义明细全拉）；"
                       "hidden 列查询时会被拒绝或剔除，请勿在 SQL 中点名。row_filter_applied=true 表示查询会自动附加行级过滤。",
        "next_step": (
            f"查询时在 SQL 中用三段名（或当前 catalog 下的限定名），datasource 传 '{base_meta['datasource']}'，"
            "先 check_sql 再 execute_sql；批量导出/跨源关联用 export_query_file（分析优先 format='parquet'）。"
        ),
    }
    if truncated:
        payload["notice"] = f"共匹配 {total} 个字段，本次只返回前 {len(page)} 个；请用 keyword 过滤字段名或调大 limit。"
    return _text(payload, compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS, tool_name=TOOL_NAME)
