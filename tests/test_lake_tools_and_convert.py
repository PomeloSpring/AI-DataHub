"""Chat 湖仓浏览工具 `explore_lakehouse` 与本地文件转换 `convert_workspace_file` 窄测。

离线：不连真实 Doris / 数据源、不写业务库、不调 LLM、不上传 OSS。
覆盖：
- 通道与授权边界：external_mcp 拒绝、语义层 AS-BOT（无 execute_sql/system）拒绝、非 Doris 源拒绝、
  角色未授权源 fail-closed、表级 check_access 无权时不拉列清单；
- 四级元数据浏览：catalogs / databases / tables（catalog+database 列该库表）/ columns（含 policy 标签），
  keyword 当前层过滤、limit 截断显式 notice、TABLES_UNAVAILABLE 显式报错不回空清单；
- `lake_catalog` 源层脱敏（不带 CatalogId/ErrorMsg）与错误码映射；
- `convert_workspace_file` 五种格式互转、`/workspace/` 前缀、无后缀自动补、`{"data": [...]}` 包装、
  路径越界/符号链接/同文件/后缀冲突/超行预算/已存在未 overwrite 拒绝；
- `export_query_file` 新增 `json` 格式与后缀冲突前置拒绝；
- 注册与出站守卫：不进外部 MCP `GATEWAY_TOOLS`（仍 46 个），所有返回形状（含 isError 分支）
  均过 `outbound_guard.assert_no_sensitive` 且零敏感命中；中文标签与技能口径登记。
"""
from __future__ import annotations

import asyncio
import csv
import functools
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest

from backend.core import lake_catalog
from backend.core.enforcer import PermissionResult, permission_enforcer
from backend.core.lake_catalog import LakeCatalogError
from backend.core.role_service import role_service
from backend.modules.mind.execution import outbound_guard, session_cloud
from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS, context as ctxmod, query_tools as qt
from backend.modules.mind.execution.sdk_tools.file_convert import CONVERT_TOOL_SPEC, convert_workspace_file
from backend.modules.mind.execution.sdk_tools.lake_tools import EXPLORE_TOOL_SPEC, explore_lakehouse
from backend.modules.mind.execution.sdk_tools.query_file_export import export_query_file

EXPLORE_QUALIFIED = "mcp__datahub_catalog__explore_lakehouse"
CONVERT_QUALIFIED = "mcp__datahub_query__convert_workspace_file"
EXEC_SQL_QUALIFIED = "mcp__datahub_query__execute_sql"
DS_ID = 7


def _payload(res: dict) -> tuple[dict, bool]:
    assert isinstance(res, dict) and isinstance(res.get("content"), list)
    body = json.loads(res["content"][0]["text"])
    return body, bool(res.get("isError"))


def _clean(res: dict, tool_name: str) -> dict:
    assert outbound_guard.assert_no_sensitive(res, tool_name) is res, res
    text = res["content"][0]["text"]
    assert outbound_guard.find_sensitive_hits(text) == [], text
    body, _ = _payload(res)
    return body


def _async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return wrapper


@pytest.fixture()
def env(tmp_path, monkeypatch):
    holder = {}

    def _make(*, allowed=(EXEC_SQL_QUALIFIED,), selection=None, user_id=42,
              ds_id=DS_ID, extra_patch=None):
        root = tmp_path / "sess"
        ws = root / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        policy = SimpleNamespace(
            allowed=frozenset(allowed), standard=("read", "write", "bash"),
            selection=dict(selection or {}),
        )
        runtime = SimpleNamespace(root=root, workspace=ws, key="a" * 32, policy=policy, verify=lambda: None)
        extra = {"secure_runtime": runtime, "available_datasource_ids": [DS_ID]}
        if extra_patch:
            extra.update(extra_patch)
        ctx = ExecutionContext(
            workspace_id=305, datasource_id=ds_id, user_id=user_id,
            username="tester", user_role="analyst", extra=extra)
        ctxmod.set_execution_context(ctx)
        holder["ctx"] = ctx
        return ctx, ws

    def _ds_row(ds_id):
        if int(ds_id or 0) == DS_ID:
            return {"id": DS_ID, "name": "Doris", "db_type": "doris", "database_name": "stardb"}
        return None

    monkeypatch.setattr("backend.common.db.get_datasource_by_id", _ds_row)
    monkeypatch.setattr("backend.common.db.datasource_db.get_datasource_by_id", _ds_row)
    monkeypatch.setattr(lake_catalog, "catalog_names", lambda ds_id: {"internal", "paimon_catalog"})
    monkeypatch.setattr(role_service, "get_user_allowed_datasources", lambda u, w: [DS_ID])

    def _fake_resolve_source(name, available):
        # 模拟 resource_guard._resolve_authorized_source：业务名在可用源内解析为 id，否则 fail-closed
        if str(name) in ("Doris", "MySQL源") and DS_ID in (available or []):
            return DS_ID
        raise PermissionError(f"未找到已授权数据源「{name}」")

    monkeypatch.setattr("backend.modules.mind.execution.resource_guard._resolve_authorized_source",
                        _fake_resolve_source)
    monkeypatch.setattr(session_cloud, "sync_available", lambda: False)
    monkeypatch.setattr(qt, "_huge_scan_guard", lambda sql, ds_id: None)
    monkeypatch.setattr(qt, "_sls_time_window_notice", lambda sql, ds_id: "")
    monkeypatch.setattr(qt, "_target_echo", lambda ds_id: {"source_name": "Doris"} if ds_id else {})
    monkeypatch.setattr(qt, "_datasource_db_type", lambda ds_id: "doris")
    monkeypatch.setattr("backend.semantics.execute._sql_audit", lambda *a, **k: None)
    monkeypatch.setattr("backend.semantics.execute._shadow_check", lambda *a, **k: None)
    monkeypatch.setattr(permission_enforcer, "check_access", lambda **kw: PermissionResult(allowed=True))

    ctx, ws = _make()
    yield _make, ctx, ws, monkeypatch
    ctxmod._context_var.set(None)


# ── 1. 注册、标签与外部 MCP 隔离 ───────────────────────────────────────────────


def test_tool_registration_labels_and_gateway_boundary():
    assert "explore_lakehouse" in TOOL_SERVER_TOOLS["catalog"][1]
    assert "convert_workspace_file" in TOOL_SERVER_TOOLS["query"][1]
    from backend.modules.mind.execution.external_mcp.server import GATEWAY_TOOLS
    assert len(GATEWAY_TOOLS) == 46
    assert "explore_lakehouse" not in GATEWAY_TOOLS and "convert_workspace_file" not in GATEWAY_TOOLS

    from backend.modules.platform.api.as_bots import _TOOL_LABELS
    assert _TOOL_LABELS["explore_lakehouse"] == "湖仓目录浏览"
    assert _TOOL_LABELS["convert_workspace_file"] == "工作区文件转换"

    # schema 黑盒：不含 datasource_id
    assert "datasource_id" not in EXPLORE_TOOL_SPEC["schema"]
    assert "datasource_id" not in CONVERT_TOOL_SPEC["schema"]

    # 技能正文口径已同步（不改常驻 prompt_composer）
    root = Path(__file__).resolve().parents[1]
    da = (root / "backend/modules/mind/config/skills/data-analysis/SKILL.md").read_text(encoding="utf-8")
    pro = (root / "backend/modules/mind/config/skills/pro-analysis/SKILL.md").read_text(encoding="utf-8")
    rep = (root / "backend/modules/mind/config/skills/report-delivery/SKILL.md").read_text(encoding="utf-8")
    assert "explore_lakehouse" in da and "convert_workspace_file" in da
    assert 'format="parquet"' in da
    assert "explore_lakehouse" in pro and "convert_workspace_file" in pro
    assert 'format="json"' in rep and "convert_workspace_file" in rep


@_async_test
async def test_handlers_reject_external_mcp(env):
    _make, ctx, ws, _ = env
    ctx.extra["external_mcp"] = True
    r1 = await explore_lakehouse({"datasource": "Doris"})
    b1 = _clean(r1, EXPLORE_QUALIFIED)
    assert r1.get("isError") is True and "Chat" in b1["error"]

    r2 = await convert_workspace_file({"source_path": "data/a.json", "target_path": "data/a.parquet"})
    b2 = _clean(r2, CONVERT_QUALIFIED)
    assert r2.get("isError") is True and b2["file_written"] is False


# ── 2. explore_lakehouse 分域、授权与四级浏览 ──────────────────────────────────


@_async_test
async def test_explore_access_guards(env, monkeypatch):
    _make, ctx, ws, mp = env

    # 语义层 AS-BOT（既无 execute_sql 也无 system 组）显式拒绝
    _make(allowed=("mcp__datahub_semantic__run_semantic_query",), selection={"semantic": ["run_semantic_query"]})
    res = await explore_lakehouse({})
    body = _clean(res, EXPLORE_QUALIFIED)
    assert res.get("isError") is True and "语义层" in body["error"]

    # system 组（selection 含 system）可读物理元数据（按 waker-datasource-domain §3）
    _make(allowed=(), selection={"system": ["system_usage"]})
    monkeypatch.setattr(lake_catalog, "list_catalogs", lambda ds_id: [{"catalog": "internal", "type": "internal", "is_current": True}])
    res = await explore_lakehouse({})
    body = _clean(res, EXPLORE_QUALIFIED)
    assert not res.get("isError") and body["level"] == "catalogs"

    # 非 Doris 数据源拒绝
    monkeypatch.setattr("backend.common.db.get_datasource_by_id",
                        lambda i: {"id": DS_ID, "name": "MySQL源", "db_type": "mysql", "database_name": "biz"})
    res = await explore_lakehouse({"datasource": "Doris"})
    body = _clean(res, EXPLORE_QUALIFIED)
    assert res.get("isError") is True and body["code"] == "NOT_DORIS"
    monkeypatch.setattr("backend.common.db.get_datasource_by_id",
                        lambda i: {"id": DS_ID, "name": "Doris", "db_type": "doris", "database_name": "stardb"})

    # 角色未授权数据源 fail-closed
    monkeypatch.setattr(role_service, "get_user_allowed_datasources", lambda u, w: [])
    res = await explore_lakehouse({"datasource": "Doris"})
    body = _clean(res, EXPLORE_QUALIFIED)
    assert res.get("isError") is True and body["code"] == "DATASOURCE_ACCESS_DENIED"
    monkeypatch.setattr(role_service, "get_user_allowed_datasources", lambda u, w: [DS_ID])

    # limit 边界校验
    for bad in (0, 501, True, "abc"):
        r = await explore_lakehouse({"limit": bad})
        _clean(r, EXPLORE_QUALIFIED)
        assert r.get("isError") is True


@_async_test
async def test_explore_four_levels_and_policy_labels(env, monkeypatch):
    _make, ctx, ws, mp = env
    cats = [{"catalog": "internal", "type": "internal", "is_current": True},
            {"catalog": "paimon_catalog", "type": "paimon", "is_current": False}]
    monkeypatch.setattr(lake_catalog, "list_catalogs", lambda ds_id: cats)
    monkeypatch.setattr(lake_catalog, "list_databases", lambda ds_id, cat: ["alliedstar", "alliedstar_paimon", "default"])
    monkeypatch.setattr(lake_catalog, "list_tables", lambda ds_id, cat, db: ["orders", "user_info", "user_info_bak"])

    def fake_cols(ds_id, db, tbl, catalog=None):
        assert (ds_id, db, tbl, catalog) == (DS_ID, "alliedstar", "user_info", "paimon_catalog")
        return [
            {"name": "user_id", "type": "bigint", "nullable": False, "comment": "用户ID"},
            {"name": "name", "type": "text", "nullable": True, "comment": "姓名"},
            {"name": "age", "type": "int", "nullable": True, "comment": "年龄"},
        ]

    monkeypatch.setattr(lake_catalog, "list_columns", fake_cols)

    # 1) 列 catalogs（keyword 过滤当前层）
    r = await explore_lakehouse({"datasource": "Doris", "keyword": "PAIMON"})
    b = _clean(r, EXPLORE_QUALIFIED)
    assert not r.get("isError") and b["level"] == "catalogs" and b["total"] == 1
    assert b["catalogs"][0]["catalog"] == "paimon_catalog" and "CatalogId" not in json.dumps(b)

    # 2) catalog → databases（带截断 notice）
    r = await explore_lakehouse({"catalog": "paimon_catalog", "limit": 2})
    b = _clean(r, EXPLORE_QUALIFIED)
    assert b["level"] == "databases" and b["total"] == 3 and b["truncated"] is True and "notice" in b

    # 3) catalog + database → 列**该库表**（不是 databases）
    r = await explore_lakehouse({"catalog": "paimon_catalog", "database": "alliedstar"})
    b = _clean(r, EXPLORE_QUALIFIED)
    assert b["level"] == "tables" and b["tables"] == ["orders", "user_info", "user_info_bak"] and b["database"] == "alliedstar"

    # 只传 database 不传 catalog → 显式报错指路，不猜 catalog
    r = await explore_lakehouse({"database": "alliedstar"})
    b = _clean(r, EXPLORE_QUALIFIED)
    assert r.get("isError") is True and "catalog" in b["error"]

    # 4) columns：policy 标签与行级过滤标记
    monkeypatch.setattr(permission_enforcer, "check_access", lambda **kw: PermissionResult(
        allowed=True, row_filter="age >= 18", hidden_columns=["user_id"], masked_columns={"name": "hash"}))
    r = await explore_lakehouse({"datasource": "Doris", "catalog": "paimon_catalog",
                                 "database": "alliedstar", "table": "user_info"})
    b = _clean(r, EXPLORE_QUALIFIED)
    assert b["level"] == "columns" and b["policy_key"] == "paimon_catalog.alliedstar.user_info"
    assert b["row_filter_applied"] is True
    pol = {c["name"]: c["policy"] for c in b["columns"]}
    assert pol == {"user_id": "hidden", "name": "masked:hash", "age": "visible"}
    assert b["table_ref"] == "paimon_catalog.alliedstar.user_info"
    assert "datasource_id" not in json.dumps(b)

    # 表级权限拒绝：连列清单函数都不调用，且文案不含物理库表外的泄露键
    called = []
    monkeypatch.setattr(lake_catalog, "list_columns", lambda *a, **k: called.append(1) or [])
    monkeypatch.setattr(permission_enforcer, "check_access",
                        lambda **kw: PermissionResult(allowed=False, reason="表不在角色白名单内"))
    r = await explore_lakehouse({"catalog": "paimon_catalog", "database": "alliedstar", "table": "secret_t"})
    b = _clean(r, EXPLORE_QUALIFIED)
    assert r.get("isError") is True and b["code"] == "TABLE_ACCESS_DENIED" and called == []

    # 单库 TABLES_UNAVAILABLE 显式报错（不回空表清单）
    monkeypatch.setattr(permission_enforcer, "check_access", lambda **kw: PermissionResult(allowed=True))

    def _bad_db(ds_id, cat, db):
        raise LakeCatalogError("库「paimon_catalog.bad」的表清单读取失败", code="TABLES_UNAVAILABLE")

    monkeypatch.setattr(lake_catalog, "list_tables", _bad_db)
    r = await explore_lakehouse({"catalog": "paimon_catalog", "database": "bad"})
    b = _clean(r, EXPLORE_QUALIFIED)
    assert r.get("isError") is True and b["code"] == "TABLES_UNAVAILABLE" and "tables" not in b


def test_lake_catalog_source_sanitization_and_error_codes(monkeypatch):
    monkeypatch.setattr(lake_catalog, "_query_rows", lambda ds_id, sql, **kw: [
        {"CatalogName": "paimon_catalog", "Type": "paimon", "IsCurrent": "1",
         "CatalogId": 999, "ErrorMsg": "internal detail", "Comment": "c"},
    ])
    out = lake_catalog.list_catalogs(DS_ID, use_cache=False)
    assert out == [{"catalog": "paimon_catalog", "type": "paimon", "is_current": True}]

    def _fail(*a, **k):
        raise LakeCatalogError("raw db failure", code="QUERY_FAILED")

    monkeypatch.setattr(lake_catalog, "_query_rows", _fail)
    with pytest.raises(LakeCatalogError) as e1:
        lake_catalog.list_tables(DS_ID, "paimon_catalog", "bad_db")
    assert e1.value.code == "TABLES_UNAVAILABLE"
    with pytest.raises(LakeCatalogError) as e2:
        lake_catalog.list_databases(DS_ID, "paimon_catalog")
    assert e2.value.code == "DATABASES_UNAVAILABLE"
    with pytest.raises(LakeCatalogError) as e3:
        lake_catalog.list_columns(DS_ID, "bad_db", "t", catalog="paimon_catalog")
    assert e3.value.code == "COLUMNS_UNAVAILABLE"


# ── 3. convert_workspace_file 五格式互转与拒绝路径 ─────────────────────────────


@_async_test
async def test_convert_roundtrip_five_formats_and_json_data_wrapper(env):
    _make, ctx, ws, mp = env
    data_dir = ws / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    records = [{"id": 1, "name": "张三", "score": 9.5}, {"id": 2, "name": "李四", "score": 8.0}]

    # 1) json（{"data": [...]} 包装）→ parquet（验证原生类型保留与包装 warning）
    (data_dir / "src.json").write_text(json.dumps({"data": records}, ensure_ascii=False), encoding="utf-8")
    r = await convert_workspace_file({
        "source_path": "/workspace/data/src.json", "target_path": "converted/result", "target_format": "parquet"})
    b = _clean(r, CONVERT_QUALIFIED)
    assert not r.get("isError") and b["file_written"] is True and b["row_count"] == 2
    assert b["path"] == "converted/result.parquet" and b["sandbox_path"] == "/workspace/converted/result.parquet"
    assert b["source_format"] == "json" and any("data" in w for w in b["warnings"])
    assert b["oss_sync"]["synced_to_oss"] is False
    pq_tbl = pq.read_table(ws / "converted/result.parquet")
    assert pq_tbl.column("id").to_pylist() == [1, 2]

    # 2) parquet → jsonl → json（全链路保留数值/中文原值）
    r = await convert_workspace_file({
        "source_path": "converted/result.parquet", "target_path": "converted/mid.jsonl"})
    _clean(r, CONVERT_QUALIFIED)
    assert r.get("isError") is None or r.get("isError") is False
    r = await convert_workspace_file({
        "source_path": "workspace/converted/mid.jsonl", "target_path": "converted/back.json", "overwrite": False})
    b = _clean(r, CONVERT_QUALIFIED)
    assert b["file_written"] is True
    back = json.loads((ws / "converted/back.json").read_text(encoding="utf-8"))
    assert back == records

    # 3) json → csv → xlsx → jsonl（表头与行数无损）
    r = await convert_workspace_file({
        "source_path": "data/src.json", "target_path": "data/out_csv.csv", "target_format": "csv"})
    _clean(r, CONVERT_QUALIFIED)
    assert not r.get("isError")
    r = await convert_workspace_file({
        "source_path": "data/out_csv.csv", "target_path": "data/out_xlsx.xlsx", "target_format": "xlsx"})
    _clean(r, CONVERT_QUALIFIED)
    assert not r.get("isError")
    r = await convert_workspace_file({
        "source_path": "data/out_xlsx.xlsx", "target_path": "data/out_xlsx.jsonl", "target_format": "jsonl"})
    _clean(r, CONVERT_QUALIFIED)
    assert not r.get("isError")
    lines = [json.loads(line) for line in (ws / "data/out_xlsx.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2 and list(lines[0].keys()) == ["id", "name", "score"]


@_async_test
async def test_convert_rejections_and_overwrite_and_budget(env):
    _make, ctx, ws, mp = env
    data_dir = ws / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "a.json").write_text(json.dumps([{"x": 1}, {"x": 2}]), encoding="utf-8")
    (data_dir / "exist.parquet").write_text("sentinel", encoding="utf-8")

    # 超预算：json 边读边拒，目标文件不生成
    r = await convert_workspace_file({
        "source_path": "data/a.json", "target_path": "data/budget.parquet",
        "target_format": "parquet", "max_rows": 1})
    b = _clean(r, CONVERT_QUALIFIED)
    assert r.get("isError") is True and b["file_written"] is False and b.get("row_budget_exceeded") is True
    assert not (data_dir / "budget.parquet").exists()

    # parquet 源 footer metadata 超预算同样拒（构造 5 行 parquet）
    pq.write_table(__import__("pyarrow").table({"x": [1, 2, 3, 4, 5]}), data_dir / "big.parquet")
    r = await convert_workspace_file({
        "source_path": "data/big.parquet", "target_path": "data/big_out.json",
        "target_format": "json", "max_rows": 2})
    b = _clean(r, CONVERT_QUALIFIED)
    assert r.get("isError") is True and b["file_written"] is False and b.get("row_budget_exceeded") is True
    assert not (data_dir / "big_out.json").exists()

    # 已存在且未 overwrite → 拒绝且不改原文件
    r = await convert_workspace_file({"source_path": "data/a.json", "target_path": "data/exist.parquet"})
    b = _clean(r, CONVERT_QUALIFIED)
    assert r.get("isError") is True and b["file_written"] is False
    assert (data_dir / "exist.parquet").read_text(encoding="utf-8") == "sentinel"

    # overwrite=True → 成功覆盖
    r = await convert_workspace_file({
        "source_path": "data/a.json", "target_path": "data/exist.parquet", "overwrite": True})
    b = _clean(r, CONVERT_QUALIFIED)
    assert not r.get("isError") and b["file_written"] is True
    assert pq.read_table(data_dir / "exist.parquet").num_rows == 2

    # 后缀与 target_format 冲突（转换前拒）
    r = await convert_workspace_file({
        "source_path": "data/a.json", "target_path": "data/wrong.csv", "target_format": "parquet"})
    b = _clean(r, CONVERT_QUALIFIED)
    assert r.get("isError") is True and "不一致" in b["error"] and not (data_dir / "wrong.csv").exists()

    # 未知格式 / 超 cap / 非正 max_rows
    for extra in ({"target_format": "xml"}, {"max_rows": 0}, {"max_rows": 10**12}):
        r = await convert_workspace_file({"source_path": "data/a.json", "target_path": "data/z.json", **extra})
        b = _clean(r, CONVERT_QUALIFIED)
        assert r.get("isError") is True and b["file_written"] is False

    # 路径越界 / 服务器绝对路径 / 同文件 / 符号链接
    outside = ws.parent / "outside_secret.json"
    outside.write_text('[{"s": 1}]', encoding="utf-8")
    os.symlink(outside, data_dir / "link.json")
    os.symlink(ws.parent, data_dir / "linkdir")
    for src_p, dst_p in (
        ("../outside_secret.json", "data/o.parquet"),
        (str(outside), "data/o.parquet"),
        ("data/a.json", "../escape.parquet"),
        ("/etc/passwd", "data/p.parquet"),
        ("data/a.json", "data/a.json"),
        ("data/link.json", "data/linked_out.parquet"),
        ("data/linkdir/x.json", "data/dir_out.parquet"),
        ("data/nonexistent.json", "data/no.parquet"),
    ):
        r = await convert_workspace_file({
            "source_path": src_p, "target_path": dst_p, "target_format": "parquet"})
        b = _clean(r, CONVERT_QUALIFIED)
        assert r.get("isError") is True and b["file_written"] is False, (src_p, dst_p, b)
    assert not (data_dir / "o.parquet").exists()
    assert not (ws.parent / "escape.parquet").exists()

    # 匿名身份拒绝
    _make(user_id=0)
    r = await convert_workspace_file({"source_path": "data/a.json", "target_path": "data/anon.parquet"})
    b = _clean(r, CONVERT_QUALIFIED)
    assert r.get("isError") is True and b["file_written"] is False


# ── 4. export_query_file 的 json 格式与后缀冲突前置拒绝 ─────────────────────────


@_async_test
async def test_export_query_file_json_format_and_mismatch(env, monkeypatch):
    _make, ctx, ws, mp = env
    import pandas as pd

    calls = []

    def fake_exec(sql, **kwargs):
        calls.append(sql)
        return pd.DataFrame([{"id": 1, "name": "中文"}, {"id": 2, "name": "测试"}]), 7, 2

    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", fake_exec)
    res = await export_query_file({"sql": "SELECT id, name FROM orders LIMIT 100", "file_name": "orders_export",
                                   "format": "json", "max_rows": 100})
    b = _clean(res, "mcp__datahub_query__export_query_file")
    assert not res.get("isError") and b["file_written"] is True and b["format"] == "json"
    assert b["path"] == "data/orders_export.json"
    rows = json.loads((ws / "data/orders_export.json").read_text(encoding="utf-8"))
    assert rows == [{"id": 1, "name": "中文"}, {"id": 2, "name": "测试"}]
    assert len(calls) == 1

    # 后缀与 format 冲突在取数前拒绝（不再调 execute_query_with_permission）
    res2 = await export_query_file({"sql": "SELECT id, name FROM orders LIMIT 100", "file_name": "bad.csv",
                                    "format": "json", "max_rows": 100})
    b2 = _clean(res2, "mcp__datahub_query__export_query_file")
    assert res2.get("isError") is True and b2["file_written"] is False
    assert len(calls) == 1
