"""语义批量单批预算、IN 键数硬校验、分页器与 list_datasets 预算契约（§3.6 / §5.4 / §9.1）。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest

from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import semantic_query as sq
from backend.modules.mind.execution.sdk_tools import semantic_tools as st
from backend.semantics import dataset_compiler as dc
from backend.semantics import planner
from backend.semantics.batch_limits import (
    SEMANTIC_BATCH_CONCURRENCY,
    SEMANTIC_BATCH_DEFAULT_ROWS,
    SEMANTIC_BATCH_MAX_ROWS,
    SEMANTIC_IN_FILTER_MAX_KEYS,
    SEMANTIC_INTENTS_MAX_ITEMS,
    SEMANTIC_PREVIEW_MAX_ROWS,
)
from backend.semantics.models import SemanticQuery

ROOT = Path(__file__).resolve().parents[1]


def _binding(**kw):
    from backend.semantics.models import ResolvedBinding
    base = dict(object_key="case", datasource_id=1, physical_table="t_case_records", db_name="stardb")
    base.update(kw)
    return ResolvedBinding(**base)


@pytest.fixture
def offline_catalog(monkeypatch):
    from backend.semantics.planner import _ColumnResolver
    phys = {"create_time": {"data_type": "datetime", "business_desc": "创建时间"},
            "case_status": {"data_type": "int", "business_desc": "案例状态"}}
    dims = {"创建日期": {"name": "创建日期", "target_column": "create_time",
                       "category": "时间", "aliases": [], "value_labels": {}},
            "案例状态": {"name": "案例状态", "target_column": "case_status",
                       "category": "状态", "aliases": [], "value_labels": {}}}
    metrics = {"案例数": {"name": "案例数", "formula": "COUNT(*)", "agg_type": "COUNT",
                        "aliases": []}}
    monkeypatch.setattr(_ColumnResolver, "_load_phys", lambda self: dict(phys))
    monkeypatch.setattr(_ColumnResolver, "_load_dims", lambda self: dict(dims))
    monkeypatch.setattr(_ColumnResolver, "_load_metrics", lambda self: dict(metrics))
    monkeypatch.setattr(planner, "_load_object_links", lambda *a, **k: {})
    monkeypatch.setattr(planner, "_cross_object_suggestions", lambda *a, **k: [])
    monkeypatch.setattr(planner, "_dataset_has_scopes", lambda *a, **k: False)


def test_constants_and_rule_contract_alignment():
    assert SEMANTIC_PREVIEW_MAX_ROWS == 200
    assert SEMANTIC_BATCH_MAX_ROWS == 2000
    assert SEMANTIC_BATCH_DEFAULT_ROWS == 1000
    assert SEMANTIC_IN_FILTER_MAX_KEYS == 500
    assert SEMANTIC_INTENTS_MAX_ITEMS == 8
    assert SEMANTIC_BATCH_CONCURRENCY == 4

    schema_limit = SemanticQuery.model_json_schema()["properties"]["limit"]
    max_le = schema_limit.get("maximum") or max(
        (sub.get("maximum", 0) for sub in schema_limit.get("anyOf", [])), default=0)
    assert max_le == SEMANTIC_BATCH_MAX_ROWS
    # 超 2000 直接被契约 schema 拒绝
    with pytest.raises(Exception):
        SemanticQuery.model_validate({"object": "case", "limit": 2001})

    rule = (ROOT / ".qoder/rules/security-guardrails.md").read_text(encoding="utf-8")
    assert "batch_limits.py" in rule and "BATCH_LIMIT_EXCEEDED" in rule
    assert "IN_FILTER_TOO_MANY_KEYS" in rule
    assert f"{SEMANTIC_BATCH_MAX_ROWS // 1000},000" in rule and "**200**" in rule
    assert "**500**" in rule and "**8**" in rule
    onto_rule = (ROOT / ".qoder/rules/ontology-modeling.md").read_text(encoding="utf-8")
    assert "batch_limits.py" in onto_rule and "security-guardrails.md" in onto_rule


def test_planner_backstop_rejects_over_2000_limit_and_accepts_controlled_exemption(offline_catalog):
    b = _binding()
    q = SemanticQuery.model_construct(
        **{**SemanticQuery(object="case", metrics=["案例数"]).model_dump(), "limit": 5000})
    p = planner.plan(q, b)
    assert p.sql == ""
    assert p.provenance.get("error_code") == "BATCH_LIMIT_EXCEEDED"
    assert p.provenance.get("max_limit") == 2000

    # 服务端受控内部豁免标记（非 LLM 入参可传）：只放宽计划编译层，gates.head(5000) 仍在
    p_ex = planner.plan(q, b, internal_limit_exempt=True)
    assert "LIMIT" in p_ex.sql and "5000" in p_ex.sql


def test_planner_rejects_over_500_in_keys_and_accepts_500(offline_catalog):
    b = _binding()
    for op in ("in", "nin"):
        q = SemanticQuery(object="case", metrics=["案例数"],
                          filters=[{"dim": "案例状态", "op": op, "value": list(range(501))}])
        p = planner.plan(q, b)
        assert p.sql == "", f"{op} 501 键不得生成 SQL"
        assert p.provenance.get("error_code") == "IN_FILTER_TOO_MANY_KEYS"

        q1500 = SemanticQuery(object="case", metrics=["案例数"],
                              filters=[{"dim": "案例状态", "op": op, "value": list(range(1500))}])
        p2 = planner.plan(q1500, b)
        assert p2.sql == "" and p2.provenance.get("error_code") == "IN_FILTER_TOO_MANY_KEYS"

        ok_q = SemanticQuery(object="case", metrics=["案例数"],
                             filters=[{"dim": "案例状态", "op": op, "value": list(range(500))}])
        ok_p = planner.plan(ok_q, b)
        assert ok_p.sql != "" and "IN (" in ok_p.sql


def test_dataset_compiler_no_silent_slice_and_raises():
    src = (ROOT / "backend/semantics/dataset_compiler.py").read_text(encoding="utf-8")
    assert "arr[:1000]" not in src and "arr[:" not in src

    cond = dc._render_condition("`c`", "in", [1, 2, 3], None)
    assert cond is not None and "IN (" in cond
    for n in (501, 1500):
        with pytest.raises(Exception) as ei:
            dc._render_condition("`c`", "in", list(range(n)), None)
        assert "IN_FILTER_TOO_MANY_KEYS" in str(ei.value)
        assert str(n) in str(ei.value)
        assert "500" in str(ei.value)


def test_execute_semantic_core_limit_rejected_before_sql(monkeypatch):
    ctx = ExecutionContext(user_id=1, username="u", user_role="analyst", datasource_id=1, extra={})
    touched = []

    async def _never_src(*a, **k):
        touched.append("src")
        return None, None

    def _never_plan(*a, **k):
        touched.append("plan")
        raise AssertionError("limit 超预算不得调 planner")

    from backend.semantics import execute as sem_exec
    monkeypatch.setattr(sq, "_resolve_effective_source", _never_src)
    monkeypatch.setattr(planner, "plan", _never_plan)
    monkeypatch.setattr(sem_exec, "execute_plan", lambda *a, **k: touched.append("exec"))

    out, is_err = asyncio.run(sq.execute_semantic_core(
        {"object": "case", "metrics": ["案例数"], "limit": 1000}, ctx, llm_preview=True))
    assert is_err and out["ok"] is False and out["error_code"] == "BATCH_LIMIT_EXCEEDED"
    assert out["max_limit"] == 200 and out["row_count"] is None and out["retryable"] is True

    for lim in (2001, 10000):
        out2, err2 = asyncio.run(sq.execute_semantic_core(
            {"object": "case", "metrics": ["案例数"], "limit": lim}, ctx, llm_preview=False))
        assert err2 and out2["error_code"] == "BATCH_LIMIT_EXCEEDED"
        assert out2["max_limit"] == 2000 and out2["max_limit"] == SEMANTIC_BATCH_MAX_ROWS
    assert touched == [], f"超预算请求触达了 SQL 前置步骤: {touched}"


def test_planner_in_limit_error_code_contract_mapping():
    from backend.semantics.contract import tool_error_meta
    m = tool_error_meta("GOVERNANCE_BLOCKED")
    assert m["retryable"] is False and "绕过" in (m["retry_hint"] + str(m))
    t = tool_error_meta("BATCH_LIMIT_EXCEEDED")
    assert t["retryable"] is True


# ── list_datasets 分页 / 字符预算 / 直建隔离（截图 62 回归）─────────────────


def test_list_datasets_budget_and_pagination(monkeypatch):
    fake_rows = []
    for i in range(500):
        is_adhoc = i % 5 == 0
        fake_rows.append({
            "id": 1000 + i,
            "name": f"数据集{i:03d}",
            "source_type": "semantic",
            "object_key": "case" if i % 2 == 0 else "user",
            "description": ("会话直建产物说明 " if is_adhoc else "") + "长描述" * 200,
            "origin": "ai_session" if is_adhoc else "manual",
            "field_count": 8,
            "datasource_name": "prd-cn",
            "available_source_names": ["prd-cn"],
        })
    monkeypatch.setattr(
        "backend.modules.mind.execution.sdk_tools.context.get_execution_context",
        lambda: ExecutionContext(user_id=1, username="u", user_role="admin", datasource_id=0, extra={}))

    def fake_list(identity, keyword="", exclude_adhoc=False, object_key="", limit=None, offset=0, **kw):
        rows = [r for r in fake_rows
                if (not exclude_adhoc or not (r["origin"] == "ai_session" or "会话直建产物" in r["description"]))
                and (not object_key or r["object_key"] == object_key)
                and (not keyword or keyword in r["name"])]
        return [dict(r) for r in rows[offset:offset + limit]]

    def fake_count(identity, keyword="", exclude_adhoc=False, object_key=""):
        return len(fake_list(identity, keyword, exclude_adhoc, object_key, limit=100000, offset=0))

    from backend.modules.viz.services import dataset_service
    monkeypatch.setattr(dataset_service, "list_datasets", fake_list)
    monkeypatch.setattr(dataset_service, "count_datasets", fake_count)

    def call(args):
        res = asyncio.run(st.list_datasets(args))
        text = "".join(c.get("text", "") for c in res.get("content", []))
        return text, json.loads(text)

    text, body = call({})
    assert len(text) < 24_000, f"单次返回 {len(text)} 字符超预算"
    assert body["total"] == 400 and body["returned"] == 50 and body["offset"] == 0
    assert body["next_offset"] == 50 and body["truncated"] is True
    assert body["excluded_adhoc_count"] == 100
    for item in body["datasets"]:
        assert len(item["description"]) <= 120 and item["description_truncated"] is True
        assert "sql_query" not in item and "available_datasources" in item

    # 按 next_offset 翻页无重行
    t2, b2 = call({"offset": body["next_offset"]})
    ids1 = {d["id"] for d in body["datasets"]}
    ids2 = {d["id"] for d in b2["datasets"]}
    assert ids1.isdisjoint(ids2)

    # include_adhoc=True 能查出直建产物
    _, b_all = call({"include_adhoc": True, "limit": 200})
    assert b_all["total"] == 500 and b_all["excluded_adhoc_count"] == 0
    assert any(d["id"] in {1000 + i for i in range(0, 500, 5)} for d in b_all["datasets"])

    # object_key 精准过滤 + 字符预算极端压缩（把 budget 调极小验证缩减而非报错/超限）
    _, b_obj = call({"object_key": "user", "limit": 200})
    assert b_obj["total"] == 200 and b_obj["excluded_adhoc_count"] == 50
    assert all(d["object_key"] == "user" for d in b_obj["datasets"])
    monkeypatch.setattr(st, "LIST_DATASETS_MAX_CHARS", 3000)
    small_text, b_small = call({"limit": 200})
    assert len(small_text) <= 3000
    assert b_small["truncated"] is True and b_small["returned"] < 200
    assert b_small["next_offset"] == b_small["returned"]
