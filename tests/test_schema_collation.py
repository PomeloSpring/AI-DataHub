"""库级排序规则一致性门禁（防 unicode_ci / 0900_ai_ci 再次混排）。

锁住的行为（迁移 docker/mysql/collation_unify_migration.sql + init.sql 建库声明）:
1. 目标口径 = utf8mb4_0900_ai_ci（MySQL 8 默认；init.sql 以此为库默认，建表不写 COLLATE 跟随）；
2. 每张基础表的 TABLE_COLLATION 必须等于库默认 collation——表级与库级不一致即漂移；
3. 文本列的 COLLATION_NAME 必须等于库默认，唯一例外是显式列在 BIN_ALLOWLIST 里的
   按字节比较列（业务 ID 需要区分大小写，必须保持 *_bin）。

为什么必须把门禁做在库里而不是只改每个 SQL：
   两族并存时，跨族表按字符串关联报 1267 Illegal mix of collations，UNION 混合报 1271，
   这类错误只在真库出现（桩库跳过 SQL 语义校验），且历史上 adh_business_terms 就是
   「表默认被改成 0900、文本列仍 unicode」的半截混合体，直接打挂 /api/metrics/asset-pool。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from backend.common.db.metadata_db import get_metadata_conn  # noqa: E402

TARGET_COLLATION = "utf8mb4_0900_ai_ci"

# 业务语义要求按字节区分大小写的列（主键/唯一键）：保持 *_bin，不参与统一口径
BIN_ALLOWLIST = {
    ("adh_agent_sessions", "session_key"),        # 会话主键（char(32) 随机串）
    ("adh_knowledge_bases", "qmind_notebook_id"),  # STORED 生成列 + uk_qmind_notebook
    ("adh_user_assets", "id"),
    ("adh_workspace_assets", "id"),
}


def _fetch(sql: str, params: tuple = ()):
    try:
        conn = get_metadata_conn()
    except Exception as exc:  # 无库环境不阻断整个测试集
        pytest.skip(f"metadata db unavailable: {exc}")
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall() or []
        return rows
    finally:
        conn.close()


def test_database_default_collation_is_0900():
    """库默认口径必须是 utf8mb4_0900_ai_ci（与 init.sql 建库声明同源）。"""
    rows = _fetch("SELECT DEFAULT_COLLATION_NAME AS c FROM information_schema.SCHEMATA "
                  "WHERE SCHEMA_NAME = DATABASE()")
    assert rows, "当前连接没有默认库"
    assert rows[0]["c"] == TARGET_COLLATION, (
        f"库默认 collation 是 {rows[0]['c']}，应为 {TARGET_COLLATION}；"
        "新环境请检查 docker/mysql/init.sql 的 CREATE DATABASE 声明")


def test_every_table_matches_database_default_collation():
    """每张基础表的表级 collation 必须等于库默认（表级漂移会让新列继承错误口径）。"""
    rows = _fetch(
        "SELECT t.TABLE_NAME AS name, t.TABLE_COLLATION AS coll FROM information_schema.TABLES t "
        "JOIN information_schema.SCHEMATA s ON s.SCHEMA_NAME = t.TABLE_SCHEMA "
        "WHERE t.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE' "
        "AND t.TABLE_COLLATION <> s.DEFAULT_COLLATION_NAME ORDER BY t.TABLE_NAME")
    assert not rows, (
        "以下表与库默认 collation 不一致（跑 collation_unify_migration.sql）: "
        + ", ".join(f"{r['name']}={r['coll']}" for r in rows))


def test_text_columns_match_database_default_except_bin_allowlist():
    """文本列 collation 必须等于库默认；白名单列必须仍是 *_bin（防止被 CONVERT 改掉）。"""
    rows = _fetch(
        "SELECT TABLE_NAME AS tbl, COLUMN_NAME AS col, COLLATION_NAME AS coll "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND COLLATION_NAME IS NOT NULL ORDER BY TABLE_NAME, COLUMN_NAME")
    drift, allowlist_violations = [], []
    for r in rows:
        key = (r["tbl"], r["col"])
        if key in BIN_ALLOWLIST:
            if not r["coll"].endswith("_bin"):
                allowlist_violations.append(f"{r['tbl']}.{r['col']}={r['coll']}")
            continue
        if r["coll"] != TARGET_COLLATION:
            drift.append(f"{r['tbl']}.{r['col']}={r['coll']}")
    assert not allowlist_violations, (
        "以下列必须保持 *_bin 的按字节语义，却被改成了其它 collation: "
        + ", ".join(allowlist_violations))
    assert not drift, (
        "以下文本列与库默认 collation 不一致（历史缺陷：adh_business_terms 表默认 0900、"
        "列仍 unicode，直接导致 UNION 1271 与跨表 1267）: " + ", ".join(drift[:20])
        + (" ..." if len(drift) > 20 else ""))
