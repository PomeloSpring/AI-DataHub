"""数据集在途相同查询合并（single-flight）与执行错因文案回归。

背景（2026-12-30）：
1. 同一看板多张 KPI 卡共用同一数据集、参数一致，整板并发刷新时 3~4 份相同 SQL
   同时打源库互相拖慢至 30s 读超时；合并**仅在途**相同执行（不跨用户/参数/角色 scopes，
   非 TTL 缓存，失败原样抛给所有等待方）。
2. 上游已判出 query_timeout 类别，_exec_fail_text 因映射缺失把它说成“连接/凭据不可用”。
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.modules.viz.services import dataset_service as svc


@pytest.fixture(autouse=True)
def _clean_inflight():
    svc._INFLIGHT_RUNS.clear()
    yield
    svc._INFLIGHT_RUNS.clear()


def _patch_common(monkeypatch):
    ds_row = {"id": 1, "name": "测试集", "status": "active", "sql_query": "SELECT 1 AS 值"}
    monkeypatch.setattr(svc, "get_dataset", lambda _id: dict(ds_row))
    monkeypatch.setattr(svc, "_assert_dataset_visible", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_scope_filters", lambda _id, identity: (
        [{"field": "区域", "op": "eq", "value": identity.get("scope_tag")}]
        if identity.get("scope_tag") else []
    ))
    monkeypatch.setattr(svc, "resolve_effective_source", lambda ds, identity, **k: 101)
    monkeypatch.setattr(svc, "effective_source_name", lambda _e: "测试源")
    monkeypatch.setattr(svc, "field_formats_for", lambda _ds, _cols: {})
    monkeypatch.setattr(
        "backend.modules.viz.services.report_document_service.normalize_chart_rows",
        lambda cols, rows: (cols, rows),
    )


def test_concurrent_identical_calls_share_one_execution_and_deepcopy(monkeypatch):
    _patch_common(monkeypatch)
    calls = []
    barrier = threading.Barrier(4)

    def fake_query_sql(ds, params, scopes, identity):
        calls.append((params["limit"], dict(identity)))
        time.sleep(0.2)
        return {"columns": ["值"], "rows": [{"值": 1}], "row_count": 1}

    monkeypatch.setattr(svc, "_query_sql", fake_query_sql)
    identity = {"user_id": 42, "username": "u42", "role": "analyst"}

    def worker(_):
        barrier.wait(timeout=5)
        return svc.query_dataset(1, {"limit": 10, "args": {"a": "x"}}, dict(identity))

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(worker, range(4)))

    assert len(calls) == 1, f"并发相同请求应只真实执行一次，实际 {len(calls)} 次"
    assert all(r["rows"] == [{"值": 1}] for r in results)
    # 各调用方拿到独立深拷贝，互不污染
    results[0]["rows"][0]["值"] = 999
    assert results[1]["rows"][0]["值"] == 1
    # 执行完即移除在途项，下一轮刷新必定重新取数（非 TTL 缓存）
    assert svc._INFLIGHT_RUNS == {}
    svc.query_dataset(1, {"limit": 10, "args": {"a": "x"}}, dict(identity))
    assert len(calls) == 2


def test_different_user_params_or_scopes_do_not_share(monkeypatch):
    _patch_common(monkeypatch)
    calls = []
    barrier = threading.Barrier(4)

    def fake_query_sql(ds, params, scopes, identity):
        calls.append((params.get("args"), identity["user_id"], list(scopes)))
        time.sleep(0.2)
        return {"columns": ["值"], "rows": [{"值": 1}], "row_count": 1}

    monkeypatch.setattr(svc, "_query_sql", fake_query_sql)

    cases = [
        ({"args": {"a": "x"}}, {"user_id": 1, "username": "u1"}),
        ({"args": {"a": "x"}}, {"user_id": 2, "username": "u2"}),  # 不同用户
        ({"args": {"a": "y"}}, {"user_id": 1, "username": "u1"}),  # 不同参数
        ({"args": {"a": "x"}}, {"user_id": 1, "username": "u1", "scope_tag": "华东"}),  # 不同行级 scope
    ]

    def worker(i):
        args, ident = cases[i]
        barrier.wait(timeout=5)
        return svc.query_dataset(1, dict(args), dict(ident))

    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(worker, range(4)))

    assert len(calls) == 4, "不同用户/参数/行级范围绝不可合并"


def test_leader_failure_propagates_to_waiters_and_clears_registry(monkeypatch):
    _patch_common(monkeypatch)
    calls = []
    barrier = threading.Barrier(3)

    def failing_query_sql(ds, params, scopes, identity):
        calls.append(1)
        time.sleep(0.2)
        raise ValueError("模拟执行超时文案")

    monkeypatch.setattr(svc, "_query_sql", failing_query_sql)
    identity = {"user_id": 7, "username": "u7"}

    def worker(_):
        barrier.wait(timeout=5)
        with pytest.raises(ValueError, match="模拟执行超时文案"):
            svc.query_dataset(1, {"limit": 10}, dict(identity))
        return "raised"

    with ThreadPoolExecutor(max_workers=3) as ex:
        out = list(ex.map(worker, range(3)))

    assert out == ["raised"] * 3
    assert len(calls) == 1
    assert svc._INFLIGHT_RUNS == {}


def test_exec_fail_text_query_timeout_and_ambiguous_not_misreported_as_connectivity():
    for cat, kw in (("query_timeout", "读超时"), ("ambiguous_column", "同名列")):
        # 模拟 governed_query 传来的已翻译中文文案 + exec_category
        humanized = "某个中文错因（不再含英文 timeout/ambiguous 判据）"
        out = svc._exec_fail_text(humanized, "mysql", cat)
        assert out != svc._EXEC_FAIL_HINT
        assert kw in out
        assert "连接/凭据" not in out
        for leak in ("SELECT", "10.0.", "datasource_id", "密码"):
            assert leak not in out
    # 原始英文异常在未带类别时也应被分类为 query_timeout 且给出专用文案
    raw = "(2013, 'Lost connection to MySQL server during query (The read operation timed out)')"
    out2 = svc._exec_fail_text(raw, "mysql")
    assert out2 == svc._EXEC_FAIL_HINT_BY_CATEGORY["query_timeout"]
