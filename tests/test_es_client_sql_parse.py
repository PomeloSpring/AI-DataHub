"""ES SQL 词法解析、游标续取、超时分类与诚实截断回执的窄单测（全离线 mock）。"""
from __future__ import annotations

import asyncio
import json

import pandas as pd
import pytest
import requests

import backend.core.enforcer as enf_mod
import backend.core.es_client as es
import backend.core.query_executor as qexec
import backend.modules.mind.execution.sdk_tools.query_tools as qt
import backend.modules.mind.execution.sdk_tools.context as ctxmod
from backend.modules.mind.execution.models import ExecutionContext
from backend.core.enforcer import PermissionEnforcer, PermissionResult


def _ctx(**kw) -> es.EsCtx:
    base = dict(
        datasource_id=88, label="测试ES源", base_url="https://es-inner.invalid:9200",
        username="", password="", api_key="", verify_certs=True, timeout_sec=20,
        max_rows=1000, allowed=("idx-name",),
    )
    base.update(kw)
    return es.EsCtx(**base)


# ── 词法归一与 SELECT 校验 ───────────────────────────────────────────────

def test_substring_from_is_not_extracted_as_index():
    scope = _ctx()
    query, cap, declared = es._validate_select(
        "SELECT SUBSTRING(evenTime FROM 1 FOR 7) AS m FROM \"idx-name\" LIMIT 100", scope)
    assert es.from_indexes(query) == ["idx-name"]
    assert "SUBSTRING" in query and "FROM 1 FOR 7" in query
    assert (cap, declared) == (100, 100)


def test_limit_comma_zero_normalized_and_nonzero_offset_rejected():
    scope = _ctx()
    query, cap, declared = es._validate_select(
        'SELECT "app.keyword" FROM "idx-name" LIMIT 0, 200', scope)
    assert query.endswith("LIMIT 200") and (cap, declared) == (200, 200)

    for sql in (
        'SELECT "app.keyword" FROM "idx-name" LIMIT 10, 200',
        'SELECT "app.keyword" FROM "idx-name" LIMIT 20 OFFSET 5',
    ):
        with pytest.raises(es.EsError) as ei:
            es.parse_select(sql, scope)
        msg = str(ei.value)
        assert "OFFSET" in msg and "不会被静默丢弃" in msg
        # 不得把非零 offset 静默改写成 LIMIT n
        assert "LIMIT 200" not in msg or "WHERE" in msg


def test_backtick_identifiers_normalized_to_double_quotes():
    scope = _ctx(allowed=("idx-name",))
    query, cap = es.parse_select("SELECT `@timestamp` FROM `idx-name` LIMIT 10", scope)
    assert '"@timestamp"' in query and 'FROM "idx-name"' in query and cap == 10


def test_string_double_dash_and_semicolon_not_treated_as_comment_or_statement_break():
    scope = _ctx()
    q1, _ = es.parse_select('SELECT "a" FROM "idx-name" WHERE "tag" = \'a--b\' LIMIT 5', scope)
    assert "'a--b'" in q1
    q2, _ = es.parse_select('SELECT "a" FROM "idx-name" WHERE "tag" = \'x;y\' LIMIT 5;', scope)
    assert "'x;y'" in q2 and q2.endswith("LIMIT 5")
    with pytest.raises(es.EsError):
        es.parse_select('SELECT "a" FROM "idx-name" LIMIT 5; DROP TABLE x', scope)


def test_non_substring_subquery_from_rejected():
    scope = _ctx()
    with pytest.raises(es.EsError):
        es.parse_select('SELECT "a" FROM "idx-name" WHERE "a" IN (SELECT b FROM other) LIMIT 5', scope)


def test_max_rows_cap_is_reported_not_silent():
    scope = _ctx(max_rows=50)
    query, cap, declared = es._validate_select(
        'SELECT "a" FROM "idx-name" LIMIT 500', scope)
    assert query.endswith("LIMIT 50") and (cap, declared) == (50, 500)


# ── 游标续取与关闭 ───────────────────────────────────────────────────────

def test_run_sql_follows_cursor_and_closes_remaining(monkeypatch):
    calls: list[dict] = []
    pages = [
        {"columns": [{"name": "a", "type": "integer"}], "rows": [[i] for i in range(200)], "cursor": "c1"},
        {"rows": [[i] for i in range(200, 350)], "cursor": "c2"},
    ]

    def fake_request(method, path, *, params=None, json_body=None, ctx=None):
        calls.append({"method": method, "path": path, "body": json_body})
        if path == es._SQL_CLOSE_PATH:
            return {"succeeded": True}
        assert path == es._SQL_PATH
        return pages[len([c for c in calls if c["path"] == es._SQL_PATH]) - 1]

    monkeypatch.setattr(es, "_request", fake_request)
    out = es.run_sql('SELECT "a" FROM "idx-name" LIMIT 350', ctx=_ctx())
    assert out["row_count"] == 350 and out["incomplete"] is False
    assert out["limit_applied"] == 350 and out["declared_limit"] == 350 and out["limit_capped"] is False
    sql_calls = [c for c in calls if c["path"] == es._SQL_PATH]
    assert "query" in sql_calls[0]["body"] and sql_calls[0]["body"]["fetch_size"] == 350
    assert sql_calls[1]["body"] == {"cursor": "c1"}
    close_calls = [c for c in calls if c["path"] == es._SQL_CLOSE_PATH]
    assert len(close_calls) == 1 and close_calls[0]["body"] == {"cursor": "c2"}


def test_run_sql_repeated_cursor_marks_incomplete_without_infinite_loop(monkeypatch):
    def fake_request(method, path, *, params=None, json_body=None, ctx=None):
        if path == es._SQL_CLOSE_PATH:
            return {}
        if "cursor" in json_body:
            return {"rows": [[1]], "cursor": "same-cursor"}
        return {"columns": [{"name": "a"}], "rows": [[1]], "cursor": "same-cursor"}

    monkeypatch.setattr(es, "_request", fake_request)
    out = es.run_sql('SELECT "a" FROM "idx-name" LIMIT 500', ctx=_ctx())
    assert out["incomplete"] is True and out["row_count"] < 500


# ── 超时/连接分类 ────────────────────────────────────────────────────────

@pytest.mark.parametrize("exc,cat,needle,forbidden", [
    (requests.exceptions.ConnectTimeout("https://es-inner.invalid:9200 timed out"),
     "connectivity", "连接超时", "扫描量/分组基数过大"),
    (requests.exceptions.Timeout("read timed out"), "query_timeout", "读取超时", "es-inner"),
    (requests.exceptions.ConnectionError("Connection refused es-inner:9200"),
     "connectivity", "连接失败", "es-inner"),
])
def test_request_exception_taxonomy_has_no_infra_leak(monkeypatch, exc, cat, needle, forbidden):
    class _Sess:
        def request(self, **kwargs):
            raise exc

    monkeypatch.setattr(es, "_session_for", lambda ctx: _Sess())
    with pytest.raises(es.EsError) as ei:
        es._request("POST", es._SQL_PATH, json_body={"query": "SELECT 1"}, ctx=_ctx())
    assert getattr(ei.value, "exec_category", "") == cat
    assert needle in str(ei.value)
    assert forbidden not in str(ei.value)
    assert "es-inner" not in str(ei.value) and "9200" not in str(ei.value)


def test_connect_timeout_distinguished_from_scan_size(monkeypatch):
    class _Sess:
        def request(self, **kwargs):
            raise requests.exceptions.ConnectTimeout("connect timeout")

    monkeypatch.setattr(es, "_session_for", lambda ctx: _Sess())
    with pytest.raises(es.EsError) as ei:
        es._request("POST", es._SQL_PATH, json_body={}, ctx=_ctx())
    assert "不是查询扫描量" in str(ei.value)


# ── enforcer 归一与列级改写报错去 SQL 片段 ─────────────────────────────────

def test_restrict_columns_in_es_sql_err_does_not_leak_sql_or_rls_predicate(monkeypatch):
    secret_sql_fragment = 'WHERE tenant_id = \'secret-tenant-99\' AND "phone" = \'13800001111\''
    err_text = f"Parse error at line 3, column 17: SELECT a FROM t {secret_sql_fragment}"

    monkeypatch.setattr("backend.semantics.rls.apply_column_restriction",
                        lambda *a, **k: (None, [], err_text, []))
    result = PermissionResult()
    with pytest.raises(PermissionError) as ei:
        PermissionEnforcer()._restrict_columns_in_es_sql(
            'SELECT a FROM "idx-name" LIMIT 10', {"idx-name": {"hidden": [], "masked": {"phone": "partial"}}},
            88, "es", "es", result)
    msg = str(ei.value)
    assert "列级安全策略无法改写进 ES 查询" in msg
    for token in ("secret-tenant-99", "13800001111", "line 3", "column 17", "Parse error"):
        assert token not in msg


def test_enforce_sql_es_branch_normalizes_before_table_extract(monkeypatch):
    monkeypatch.setattr("backend.common.db.get_datasource_by_id",
                        lambda _id: {"id": 88, "db_type": "elasticsearch"})
    enforcer = PermissionEnforcer()
    monkeypatch.setattr(enforcer, "check_access", lambda *a, **k: PermissionResult())
    seen = {}

    import backend.semantics.sql_guard as sg
    orig = sg.extract_tables

    def spy_extract(sql, dialect="mysql"):
        seen["sql"] = sql
        seen["dialect"] = dialect
        return orig(sql, dialect)

    monkeypatch.setattr(sg, "extract_tables", spy_extract)
    sql, _ = enforcer.enforce_sql(
        'SELECT `@timestamp` FROM `idx-name` WHERE "x" = 1 LIMIT 0, 20',
        user_id=0, workspace_id=0, datasource_id=88)
    assert "`" not in sql and "LIMIT 20" in sql and "LIMIT 0" not in sql
    assert "`" not in seen["sql"]


# ── execute_query ES 分支绕开 mysql 文本切割 + warnings 透传 ─────────────────

def test_execute_query_es_branch_preserves_string_dash_and_emits_warnings(monkeypatch):
    monkeypatch.setattr(qexec, "_is_es_datasource", lambda ds_id: True)
    monkeypatch.setattr(qexec, "_extract_sql_from_text",
                        lambda s: (_ for _ in ()).throw(AssertionError("ES 不应走 mysql 文本切割")))

    def fake_run_sql(sql, ctx=None):
        assert "'a--b'" in sql
        return {
            "columns": [{"name": "a", "type": "keyword"}], "rows": [["a--b"]], "row_count": 1,
            "indexes": ["idx-name"], "limit_applied": 50, "declared_limit": 500,
            "limit_capped": True, "incomplete": False,
        }

    monkeypatch.setattr(es, "run_sql", fake_run_sql)
    monkeypatch.setattr(es, "ctx_for", lambda ds_id: _ctx())
    df, _ms, count = qexec.execute_query('SELECT "a" FROM "idx-name" WHERE "tag" = \'a--b\' LIMIT 500', datasource_id=88)
    assert count == 1 and df.attrs["es_limit_capped"] is True

    from backend.semantics import execute as sem_exec
    monkeypatch.setattr(qexec, "execute_query_with_permission",
                        lambda *a, **k: (df, 3, 1))
    res = sem_exec.execute_sql('SELECT "a" FROM "idx-name" LIMIT 500',
                               sem_exec.PolicyContext(user_id=0, datasource_id=88))
    assert res.warnings and "收紧为 50" in res.warnings[0]


# ── query_tools 截断诚实回执 ─────────────────────────────────────────────

def test_execute_sql_tool_reports_returned_vs_fetched_and_truncation_warning(monkeypatch):
    from backend.semantics.models import ResultColumn, SemanticResult
    import backend.semantics.execute as sem_exec

    cols = [ResultColumn(name="uid")]
    rows = [[i] for i in range(500)]
    fake_res = SemanticResult(columns=cols, rows=rows, row_count=500, warnings=["源侧提示"], elapsed_ms=12)
    monkeypatch.setattr(sem_exec, "execute_sql", lambda *a, **k: fake_res)
    monkeypatch.setattr(qt, "_huge_scan_guard", lambda sql, ds: None)
    monkeypatch.setattr(qt, "_resolve_datasource_arg", lambda args, ctx, hint="": 8)
    monkeypatch.setattr(qt, "_sql_approval_gate", _async_none)
    monkeypatch.setattr(qt, "_sls_time_window_notice", lambda sql, ds: "")
    monkeypatch.setattr(qt, "_datasource_db_type", lambda ds: "elasticsearch")
    monkeypatch.setattr(qt, "_target_echo", lambda ds: {"name": "测试ES源", "dialect": "es"})

    token = ctxmod.set_execution_context(ExecutionContext(
        user_id=42, username="alice", workspace_id=7, datasource_id=8, user_role="analyst"))
    try:
        out = asyncio.run(qt.execute_sql({"sql": "SELECT uid FROM idx LIMIT 500"}))
    finally:
        ctxmod.ExecutionContextVar.reset(token)

    payload = json.loads(out["content"][0]["text"])
    assert payload["row_count"] == 500 and payload["fetched_rows"] == 500 and payload["returned_rows"] == 200
    assert len(payload["rows"]) == 200 and payload["truncated"] is True
    assert "严禁拿这份截断清单" in payload["truncation_note"]
    assert "源侧提示" in payload["warnings"]


async def _async_none(*a, **k):
    return None
