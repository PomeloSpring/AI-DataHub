"""业务术语服务 — 管理 adh_business_terms 表的 CRUD 操作，支持图谱同步。"""

import logging
import time as _time
from contextlib import contextmanager
from datetime import datetime
from typing import Optional

from backend.common.db.metadata_db import get_metadata_conn

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@contextmanager
def _write_connection(connection=None):
    """复用调用方事务；自有连接仍由 DBConnection 提交/回滚。"""
    if connection is not None:
        yield connection
        return
    from backend.common.db import DBConnection
    with DBConnection() as conn:
        yield conn


def _clear_term_cache(datasource_id: int) -> None:
    """术语缓存是读侧旁路；失效失败只告警，不掩盖已提交的写入。"""
    try:
        from backend.modules.mind.rag.terminology_manager import clear_cache
        clear_cache(int(datasource_id or 0))
    except Exception as exc:  # noqa: BLE001
        logger.warning("术语缓存失效失败: %s", exc)


def _emit_graph_sync(event_type: str, data: dict):
    """向图谱同步服务发送事件（非关键路径，失败不影响主流程）。"""
    try:
        from backend.modules.semhub.graph.graph_sync_service import get_graph_sync_service, SyncEventType
        import asyncio
        sync_service = get_graph_sync_service()
        asyncio.create_task(sync_service.emit_event(
            SyncEventType(event_type), data,
        ))
    except Exception as e:
        logger.warning("图谱同步失败（非关键）: %s", e)


class TermService:
    """业务术语服务 — 管理业务术语的增删改查及图谱同步。"""

    @staticmethod
    def list_terms(page: int = 1, size: int = 50, search: str = "",
                   datasource_id: Optional[int] = None,
                   include_inactive: bool = False) -> dict:
        """分页查询业务术语（默认只查 is_active=1 生效行；管理端显式传 include_inactive=True）。"""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                conditions = []
                params = []
                if not include_inactive:
                    conditions.append("is_active = 1")
                if datasource_id:
                    conditions.append("(datasource_id = %s OR datasource_id = 0)")
                    params.append(datasource_id)
                if search:
                    conditions.append("(term_cn LIKE %s OR term_en LIKE %s OR term_aliases LIKE %s)")
                    params.extend([f"%{search}%", f"%{search}%", f"%{search}%"])
                where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

                cur.execute(f"SELECT COUNT(*) AS total FROM adh_business_terms {where}", params)
                total = cur.fetchone()["total"]

                offset = (page - 1) * size
                cur.execute(
                    f"SELECT id, term_cn, term_en, term_aliases, term_type, "
                    f"target_table, target_column, calculation, description, usage_count, "
                    f"is_active, created_at, updated_at "
                    f"FROM adh_business_terms {where} "
                    f"ORDER BY usage_count DESC, term_cn LIMIT %s OFFSET %s",
                    params + [size, offset],
                )
                rows = cur.fetchall()
                for r in rows:
                    for k in ("created_at", "updated_at"):
                        if hasattr(r.get(k), "isoformat"):
                            r[k] = r[k].isoformat()
                return {"total": total, "items": rows}
        finally:
            conn.close()

    @staticmethod
    def search_terms(keywords: list, size: int = 60,
                     datasource_id: Optional[int] = None,
                     include_inactive: bool = False) -> dict:
        """多关键词**一次查询**：每词一组 LIKE(term_cn/term_en/term_aliases)，词间 OR。

        存量的 list_terms 只接一个 search 串，调用方要查 N 个词就得跑 N 次
        （= N 次元库建连 + 2N 条 SQL）；本方法把它压成 1 次建连 + 1 条 SQL。
        判定口径与 list_terms 逐项一致（同一张表、同样三段 LIKE、同排序），只是多给
        每行标 matched_keywords，让调用方知道哪个词命中了什么（0 命中词不假装有结果）。
        """
        words: list[str] = []
        for w in (keywords or []):
            w = str(w or "").strip()
            if w and w not in words:
                words.append(w)
        if not words:
            return {"total": 0, "items": [], "queried_keywords": []}
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                conditions: list[str] = []
                params: list = []
                if not include_inactive:
                    conditions.append("is_active = 1")
                if datasource_id:
                    conditions.append("(datasource_id = %s OR datasource_id = 0)")
                    params.append(datasource_id)
                groups = []
                for w in words:
                    groups.append("(term_cn LIKE %s OR term_en LIKE %s OR term_aliases LIKE %s)")
                    params.extend([f"%{w}%"] * 3)
                conditions.append("(" + " OR ".join(groups) + ")")
                where = f"WHERE {' AND '.join(conditions)}"
                cur.execute(
                    f"SELECT id, term_cn, term_en, term_aliases, term_type, "
                    f"target_table, target_column, calculation, description, usage_count, "
                    f"is_active, created_at, updated_at "
                    f"FROM adh_business_terms {where} "
                    f"ORDER BY usage_count DESC, term_cn LIMIT %s",
                    params + [size],
                )
                rows = cur.fetchall()
                for r in rows:
                    for k in ("created_at", "updated_at"):
                        if hasattr(r.get(k), "isoformat"):
                            r[k] = r[k].isoformat()
                    # 命中词标注在 Python 侧比对（与 LIKE '%w%' 同语义），不额外查库
                    r["matched_keywords"] = [
                        w for w in words
                        if w in str(r.get("term_cn") or "") or w in str(r.get("term_en") or "")
                        or w in str(r.get("term_aliases") or "")]
                return {"total": len(rows), "items": rows, "queried_keywords": words}
        finally:
            conn.close()

    @staticmethod
    def get_term(row_id: int) -> Optional[dict]:
        """获取单条业务术语。"""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, term_cn, term_en, term_aliases, term_type, "
                    "target_table, target_column, calculation, description, usage_count, "
                    "is_active, created_at, updated_at "
                    "FROM adh_business_terms WHERE id = %s", (row_id,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                for k in ("created_at", "updated_at"):
                    if hasattr(row.get(k), "isoformat"):
                        row[k] = row[k].isoformat()
                return row
        finally:
            conn.close()

    @staticmethod
    def create_term(data: dict, *, connection=None, return_existing: bool = False) -> dict:
        """创建业务术语；同名术语按数据源分桶，决策服务可复用同一事务。"""
        datasource_id = int(data.get("datasource_id") or 0)
        with _write_connection(connection) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM adh_business_terms "
                    "WHERE term_cn = %s AND COALESCE(datasource_id, 0) = %s LIMIT 1",
                    (data["term_cn"], datasource_id))
                existing = cur.fetchone()
                if existing:
                    if return_existing:
                        return {"success": True, "id": int(existing["id"]), "created": False}
                    return {"success": False, "id": int(existing["id"]),
                            "message": f"术语 '{data['term_cn']}' 已存在"}

                now = _now()
                row_id = int(_time.time() * 1000000)
                cur.execute(
                    "INSERT INTO adh_business_terms "
                    "(id, term_cn, term_en, term_aliases, term_type, "
                    "target_table, target_column, calculation, description, "
                    "usage_count, is_active, created_at, updated_at, datasource_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 1, %s, %s, %s)",
                    (row_id, data["term_cn"], data.get("term_en") or "", data.get("term_aliases") or "",
                     data.get("term_type", "dimension"), data.get("target_table") or "", data.get("target_column") or "",
                     data.get("calculation") or "", data.get("description") or "", now, now, datasource_id),
                )

        if connection is None:
            _clear_term_cache(datasource_id)
            _emit_graph_sync("term_created", {
                "term_cn": data["term_cn"],
                "term_en": data.get("term_en"),
                "term_aliases": data.get("term_aliases"),
                "target_table": data.get("target_table"),
                "target_column": data.get("target_column"),
                "calculation": data.get("calculation"),
                "description": data.get("description"),
            })
        return {"success": True, "id": row_id, "created": True}

    @staticmethod
    def update_term(row_id: int, data: dict, *, connection=None) -> dict:
        """更新业务术语；保留数据源归属与创建时间，缓存/图谱在提交后处理。"""
        with _write_connection(connection) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT term_cn, term_en, term_aliases, term_type, "
                    "target_table, target_column, calculation, description, usage_count, is_active, "
                    "created_at, COALESCE(datasource_id, 0) AS datasource_id "
                    "FROM adh_business_terms WHERE id = %s", (row_id,),
                )
                row = cur.fetchone()
                if not row:
                    return {"success": False, "message": "术语不存在"}

                # 合并更新
                fields = {}
                for f in ("term_cn", "term_en", "term_aliases", "term_type",
                           "target_table", "target_column", "calculation", "description"):
                    val = data.get(f)
                    if val is not None:
                        fields[f] = val
                    else:
                        fields[f] = row[f] or ""

                now = _now()

                # Doris DUPLICATE KEY 表不支持 UPDATE，使用 DELETE + INSERT
                cur.execute("DELETE FROM adh_business_terms WHERE id = %s", (row_id,))
                cur.execute(
                    "INSERT INTO adh_business_terms "
                    "(id, term_cn, term_en, term_aliases, term_type, "
                    "target_table, target_column, calculation, description, "
                    "usage_count, is_active, created_at, updated_at, datasource_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (row_id, fields["term_cn"], fields["term_en"], fields["term_aliases"],
                     fields["term_type"], fields["target_table"], fields["target_column"],
                     fields["calculation"], fields["description"],
                     row.get("usage_count", 0), row.get("is_active", 1),
                     row.get("created_at") or now, now, int(row.get("datasource_id") or 0)),
                )
        if connection is None:
            _clear_term_cache(int(row.get("datasource_id") or 0))
        return {"success": True}

    @staticmethod
    def delete_term(row_id: int) -> dict:
        """删除业务术语。"""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                # 先获取术语信息用于图谱同步
                cur.execute("SELECT term_cn, COALESCE(datasource_id, 0) AS datasource_id "
                            "FROM adh_business_terms WHERE id = %s", (row_id,))
                term = cur.fetchone()

                cur.execute("DELETE FROM adh_business_terms WHERE id = %s", (row_id,))
            conn.commit()
            if term:
                _clear_term_cache(int(term.get("datasource_id") or 0))
                _emit_graph_sync("term_deleted", {"term_cn": term["term_cn"]})

            return {"success": True}
        finally:
            conn.close()

    @staticmethod
    def toggle_term(row_id: int) -> dict:
        """切换业务术语的启用/禁用状态。"""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                # 获取当前 is_active 值
                cur.execute("SELECT is_active FROM adh_business_terms WHERE id = %s", (row_id,))
                row = cur.fetchone()
                if not row:
                    return {"success": False, "message": "术语不存在"}

                # 切换：NULL 或 1 -> 0，否则 -> 1
                current = row.get("is_active")
                new_val = 0 if (current is None or current == 1) else 1

                # 获取完整行数据
                cur.execute(
                    "SELECT id, term_cn, term_en, term_aliases, term_type, "
                    "target_table, target_column, calculation, description, usage_count, "
                    "created_at, updated_at, datasource_id "
                    "FROM adh_business_terms WHERE id = %s", (row_id,),
                )
                full_row = cur.fetchone()

                cur.execute("DELETE FROM adh_business_terms WHERE id = %s", (row_id,))

                now = _now()

                cur.execute(
                    "INSERT INTO adh_business_terms "
                    "(id, term_cn, term_en, term_aliases, term_type, "
                    "target_table, target_column, calculation, description, "
                    "usage_count, is_active, created_at, updated_at, datasource_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (row_id, full_row["term_cn"], full_row.get("term_en") or "",
                     full_row.get("term_aliases") or "", full_row.get("term_type") or "",
                     full_row.get("target_table") or "", full_row.get("target_column") or "",
                     full_row.get("calculation") or "", full_row.get("description") or "",
                     full_row.get("usage_count") or 0, new_val,
                     full_row.get("created_at") or now, now,
                     full_row.get("datasource_id") or 0),
                )
            conn.commit()
            _clear_term_cache(int(full_row.get("datasource_id") or 0))
            return {"success": True, "is_active": new_val}
        finally:
            conn.close()
