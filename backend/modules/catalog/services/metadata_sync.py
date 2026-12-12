"""
AI-DataHub Metadata Sync

Incremental sync of table info and column metadata from MySQL/Doris/SLS/ES,
covering both direct-connect datasources and remote_http (HTTP gateway) ones:
- direct mysql/doris → pymysql 直连 information_schema 探查
- remote_http → 网关 metadata 通道（partner_metadata_request，不持库凭据、禁直连）
- sls → PG 协议 information_schema；es → 索引别名 + _field_caps
- Table info → adh.adh_table_info (table_comment, business_desc, tags)
- Column metadata → adh.adh_column_metadata (column_comment, business_desc)

Preserves user-defined business_desc. Only updates rows where system fields have changed.

Usage: 由 MetadataService（POST /api/admin/sync/metadata[/columns]）按数据源调用。
"""

import re
import time as _time
from datetime import datetime

import pymysql

from backend.common.crypto import decrypt_password, is_encrypted
from backend.common.config import (
    METADATA_DB_HOST, METADATA_DB_PORT, METADATA_DB_USER,
    METADATA_DB_PASSWORD, METADATA_DB_DATABASE,
)
from backend.semantics.dialect import is_es_db_type  # ES 型判定单一入口（与执行分派同源）


# ---------------------------------------------------------------------------
# Region / Domain tag extraction
# ---------------------------------------------------------------------------

_REGION_SUFFIXES = {
    "_cn": "cn", "_en": "en", "_eu": "eu",
    "_jp": "jp", "_uk": "uk", "_us": "us",
}

_DOMAIN_PREFIX_RULES = [
    (r"^dim_case\b", "case"),
    (r"^t_equipment\b", "equipment"),
    (r"^dim_user\b", "user"),
    (r"^dwd_observability\b", "observability"),
    (r"^dwd_t_case\b", "case"),
    (r"^dim_hospital\b", "hospital"),
    (r"^dwd_\w+", "dwd"),
    (r"^ods_\w+", "ods"),
    (r"^adh_", "adh"),
]


def extract_region_tag(table_name: str) -> str:
    lower = table_name.lower()
    for suffix, tag in _REGION_SUFFIXES.items():
        if lower.endswith(suffix):
            return tag
    return "all"


def extract_domain_tag(table_name: str) -> str:
    """表名**前缀**启发式推断业务域（仅用于新建行的初始值）。

    局限：规则只认 dim_/dwd_/ods_/adh_ 前缀，对 `t_*` 这类业务表一条都不命中，
    全部回落 'other'。真正的业务域事实源是 `adh_tag_values` 的人工标注，
    由 `tags_service.derive_table_domain_tags` 派生回写 domain_tag。
    因此本函数的产出**不得覆盖已有行**（见 sync_tables 的变更判定）。
    """
    lower = table_name.lower()
    for pattern, domain in _DOMAIN_PREFIX_RULES:
        if re.match(pattern, lower):
            return domain
    return "other"


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _get_doris_conn(database=None):
    """连接元数据库（存放 adh_table_info / adh_column_metadata 等元数据表）。

    历史上此处读 DORIS_* 环境变量（默认 127.0.0.1:9030）；现统一以
    METADATA_DB_* 为唯一配置源（config.py 已将 DORIS_* 标记为 deprecated
    别名）。否则未配 DORIS_* 的部署会静默回落本地地址连不上，
    同步一行都写不进去且报错难以定位。
    """
    return pymysql.connect(
        host=METADATA_DB_HOST,
        port=METADATA_DB_PORT,
        user=METADATA_DB_USER,
        password=METADATA_DB_PASSWORD,
        database=database or METADATA_DB_DATABASE,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )


def _fetch_tables(conn, schema="alliedstar"):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT TABLE_NAME, TABLE_COMMENT FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'",
            (schema,),
        )
        return cur.fetchall()


def _fetch_columns(conn, table_name, schema="alliedstar"):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COLUMN_NAME, DATA_TYPE, COLUMN_COMMENT, COLUMN_KEY, IS_NULLABLE "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
            "ORDER BY ORDINAL_POSITION",
            (schema, table_name),
        )
        return cur.fetchall()


# ---------------------------------------------------------------------------
def _get_datasource_config(ds_id: int) -> dict:
    """Read datasource connection config from adh_datasources table.

    按连接模式返回两种形态：
    - direct → 直连参数（host/port/user/password…，密码解密供 pymysql）；
    - remote_http → {"connection_mode": "remote_http", "row": 原始行}，
      token 保持加密、由 partner_metadata_request 解密（与 RemoteHttpConnector
      同一口径），本函数不再为其提供直连参数。
    """
    conn = _get_doris_conn(METADATA_DB_DATABASE)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * "
                "FROM adh_datasources WHERE id = %s",
                (ds_id,),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Datasource {ds_id} not found")
            from backend.common.db.datasource_db import is_remote_http
            if is_remote_http(row):
                return {"db_type": row.get("db_type") or "mysql",
                        "connection_mode": "remote_http", "row": row}
            # Decrypt password if it's encrypted
            password = row["password"] or ""
            if password and is_encrypted(password):
                try:
                    password = decrypt_password(password)
                except ValueError as e:
                    print(f"[metadata_sync] WARNING: Failed to decrypt password for datasource {ds_id}: {e}")
            return {
                "db_type": row.get("db_type") or "mysql",
                "host": row["host"],
                "port": row["port"],
                "user": row["username"],
                "password": password,
                "database": row.get("database_name") or "alliedstar",
                "ssl": bool(row.get("ssl", 0)),
                "connection_mode": "direct",
            }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Sync logic — MySQL / Doris (information_schema)
# ---------------------------------------------------------------------------

def _apply_sync(ds_id: int, dst_conn, tables: list, fetch_columns) -> dict:
    """通用元数据回写（MySQL/Doris 与 SLS 共用）：diff adh_table_info / adh_column_metadata。

    tables: [{TABLE_NAME, TABLE_COMMENT}]；fetch_columns(table_name) -> [{COLUMN_NAME, DATA_TYPE,
    COLUMN_COMMENT, COLUMN_KEY, IS_NULLABLE}]。src_conn/dst_conn 生命周期由调用方
    （_sync_mysql_metadata / _sync_sls_metadata）负责，本函数只管回写 + commit/rollback。
    更新分支只用系统字段判变更、保留人工 business_desc 与派生 region_tag/domain_tag
    （同步不得覆盖人工标注——见 test_domain_tag_derivation）。

    Returns:
        {"tables_deleted": [表名...], "columns_deleted": n}——调用方据此触发血缘
        物理存在性对账（表在源上消失后，指向它的血缘链路必须同批收敛，否则
        LLM 下钻会拿到已经不存在的依赖）。
    """
    try:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # ── 1. Sync table info ──────────────────────────────────────────
        existing_tables = {}
        with dst_conn.cursor() as cur:
            cur.execute(
                "SELECT id, table_name, table_comment, table_business_desc, keywords, region_tag, domain_tag, is_active "
                "FROM adh_table_info WHERE datasource_id = %s",
                (ds_id,),
            )
            for row in cur.fetchall():
                existing_tables[row["table_name"]] = row

        fresh_table_names = set()
        tables_to_insert = []
        tables_to_update = []

        for tbl in tables:
            table_name = tbl["TABLE_NAME"]
            fresh_table_names.add(table_name)
            table_comment = tbl.get("TABLE_COMMENT", "") or ""
            region_tag = extract_region_tag(table_name)
            domain_tag = extract_domain_tag(table_name)

            old = existing_tables.get(table_name)
            if old is None:
                tables_to_insert.append({
                    "table_name": table_name,
                    "table_comment": table_comment,
                    "region_tag": region_tag,
                    "domain_tag": domain_tag,
                })
            else:
                # 只按表注释判变更；region_tag/domain_tag 不参与判定也不覆盖——
                # 它们是派生缓存(事实源 = adh_tag_values 人工标注)。元数据同步的
                # 表名启发式一旦写回就会冲掉人工标注(历史: 249 张表全 'other')。
                changed = (old.get("table_comment") or "") != table_comment
                if changed:
                    tables_to_update.append({
                        "id": old["id"],
                        "table_name": table_name,
                        "table_comment": table_comment,
                        "table_business_desc": old.get("table_business_desc") or "",
                        "keywords": old.get("keywords") or "",
                        # 保留已有值：同步不覆盖派生/人工标注
                        "region_tag": old.get("region_tag") or region_tag,
                        "domain_tag": old.get("domain_tag") or domain_tag,
                        "is_active": old.get("is_active", 1),
                    })

        tables_to_delete = set(existing_tables.keys()) - fresh_table_names

        with dst_conn.cursor() as cur:
            for tname in tables_to_delete:
                cur.execute("DELETE FROM adh_table_info WHERE table_name = %s AND datasource_id = %s", (tname, ds_id))

            for r in tables_to_update:
                cur.execute("DELETE FROM adh_table_info WHERE id = %s", (r["id"],))
                cur.execute(
                    "INSERT INTO adh_table_info "
                    "(id, datasource_id, table_name, table_comment, table_business_desc, keywords, region_tag, domain_tag, is_active, sync_time) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (r["id"], ds_id, r["table_name"], r["table_comment"], r["table_business_desc"],
                     r.get("keywords") or "", r["region_tag"], r["domain_tag"], r["is_active"], now),
                )

            for r in tables_to_insert:
                row_id = int(_time.time() * 1000000) + tables_to_insert.index(r)
                cur.execute(
                    "INSERT INTO adh_table_info "
                    "(id, datasource_id, table_name, table_comment, table_business_desc, keywords, region_tag, domain_tag, is_active, sync_time) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s)",
                    (row_id, ds_id, r["table_name"], r["table_comment"], "", "",
                     r["region_tag"], r["domain_tag"], now),
                )

        # ── 2. Sync column metadata ─────────────────────────────────────
        existing_cols = {}
        with dst_conn.cursor() as cur:
            cur.execute(
                "SELECT id, table_name, column_name, data_type, column_comment, business_desc, keywords, "
                "is_key, is_nullable, is_active "
                "FROM adh_column_metadata WHERE datasource_id = %s",
                (ds_id,),
            )
            for row in cur.fetchall():
                key = (row["table_name"], row["column_name"])
                existing_cols[key] = row

        fresh_col_keys = set()
        cols_to_insert = []
        cols_to_update = []

        for tbl in tables:
            table_name = tbl["TABLE_NAME"]
            columns = fetch_columns(table_name)
            for col in columns:
                col_name = col["COLUMN_NAME"]
                key = (table_name, col_name)
                fresh_col_keys.add(key)

                is_key = "true" if col["COLUMN_KEY"] == "PRI" else "false"
                col_comment = col.get("COLUMN_COMMENT", "") or ""
                data_type = col["DATA_TYPE"]
                is_nullable = col["IS_NULLABLE"]

                old = existing_cols.get(key)
                if old is None:
                    cols_to_insert.append({
                        "table_name": table_name,
                        "column_name": col_name,
                        "data_type": data_type,
                        "column_comment": col_comment,
                        "is_key": is_key,
                        "is_nullable": is_nullable,
                    })
                else:
                    changed = (
                        (old.get("data_type") or "") != data_type
                        or (old.get("column_comment") or "") != col_comment
                        or (old.get("is_key") or "") != is_key
                        or (old.get("is_nullable") or "") != is_nullable
                    )
                    if changed:
                        cols_to_update.append({
                            "id": old["id"],
                            "table_name": table_name,
                            "column_name": col_name,
                            "data_type": data_type,
                            "column_comment": col_comment,
                            "business_desc": old.get("business_desc") or "",
                            "keywords": old.get("keywords") or "",
                            "is_key": is_key,
                            "is_nullable": is_nullable,
                            "is_active": old.get("is_active", 1),
                        })

        cols_to_delete = set(existing_cols.keys()) - fresh_col_keys

        with dst_conn.cursor() as cur:
            for (tn, cn) in cols_to_delete:
                cur.execute(
                    "DELETE FROM adh_column_metadata WHERE table_name = %s AND column_name = %s AND datasource_id = %s",
                    (tn, cn, ds_id),
                )

            for r in cols_to_update:
                cur.execute("DELETE FROM adh_column_metadata WHERE id = %s", (r["id"],))
                cur.execute(
                    "INSERT INTO adh_column_metadata "
                    "(id, datasource_id, table_name, column_name, data_type, column_comment, "
                    "business_desc, keywords, is_key, is_nullable, is_active, sync_time) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (r["id"], ds_id, r["table_name"], r["column_name"], r["data_type"],
                     r["column_comment"], r["business_desc"], r.get("keywords") or "",
                     r["is_key"], r["is_nullable"], r["is_active"], now),
                )

            for r in cols_to_insert:
                row_id = int(_time.time() * 1000000) + cols_to_insert.index(r) + 500000
                cur.execute(
                    "INSERT INTO adh_column_metadata "
                    "(id, datasource_id, table_name, column_name, data_type, column_comment, "
                    "business_desc, keywords, is_key, is_nullable, is_active, sync_time) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s)",
                    (row_id, ds_id, r["table_name"], r["column_name"], r["data_type"],
                     r["column_comment"], "", "", r["is_key"], r["is_nullable"],
                     now),
                )

        dst_conn.commit()
        print(f"[metadata_sync] Done — "
              f"tables: {len(tables)} ({len(tables_to_insert)} new, {len(tables_to_update)} updated, {len(tables_to_delete)} deleted), "
              f"columns: {len(cols_to_insert)} new, {len(cols_to_update)} updated, {len(cols_to_delete)} deleted.")
        return {"tables_deleted": sorted(tables_to_delete),
                "columns_deleted": len(cols_to_delete)}
    except Exception as exc:
        dst_conn.rollback()
        print(f"[metadata_sync] ERROR: {exc}")
        raise


def _sync_mysql_metadata(ds_id: int, ds_config: dict) -> dict:
    """Full sync for MySQL/Doris datasources。

    direct → pymysql 直连 information_schema 探查 + 通用回写；
    remote_http → 网关 metadata 通道（逐表 list_columns，N+1 次 HTTP 往返）。
    """
    if ds_config.get("connection_mode") == "remote_http":
        return _sync_remote_metadata(ds_id, ds_config["row"])
    src_conn = pymysql.connect(
        host=ds_config["host"], port=ds_config["port"],
        user=ds_config["user"], password=ds_config["password"],
        database="information_schema",
        charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
    )
    dst_conn = _get_doris_conn(METADATA_DB_DATABASE)
    target_schema = ds_config["database"]
    try:
        tables = _fetch_tables(src_conn, target_schema)
        return _apply_sync(ds_id, dst_conn, tables,
                           lambda t: _fetch_columns(src_conn, t, target_schema))
    finally:
        src_conn.close()
        dst_conn.close()


# ---------------------------------------------------------------------------
# Sync logic — remote_http（HTTP 查询网关的 metadata 通道）
# ---------------------------------------------------------------------------
# remote_http 源不持有数据库凭证，禁止直连（联邦/写入的 require_direct_source 禁令
# 不变）；表/列结构来自网关 operation="metadata" 的结构化接口（契约见
# backend/common/partner_query.py:partner_metadata_request 与 mysql-mcp 侧计划）。
# 输出与 MySQL fetcher 同构（TABLE_NAME/…、COLUMN_NAME/… 键空间），复用
# _apply_sync/_apply_columns_sync 的 diff 回写与人工标注保留逻辑。
# 网关拒绝/不可达一律抛 PartnerQueryError 上抛（fail-loud），绝不回退直连或空表。

def _remote_fetch_tables(row: dict) -> list:
    from backend.common.partner_query import partner_metadata_request

    payload = partner_metadata_request(row, "list_tables")
    return [{"TABLE_NAME": t["name"], "TABLE_COMMENT": t.get("comment") or ""}
            for t in payload.get("tables") or []]


def _remote_fetch_columns(row: dict, table_name: str) -> list:
    from backend.common.partner_query import partner_metadata_request

    payload = partner_metadata_request(row, "list_columns", table=table_name)
    return [{"COLUMN_NAME": c["name"], "DATA_TYPE": c["type"],
             "COLUMN_COMMENT": c.get("comment") or "",
             "COLUMN_KEY": c.get("key") or "",
             "IS_NULLABLE": "YES" if c.get("nullable") else "NO"}
            for c in payload.get("columns") or []]


def _sync_remote_metadata(ds_id: int, row: dict) -> dict:
    """remote_http 源的整源元数据同步（网关 metadata 通道）。"""
    dst_conn = _get_doris_conn(METADATA_DB_DATABASE)
    try:
        tables = _remote_fetch_tables(row)
        if not tables:
            # 空清单在直连语义下=库真空（会删光登记）；对网关意味着默认库名配错或库真真空
            # （网关白名单为空=默认库全表，不再因"白名单没配对"产生空清单）。
            # 宁可拒收让用户去查网关配置，也不冒清空 catalog 的险。
            raise ValueError(
                "网关 metadata 通道未返回任何表：请确认远端库非空，"
                "且库名与网关侧登记的默认库一致")
        return _apply_sync(ds_id, dst_conn, tables,
                           lambda t: _remote_fetch_columns(row, t))
    finally:
        dst_conn.close()


def _sync_remote_table_columns(ds_id: int, row: dict, table_name: str) -> dict:
    """remote_http 源的单表列同步（网关 metadata 通道）。"""
    dst_conn = _get_doris_conn(METADATA_DB_DATABASE)
    try:
        columns = _remote_fetch_columns(row, table_name)
        return _apply_columns_sync(ds_id, dst_conn, table_name, columns)
    finally:
        dst_conn.close()


# ---------------------------------------------------------------------------
# Sync logic — SLS（阿里云日志服务，PG 协议接入）
# ---------------------------------------------------------------------------
# SLS 的 PG 端点支持 information_schema（官方文档"查询元数据"），但 LogStore 映射在
# 同名 project 的 schema 下，且不填 table_catalog / 不支持 ::regclass/obj_description/
# ordinal_position。故 SLS 专用 fetcher 只用文档保证的字段，输出与 MySQL 同构的
# {TABLE_NAME/TABLE_COMMENT} / {COLUMN_NAME/DATA_TYPE/COLUMN_COMMENT/COLUMN_KEY/IS_NULLABLE}，
# 以复用 _apply_sync（含 tag/business_desc 保留）。SLS 不支持主键 → COLUMN_KEY 恒 ''。

def _fetch_tables_sls(conn, project_schema: str) -> list:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name AS \"TABLE_NAME\", '' AS \"TABLE_COMMENT\" "
            "FROM information_schema.tables WHERE table_schema = %s ORDER BY table_name",
            (project_schema,),
        )
        return [dict(r) for r in (cur.fetchall() or [])]


def _fetch_columns_sls(conn, table_name: str, project_schema: str = None) -> list:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name AS \"COLUMN_NAME\", data_type AS \"DATA_TYPE\", "
            "'' AS \"COLUMN_COMMENT\", '' AS \"COLUMN_KEY\", 'YES' AS \"IS_NULLABLE\" "
            "FROM information_schema.columns WHERE table_name = %s ORDER BY column_name",
            (table_name,),
        )
        return [dict(r) for r in (cur.fetchall() or [])]


def _open_sls_conn(ds_config: dict):
    """SLS 走 psycopg2（simple 协议，客户端参数插值），复用 datasource_db PG 工厂。"""
    from backend.common.db.datasource_db import get_datasource_conn

    return get_datasource_conn(
        "sls", ds_config["host"], ds_config["port"],
        ds_config["user"], ds_config["password"], ds_config["database"],
        ssl=bool(ds_config.get("ssl", False)),
    )


def _sync_sls_metadata(ds_id: int, ds_config: dict) -> dict:
    """Full sync for SLS（PG 协议）datasources：LogStore→表、字段→列元数据。"""
    src_conn = _open_sls_conn(ds_config)
    dst_conn = _get_doris_conn(METADATA_DB_DATABASE)
    project_schema = ds_config["database"]
    try:
        tables = _fetch_tables_sls(src_conn, project_schema)
        return _apply_sync(ds_id, dst_conn, tables,
                           lambda t: _fetch_columns_sls(src_conn, t, project_schema))
    finally:
        src_conn.close()
        dst_conn.close()


def _sync_es_metadata(ds_id: int) -> dict:
    """ES 型数据源的元数据同步：表 = 已登记索引别名，列 = `_field_caps` 字段并集。

    口径与拍板一致（2026-11-13）：**取并集**、不逐索引展开、不统计索引数量。
    表名写成别名是故意与行级策略/敏感字段登记的键空间对齐（同一个逻辑表在 ES 与
    MySQL 两个通道用同一个名字治理）；`t-别名*` 模式写法在取数侧由 `es_alias_of` 归一。
    字段清单直接复用 `datasource_service` 的 ES 分支，不开第二套口径。
    """
    from backend.modules.catalog.services.datasource_service import es_column_list, es_table_list

    ds = {"id": ds_id}
    tables = es_table_list(ds)
    dst_conn = _get_doris_conn(METADATA_DB_DATABASE)
    try:
        return _apply_sync(ds_id, dst_conn, tables, lambda t: es_column_list(ds, t))
    finally:
        dst_conn.close()


def _sync_es_table_columns(ds_id: int, table_name: str) -> dict:
    """单个别名的列元数据同步（与全量同步共用 `es_column_list`）。"""
    from backend.modules.catalog.services.datasource_service import es_column_list

    columns = es_column_list({"id": ds_id}, table_name)
    dst_conn = _get_doris_conn(METADATA_DB_DATABASE)
    try:
        return _apply_columns_sync(ds_id, dst_conn, table_name, columns)
    finally:
        dst_conn.close()


def sync_metadata(ds_id: int = 0) -> dict:
    """Incremental sync: sync table info and column metadata.

    Dispatches by datasource type: mysql/doris → 直连 information_schema(pymysql)
    或 remote_http 网关 metadata 通道; sls → PG 协议 information_schema(psycopg2);
    es → 索引别名 + `_field_caps` 并集。
    其余类型 fail-loud 报错（不给默认方言去探）。

    表在源上消失时同批触发血缘物理存在性对账（`prune_missing_table_lineage`）：
    catalog 删行的同时，指向它的血缘链路必须一起收，否则 LLM 会把已删除的
    表当成仍然有效的依赖。血缘是派生视图，对账失败只告警不回滚元数据同步，
    但必须显式记录（不静默）。
    """
    if not ds_id:
        raise ValueError("datasource_id is required")

    ds_config = _get_datasource_config(ds_id)
    db_type = ds_config["db_type"]

    if db_type in ("mysql", "doris"):
        summary = _sync_mysql_metadata(ds_id, ds_config)
    elif db_type == "sls":
        summary = _sync_sls_metadata(ds_id, ds_config)
    elif is_es_db_type(db_type):
        summary = _sync_es_metadata(ds_id)
    else:
        raise ValueError(f"暂不支持从 {db_type} 类型数据源同步元数据")
    _reconcile_lineage_after_drop(summary)
    return summary or {}


def _reconcile_lineage_after_drop(summary: dict) -> None:
    """表在源上消失后收敛血缘（派生视图，失败不得阻断元数据同步主链路）。"""
    dropped = (summary or {}).get("tables_deleted") or []
    if not dropped:
        return
    try:
        from backend.modules.gov.services.lineage_service import (
            prune_missing_table_lineage)
        res = prune_missing_table_lineage(0, dry_run=False)
        print(f"[metadata_sync] 血缘对账：源上消失 {len(dropped)} 张表 "
              f"({', '.join(dropped[:5])}{'…' if len(dropped) > 5 else ''})，"
              f"清理表节点 {res.get('nodes_deleted', 0)} 个 / 边 {res.get('edges_deleted', 0)} 条，"
              f"未决缺口 {res.get('gap_count', 0)} 条")
    except Exception as exc:  # noqa: BLE001 — 派生视图失败不得回滚事实源同步
        print(f"[metadata_sync] WARN 血缘对账失败（元数据已同步，"
              f"血缘待下次重建收敛）: {exc}")


def sync_table_columns(ds_id: int, table_name: str) -> dict:
    """Sync column metadata for a single table.

    Dispatches by datasource type (mysql/doris 与 sls)。Returns a summary dict
    with counts of inserted/updated/deleted columns.
    """
    if not ds_id:
        raise ValueError("datasource_id is required")
    if not table_name:
        raise ValueError("table_name is required")

    ds_config = _get_datasource_config(ds_id)
    db_type = ds_config["db_type"]

    if db_type in ("mysql", "doris"):
        return _sync_mysql_table_columns(ds_id, ds_config, table_name)
    elif db_type == "sls":
        return _sync_sls_table_columns(ds_id, ds_config, table_name)
    elif is_es_db_type(db_type):
        return _sync_es_table_columns(ds_id, table_name)
    else:
        raise ValueError(f"暂不支持从 {db_type} 类型数据源同步元数据")


# ---------------------------------------------------------------------------
# Sync logic — Table Relations (Foreign Keys)
# ---------------------------------------------------------------------------
# 网关 metadata 契约只含表/列枚举，不含外键（KEY_COLUMN_USAGE）——表关系自动同步
# 仍仅支持直连 MySQL/Doris，remote_http 显式拒绝而非静默跳过。

def _fetch_foreign_keys(conn, schema: str) -> list:
    """Fetch foreign key relationships from MySQL information_schema.

    Returns list of dicts with keys: source_table, source_column,
    target_table (referenced table), target_column (referenced column).
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT TABLE_NAME AS source_table, COLUMN_NAME AS source_column, "
            "REFERENCED_TABLE_NAME AS target_table, REFERENCED_COLUMN_NAME AS target_column "
            "FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION",
            (schema,),
        )
        return cur.fetchall()


def sync_table_relations(ds_id: int) -> dict:
    """Sync table relations (foreign keys) from MySQL/Doris datasource.

    Reads foreign keys from information_schema.KEY_COLUMN_USAGE,
    writes to adh_table_relations with embeddings.
    Returns summary dict with inserted/updated/deleted counts.
    """
    if not ds_id:
        raise ValueError("datasource_id is required")

    ds_config = _get_datasource_config(ds_id)
    db_type = ds_config["db_type"]

    if ds_config.get("connection_mode") == "remote_http":
        raise ValueError("表关联关系自动同步仅支持直连 MySQL/Doris 数据源"
                         "（网关 metadata 契约未含外键枚举）")
    if db_type not in ("mysql", "doris"):
        raise ValueError(f"表关联关系自动同步暂仅支持 MySQL/Doris 数据源，当前类型: {db_type}")

    src_conn = pymysql.connect(
        host=ds_config["host"], port=ds_config["port"],
        user=ds_config["user"], password=ds_config["password"],
        database="information_schema",
        charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
    )
    dst_conn = _get_doris_conn(METADATA_DB_DATABASE)
    target_schema = ds_config["database"]

    try:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 1. Fetch foreign keys from source
        foreign_keys = _fetch_foreign_keys(src_conn, target_schema)

        # 2. Get existing relations
        existing = {}
        with dst_conn.cursor() as cur:
            cur.execute(
                "SELECT id, source_table, source_column, target_table, target_column, "
                "relation_type, join_type, description, is_active "
                "FROM adh_table_relations WHERE datasource_id = %s",
                (ds_id,),
            )
            for row in cur.fetchall():
                key = (row["source_table"], row["source_column"],
                       row["target_table"], row["target_column"])
                existing[key] = row

        fresh_keys = set()
        to_insert = []
        to_update = []

        for fk in foreign_keys:
            key = (fk["source_table"], fk["source_column"],
                   fk["target_table"], fk["target_column"])
            fresh_keys.add(key)

            old = existing.get(key)
            if old is None:
                to_insert.append(fk)
            # If already exists, no update needed (FK metadata is static)

        to_delete_keys = set(existing.keys()) - fresh_keys

        with dst_conn.cursor() as cur:
            for key in to_delete_keys:
                cur.execute(
                    "DELETE FROM adh_table_relations "
                    "WHERE source_table = %s AND source_column = %s "
                    "AND target_table = %s AND target_column = %s AND datasource_id = %s",
                    (*key, ds_id),
                )

            for idx, fk in enumerate(to_insert):
                row_id = int(_time.time() * 1000000) + idx
                description = f"{fk['source_table']}.{fk['source_column']} 关联 {fk['target_table']}.{fk['target_column']}"
                cur.execute(
                    "INSERT INTO adh_table_relations "
                    "(id, datasource_id, source_table, source_column, target_table, target_column, "
                    "relation_type, join_type, description, is_active, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s)",
                    (row_id, ds_id, fk["source_table"], fk["source_column"],
                     fk["target_table"], fk["target_column"], "1:N", "INNER",
                     description, now, now),
                )

        dst_conn.commit()
        result = {
            "inserted": len(to_insert),
            "updated": len(to_update),
            "deleted": len(to_delete_keys),
        }
        print(f"[metadata_sync:relations] Done — "
              f"foreign_keys: {len(foreign_keys)}, "
              f"inserted: {result['inserted']}, updated: {result['updated']}, deleted: {result['deleted']}")
        return result
    except Exception as exc:
        dst_conn.rollback()
        print(f"[metadata_sync:relations] ERROR: {exc}")
        raise
    finally:
        src_conn.close()
        dst_conn.close()


def _apply_columns_sync(ds_id: int, dst_conn, table_name: str, columns: list) -> dict:
    """单表列元数据通用回写（MySQL/Doris 与 SLS 共用）；返回 summary dict。

    columns: [{COLUMN_NAME, DATA_TYPE, COLUMN_COMMENT, COLUMN_KEY, IS_NULLABLE}]；
    dst_conn 生命周期由调用方负责，本函数只管回写 + commit/rollback（保留人工 business_desc）。
    """
    try:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if not columns:
            raise ValueError(f"表 '{table_name}' 在数据源中不存在或无字段")

        existing_cols = {}
        with dst_conn.cursor() as cur:
            cur.execute(
                "SELECT id, table_name, column_name, data_type, column_comment, business_desc, "
                "is_key, is_nullable, is_active "
                "FROM adh_column_metadata WHERE datasource_id = %s AND table_name = %s",
                (ds_id, table_name),
            )
            for row in cur.fetchall():
                existing_cols[row["column_name"]] = row

        fresh_col_names = set()
        cols_to_insert = []
        cols_to_update = []

        for col in columns:
            col_name = col["COLUMN_NAME"]
            fresh_col_names.add(col_name)

            is_key = "true" if col["COLUMN_KEY"] == "PRI" else "false"
            col_comment = col.get("COLUMN_COMMENT", "") or ""
            data_type = col["DATA_TYPE"]
            is_nullable = col["IS_NULLABLE"]

            old = existing_cols.get(col_name)
            if old is None:
                cols_to_insert.append({
                    "table_name": table_name,
                    "column_name": col_name,
                    "data_type": data_type,
                    "column_comment": col_comment,
                    "is_key": is_key,
                    "is_nullable": is_nullable,
                })
            else:
                changed = (
                    (old.get("data_type") or "") != data_type
                    or (old.get("column_comment") or "") != col_comment
                    or (old.get("is_key") or "") != is_key
                    or (old.get("is_nullable") or "") != is_nullable
                )
                if changed:
                    cols_to_update.append({
                        "id": old["id"],
                        "table_name": table_name,
                        "column_name": col_name,
                        "data_type": data_type,
                        "column_comment": col_comment,
                        "business_desc": old.get("business_desc") or "",
                        "is_key": is_key,
                        "is_nullable": is_nullable,
                        "is_active": old.get("is_active", 1),
                    })

        cols_to_delete = set(existing_cols.keys()) - fresh_col_names

        with dst_conn.cursor() as cur:
            # 0. 兜底登记表行：单表列同步过去只写列，表行只能靠「整源全量同步」产生
            #    —— 新落地的物化目标表因此「有列无表」：adh_table_info 查不到它，
            #    search_metadata / 资产目录 / 血缘列级全都看不见（历史缺陷）。
            #    这里只补缺失行并推进 sync_time；已存在时**不覆盖** table_comment /
            #    table_business_desc / keywords / region_tag / domain_tag（人工标注与
            #    派生缓存的事实源不是元数据同步）。
            cur.execute(
                "SELECT id FROM adh_table_info WHERE datasource_id = %s AND table_name = %s",
                (ds_id, table_name),
            )
            _tbl_row = cur.fetchone()
            if _tbl_row is None:
                cur.execute(
                    "INSERT INTO adh_table_info "
                    "(id, datasource_id, table_name, table_comment, table_business_desc, "
                    " keywords, region_tag, domain_tag, is_active, sync_time) "
                    "VALUES (%s, %s, %s, '', '', '', %s, %s, 1, %s)",
                    (int(_time.time() * 1000000) + 800000, ds_id, table_name,
                     extract_region_tag(table_name), extract_domain_tag(table_name), now),
                )
            else:
                cur.execute("UPDATE adh_table_info SET sync_time = %s WHERE id = %s",
                            (now, _tbl_row["id"]))

            for cn in cols_to_delete:
                cur.execute(
                    "DELETE FROM adh_column_metadata WHERE table_name = %s AND column_name = %s AND datasource_id = %s",
                    (table_name, cn, ds_id),
                )

            for r in cols_to_update:
                cur.execute("DELETE FROM adh_column_metadata WHERE id = %s", (r["id"],))
                cur.execute(
                    "INSERT INTO adh_column_metadata "
                    "(id, datasource_id, table_name, column_name, data_type, column_comment, "
                    "business_desc, keywords, is_key, is_nullable, is_active, sync_time) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (r["id"], ds_id, r["table_name"], r["column_name"], r["data_type"],
                     r["column_comment"], r["business_desc"], r.get("keywords") or "",
                     r["is_key"], r["is_nullable"], r["is_active"], now),
                )

            for idx, r in enumerate(cols_to_insert):
                row_id = int(_time.time() * 1000000) + idx + 500000
                cur.execute(
                    "INSERT INTO adh_column_metadata "
                    "(id, datasource_id, table_name, column_name, data_type, column_comment, "
                    "business_desc, keywords, is_key, is_nullable, is_active, sync_time) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s)",
                    (row_id, ds_id, r["table_name"], r["column_name"], r["data_type"],
                     r["column_comment"], "", "", r["is_key"], r["is_nullable"],
                     now),
                )

        dst_conn.commit()
        return {
            "table_name": table_name,
            "total_columns": len(columns),
            "inserted": len(cols_to_insert),
            "updated": len(cols_to_update),
            "deleted": len(cols_to_delete),
        }
    except Exception as exc:
        dst_conn.rollback()
        raise


def _sync_mysql_table_columns(ds_id: int, ds_config: dict, table_name: str) -> dict:
    """Sync column metadata for a single MySQL/Doris table（remote_http 走网关 metadata 通道）。"""
    if ds_config.get("connection_mode") == "remote_http":
        return _sync_remote_table_columns(ds_id, ds_config["row"], table_name)
    src_conn = pymysql.connect(
        host=ds_config["host"], port=ds_config["port"],
        user=ds_config["user"], password=ds_config["password"],
        database="information_schema",
        charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
    )
    dst_conn = _get_doris_conn(METADATA_DB_DATABASE)
    target_schema = ds_config["database"]
    try:
        columns = _fetch_columns(src_conn, table_name, target_schema)
        return _apply_columns_sync(ds_id, dst_conn, table_name, columns)
    finally:
        src_conn.close()
        dst_conn.close()


def _sync_sls_table_columns(ds_id: int, ds_config: dict, table_name: str) -> dict:
    """Sync column metadata for a single SLS（PG 协议）表/LogStore。"""
    src_conn = _open_sls_conn(ds_config)
    dst_conn = _get_doris_conn(METADATA_DB_DATABASE)
    project_schema = ds_config["database"]
    try:
        columns = _fetch_columns_sls(src_conn, table_name, project_schema)
        return _apply_columns_sync(ds_id, dst_conn, table_name, columns)
    finally:
        src_conn.close()
        dst_conn.close()


if __name__ == "__main__":
    sync_metadata()
