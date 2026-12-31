"""语义工具契约（§3.1-§3.5）：严格入参、时间过滤、未解析硬失败、行数真话与批量并发。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import semantic_query as sq
from backend.modules.mind.execution import resource_guard
from backend.semantics import planner
from backend.semantics import binding_resolver
from backend.semantics.contract import SemanticError
from backend.semantics.intent import parse_intent
from backend.semantics.models import Guardrail, SemanticQuery


def _ctx(**extra):
    e = {"available_datasource_ids": [1, 2], "question": "原始业务问题", **extra}
    return ExecutionContext(user_id=7, username="tester", user_role="analyst",
                            workspace_id=3, datasource_id=e.get("_ds", 1), extra=e)


def _binding(**kw):
    base = dict(object_key="case", datasource_id=1, physical_table="t_case",
                dataset_ref="", model_id=1, access=None,
                db_type="mysql", column_map={},
                guardrail=Guardrail(query_mode="raw_source", size_class="small", allow_full_scan=True))
    base.update(kw)
    return SimpleNamespace(**base)


def _plan_obj(*, sql="SELECT 1", prov=None, warnings=None, tables=None):
    return SimpleNamespace(
        sql=sql, secured_sql=sql, warnings=list(warnings or []),
        provenance=prov if prov is not None else {"time_filter": {"requested": False, "applied": False}, "effective_limit": 100},
        resolved_tables=list(tables or ["t_case"]), dialect="mysql",
        guardrail=SimpleNamespace(query_mode="raw_source", size_class="small", allow_full_scan=True))


# ── 1. 严格入参与形状校验 ─────────────────────────────────────────────

def test_parse_intent_strict_rejects_unknown_and_invalid_filters():
    q, err, notes = parse_intent({"object": "case", "metrics": ["案例数"], "foo": 1}, strict=True)
    assert q is None and "foo" in err and "object" in err

    q2, err2, _ = parse_intent({"object": "case", "filters": [{"op": "eq", "value": 1}]}, strict=True)
    assert q2 is None and "filter" in err2.lower()

    # 默认 strict=False 不破坏 REST /resolve 等既有调用方，但记 note
    q3, err3, notes3 = parse_intent({"object": "case", "foo": 1}, strict=False)
    assert q3 is not None and not err3 and any("foo" in n for n in notes3)


def test_run_semantic_query_intent_json_shape_errors_not_500(monkeypatch):
    monkeypatch.setattr(
        "backend.modules.mind.execution.sdk_tools.context.get_execution_context",
        lambda: _ctx())
    for bad in ([{"object": "case"}], ["a"], 123, "123"):
        res = asyncio.run(sq.run_semantic_query({"intent_json": bad}))
        body = json.loads(res["content"][0]["text"])
        assert res.get("isError") is True
        assert body["error_code"] == "INVALID_INTENT_SHAPE"
        assert body["row_count"] is None and body.get("ok") is False

    res2 = asyncio.run(sq.run_semantic_query({"intent_json": "not json {"}))
    b2 = json.loads(res2["content"][0]["text"])
    assert res2.get("isError") is True and b2["error_code"] in ("INVALID_INTENT_SHAPE", "INVALID_INTENT_FIELD")

    # intent_json 支持 dict 与 JSON 对象字符串
    called = []

    async def fake_single(payload, c, *, row_limit=200):
        called.append(payload)
        return {"ok": True, "row_count": 0, "rows": [], "columns": [], "rows_returned": 0,
                "gate_truncated": False, "may_be_limited": False, "truncated": False}, False

    monkeypatch.setattr(sq, "_execute_single", fake_single)
    for good in ({"object": "case"}, '{"object": "case"}'):
        r = asyncio.run(sq.run_semantic_query({"intent_json": good}))
        body = json.loads(r["content"][0]["text"])
        assert not r.get("isError") and body["ok"] is True
    assert len(called) == 2 and all(c["object"] == "case" for c in called)


# ── 2. 时间过滤与时间边界 ─────────────────────────────────────────────

def test_render_time_bounds_mysql_date_end_inclusive_day():
    from backend.semantics.planner import _ColumnResolver
    b = SimpleNamespace(db_type="mysql", physical_table="t_case", column_map={},
                        object_key="case")
    r = _ColumnResolver.__new__(_ColumnResolver)
    r.binding = b
    r.dialect = "mysql"
    r.engine = "mysql"
    r._prefix = ""
    r._phys = {"create_time": {"data_type": "datetime", "business_desc": "创建时间"}}
    r._metrics = {}
    r._dims = {}
    r._index = None
    r._dim_origin = {}
    r._res_trace = {}
    r._fuzzy_candidates = {}

    cond = r.render_time_bounds("2026-01-01", "2026-01-31", "创建时间", [])
    assert cond is not None and "<" in cond and "2026-02-01 00:00:00" in cond and "2026-01-31` <=" not in cond

    cond_dt = r.render_time_bounds("2026-01-01 08:00:00", "2026-01-31 23:59:59", "创建时间", [])
    assert "<=" in cond_dt and "2026-01-31 23:59:59" in cond_dt


@pytest.mark.parametrize("case_name", ["snapshot_no_time_column", "unresolved_time_column", "time_filter_false"])
def test_time_filter_requested_not_applied_blocks_execute(monkeypatch, case_name):
    ctx = _ctx()
    monkeypatch.setattr(binding_resolver, "resolve_binding",
                        lambda *a, **k: (_binding(time_mode="snapshot" if case_name == "snapshot_no_time_column" else "event"), []))
    monkeypatch.setattr(resource_guard, "validate_binding", lambda *a, **k: None)

    prov = {"time_filter": {"requested": True, "applied": False, "kind": "window",
                            "time_window": "7d", "note": "snapshot_time_column_required"},
            "effective_limit": 100}
    warnings = ["本对象为快照主档（time_mode=snapshot）"] if case_name == "snapshot_no_time_column" else []
    monkeypatch.setattr(planner, "plan", lambda q, b, **kw: _plan_obj(prov=prov, warnings=warnings))

    executed = []
    from backend.semantics import execute as sem_exec
    monkeypatch.setattr(sem_exec, "execute_plan", lambda *a, **k: executed.append(1))

    out, is_err = asyncio.run(sq.execute_semantic_core(
        {"object": "case", "metrics": ["案例数"], "time_window": "7d"}, ctx, llm_preview=False))
    assert is_err and out["ok"] is False and out["error_code"] == "TIME_FILTER_UNRESOLVED"
    assert out["row_count"] is None and out["rows"] is None
    assert out["time_filter"]["requested"] is True and out["time_filter"]["applied"] is False
    assert executed == [], "时间过滤未生效时绝不下发 SQL"


def test_snapshot_planner_time_mode(monkeypatch):
    from backend.semantics.planner import _ColumnResolver
    phys = {"create_time": {"data_type": "datetime", "business_desc": "创建时间"}}
    dims = {"创建日期": {"name": "创建日期", "target_column": "create_time",
                       "category": "时间", "aliases": [], "value_labels": {}}}
    monkeypatch.setattr(_ColumnResolver, "_load_phys", lambda self: dict(phys))
    monkeypatch.setattr(_ColumnResolver, "_load_dims", lambda self: dict(dims))
    monkeypatch.setattr(_ColumnResolver, "_load_metrics", lambda self: {})
    monkeypatch.setattr(planner, "_load_object_links", lambda *a, **k: {})
    monkeypatch.setattr(planner, "_cross_object_suggestions", lambda *a, **k: [])
    from backend.semantics.models import ResolvedBinding
    b = ResolvedBinding(object_key="user", datasource_id=1, physical_table="t_user",
                        db_name="stardb", time_mode="snapshot")

    q_snap = SemanticQuery(object="user", dimensions=["创建日期"], time_window="7d")
    p_snap = planner.plan(q_snap, b)
    tf = p_snap.provenance["time_filter"]
    assert tf["requested"] is True and tf["applied"] is False and tf["note"] == "snapshot_time_column_required"

    q_explicit = SemanticQuery(object="user", dimensions=["创建日期"], time_window="7d", time_column="创建日期")
    p_exp = planner.plan(q_explicit, b)
    assert p_exp.provenance["time_filter"]["applied"] is True

    q_none = SemanticQuery(object="user", dimensions=["创建日期"])
    assert planner.plan(q_none, b).provenance["time_filter"]["requested"] is False

    doc = {"objects": [{"key": "user", "time_mode": "bogus"}]}
    from backend.modules.catalog.services import ontology_service
    assert any("time_mode" in e for e in ontology_service.validate_doc_formats(doc))
    assert ontology_service.validate_doc_formats({"objects": [{"key": "user", "time_mode": "snapshot"}]}) == []


# ── 3. 未解析硬失败与错误 row_count=null / 行数键顺序 ───────────────────

def test_unresolved_hard_fails_with_null_counts(monkeypatch):
    monkeypatch.setattr(binding_resolver, "resolve_binding", lambda *a, **k: (_binding(), []))
    monkeypatch.setattr(resource_guard, "validate_binding", lambda *a, **k: None)
    prov = {"unresolved_terms": [{"term": "用户数", "type": "metric"}],
            "time_filter": {"requested": False, "applied": False}, "effective_limit": 100}
    monkeypatch.setattr(planner, "plan", lambda q, b, **kw: _plan_obj(prov=prov))
    executed = []
    from backend.semantics import execute as sem_exec
    monkeypatch.setattr(sem_exec, "execute_plan", lambda *a, **k: executed.append(1))

    out, is_err = asyncio.run(sq.execute_semantic_core(
        {"object": "case", "metrics": ["用户数"]}, _ctx(), llm_preview=True))
    assert is_err and out["ok"] is False and out["error_code"] == "UNRESOLVED_FIELD_NAME"
    assert out["row_count"] is None and out["rows"] is None and out["columns"] is None
    assert executed == []


def test_semantic_error_rejection_has_null_row_count_and_key_order(monkeypatch):
    monkeypatch.setattr(binding_resolver, "resolve_binding", lambda *a, **k: (_binding(), []))
    monkeypatch.setattr(resource_guard, "validate_binding", lambda *a, **k: None)
    monkeypatch.setattr(planner, "plan", lambda q, b, **kw: _plan_obj())

    from backend.semantics import execute as sem_exec
    def _raise_semantic():
        raise SemanticError("FORBIDDEN", "权限不足，已拒绝")

    monkeypatch.setattr(sem_exec, "execute_plan", lambda *a, **k: _raise_semantic())

    out, is_err = asyncio.run(sq.execute_semantic_core(
        {"object": "case", "metrics": ["案例数"]}, _ctx(), llm_preview=False))
    assert is_err and out["ok"] is False and out["row_count"] is None and out["rows"] is None
    assert out["error_code"] == "GOVERNANCE_BLOCKED" and out["retryable"] is False

    # 成功结果键顺序：行数/截断键在 rows 与 intent 之前，intent 最后
    ok_result = SimpleNamespace(
        columns=[SimpleNamespace(name="案例数")], rows=[(1,)], row_count=1,
        elapsed_ms=5, applied_rls=[], masked_columns=[])
    monkeypatch.setattr(sem_exec, "execute_plan", lambda *a, **k: ok_result)
    monkeypatch.setattr(sq, "record_unattended_query", lambda *a, **k: None, raising=False)
    p_out, p_err = asyncio.run(sq.execute_semantic_core(
        {"object": "case", "metrics": ["案例数"], "limit": 100}, _ctx(), llm_preview=True))
    assert not p_err and p_out["ok"] is True and p_out["intent"]["metrics"] == ["案例数"]
    sq._apply_payload_budget(p_out, 10_000)
    keys = list(p_out.keys())
    assert keys[-1] == "intent", f"intent 必须最后: {keys[-5:]}"
    assert keys.index("row_count") < keys.index("rows")
    assert keys.index("rows_returned") < keys.index("rows")
    assert keys.index("gate_truncated") < keys.index("rows")
    assert keys.index("may_be_limited") < keys.index("rows")
    dumped = json.loads(json.dumps(p_out, ensure_ascii=False))
    assert list(dumped.keys())[-1] == "intent"


# ── 4. intents_json 有界并发与 resource_guard 预演 ──────────────────────

def test_intents_json_bounded_concurrency_order_and_isolation(monkeypatch):
    ctx = _ctx()
    monkeypatch.setattr(
        "backend.modules.mind.execution.sdk_tools.context.get_execution_context", lambda: ctx)
    state = {"active": 0, "peak": 0}

    async def fake_single(payload, c, *, row_limit=200):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        try:
            await asyncio.sleep(0.02)
            # 修改请求副本 extra，不得串到别的并发子任务或会话 ctx
            c.extra["site_code"] = str(payload.get("site") or "")
            if payload.get("object") == "boom":
                raise RuntimeError("isolated failure")
            return {"ok": True, "object": payload["object"], "site_seen": c.extra["site_code"],
                    "row_count": 1, "rows": [{"n": 1}], "columns": ["n"], "rows_returned": 1,
                    "gate_truncated": False, "may_be_limited": False, "truncated": False}, False
        finally:
            state["active"] -= 1

    monkeypatch.setattr(sq, "_execute_single", fake_single)
    items = [{"object": f"obj{i}", "site": f"站{i}"} for i in range(7)]
    items[3] = {"object": "boom", "site": "站3"}
    res = asyncio.run(sq.run_semantic_query({"intents_json": json.dumps(items, ensure_ascii=False)}))
    body = json.loads(res["content"][0]["text"])
    assert 1 < state["peak"] <= 4, f"并发峰值异常: {state}"
    results = body["results"]
    assert [r["index"] for r in results] == list(range(7)), "批量结果必须按输入顺序组装"
    for i, r in enumerate(results):
        if i == 3:
            assert r["ok"] is False and r["error_code"] == "INTERNAL_EXECUTION_ERROR" and r["row_count"] is None
        else:
            assert r["ok"] is True and r["site_seen"] == f"站{i}"
    assert body.get("all_ok") is False
    assert ctx.extra.get("site_code") != "站6", "不得回写会话 ctx.extra"

    # 超过 8 条直接拒
    r9 = asyncio.run(sq.run_semantic_query({"intents_json": [{"object": "x"}] * 9}))
    assert r9.get("isError") is True


def test_resource_guard_batch_self_resolved(monkeypatch):
    runtime = SimpleNamespace(policy=SimpleNamespace(allowed={"mcp__datahub_semantic__run_semantic_query"}))
    ctx = _ctx(_ds=0)
    ctx.datasource_id = 0
    ctx.extra["secure_runtime"] = runtime
    ctx.model_id = None
    monkeypatch.setattr(resource_guard, "bind_resources", lambda c, p: {1, 2})
    monkeypatch.setattr(resource_guard, "_resolve_site_arg",
                        lambda ref, avail, mid=None, object_key="": 1 if ref == "中国" else (_ for _ in ()).throw(ValueError(f"越权站点 {ref}")))
    monkeypatch.setattr(resource_guard, "_resolve_authorized_source",
                        lambda ref, avail: 2 if ref == "prd-jp" else (_ for _ in ()).throw(ValueError(f"越权源 {ref}")))
    from backend.core import site_service
    monkeypatch.setattr(site_service, "is_aggregate_site", lambda code: False)
    monkeypatch.setattr("backend.modules.mind.execution.tool_policy.is_system_scope", lambda p: False)

    qn = "mcp__datahub_semantic__run_semantic_query"
    # 全部项显式带授权内 site/datasource → 聚合/未定源也放行，且不回写 ctx.datasource_id
    out = resource_guard.validate_tool_resources(ctx, qn, {
        "intents_json": [{"object": "case", "site": "中国"}, {"object": "case", "datasource": "prd-jp"}]})
    assert isinstance(out, dict) and ctx.datasource_id == 0

    # 任一项越权 → 显式拒
    with pytest.raises(Exception):
        resource_guard.validate_tool_resources(ctx, qn, {
            "intents_json": [{"object": "case", "site": "中国"}, {"object": "case", "site": "火星站"}]})

    # 越权 datasource_id 不在授权集 → _check_source 拒；user_id 身份字段 → reject_identity 拒
    with pytest.raises(Exception):
        resource_guard.validate_tool_resources(ctx, qn, {
            "intents_json": [{"object": "case", "site": "中国", "datasource_id": 999}]})
    with pytest.raises(Exception):
        resource_guard.validate_tool_resources(ctx, qn, {
            "intents_json": [{"object": "case", "site": "中国", "user_id": 99}]})
