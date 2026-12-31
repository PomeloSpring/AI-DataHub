"""Doris 湖仓 Catalog 实时元数据只读访问层（不建湖表业务主表、不回传内部 id/地址）。

为什么独立于此模块（用户口径：「怎么查到 adh 表了，应该在 doris 里面做文章把」）：
湖表（如 Paimon Catalog 下的表）物理真源在 Doris 的外部/内部 Catalog 里，平台不把它
物化成 `adh_table_info` 行，也不建 `adh_lake_*` 业务表；Chat 元数据浏览、`SELECT *`
列级策略展开、策略保存时的 Catalog 校验都直接读 Doris 实时元数据。

已实机核实的 Doris 4.0.3 行为（取证驱动，勿凭 MySQL 经验改写）：
- `SHOW CATALOGS` 列名为 `CatalogName` / `Type` / `IsCurrent` / `Comment` 等；绝不外发
  `CatalogId`、`ErrorMsg`、Catalog 连接属性（含 OSS endpoint/AK/SK 风险）。
- 外部 Catalog 的 `information_schema` 在 Doris 4.0.3 返回的是 Doris 自身系统表而不是
  Paimon 表目录，**禁止**用它列湖表；必须用 `SHOW DATABASES FROM catalog` 与
  `SHOW TABLES FROM catalog.db`。
- 单个外部库存在坏元数据表（如实测 `$null` 表）时 `SHOW TABLES` 会整库报错，调用方须
  **按库隔离**失败（显式标 `partial`/`error`），不得静默吞成空表清单，也不得一个坏库拖死全局。

安全口径（security-guardrails §7 / no-silent-degradation）：
- 所有抛出的 `LakeCatalogError` 文案都是固定中文业务文案（只含 catalog/库/表业务名），
  原始驱动报错只进 `logger`；本模块任何返回值不含 host/port/账号/连接串/密码/datasource_id。
- 这里只执行 `SHOW ...` 元数据语句，不读取业务数据行，因此不是取数旁路（与既有 ES
  catalog / information_schema 元数据读取同类）；调用方负责先做角色数据源授权裁决。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

# 元数据查询预算：Catalog/库/表浏览要交互响应，读超时给短一些（源 extra_config 仍可收紧 connect）
LAKE_METADATA_TIMEOUT_SEC = 15

_CACHE_LOCK = threading.Lock()
_CACHE: dict = {}  # key -> (expires_at, value)
_CATALOG_TTL_SEC = 30.0
_COLUMNS_TTL_SEC = 30.0


class LakeCatalogError(RuntimeError):
    """湖仓元数据读取失败的对外安全异常（str(exc) 可直接给业务层/LLM 看，不含连接细节）。"""

    def __init__(self, message: str, code: str = "LAKE_CATALOG_ERROR"):
        super().__init__(message)
        self.code = code


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _cache_get(key):
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item and item[0] > time.time():
            return item[1]
    return None


def _cache_set(key, value, ttl: float) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (time.time() + ttl, value)


def quote_ident(name: str) -> str:
    """反引号包裹标识符（内部反引号双写转义；拒绝空名与 NUL）。"""
    s = str(name or "").strip()
    if not s or "\x00" in s:
        raise ValueError("标识符不能为空")
    return "`" + s.replace("`", "``") + "`"


def clean_ident_part(part: str) -> str:
    """剥掉单段标识符外层的反引号/双引号（输入来自 sqlglot table_key 时已是净名，幂等）。"""
    s = str(part or "").strip()
    if len(s) >= 2 and s[0] in "`\"" and s[-1] == s[0]:
        inner = s[1:-1]
        quote = s[0]
        return inner.replace(quote * 2, quote)
    return s


def _doris_row(datasource_id: int) -> dict:
    from backend.common.db import get_datasource_by_id

    row = get_datasource_by_id(int(datasource_id or 0)) or {}
    if (row.get("db_type") or "").strip().lower() != "doris":
        raise LakeCatalogError(
            "湖仓 Catalog 元数据浏览仅支持 Doris 类型数据源，请通过 datasource 指定已授权的 Doris 数据源",
            code="NOT_DORIS",
        )
    return row


def _query_rows(datasource_id: int, sql: str, *, timeout_sec: int = LAKE_METADATA_TIMEOUT_SEC) -> list[dict]:
    """在目标 Doris 源上执行只读 SHOW 元数据语句并返回 dict 行（测试可替换本函数）。

    失败统一抛 `LakeCatalogError`（对外只给固定业务文案；原始报错只进服务端日志）。
    """
    from backend.common.db.datasource_db import (
        get_datasource_conn, resolve_timeouts,
    )

    row = _doris_row(datasource_id)
    conn = None
    try:
        connect_sec, read_sec = resolve_timeouts(row, timeout_sec=timeout_sec)
        conn = get_datasource_conn(
            row.get("db_type") or "doris",
            row["host"],
            row["port"],
            row.get("username") or "",
            row.get("password") or "",
            row.get("database_name") or None,
            read_timeout=read_sec,
            connect_timeout=connect_sec,
        )
        with conn.cursor() as cur:
            cur.execute(sql)
            return [dict(r) for r in (cur.fetchall() or [])]
    except LakeCatalogError:
        raise
    except Exception as exc:  # noqa: BLE001 — 原始驱动异常只进服务端日志（§7）
        logger.warning("[lake_catalog] Doris 元数据查询失败(ds=%s): %s", datasource_id, exc)
        raise LakeCatalogError(
            "Doris 元数据读取失败（连接超时或外部 Catalog 服务异常），请稍后重试或联系管理员查看服务端日志",
            code="QUERY_FAILED",
        ) from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _first_col(row: dict) -> str:
    for v in (row or {}).values():
        if v is not None:
            return str(v)
    return ""


def list_catalogs(datasource_id: int, *, use_cache: bool = True) -> list[dict]:
    """实时 Catalog 清单：``[{catalog, type, is_current}]``（不含 CatalogId/ErrorMsg/properties）。"""
    key = ("catalogs", int(datasource_id or 0))
    if use_cache:
        cached = _cache_get(key)
        if cached is not None:
            return [dict(x) for x in cached]
    rows = _query_rows(int(datasource_id), "SHOW CATALOGS")
    out: list[dict] = []
    for r in rows:
        name = str(r.get("CatalogName") or r.get("catalog_name") or "").strip()
        if not name:
            continue
        out.append({
            "catalog": name,
            "type": str(r.get("Type") or r.get("type") or ""),
            "is_current": r.get("IsCurrent") in (1, "1", True),
        })
    _cache_set(key, out, _CATALOG_TTL_SEC)
    return [dict(x) for x in out]


def catalog_names(datasource_id: int) -> set[str]:
    """当前 Doris 源可用的 catalog 名小写集合（含 `adh_catalogs` 已登记项与内建 `internal`）。

    永不抛异常：实时 `SHOW CATALOGS` 失败时回落到平台 `adh_catalogs` 登记 ∪ `{internal}`，
    宁可让未确认的外部 catalog 三段名走原有「跨源数据源名解析」再 fail-closed 拒绝，
    也不在治理解析里抛裸连接错误。供 `table_ref.resolve_table_ref` 高频调用。
    """
    names: set[str] = {"internal"}
    try:
        names.update(c["catalog"].strip().lower() for c in list_catalogs(datasource_id) if c.get("catalog"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[lake_catalog] SHOW CATALOGS 不可用，回落平台已登记 catalog(ds=%s): %s",
                       datasource_id, exc)
    try:
        from backend.common.db.metadata_db import get_metadata_conn
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT catalog_name FROM adh_catalogs WHERE datasource_id=%s AND is_active=1",
                    (int(datasource_id),),
                )
                for r in cur.fetchall() or []:
                    val = str((r or {}).get("catalog_name") or "").strip().lower()
                    if val:
                        names.add(val)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — adh_catalogs 未建/不可用时只靠实时与 internal
        logger.debug("[lake_catalog] adh_catalogs 读取跳过(ds=%s): %s", datasource_id, exc)
    return names


def list_databases(datasource_id: int, catalog: str) -> list[str]:
    """指定 Catalog 下的数据库名清单（不用外部 Catalog 的 information_schema）。"""
    cat = str(catalog or "").strip()
    if not cat:
        raise ValueError("catalog 不能为空")
    try:
        rows = _query_rows(int(datasource_id), f"SHOW DATABASES FROM {quote_ident(cat)}")
    except LakeCatalogError as exc:
        if exc.code == "QUERY_FAILED":
            raise LakeCatalogError(
                f"Catalog「{cat}」的库清单读取失败（外部 Catalog 连接异常或超时）",
                code="DATABASES_UNAVAILABLE",
            ) from exc
        raise
    out = sorted({name for name in (_first_col(r).strip() for r in rows) if name})
    return out


def list_tables(datasource_id: int, catalog: str, database: str) -> list[str]:
    """指定 ``catalog.database`` 下的表名清单；失败抛 `LakeCatalogError` 供调用方按库隔离。"""
    cat, db = str(catalog or "").strip(), str(database or "").strip()
    if not cat or not db:
        raise ValueError("catalog 与 database 不能为空")
    try:
        rows = _query_rows(int(datasource_id), f"SHOW TABLES FROM {quote_ident(cat)}.{quote_ident(db)}")
    except LakeCatalogError as exc:
        if exc.code == "QUERY_FAILED":
            raise LakeCatalogError(
                f"库「{cat}.{db}」的表清单读取失败（该库可能含元数据异常的外部表或 Catalog 响应超时）",
                code="TABLES_UNAVAILABLE",
            ) from exc
        raise
    return sorted({name for name in (_first_col(r).strip() for r in rows) if name})


def list_columns(datasource_id: int, database: str, table: str,
                 catalog: Optional[str] = None) -> list[dict]:
    """指定表的实时列清单：``[{name, type, nullable, comment}]``（`SHOW FULL COLUMNS`）。"""
    db, tbl = str(database or "").strip(), str(table or "").strip()
    cat = str(catalog or "").strip()
    if not tbl:
        raise ValueError("table 不能为空")
    target = f"{quote_ident(cat)}.{quote_ident(db)}.{quote_ident(tbl)}" if cat and db else (
        f"{quote_ident(db)}.{quote_ident(tbl)}" if db else quote_ident(tbl)
    )
    try:
        rows = _query_rows(int(datasource_id), f"SHOW FULL COLUMNS FROM {target}")
    except LakeCatalogError as exc:
        if exc.code == "QUERY_FAILED":
            label = f"{cat}.{db}.{tbl}" if cat else (f"{db}.{tbl}" if db else tbl)
            raise LakeCatalogError(
                f"表「{label}」的字段清单读取失败（表不存在、无访问权限或外部元数据异常）",
                code="COLUMNS_UNAVAILABLE",
            ) from exc
        raise
    out: list[dict] = []
    for r in rows:
        name = str(r.get("Field") or r.get("field") or "").strip()
        if not name:
            continue
        out.append({
            "name": name,
            "type": str(r.get("Type") or r.get("type") or ""),
            "nullable": r.get("Null") in ("YES", "yes", True, 1),
            "comment": str(r.get("Comment") or r.get("comment") or "")[:300],
        })
    return out


def get_column_names(datasource_id: int, table_ref: str) -> Optional[list[str]]:
    """供 `SELECT *` 列级策略展开用：按限定表引用实查有序列名，失败返回 None（不抛裸错、不猜列）。

    - `catalog.db.table`：按指定 catalog/库/表实查；
    - `db.table`：按当前连接 catalog（Doris 默认 internal）的 `db.table` 实查；
    - `table`：按数据源默认库实查。
    返回 None 时由 enforcer 回退到结果侧脱敏兜底（fail-safe 既有语义，并在 policies_applied 标注）。
    """
    ds_id = int(datasource_id or 0)
    if not ds_id:
        return None
    ref = str(table_ref or "").strip()
    if not ref:
        return None
    parts = [clean_ident_part(p) for p in ref.split(".")]
    parts = [p for p in parts if p]
    if not parts or len(parts) > 3:
        return None
    try:
        if len(parts) == 3:
            cat, db, tbl = parts
        elif len(parts) == 2:
            cat, db, tbl = None, parts[0], parts[1]
        else:
            cat, db, tbl = None, str(_doris_row(ds_id).get("database_name") or ""), parts[0]
        cols = list_columns(ds_id, db, tbl, catalog=cat)
    except Exception as exc:  # noqa: BLE001 — 供 enforcer * 展开兜底用，详情已在下层记日志
        logger.warning("[lake_catalog] 实时列清单不可用(ds=%s, ref=%s): %s", ds_id, ref, exc)
        return None
    names = [c["name"] for c in cols if c.get("name")]
    return names or None
