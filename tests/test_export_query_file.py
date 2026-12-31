"""export_query_file（多格式治理取数落文件）与沙箱脚本编排链路的离线窄测。

不打真实数据源、不调 LLM、不上传 OSS：
- SQL 路验证经 `semantics.execute.execute_sql` → `query_executor.execute_query_with_permission`
  拿全量（>200 行对话预览截断不生效），支持 parquet / csv / xlsx / jsonl 四种格式落盘并回读核验；
- 格式口径由 skills 指定（data-analysis / pro-analysis 优先 parquet，report-delivery 指定 xlsx/csv），
  常驻提示词不重复写工具专段；file_name 后缀推断 format、后缀与 format 冲突在查询前显式拒；
- 超预算 / 语义闸门截断 / 权限拒绝 / DDL / 路径越界 / 外部 MCP / 匿名身份一律显式拒且不产文件；
- SQL 审批 approved 分支只转 CSV 不重跑 SQL；pending 不产文件；
- 工具注册/出站守卫/外部 MCP 网关隔离锁定。
"""
from __future__ import annotations

import asyncio
import csv
import functools
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pyarrow.parquet as pq
import pytest

from backend.modules.mind.execution import outbound_guard, sandbox_worker
from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import context as ctxmod
from backend.modules.mind.execution.sdk_tools import query_tools as qt
from backend.modules.mind.execution.sdk_tools import semantic_query
from backend.modules.mind.execution.sdk_tools.query_file_export import (
    export_query_file,
    EXPORT_TOOL_SPEC,
)
from backend.modules.mind.execution import session_cloud
from backend.modules.platform.services.sandbox_executor import (
    _outer_comm_timeout,
    _sandbox_memory_mb,
)
from backend.semantics.contract import ErrorCode, SemanticError


EXPORT_QUALIFIED = "mcp__datahub_query__export_query_file"
EXEC_SQL_QUALIFIED = "mcp__datahub_query__execute_sql"
RUN_SEMANTIC_QUALIFIED = "mcp__datahub_semantic__run_semantic_query"
WS_PREFIX = "mcp__datahub_workspace__"


def _payload(res: dict) -> tuple[dict, bool]:
    assert isinstance(res, dict) and isinstance(res.get("content"), list)
    body = json.loads(res["content"][0]["text"])
    return body, bool(res.get("isError"))


def _clean_for_llm(res: dict) -> str:
    """断言出站守卫原样放行（未判敏感拦截），并直接核对无敏感命中。"""
    assert outbound_guard.assert_no_sensitive(res, EXPORT_QUALIFIED) is res, res
    text = res["content"][0]["text"]
    assert outbound_guard.find_sensitive_hits(text) == []
    return text


def _async_test(fn):
    """本仓库未装 pytest-asyncio，统一同步入口内 asyncio.run（functools.wraps 保留 fixture 签名）。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return wrapper


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """构造 Chat 会话 runtime + ExecutionContext，并默认隔离 OSS 与元库辅助查询。"""
    holder = {}

    def _make(*, allowed=(), chat_mode="", user_id=42, ds_id=7, datasource_id_in_extra=None):
        root = tmp_path / "sess"
        ws = root / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        policy = SimpleNamespace(
            allowed=frozenset(allowed),
            standard=("read", "write", "bash"),
            selection={},
        )
        runtime = SimpleNamespace(
            root=root, workspace=ws, key="a" * 32, policy=policy, verify=lambda: None)
        extra = {
            "secure_runtime": runtime,
            "available_datasource_ids": [ds_id],
            "chat_mode": chat_mode,
        }
        if datasource_id_in_extra is not None:
            extra["datasource_id"] = datasource_id_in_extra
        ctx = ExecutionContext(
            workspace_id=305, datasource_id=ds_id, user_id=user_id,
            username="tester", user_role="analyst", extra=extra)
        return ctx, ws, root

    monkeypatch.setattr(session_cloud, "sync_available", lambda: False)
    # 隔离元库辅助信息（单测只锁导出链路本身的分支与文件产物）
    monkeypatch.setattr(qt, "_huge_scan_guard", lambda sql, ds_id: None)
    monkeypatch.setattr(qt, "_sls_time_window_notice", lambda sql, ds_id: "")
    monkeypatch.setattr(qt, "_target_echo", lambda ds_id: {"source_name": "业务源A"} if ds_id else {})
    monkeypatch.setattr(qt, "_datasource_db_type", lambda ds_id: "mysql")
    monkeypatch.setattr("backend.semantics.execute._sql_audit", lambda *a, **k: None)
    monkeypatch.setattr("backend.semantics.execute._shadow_check", lambda *a, **k: None)

    default_ctx, _, _ = _make(allowed=(EXEC_SQL_QUALIFIED, RUN_SEMANTIC_QUALIFIED))
    token = ctxmod.set_execution_context(default_ctx)
    holder["ctx"] = default_ctx
    yield _make, default_ctx, tmp_path
    ctxmod._context_var.reset(token)


# ── 1. SQL 路：走治理口拿全量（>200 行预览不截断）并写列存 Parquet ─────────────


@_async_test
async def test_sql_export_full_300_rows_through_governance(env, monkeypatch):
    _make, ctx, _ = env

    calls = []

    def fake_exec(sql, **kwargs):
        calls.append((sql, kwargs))
        df = pd.DataFrame({
            "ip": [f"10.1.0.{i % 250}" for i in range(300)],  # 业务 IP 列不应被出站守卫误伤
            "amount": [i * 2 for i in range(300)],
        })
        return df, 12, 300

    write_calls = []
    real_write = pq.write_table

    def spy_write(table_arg, where, *a, **kw):
        write_calls.append(kw)
        return real_write(table_arg, where, *a, **kw)

    monkeypatch.setattr(pq, "write_table", spy_write)
    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", fake_exec)
    res = await export_query_file({"sql": "SELECT ip, amount FROM orders", "file_name": "orders_full",
                                      "max_rows": 1000})
    text = _clean_for_llm(res)
    body, is_err = _payload(res)
    assert not is_err and body["file_written"] is True
    assert body["row_count"] == 300 and body["written_rows"] == 300
    assert body["sandbox_path"] == "/workspace/data/orders_full.parquet"
    assert body["path"] == "data/orders_full.parquet"
    assert body["may_be_limited"] is False and body["truncated"] is False
    assert len(body["preview_rows"]) == 10 and isinstance(body["preview_rows"][0], list)
    # 出站黑盒：不出现生成 SQL / datasource_id
    assert "base_sql" not in body and "datasource_id" not in body and "SELECT ip" not in text

    # 缺外层 LIMIT 自动补 max_rows+1 探测溢出（1001），并非工具层 200 截断
    assert len(calls) == 1
    assert "1001" in calls[0][0] and "LIMIT" in calls[0][0].upper()
    assert calls[0][1]["datasource_id"] == 7
    assert calls[0][1]["user_context"]["user_id"] == 42

    pq_path = ctx_ws(ctx) / "data" / "orders_full.parquet"
    assert pq_path.is_file()
    table = pq.read_table(pq_path)
    assert table.num_rows == 300 and table.column_names == ["ip", "amount"]
    assert write_calls and write_calls[0].get("version") == "2.4" and write_calls[0].get("compression") == "snappy"
    # 列存回读值与源一致（不是字符串 CSV）
    assert table.column("amount").to_pylist()[:3] == [0, 2, 4]
    # OSS 未配置时显式标注未上云，但本地文件可用
    assert body["oss_sync"]["synced_to_oss"] is False
    assert any("OSS" in w for w in body["warnings"])


def ctx_ws(ctx) -> Path:
    return Path(ctx.extra["secure_runtime"].workspace)


@_async_test
async def test_duplicate_column_names_deduped(env, monkeypatch):
    _make, ctx, _ = env
    ctx.datasource_id = 7
    monkeypatch.setattr(qt, "_resolve_datasource_arg", lambda args, c, hint="": 7)

    class _R:
        rows = [[1, 2, 3]]
        columns = [SimpleNamespace(name="v"), SimpleNamespace(name="v"), SimpleNamespace(name="v")]
        row_count = 1
        elapsed_ms = 3
        warnings = []

    monkeypatch.setattr("backend.semantics.execute.execute_sql", lambda sql, pol: _R())
    res = await export_query_file({"sql": "SELECT 1 LIMIT 1", "file_name": "dedup"})
    body, is_err = _payload(res)
    assert not is_err
    assert body["columns"] == ["v", "v__1", "v__2"]
    assert pq.read_table(ctx_ws(ctx) / "data" / "dedup.parquet").num_rows == 1


# ── 2. 超预算 / 非法 SQL / 权限拒绝：不产文件、不静默截断 ────────────────────


@_async_test
async def test_auto_limit_overflow_budget_exceeded_writes_nothing(env, monkeypatch):
    _make, ctx, _ = env
    calls = []

    def fake_exec(sql, **kwargs):
        calls.append(sql)
        # 模拟源侧按 LIMIT 51 返回满 51 行（预算 max_rows=50）
        return pd.DataFrame({"id": range(51)}), 5, 51

    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", fake_exec)
    res = await export_query_file({"sql": "SELECT id FROM orders", "max_rows": 50})
    body, is_err = _payload(res)
    assert is_err and body["file_written"] is False and body["row_budget_exceeded"] is True
    assert body["max_rows"] == 50 and body["fetched_rows"] == 51
    data_dir = ctx_ws(ctx) / "data"
    assert not data_dir.exists() or not list(data_dir.glob("*.parquet"))
    assert "LIMIT 51" in calls[0].upper() and "LIMIT 50" not in calls[0].upper()  # 补 LIMIT max_rows+1 探测溢出


@_async_test
async def test_explicit_limit_over_budget_or_non_positive_rejected_before_execute(env, monkeypatch):
    calls = []
    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission",
                        lambda *a, **k: calls.append(a) or (pd.DataFrame({"a": [1]}), 1, 1))
    over = await export_query_file({"sql": "SELECT a FROM orders LIMIT 500", "max_rows": 100})
    b1, e1 = _payload(over)
    assert e1 and b1["file_written"] is False and b1["source_limit"] == 500

    zero = await export_query_file({"sql": "SELECT a FROM orders LIMIT 0"})
    b2, e2 = _payload(zero)
    assert e2 and b2["file_written"] is False
    assert calls == []


@_async_test
async def test_ddl_and_multi_statement_rejected_before_execute(env, monkeypatch):
    calls = []
    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission",
                        lambda *a, **k: calls.append(a))
    for bad in ("DROP TABLE orders", "SELECT 1; DROP TABLE orders"):
        res = await export_query_file({"sql": bad})
        body, is_err = _payload(res)
        assert is_err and body["file_written"] is False
    assert calls == []


@_async_test
async def test_permission_denied_and_raw_error_sanitized(env, monkeypatch):
    def denied(sql, **kwargs):
        raise PermissionError("Access denied for user root@10.0.0.9 to table secret_pay")

    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", denied)
    res = await export_query_file({"sql": "SELECT a FROM orders LIMIT 10"})
    text = _clean_for_llm(res)
    body, is_err = _payload(res)
    assert is_err and body["file_written"] is False
    # execute_sql 把 PermissionError 包装成 SemanticError(FORBIDDEN, blocked_at="permission")；
    # 拒绝原因文案透传（与既有 execute_sql 同口径），但原始异常栈/密码连接串绝不出现
    assert body.get("blocked_at") == "permission"
    assert "Traceback" not in text

    def boom(sql, **kwargs):
        raise RuntimeError("pymysql err: (2003, \"Can't connect to MySQL server on '10.0.0.9'\")")

    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", boom)
    res2 = await export_query_file({"sql": "SELECT a FROM orders LIMIT 10"})
    text2 = _clean_for_llm(res2)
    _b2, is_err2 = _payload(res2)
    assert is_err2 and _b2["file_written"] is False
    assert "10.0.0.9" not in text2 and "pymysql" not in text2
    assert not (ctx_ws(env[1]) / "data").exists() or not list((ctx_ws(env[1]) / "data").glob("*.parquet"))


# ── 3. 授权与模式门控（不得借导出工具放大 execute_sql / 严谨探索档权限）─────────


@_async_test
async def test_sql_branch_requires_execute_sql_grant_and_mode_allows(env, monkeypatch):
    _make, base_ctx, _ = env
    calls = []
    monkeypatch.setattr("backend.semantics.execute.execute_sql", lambda *a, **k: calls.append(1))

    # 仅授权导出 + 语义（如 analyst）：sql 分支拒，intent_json 分支可用
    ctx_no_sql, _, _ = _make(allowed=(EXPORT_QUALIFIED, RUN_SEMANTIC_QUALIFIED))
    tok = ctxmod.set_execution_context(ctx_no_sql)
    try:
        res = await export_query_file({"sql": "SELECT a FROM t LIMIT 5"})
        body, is_err = _payload(res)
        assert is_err and body["file_written"] is False and "execute_sql" in body["error"]
        assert calls == []

        async def fake_core(payload, c, *, row_limit=None, llm_preview=False, allow_partial=False):
            assert row_limit is None and llm_preview is False and allow_partial is False
            return {"ok": True, "columns": ["a"], "rows": [{"a": 1}], "row_count": 1,
                    "may_be_limited": False, "object": "订单"}, False

        monkeypatch.setattr(semantic_query, "execute_semantic_core", fake_core)
        res_ok = await export_query_file({"intent_json": {"object": "订单", "metrics": ["订单量"]},
                                            "file_name": "only_intent"})
        b_ok, e_ok = _payload(res_ok)
        assert not e_ok and b_ok["file_written"] is True and b_ok["row_count"] == 1
    finally:
        ctxmod._context_var.reset(tok)

    # 授权了 execute_sql，但严谨 / 探索档本轮硬禁 execute_sql：sql 分支拒，intent_json 放行
    for mode in ("rigorous", "explore"):
        ctx_mode, ws_mode, _ = _make(allowed=(EXPORT_QUALIFIED, EXEC_SQL_QUALIFIED, RUN_SEMANTIC_QUALIFIED),
                                     chat_mode=mode)
        tok = ctxmod.set_execution_context(ctx_mode)
        try:
            r_sql = await export_query_file({"sql": "SELECT a FROM t LIMIT 5", "file_name": f"m_{mode}"})
            bm, em = _payload(r_sql)
            assert em and bm["file_written"] is False
            assert "intent_json" in (bm.get("hint") or "")

            async def fake_core2(payload, c, *, row_limit=None, llm_preview=False, allow_partial=False):
                return {"ok": True, "columns": ["a"], "rows": [{"a": 9}], "row_count": 1,
                        "may_be_limited": False}, False

            monkeypatch.setattr(semantic_query, "execute_semantic_core", fake_core2)
            r_int = await export_query_file({"intent_json": {"object": "订单"}, "file_name": f"ok_{mode}"})
            bi, ei = _payload(r_int)
            assert not ei and bi["file_written"] is True
        finally:
            ctxmod._context_var.reset(tok)

    # 二选一校验：两个都给或都不给均拒
    for bad_args in ({}, {"sql": "SELECT 1 LIMIT 1", "intent_json": {"object": "订单"}}):
        r_both = await export_query_file(bad_args)
        bb, eb = _payload(r_both)
        assert eb and bb["file_written"] is False
    assert calls == []


# ── 4. 语义路（intent_json）：row_limit=None、闸门截断拒写、禁 SQL 字段 ─────────


@_async_test
async def test_intent_export_passes_row_limit_none_and_strips_identity(env, monkeypatch):
    _make, ctx, _ = env
    seen = {}

    async def fake_core(payload, c, *, row_limit=None, llm_preview=False, allow_partial=False):
        seen.clear()
        seen.update(payload)
        seen["_kw"] = (row_limit, llm_preview, allow_partial)
        return {
            "ok": True,
            "columns": ["地区", "金额"], "rows": [{"地区": "华东", "金额": 10 + i} for i in range(300)],
            "row_count": 300, "may_be_limited": False, "object": "订单", "query_mode": "semantic",
            "applied_rls": ["华东"], "masked_columns": ["手机号"],
        }, False

    monkeypatch.setattr(semantic_query, "execute_semantic_core", fake_core)
    intent = {"object": "订单", "metrics": ["销售额"], "datasource_id": 999, "user_id": 888}
    res = await export_query_file({"intent_json": json.dumps(intent), "site": "中国",
                                      "file_name": "cn_sales", "max_rows": 500})
    body, is_err = _payload(res)
    assert not is_err and body["row_count"] == 300
    assert "datasource_id" not in seen and "user_id" not in seen and "workspace_id" not in seen
    assert seen["dry_run"] is False and seen["site"] == "中国"
    assert seen["_kw"] == (None, False, False)
    assert 1 <= seen["limit"] <= 1000 and "gt" not in json.dumps(seen.get("filters") or [])
    assert body["may_be_limited"] is False and body["page_count"] == 1
    assert "governance_notes" in body
    t = pq.read_table(ctx_ws(ctx) / "data" / "cn_sales.parquet")
    assert t.num_rows == 300 and t.column_names == ["地区", "金额"]


@_async_test
async def test_intent_export_auto_paginates_over_5000_without_partial(env, monkeypatch):
    """截图 63 回归：源侧 23,450 行自动分页拉全，单页 limit<=2000，绝不撞 5,000 截断。"""
    _make, ctx, _ = env
    total = 23450
    seen_limits, seen_orders, oss_calls = [], [], []

    async def fake_core(payload, c, *, row_limit=None, llm_preview=False, allow_partial=False):
        assert row_limit is None and llm_preview is False and allow_partial is False
        seen_limits.append(payload["limit"])
        seen_orders.append(payload.get("order"))
        after = None
        for f in payload.get("filters") or []:
            if f.get("op") == "gt":
                after = f.get("value")
        start = 0 if after is None else int(str(after)[1:]) + 1
        end = min(total, start + int(payload["limit"]))
        rows = [{"账号编码": f"A{k:06d}", "值": k} for k in range(start, end)]
        return {
            "ok": True, "columns": ["账号编码", "值"], "rows": rows, "row_count": len(rows),
            "effective_limit": payload["limit"], "may_be_limited": len(rows) >= payload["limit"],
            "gate_truncated": False, "object": "应用事件",
        }, False

    monkeypatch.setattr(semantic_query, "execute_semantic_core", fake_core)

    def fake_oss(ws_dir, user_id, session_key, rel):
        oss_calls.append(rel)
        return {"synced_to_oss": True}

    monkeypatch.setattr("backend.modules.mind.execution.sdk_tools.query_file_export._sync_oss", fake_oss)
    res = await export_query_file({
        "intent_json": {"object": "应用事件", "dimensions": ["账号编码"]},
        "file_name": "full_23k", "max_rows": 30000,
    })
    body, is_err = _payload(res)
    assert not is_err, body
    assert body["file_written"] is True and body["row_count"] == total
    assert body["may_be_limited"] is False and body["page_count"] == 24
    assert len(body["preview_rows"]) <= 10
    assert max(seen_limits) <= 1000 and all(1 <= n <= 2000 for n in seen_limits)
    assert all(o == [{"by": "账号编码", "desc": False}] for o in seen_orders)
    assert len(oss_calls) == 1
    t = pq.read_table(ctx_ws(ctx) / "data" / "full_23k.parquet")
    assert t.num_rows == total


@_async_test
async def test_intent_export_user_target_limit_and_page_by_required(env, monkeypatch):
    _make, ctx, _ = env

    async def fake_core(payload, c, *, row_limit=None, llm_preview=False, allow_partial=False):
        after = None
        for f in payload.get("filters") or []:
            if f.get("op") == "gt":
                after = f.get("value")
        start = 0 if after is None else int(str(after)[1:]) + 1
        end = min(100000, start + int(payload["limit"]))
        rows = [{"编码": f"K{k:06d}", "地区": "华东"} for k in range(start, end)]
        return {
            "ok": True, "columns": ["编码", "地区"], "rows": rows, "row_count": len(rows),
            "effective_limit": payload["limit"], "may_be_limited": len(rows) >= payload["limit"],
        }, False

    monkeypatch.setattr(semantic_query, "execute_semantic_core", fake_core)
    # 显式 intent.limit=50000 作为导出目标最大行数：自动分页完成并标 may_be_limited=True
    r1 = await export_query_file({
        "intent_json": {"object": "应用事件", "dimensions": ["编码"], "limit": 50000},
        "file_name": "target_50k",
    })
    b1, e1 = _payload(r1)
    assert not e1 and b1["row_count"] == 50000 and b1["may_be_limited"] is True
    assert b1["user_limit_reached"] is True

    # 多列维度、结果超过单批且未给 page_by：显式 BATCH_PAGE_BY_REQUIRED 而非撞 5,000
    r2 = await export_query_file({
        "intent_json": {"object": "应用事件", "dimensions": ["编码", "地区"]},
        "file_name": "no_page_by", "max_rows": 5000,
    })
    b2, e2 = _payload(r2)
    assert e2 and b2["file_written"] is False
    assert b2["error_code"] == "BATCH_PAGE_BY_REQUIRED"
    assert not (ctx_ws(ctx) / "data" / "no_page_by.parquet").exists()


@_async_test
async def test_intent_gate_truncation_refuses_to_write_partial(env, monkeypatch):
    _make, ctx, _ = env

    async def fake_core(payload, c, *, row_limit=None, llm_preview=False, allow_partial=False):
        # 模拟 gates.py df.head(5000) 截断：返回 5000 行但源侧 row_count=6000
        return {"ok": True, "columns": ["a"], "rows": [{"a": i} for i in range(5000)],
                "row_count": 6000, "gate_truncated": True}, False

    monkeypatch.setattr(semantic_query, "execute_semantic_core", fake_core)
    res = await export_query_file({"intent_json": {"object": "订单"}, "file_name": "truncated_sem"})
    body, is_err = _payload(res)
    assert is_err and body["file_written"] is False and body["returned_rows"] == 5000
    assert body["row_count"] == 6000 and body["error_code"] == "PAGE_INCOMPLETE"
    assert not (ctx_ws(ctx) / "data" / "truncated_sem.parquet").exists()


@_async_test
async def test_intent_real_parse_rejects_sql_field(env, monkeypatch):
    """走真实 `_execute_single` + 真实 `parse_intent`（只桩定源步），证明 intent_json 塞 sql 必被拒。"""
    _make, ctx, _ = env

    async def fake_src(payload, c):
        return None, None

    monkeypatch.setattr(semantic_query, "_resolve_effective_source", fake_src)
    res = await export_query_file({
        "intent_json": {"object": "订单", "sql": "SELECT a FROM secret_tbl"},
        "file_name": "sql_in_intent",
    })
    _clean_for_llm(res)
    body, is_err = _payload(res)
    assert is_err and body["file_written"] is False
    assert not (ctx_ws(ctx) / "data" / "sql_in_intent.parquet").exists()


# ── 5. 文件名防穿越与覆盖保护 ────────────────────────────────────────────────


@_async_test
async def test_file_name_traversal_and_overwrite_guard(env, monkeypatch):
    _make, ctx, tmp_root = env
    monkeypatch.setattr("backend.semantics.execute.execute_sql", lambda *a, **k: _simple_sem_result())

    for bad in ("../escape", "sub/dir", ".hidden", "a\\b"):
        r = await export_query_file({"sql": "SELECT a FROM t LIMIT 5", "file_name": bad})
        b, e = _payload(r)
        assert e and b["file_written"] is False
    assert not (tmp_root / "escape.parquet").exists()

    ok1 = await export_query_file({"sql": "SELECT a FROM t LIMIT 5", "file_name": "orders"})
    b1, _ = _payload(ok1)
    assert b1["row_count"] == 2 and b1["path"] == "data/orders.parquet"

    dup = await export_query_file({"sql": "SELECT a FROM t LIMIT 5", "file_name": "orders.parquet"})
    bd, ed = _payload(dup)
    assert ed and bd["file_written"] is False and "已存在" in bd["error"]

    over = await export_query_file({"sql": "SELECT a FROM t LIMIT 5", "file_name": "orders",
                                       "overwrite": True})
    bo, eo = _payload(over)
    assert not eo and bo["file_written"] is True
    # 临时文件已原子切换清理
    assert list((ctx_ws(ctx) / "data").glob("*.parquet")) == [ctx_ws(ctx) / "data" / "orders.parquet"]
    assert not list((ctx_ws(ctx) / "data").glob("*.tmp.parquet"))


def _simple_sem_result():
    class _R:
        rows = [[1, "a"], [2, "b"]]
        columns = [SimpleNamespace(name="id"), SimpleNamespace(name="label")]
        row_count = 2
        elapsed_ms = 2
        warnings: list = []

    return _R()


# ── 6. 身份与通道隔离（仅 Chat 登录用户 + 会话工作区）──────────────────────────


@_async_test
async def test_external_mcp_non_session_and_anonymous_rejected(env):
    _make, ctx, _ = env
    # 外部 MCP 标记 → 拒
    ctx.extra["external_mcp"] = True
    r1 = await export_query_file({"sql": "SELECT a FROM t LIMIT 5"})
    b1, e1 = _payload(r1)
    assert e1 and b1["file_written"] is False and "Chat" in b1["error"]
    ctx.extra.pop("external_mcp")

    # 非会话工作区 runtime（workspace 不在 root/workspace）→ 拒
    orig_ws = ctx.extra["secure_runtime"].workspace
    ctx.extra["secure_runtime"].workspace = str(Path(orig_ws).parent / "elsewhere")
    r2 = await export_query_file({"sql": "SELECT a FROM t LIMIT 5"})
    b2, e2 = _payload(r2)
    assert e2 and b2["file_written"] is False
    ctx.extra["secure_runtime"].workspace = orig_ws

    # 匿名/无身份 user_id=0 → 拒
    ctx.user_id = 0
    r3 = await export_query_file({"sql": "SELECT a FROM t LIMIT 5"})
    b3, e3 = _payload(r3)
    assert e3 and b3["file_written"] is False


# ── 7. SQL 审批闸门：approved 只转 CSV 不重跑 SQL；pending 不产文件 ─────────────


@_async_test
async def test_approval_approved_converts_csv_without_rerun(env, monkeypatch):
    _make, ctx, _ = env
    ws = ctx_ws(ctx)
    csv_dir = ws / "sql-approvals"
    csv_dir.mkdir(parents=True, exist_ok=True)
    with (csv_dir / "approval-1.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "amt"])
        w.writerow(["1", "12.5"])
        w.writerow(["2", "3.5"])

    async def fake_gate(args, c, sql):
        return {
            "content": [{"type": "text", "text": json.dumps({
                "approved": True, "verdict": "warn", "row_count": 2,
                "columns": ["id", "amt"], "result_file": "sql-approvals/approval-1.csv",
                "truncated": False, "warnings": [],
            })}],
        }

    monkeypatch.setattr(qt, "_sql_approval_gate", fake_gate)
    exec_calls = []
    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission",
                        lambda *a, **k: exec_calls.append(1))

    res = await export_query_file({"sql": "SELECT id, amt FROM t LIMIT 5", "file_name": "appr"})
    _clean_for_llm(res)
    body, is_err = _payload(res)
    assert not is_err and body["file_written"] is True
    assert body["from_sql_approval"] is True
    assert body["value_format"] == "strings_from_approval_csv"
    assert body["may_be_limited"] is True
    assert exec_calls == []  # 绝不重跑 SQL
    t = pq.read_table(ws / "data" / "appr.parquet")
    assert t.column("amt").to_pylist() == ["12.5", "3.5"]  # 如实保留字符串类型
    assert any("CAST" in w for w in body["warnings"])


@_async_test
async def test_approval_pending_and_unsafe_csv_path_no_file(env, monkeypatch):
    _make, ctx, _ = env

    async def gate_pending(args, c, sql):
        return {"content": [{"type": "text", "text": json.dumps(
            {"pending": True, "verdict": "warn", "message": "待审批"})}]}

    monkeypatch.setattr(qt, "_sql_approval_gate", gate_pending)
    r1 = await export_query_file({"sql": "SELECT a FROM t LIMIT 5", "file_name": "pend"})
    b1, e1 = _payload(r1)
    assert e1 and b1["file_written"] is False

    async def gate_bad_path(args, c, sql):
        return {"content": [{"type": "text", "text": json.dumps(
            {"approved": True, "result_file": "../../etc/passwd", "row_count": 1})}]}

    monkeypatch.setattr(qt, "_sql_approval_gate", gate_bad_path)
    r2 = await export_query_file({"sql": "SELECT a FROM t LIMIT 5", "file_name": "badp"})
    b2, e2 = _payload(r2)
    assert e2 and b2["file_written"] is False
    assert not (ctx_ws(ctx) / "data" / "pend.parquet").exists()
    assert not (ctx_ws(ctx) / "data" / "badp.parquet").exists()


# ── 8. OSS 湖仓同步：按 manifest size 核验，不假报已上云 ─────────────────────


@_async_test
async def test_oss_sync_manifest_verification(env, monkeypatch):
    _make, ctx, _ = env
    monkeypatch.setattr("backend.semantics.execute.execute_sql", lambda *a, **k: _simple_sem_result())
    monkeypatch.setattr(session_cloud, "sync_available", lambda: True)
    monkeypatch.setattr(session_cloud, "cloud_sync_enabled", lambda uid: True)
    monkeypatch.setattr(session_cloud, "sync_session",
                        lambda *a, **k: {"uploaded": 1, "skipped": 0})

    state = {"size_delta": 0}
    real_stat_size = {}

    def fake_manifest(root):
        size = real_stat_size["size"] + state["size_delta"]
        return {"data/oss_ok.parquet": {"size": size}}

    monkeypatch.setattr(session_cloud, "read_manifest", fake_manifest)

    # 先让 size 正确：第一次执行前拿不到 size，包一层 lambda 动态读文件大小
    monkeypatch.setattr(session_cloud, "read_manifest",
                        lambda root: {"data/oss_ok.parquet": {
                            "size": (ctx_ws(ctx) / "data" / "oss_ok.parquet").stat().st_size + state["size_delta"]}})

    ok = await export_query_file({"sql": "SELECT a FROM t LIMIT 5", "file_name": "oss_ok"})
    bo, eo = _payload(ok)
    assert not eo and bo["oss_sync"]["synced_to_oss"] is True

    # 清单里 size 与本地不一致（漏传/半传）→ 显式报未确认上云
    state["size_delta"] = 123
    bad = await export_query_file({"sql": "SELECT a FROM t LIMIT 5", "file_name": "oss_ok", "overwrite": True})
    bb, eb = _payload(bad)
    assert not eb and bb["oss_sync"]["synced_to_oss"] is False
    assert any("OSS" in w for w in bb["warnings"])


# ── 9. 注册表 / 外部 MCP 隔离 / 沙箱 timeout 与内存 / 提示词条件注入 ─────────────


def test_tool_registry_and_gateway_isolation():
    from backend.modules.mind.execution import sdk_tools
    from backend.modules.mind.execution.external_mcp.server import GATEWAY_TOOLS
    from backend.modules.mind.execution.sdk_tools.compat import to_json_schema
    from backend.modules.mind.execution.sdk_tools import workspace_tools

    assert "export_query_file" in sdk_tools.TOOL_SERVER_TOOLS["query"][1]
    assert "export_query_parquet" not in sdk_tools.TOOL_SERVER_TOOLS["query"][1]  # 旧名已退役
    spec = next(s for s in qt.TOOL_SPECS if s["name"] == "export_query_file")
    assert spec["handler"] is export_query_file
    assert set(EXPORT_TOOL_SPEC["schema"]) >= {"sql", "intent_json", "format", "site", "file_name", "max_rows"}
    assert "handler" not in EXPORT_TOOL_SPEC  # handler 在 query_tools 挂载时注入，spec 保持纯声明

    built = sdk_tools.build_tool_servers(
        "qoder", None, selection={"query": ["export_query_file"]})
    assert EXPORT_QUALIFIED in built["allowed_tools"]
    assert "datahub_query" in built["servers"]

    # 外部 MCP 网关白名单绝不包含该工具
    assert "export_query_file" not in GATEWAY_TOOLS
    assert "export_query_parquet" not in GATEWAY_TOOLS

    # bash schema：timeout 可选，command 必填
    bash_schema = to_json_schema(workspace_tools.SPECS["bash"][1])
    assert bash_schema.get("required", []) == ["command"]
    assert "timeout" in bash_schema["properties"]


def test_sandbox_memory_timeout_helpers_and_worker_timeout(tmp_path, monkeypatch):
    monkeypatch.delenv("ADH_SANDBOX_MEMORY_MB", raising=False)
    assert _sandbox_memory_mb() == 1024
    monkeypatch.setenv("ADH_SANDBOX_MEMORY_MB", "64")
    assert _sandbox_memory_mb() == 256
    monkeypatch.setenv("ADH_SANDBOX_MEMORY_MB", "99999")
    assert _sandbox_memory_mb() == 4096

    assert _outer_comm_timeout({"command": "sleep 5", "timeout": 90}, 60) == 100
    assert _outer_comm_timeout({"command": "sleep 5", "timeout": 10}, 60) == 60
    assert _outer_comm_timeout({"command": "sleep 5"}, 60) == 60

    # worker 本地子进程超时返回 124（ROOT 指到临时目录，避免 /workspace 不存在）
    monkeypatch.setattr(sandbox_worker, "ROOT", tmp_path)
    t0 = time.monotonic()
    r = sandbox_worker.execute("bash", {"command": "sleep 5", "timeout": 1})
    elapsed = time.monotonic() - t0
    assert r["exit_code"] == 124 and r["timed_out"] is True and r["timeout_sec"] == 1
    assert elapsed < 4.0

    ok = sandbox_worker.execute("bash", {"command": "echo hello", "timeout": 10})
    assert ok["exit_code"] == 0 and ok["stdout"].strip() == "hello"


def test_skill_format_rules_and_resident_prompt_no_duplication():
    """格式口径归 skills（用户口径）；常驻提示词不点名导出工具、不双写格式细则（防双源漂移）。"""
    from backend.modules.mind.execution import prompt_composer

    skills_root = Path("backend/modules/mind/config/skills")
    da = (skills_root / "data-analysis" / "SKILL.md").read_text(encoding="utf-8")
    pro = (skills_root / "pro-analysis" / "SKILL.md").read_text(encoding="utf-8")
    rd = (skills_root / "report-delivery" / "SKILL.md").read_text(encoding="utf-8")
    assert 'export_query_file' in da and 'format="parquet"' in da
    assert 'export_query_file' in pro and 'format="parquet"' in pro
    assert 'export_query_file' in rd and 'format="xlsx"' in rd and 'format="csv"' in rd

    def caps(*names):
        return {"tools": [{"name": n, "description": ""} for n in names]}

    full = caps(EXPORT_QUALIFIED, WS_PREFIX + "bash", WS_PREFIX + "write", WS_PREFIX + "read")
    p = prompt_composer.compose_system_prompt(None, [], username="u", user_role="admin",
                                              capabilities=full, user_id=0, authorized_sites=[])
    import inspect
    assert not hasattr(prompt_composer, "PARQUET_SCRIPT_ANALYSIS_RULES")
    assert "跨源与批量数据分析：Parquet" not in p
    src = inspect.getsource(prompt_composer)
    assert "export_query_file" not in src and "export_query_parquet" not in src


def test_grant_script_plan_only_touches_query_and_is_idempotent():
    mod = pytest.importorskip("ops.grant_query_file_export_tool", reason="ops/ 为本地不入库目录")
    row = {"tools": {"standard": ["read", "write", "bash"], "mcp": {
        "query": ["check_sql", "export_query_parquet"], "semantic": ["run_semantic_query"]}}}
    t1, add1, rem1 = mod._plan(row)
    assert add1 == ["export_query_file"] and rem1 == ["export_query_parquet"]
    assert t1["mcp"]["query"] == ["check_sql", "export_query_file"]
    assert t1["mcp"]["semantic"] == ["run_semantic_query"]
    t2, add2, rem2 = mod._plan({"tools": t1})
    assert add2 == [] and rem2 == [] and t2 == t1
    # 默认不顺带开 execute_sql；with_execute_sql 才追加
    t3, add3, rem3 = mod._plan({"tools": {"mcp": {"query": []}}}, with_execute_sql=True)
    assert add3 == ["export_query_file", "execute_sql"] and rem3 == []
    assert t3["mcp"]["query"] == ["export_query_file", "execute_sql"]


# ── 10. 多格式导出（csv / xlsx / jsonl）与格式/后缀一致性预校验 ──────────────────


@_async_test
async def test_csv_export_explicit_and_inferred_by_suffix(env, monkeypatch):
    _make, ctx, _ = env

    class _R:
        rows = [[1, "中文,逗号"], [2, None]]
        columns = [SimpleNamespace(name="id"), SimpleNamespace(name="memo")]
        row_count = 2
        elapsed_ms = 1
        warnings = []

    calls = []

    def fake_sem(sql, pol):
        calls.append(sql)
        return _R()

    monkeypatch.setattr("backend.semantics.execute.execute_sql", fake_sem)
    # format='csv' + 无后缀 file_name
    res = await export_query_file({"sql": "SELECT id, memo FROM t", "format": "csv", "file_name": "orders_csv"})
    body, is_err = _payload(res)
    assert not is_err and body["file_written"] is True and body["format"] == "csv"
    assert body["encoding"] == "utf-8-sig" and body["path"] == "data/orders_csv.csv"
    p = ctx_ws(ctx) / "data" / "orders_csv.csv"
    raw = p.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # Excel 双击不乱码的 BOM
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        got = list(csv.reader(fh))
    assert got == [["id", "memo"], ["1", "中文,逗号"], ["2", ""]]

    # 省略 format 由 file_name='inferred.csv' 推断为 csv
    res2 = await export_query_file({"sql": "SELECT id, memo FROM t", "file_name": "inferred.csv"})
    body2, is_err2 = _payload(res2)
    assert not is_err2 and body2["format"] == "csv" and body2["path"] == "data/inferred.csv"
    assert len(calls) == 2


@_async_test
async def test_xlsx_export_and_row_cap(monkeypatch, env):
    _make, ctx, _ = env

    class _R:
        rows = [[10, "甲"], [20, "乙"]]
        columns = [SimpleNamespace(name="amt"), SimpleNamespace(name="name")]
        row_count = 2
        elapsed_ms = 1
        warnings = []

    monkeypatch.setattr("backend.semantics.execute.execute_sql", lambda s, p: _R())
    res = await export_query_file({"sql": "SELECT amt, name FROM t", "format": "xlsx", "file_name": "交付明细"})
    body, is_err = _payload(res)
    assert not is_err and body["file_written"] is True and body["format"] == "xlsx"
    assert body["sheet_name"] == "data" and body["path"] == "data/交付明细.xlsx"

    from openpyxl import load_workbook
    wb = load_workbook(ctx_ws(ctx) / "data" / "交付明细.xlsx", read_only=True)
    try:
        rows = [list(r) for r in wb["data"].iter_rows(values_only=True)]
    finally:
        wb.close()
    assert rows == [["amt", "name"], [10, "甲"], [20, "乙"]]

    # xlsx 超 Excel 数据行上限时显式拒、不产文件：工具入口按 xlsx 上限收敛 max_rows 拦截
    import backend.modules.mind.execution.sdk_tools.query_file_export as qfe
    monkeypatch.setattr(qfe, "_XLSX_MAX_DATA_ROWS", 1)
    over = await export_query_file({"sql": "SELECT amt, name FROM t", "format": "xlsx", "file_name": "too_many.xlsx"})
    b_over, e_over = _payload(over)
    assert e_over and b_over["file_written"] is False
    assert not (ctx_ws(ctx) / "data" / "too_many.xlsx").exists()
    # 底层写盘函数自身的 Excel 上限护栏同样独立生效（即便直接调用也不产 xlsx）
    frag, err = qfe._write_export_file([[1], [2]], ["a"], ctx_ws(ctx), "direct", "xlsx", False, [])
    assert frag is None and "Excel" in err
    assert not (ctx_ws(ctx) / "data" / "direct.xlsx").exists()


@_async_test
async def test_jsonl_export_serialized_types_and_outbound_guard(env, monkeypatch):
    from datetime import datetime as dt
    from decimal import Decimal

    _make, ctx, _ = env

    class _R:
        rows = [["ip-value", dt(2026, 12, 30, 12, 0, 0), Decimal("3.14")]]
        columns = [SimpleNamespace(name="ip"), SimpleNamespace(name="ts"), SimpleNamespace(name="ratio")]
        row_count = 1
        elapsed_ms = 1
        warnings = []

    monkeypatch.setattr("backend.semantics.execute.execute_sql", lambda s, p: _R())
    res = await export_query_file({"sql": "SELECT ip, ts, ratio FROM t", "format": "jsonl", "file_name": "records"})
    _clean_for_llm(res)  # 列名 ip 作值不出站拦截，JSONL 文件内容也不进文本键名
    body, is_err = _payload(res)
    assert not is_err and body["file_written"] is True and body["format"] == "jsonl"
    lines = (ctx_ws(ctx) / "data" / "records.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    obj = json.loads(lines[0])
    assert obj == {"ip": "ip-value", "ts": "2026-12-30T12:00:00", "ratio": "3.14"}


@_async_test
async def test_format_mismatch_and_unknown_format_rejected_before_query(env, monkeypatch):
    _make, ctx, _ = env
    calls = []

    def fake_sem(sql, pol):
        calls.append(sql)
        raise AssertionError("格式预校验失败不应触发源侧查询")

    monkeypatch.setattr("backend.semantics.execute.execute_sql", fake_sem)

    mismatch = await export_query_file({"sql": "SELECT a FROM t", "format": "parquet", "file_name": "a.csv"})
    b1, e1 = _payload(mismatch)
    assert e1 and b1["file_written"] is False and "不一致" in b1["error"]

    bad_fmt = await export_query_file({"sql": "SELECT a FROM t", "format": "xml"})
    b2, e2 = _payload(bad_fmt)
    assert e2 and b2["file_written"] is False and "format 不支持" in b2["error"]

    bad_suffix = await export_query_file({"sql": "SELECT a FROM t", "file_name": "a.txt"})
    b3, e3 = _payload(bad_suffix)
    assert e3 and b3["file_written"] is False and "不受支持" in b3["error"]
    assert calls == []
    data_dir = ctx_ws(ctx) / "data"
    assert not data_dir.exists() or not list(data_dir.glob("*"))
