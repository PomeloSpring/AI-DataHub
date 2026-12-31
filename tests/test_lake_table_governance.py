"""Doris 湖表三段表引用（catalog.db.table）治理与 RLS/列级脱敏适配窄测。

离线运行：不连 Doris、不写元数据库、不调 LLM。
锁定：
- `table_ref.resolve_table_ref`：Doris 实时 Catalog 内三段名归当前 Doris 源且策略键为
  `catalog.db.table` 小写；两段默认库内归裸表、非默认库归 `db.table`；首段非 Catalog 回落既有
  跨源数据源名解析（查不到 fail-closed）；非 Doris 源行为不变。
- `enforcer.enforce_sql`：湖表 RLS 注入、敏感/RLS 列脱敏与 hidden 编译进 SQL（含 `*` 实时列展开、
  别名投影、不二次脱敏）、显式 hidden/受保护派生计算拒绝、跨 catalog 同裸表策略不串味、
  表级白名单大小写不敏感、数据源未授权 fail-closed。
- `rls_loader` 二次 RLS 注入：匹配键保留完整表引用，不跨库误套；策略加载异常 fail-closed。
- `rls_service` 策略保存/更新入口对 Doris 带 `.` 表名归一（与取数侧同口径）。
"""
from __future__ import annotations

import sqlglot
from sqlglot import exp

import pytest

from backend.common import rls_loader
from backend.core import lake_catalog, table_ref
from backend.core.enforcer import PermissionResult, permission_enforcer
from backend.core.rls_service import _es_policy_table, rls_service
from backend.core.role_service import role_service
from backend.semantics import sql_guard

DS_ID = 7
OTHER_DS_ID = 99
LAKE_REF = "paimon_catalog.alliedstar.user_info"
LAKE_COLS = ["user_id", "name", "age", "update_time"]


@pytest.fixture()
def doris_env(monkeypatch):
    """统一隔离数据源行、Catalog 集合、实时列清单与角色/RLS 查询。"""

    def _ds_row(ds_id):
        ds_id = int(ds_id or 0)
        if ds_id == DS_ID:
            return {"id": DS_ID, "name": "Doris", "db_type": "doris", "database_name": "stardb"}
        if ds_id == OTHER_DS_ID:
            return {"id": OTHER_DS_ID, "name": "other_mysql", "db_type": "mysql", "database_name": "bizdb"}
        return None

    def _by_name(name):
        if str(name) == "other_mysql":
            return _ds_row(OTHER_DS_ID)
        return None

    monkeypatch.setattr("backend.common.db.get_datasource_by_id", _ds_row)
    monkeypatch.setattr("backend.common.db.datasource_db.get_datasource_by_id", _ds_row)
    monkeypatch.setattr("backend.common.db.get_datasource_by_name", _by_name)
    monkeypatch.setattr(lake_catalog, "catalog_names", lambda ds_id: {"internal", "paimon_catalog", "other_cat"})
    monkeypatch.setattr(
        lake_catalog, "get_column_names",
        lambda ds_id, ref: list(LAKE_COLS) if str(ref).replace("`", "").lower().endswith("user_info") else None,
    )
    monkeypatch.setattr(role_service, "get_user_allowed_datasources", lambda u, w: [DS_ID])
    monkeypatch.setattr(rls_service, "get_role_table_whitelist", lambda u, w, d: None)
    monkeypatch.setattr(
        rls_service, "get_effective_policies",
        lambda u, w, d, t: {"row_filter": "", "hidden_columns": [], "masked_columns": {}, "policies_applied": []},
    )
    monkeypatch.setattr(permission_enforcer, "_get_sensitive_policies", lambda w, d, t: ({}, []))
    return monkeypatch


# ── 1. 表引用解析（table_ref / enforcer._resolve_table_ref） ──────────────────


def test_resolve_table_ref_doris_three_part_and_two_part(doris_env):
    # 三段：首段是 Doris 实时 Catalog → 归当前 Doris 源，策略键小写点分，即使同名数据源存在也不路由到别的源
    doris_env.setattr("backend.common.db.get_datasource_by_name", lambda name: _ds_other() if name == "paimon_catalog" else None)
    assert table_ref.resolve_table_ref(LAKE_REF, DS_ID) == (LAKE_REF, DS_ID)
    assert table_ref.resolve_table_ref("`Paimon_Catalog`.`alliedstar`.`User_Info`", DS_ID) == (LAKE_REF, DS_ID)
    assert permission_enforcer._resolve_table_ref(LAKE_REF, DS_ID) == (LAKE_REF, DS_ID)
    assert permission_enforcer._policy_table(LAKE_REF, DS_ID) == LAKE_REF

    # 两段：默认库内归裸表（兼容默认库既有裸表策略），非默认库归 db.table 小写
    assert table_ref.resolve_table_ref("stardb.User_Info", DS_ID) == ("User_Info", DS_ID)
    assert table_ref.resolve_table_ref("Other_DB.User_Info", DS_ID) == ("other_db.user_info", DS_ID)
    # 裸表跟随当前源
    assert table_ref.resolve_table_ref("user_info", DS_ID) == ("user_info", DS_ID)


def _ds_other():
    return {"id": OTHER_DS_ID, "name": "paimon_catalog", "db_type": "mysql", "database_name": "alliedstar"}


def test_resolve_table_ref_fallback_and_non_doris_unchanged(doris_env):
    # 首段不是 Doris Catalog：回落跨源数据源业务名解析
    with pytest.raises(PermissionError):
        table_ref.resolve_table_ref("unknown_cat.db.t", DS_ID)
    doris_env.setattr("backend.common.db.get_datasource_by_name", lambda name: _ds_other() if name == "other_mysql" else None)
    assert table_ref.resolve_table_ref("other_mysql.alliedstar.t1", DS_ID) == ("t1", OTHER_DS_ID)
    # namespace 不匹配仍拒绝
    with pytest.raises(PermissionError):
        table_ref.resolve_table_ref("other_mysql.wrongdb.t1", DS_ID)

    # 非 Doris 当前源：三段按数据源名、两段非默认 namespace 严格拒绝（保持原口径）
    with pytest.raises(PermissionError):
        table_ref.resolve_table_ref("some_db.t1", OTHER_DS_ID)
    assert table_ref.resolve_table_ref("bizdb.t1", OTHER_DS_ID) == ("t1", OTHER_DS_ID)
    with pytest.raises(PermissionError):
        table_ref.resolve_table_ref("a.b.c.d", DS_ID)


# ── 2. enforce_sql：RLS + 列脱敏/hidden + `*` 展开 ─────────────────────────────


def test_enforce_sql_lake_rls_mask_and_hidden_compiled_once(doris_env):
    def fake_rls(u, w, d, t):
        assert d == DS_ID and t == LAKE_REF
        return {"row_filter": "age >= 18", "hidden_columns": ["user_id"],
                "masked_columns": {}, "policies_applied": ["rls:1"]}

    doris_env.setattr(rls_service, "get_effective_policies", fake_rls)
    doris_env.setattr(permission_enforcer, "_get_sensitive_policies",
                      lambda w, d, t: ({"name": "partial"}, []))

    raw = f"SELECT * FROM `{LAKE_REF.replace('.', '`.`')}` LIMIT 100"
    secured, res = permission_enforcer.enforce_sql(raw, 42, 1, DS_ID)

    assert res.row_filter is True
    assert "age >= 18" in secured
    # 列策略已编译进 SQL → 结果侧不再二次脱敏
    assert res.masked_columns == {}
    assert any(p.startswith("column_restriction:in_sql(") for p in res.policies_applied)

    # 外层投影不含 hidden 的 user_id，且保留脱敏后的 name 与业务列；内层脱敏只出现一次
    tree = sqlglot.parse_one(secured, read="mysql")
    outer_names = [c.alias_or_name.lower() for c in tree.expressions]
    assert "user_id" not in outer_names
    assert "name" in outer_names and "age" in outer_names and "update_time" in outer_names
    low = secured.lower()
    assert low.count("case when") == 1  # partial mask 的 CASE 表达式只编译了一层（未被二次包裹）


def test_enforce_sql_lake_explicit_hidden_and_derived_mask_rejected(doris_env):
    doris_env.setattr(rls_service, "get_effective_policies",
                      lambda u, w, d, t: {"row_filter": "", "hidden_columns": ["user_id"],
                                          "masked_columns": {}, "policies_applied": []})
    with pytest.raises(PermissionError):
        permission_enforcer.enforce_sql(f"SELECT user_id FROM `{LAKE_REF}` LIMIT 10", 42, 1, DS_ID)

    doris_env.setattr(permission_enforcer, "_get_sensitive_policies",
                      lambda w, d, t: ({"name": "hash"}, []))
    with pytest.raises(PermissionError):
        permission_enforcer.enforce_sql(f"SELECT LOWER(name) FROM `{LAKE_REF}` LIMIT 10", 42, 1, DS_ID)

    # 敏感基线 block 列即使对 admin 级用户也同样硬拒（用块名单列而非 RLS hidden）
    doris_env.setattr(permission_enforcer, "_get_sensitive_policies",
                      lambda w, d, t: ({}, ["age"]))
    with pytest.raises(PermissionError):
        permission_enforcer.enforce_sql(f"SELECT age FROM `{LAKE_REF}` LIMIT 10", 1, 1, DS_ID)


def test_enforce_sql_cross_catalog_isolation_and_whitelist_and_authz(doris_env):
    ref_b = "other_cat.other_db.user_info"
    called_tables = []

    def fake_rls(u, w, d, t):
        called_tables.append((d, t))
        if t == LAKE_REF:
            return {"row_filter": "age >= 21", "hidden_columns": [],
                    "masked_columns": {}, "policies_applied": []}
        return {"row_filter": "", "hidden_columns": [], "masked_columns": {}, "policies_applied": []}

    doris_env.setattr(rls_service, "get_effective_policies", fake_rls)
    sql = (f"SELECT a.name FROM `{LAKE_REF}` a JOIN `{ref_b}` b ON a.name = b.name LIMIT 50")
    secured, res = permission_enforcer.enforce_sql(sql, 42, 1, DS_ID)
    # 两张表都按各自所属源（同一 Doris 源）与各自完整策略键加载，不拿裸表名 user_info 串策略
    assert (DS_ID, LAKE_REF) in called_tables and (DS_ID, ref_b) in called_tables
    assert secured.count("age >= 21") == 1
    # RLS 子查询落在 cat_a 表上，cat_b 表没有被包进带过滤的子查询
    assert f"`{LAKE_REF.replace('.', '`.`')}`" in secured or "paimon_catalog" in secured
    assert "other_cat" in secured

    # 表级白名单：大小写不敏感，白名单内放行、白名单外表拒绝
    doris_env.setattr(rls_service, "get_role_table_whitelist",
                      lambda u, w, d: {"PAIMON_CATALOG.ALLIEDSTAR.USER_INFO"})
    permission_enforcer.enforce_sql(f"SELECT name FROM `{LAKE_REF}` LIMIT 10", 42, 1, DS_ID)
    with pytest.raises(PermissionError, match="白名单"):
        permission_enforcer.enforce_sql(f"SELECT name FROM `{ref_b}` LIMIT 10", 42, 1, DS_ID)

    # 角色数据源授权为空 fail-closed（不把空授权当全量）
    doris_env.setattr(role_service, "get_user_allowed_datasources", lambda u, w: [])
    with pytest.raises(PermissionError):
        permission_enforcer.enforce_sql(f"SELECT name FROM `{LAKE_REF}` LIMIT 10", 42, 1, DS_ID)


def test_star_expansion_columns_unavailable_keeps_auditable_fallback(doris_env):
    # 实时列清单拿不到时不猜列：结果侧兜底保留 masked_columns 并记录审计原因（不静默当已脱敏）
    doris_env.setattr(lake_catalog, "get_column_names", lambda ds_id, ref: None)
    doris_env.setattr(permission_enforcer, "_get_sensitive_policies",
                      lambda w, d, t: ({"name": "hash"}, []))
    secured, res = permission_enforcer.enforce_sql(f"SELECT * FROM `{LAKE_REF}` LIMIT 10", 42, 1, DS_ID)
    assert res.masked_columns.get("name") == "hash"
    assert any("column_restriction:result_side_fallback(" in p for p in res.policies_applied)


# ── 3. rls_loader 二次注入键与 fail-closed ────────────────────────────────────


def test_rls_loader_match_keys_and_second_injection(doris_env):
    refs = [LAKE_REF, "other_cat.other_db.user_info", "stardb.user_info"]
    resolved = rls_loader._resolve_table_refs(refs, DS_ID)
    assert resolved == [
        (LAKE_REF, DS_ID, LAKE_REF),
        ("other_cat.other_db.user_info", DS_ID, "other_cat.other_db.user_info"),
        ("stardb.user_info", DS_ID, "user_info"),  # 默认库两段归裸表策略键
    ]
    row_policies = [{"table_name": LAKE_REF, "filter_expr": "age > 30", "_ds_id": DS_ID}]
    merged = rls_loader._merge_policies(row_policies, [], resolved)
    assert len(merged) == 1 and merged[0]["tables"] == [LAKE_REF]

    raw = f"SELECT * FROM `{LAKE_REF.replace('.', '`.`')}` t1 JOIN other_cat.other_db.user_info t2 ON t1.name = t2.name"
    filters = {p["tables"][0]: p["row_filter"] for p in merged}
    injected, applied = sql_guard.inject_filters(raw, filters, dialect="mysql")
    assert LAKE_REF in applied and "other_cat.other_db.user_info" not in applied
    assert injected.count("age > 30") == 1


def test_rls_loader_fail_closed_on_metadata_error(doris_env):
    rls_loader._rls_cache.clear()

    def _boom():
        raise RuntimeError("db down")

    doris_env.setattr(rls_loader, "get_metadata_conn", _boom)
    with pytest.raises(PermissionError):
        rls_loader.load_rls_policies_for_query(999999, 1, DS_ID, [LAKE_REF])


# ── 4. RLS 策略保存/更新时 Doris 表名归一 ─────────────────────────────────────


def test_es_policy_table_doris_normalization(doris_env):
    assert _es_policy_table(DS_ID, "Paimon_Catalog.alliedstar.User_Info") == LAKE_REF
    assert _es_policy_table(DS_ID, "stardb.User_Info") == "User_Info"
    assert _es_policy_table(DS_ID, "Other_DB.User_Info") == "other_db.user_info"
    # 不带点的裸表名在 Doris 上原样保留
    assert _es_policy_table(DS_ID, "user_info") == "user_info"
    # 未知三段首段 → ValueError（保存时就拒绝，不等取数时才发现策略永不命中）
    with pytest.raises(ValueError):
        _es_policy_table(DS_ID, "not_a_catalog.db.t")
    # 非 Doris 非 ES 源原样返回
    assert _es_policy_table(OTHER_DS_ID, "any_db.t") == "any_db.t"


class _FakeCursor:
    def __init__(self):
        self.queries = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.queries.append((sql, params))

    def fetchone(self):
        return {"id": 123}

    def fetchall(self):
        return []


class _FakeConn:
    def __init__(self):
        self.cur = _FakeCursor()

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def close(self):
        pass


def test_rls_policy_create_and_update_use_normalized_table(doris_env, monkeypatch):
    import backend.core.rls_service as rls_mod

    conn = _FakeConn()
    monkeypatch.setattr(rls_mod, "get_metadata_conn", lambda: conn)
    monkeypatch.setattr(rls_mod, "_invalidate_as_bot_config", lambda *a, **k: None)

    pid = rls_service.create_policy({
        "name": "湖表行策略", "workspace_id": 1, "datasource_id": DS_ID,
        "table_name": "Paimon_Catalog.alliedstar.User_Info", "filter_expr": "age >= 18",
    })
    assert pid
    insert_params = conn.cur.queries[0][1]
    assert LAKE_REF in insert_params

    assert rls_service.update_policy(123, {"datasource_id": DS_ID, "table_name": "stardb.User_Info"}) is True
    update_sql, update_params = conn.cur.queries[-1]
    assert "table_name = %s" in update_sql and "User_Info" in update_params

    with pytest.raises(ValueError):
        rls_service.create_policy({
            "name": "坏表引用", "workspace_id": 1, "datasource_id": DS_ID,
            "table_name": "ghost_catalog.db.t", "filter_expr": "1=1",
        })
