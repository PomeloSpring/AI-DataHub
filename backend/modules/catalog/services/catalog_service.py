"""Catalog service - Search and metadata business logic."""

import logging
import re
from typing import Optional

from backend.common.db import DBConnection


def keyword_match_variants(keyword: str) -> tuple[list[str], str]:
    """驼峰/下划线等价检索变体：userCode ↔ user_code，compact（去下划线小写）用于去 `_` 匹配。"""
    raw = str(keyword or "").strip()
    variants: list[str] = [raw] if raw else []
    if re.search(r"[a-z0-9][A-Z]", raw) or re.search(r"[A-Z]{2}[a-z]", raw):
        s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", raw)
        snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()
        if snake and snake not in variants:
            variants.append(snake)
    if "_" in raw:
        camel = "".join(w[:1].upper() + w[1:] if i else w for i, w in enumerate(raw.split("_")))
        if camel not in variants:
            variants.append(camel)
    compact = re.sub(r"[\s_]+", "", raw).lower()
    return variants, compact

logger = logging.getLogger(__name__)


def global_search(keyword: str, search_type: Optional[str] = None, workspace_id: int = 0, limit: int = 20) -> dict:
    """Global search across tables, columns, metrics, and terms.

    Args:
        keyword: Search keyword
        search_type: Optional filter - "table", "column", "metric", "term"
        workspace_id: Workspace isolation
        limit: Max results per category

    Returns:
        dict with tables, columns, metrics, terms lists
    """
    results = {"tables": [], "columns": [], "metrics": [], "terms": []}
    pattern = f"%{keyword}%"

    with DBConnection() as conn:
        with conn.cursor() as cur:
            ws_cond = "AND workspace_id = %s" if workspace_id else ""
            ws_params = [workspace_id] if workspace_id else []

            if search_type is None or search_type == "table":
                variants, compact = keyword_match_variants(keyword)
                ors, t_params = [], []
                for v in (variants or [keyword]):
                    pv = f"%{v}%"
                    for col in ("table_name", "table_comment", "table_business_desc", "keywords", "domain_tag"):
                        ors.append(f"{col} LIKE %s")
                        t_params.append(pv)
                if compact and compact != str(keyword or "").strip():
                    ors.append("REPLACE(table_name, '_', '') LIKE %s")
                    t_params.append(f"%{compact}%")
                cur.execute(
                    f"SELECT id, table_name, table_comment, table_business_desc, domain_tag, datasource_id "
                    f"FROM adh_table_info "
                    f"WHERE ({' OR '.join(ors)}) {ws_cond} "
                    f"ORDER BY table_name LIMIT %s",
                    t_params + ws_params + [max(limit * 4, limit)],
                )
                results["tables"] = cur.fetchall()

            if search_type is None or search_type == "column":
                variants, compact = keyword_match_variants(keyword)
                ors, c_params = [], []
                for v in (variants or [keyword]):
                    pv = f"%{v}%"
                    for col in ("table_name", "column_name", "column_comment", "business_desc"):
                        ors.append(f"{col} LIKE %s")
                        c_params.append(pv)
                if compact and compact != str(keyword or "").strip():
                    ors.append("REPLACE(column_name, '_', '') LIKE %s")
                    c_params.append(f"%{compact}%")
                cur.execute(
                    f"SELECT id, table_name, column_name, data_type, column_comment, business_desc, datasource_id "
                    f"FROM adh_column_metadata "
                    f"WHERE ({' OR '.join(ors)}) {ws_cond} "
                    f"ORDER BY table_name, column_name LIMIT %s",
                    c_params + ws_params + [max(limit * 4, limit)],
                )
                results["columns"] = cur.fetchall()

            if search_type is None or search_type == "metric":
                # 列名以 `adh_metrics` 现行 schema 为准（字典改造后是 name/name_en/aliases/agg_type，
                # 旧 metric_name/metric_display_name/metric_type 已不存在；写旧列名会让整个
                # search_metadata 抛 1054 从而 tables/columns 结果一起丢）。
                cur.execute(
                    f"SELECT id, name, name_en, aliases, agg_type, category, unit, description "
                    f"FROM adh_metrics "
                    f"WHERE (name LIKE %s OR name_en LIKE %s OR aliases LIKE %s OR description LIKE %s) {ws_cond} "
                    f"ORDER BY name LIMIT %s",
                    [pattern, pattern, pattern, pattern] + ws_params + [limit],
                )
                results["metrics"] = cur.fetchall()

            if search_type is None or search_type == "term":
                cur.execute(
                    f"SELECT id, term_cn, term_en, description "
                    f"FROM adh_business_terms "
                    f"WHERE (term_cn LIKE %s OR term_en LIKE %s OR description LIKE %s) "
                    f"ORDER BY term_cn LIMIT %s",
                    [pattern, pattern, pattern, limit],
                )
                results["terms"] = cur.fetchall()

    return results


def list_tables(
    page: int = 1,
    size: int = 20,
    datasource_id: Optional[int] = None,
    search: str = "",
    workspace_id: int = 0,
) -> dict:
    """List tables with metadata, paginated.

    Args:
        page: Page number (1-based)
        size: Page size
        datasource_id: Filter by datasource
        search: Search keyword for table name
        workspace_id: Workspace isolation

    Returns:
        dict with total and items
    """
    conditions = []
    params = []

    if workspace_id:
        conditions.append("workspace_id = %s")
        params.append(workspace_id)
    if datasource_id:
        conditions.append("datasource_id = %s")
        params.append(datasource_id)
    if search:
        conditions.append("(table_name LIKE %s OR table_comment LIKE %s)")
        params.extend([f"%{search}%", f"%{search}%"])

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    with DBConnection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS total FROM adh_table_info {where}", params)
            total = cur.fetchone()["total"]

            offset = (page - 1) * size
            cur.execute(
                f"SELECT id, table_name, table_comment, table_business_desc, keywords, "
                f"region_tag, domain_tag, is_active, datasource_id, sync_time "
                f"FROM adh_table_info {where} "
                f"ORDER BY table_name LIMIT %s OFFSET %s",
                params + [size, offset],
            )
            rows = cur.fetchall()
            for r in rows:
                if hasattr(r.get("sync_time"), "isoformat"):
                    r["sync_time"] = r["sync_time"].isoformat()

    return {"total": total, "items": rows}


def get_table_detail(table_name: str, workspace_id: int = 0) -> Optional[dict]:
    """Get table detail with columns.

    Args:
        table_name: Table name
        workspace_id: Workspace isolation

    Returns:
        dict with table info and columns, or None
    """
    with DBConnection() as conn:
        with conn.cursor() as cur:
            ws_cond = "AND workspace_id = %s" if workspace_id else ""
            ws_params = [workspace_id] if workspace_id else []

            # Get table info
            cur.execute(
                f"SELECT id, table_name, table_comment, table_business_desc, keywords, "
                f"region_tag, domain_tag, is_active, datasource_id, sync_time "
                f"FROM adh_table_info WHERE table_name = %s {ws_cond}",
                [table_name] + ws_params,
            )
            table = cur.fetchone()
            if not table:
                return None

            if hasattr(table.get("sync_time"), "isoformat"):
                table["sync_time"] = table["sync_time"].isoformat()

            # Get columns
            datasource_id = table.get("datasource_id", 0)
            cur.execute(
                "SELECT id, column_name, data_type, column_comment, business_desc, "
                "keywords, is_key, is_nullable, is_active "
                "FROM adh_column_metadata "
                "WHERE table_name = %s AND datasource_id = %s "
                "ORDER BY column_name",
                [table_name, datasource_id],
            )
            table["columns"] = cur.fetchall()

    return table
