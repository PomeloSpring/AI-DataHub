"""数据集工具（list_datasets / query_dataset）黑盒回归：授权面 + 出站脱敏 + 负例。

锁定四件事（会话 1783069459433「有但不可达」缺口 + 护栏 §7 泄露缺陷）：

1. **授权面**：两个工具登记在 semantic 组，`tool_policy.normalize_tools` 接受逐工具授权 ——
   未登记时它直接抛「存在未知业务工具」，任何 AS-BOT 都授权不到，模型于是只能说
   「语义层没有这个指标」。
2. **工具层脱敏**：结果不得带物理表名清单（`resolved_tables`）/ 生成 SQL / 内部标识；
   治理串（`applied_rls` / `masked_columns`）里的物理列名必须换成业务名 ——
   与 `run_semantic_query` 同源的 `safe_governance_notes`，不自造第二套口径。
3. **出站守卫纵深**：`resolved_tables` 是禁发键，任何工具漏剥都在出口整条拒发（fail-loud），
   而不是静默放行。
4. **负例**：数据集不存在 / 越权必须 isError，**不得**退化成空结果（那会被读成「没有数据」）。

离线运行：`dataset_service` 用替身，不连库、不连数据源、不起 SDK。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import semantic_tools as stl
from backend.modules.mind.execution.sdk_tools.context import (
    ExecutionContextVar, set_execution_context,
)
from backend.modules.viz.services import dataset_service as ds

DS_NAME = "用户近3个月关键路径转换率"
DS_ROW = {
    "id": 4,
    "name": DS_NAME,
    "field_config": json.dumps([
        {"field": "step_name", "label": "步骤", "role": "dimension"},
        {"field": "user_count", "label": "用户数", "role": "measure"},
        {"field": "activator_ip", "label": "激活IP", "role": "dimension"},
    ], ensure_ascii=False),
}

# dataset_service 的真实返回形状（含必须被剥掉的治理产物与物理细节）
RAW_RESULT = {
    "columns": ["步骤", "用户数"],
    "rows": [{"步骤": "scanBegin", "用户数": 6310}],
    "row_count": 1,
    "dataset": DS_NAME,
    "execution_mode": "sql",
    "sql": "SELECT * FROM dwd_rum_events LIMIT 10",
    "base_sql": "SELECT * FROM dwd_rum_events",
    "secured_sql": "SELECT * FROM (SELECT * FROM dwd_rum_events) AS t",
    "datasource_id": 5,
    "catalog_ref": "prd-sls-cn/dwd_rum_events",
    "resolved_tables": ["dwd_rum_events"],
    "physical_table": "dwd_rum_events",
    "provenance": {"resolution_sources": {"步骤": "phys_col"}},
    "security_context": {"user_id": 7},
    "applied_rls": ["sensitive_fields:activator_ip,mobile"],
    "masked_columns": ["activator_ip"],
}

STRIPPED_KEYS = ("sql", "base_sql", "secured_sql", "datasource_id", "catalog_ref",
                 "resolved_tables", "physical_table", "provenance", "security_context")


@pytest.fixture
def ctx():
    token = set_execution_context(ExecutionContext(
        user_id=7, workspace_id=3, datasource_id=5, username="u", user_role="analyst"))
    yield
    ExecutionContextVar.reset(token)


def _call(args):
    return asyncio.run(stl.query_dataset(args))


def _payload(envelope):
    return json.loads(envelope["content"][0]["text"])


# ── 1. 授权面：登记 + 逐工具授权可被 tool_policy 接受 ──────────────────────
def test_dataset_tools_are_registered_and_authorized():
    from backend.modules.mind.execution import tool_policy
    from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS

    server, names = TOOL_SERVER_TOOLS["semantic"]
    assert server == "datahub_semantic"
    assert {"list_datasets", "query_dataset"} <= set(names), \
        "未登记时 normalize_tools 抛「存在未知业务工具」，任何 AS-BOT 都授权不到"

    normalized = tool_policy.normalize_tools(
        {"mcp": {"semantic": ["list_datasets", "query_dataset"]}})
    assert normalized["mcp"]["semantic"] == ["list_datasets", "query_dataset"]

    with pytest.raises(ValueError):
        tool_policy.normalize_tools({"mcp": {"semantic": ["query_dataset_v2"]}})


# ── 2. 工具层脱敏：物理表清单 / 生成 SQL / 内部标识一律不下发 ───────────────
def test_query_dataset_strips_physical_tables_and_maps_governance(ctx, monkeypatch):
    from backend.modules.mind.execution.outbound_guard import find_sensitive_hits

    monkeypatch.setattr(ds, "get_dataset_by_name", lambda name: DS_ROW)
    monkeypatch.setattr(ds, "query_dataset",
                        lambda ds_id, params, identity: json.loads(json.dumps(RAW_RESULT)))

    envelope = _call({"name": DS_NAME})
    payload = _payload(envelope)
    text = envelope["content"][0]["text"]

    for key in STRIPPED_KEYS:
        assert key not in payload, f"工具层漏剥：{key}"
    assert "dwd_rum_events" not in text, "物理表名不得下发给模型（护栏 §7）"
    assert "activator_ip" not in text, "治理串里的物理列名必须换成业务名"
    assert "激活IP" in text, "能映到业务名的受管控列必须如实报出业务名"
    assert payload["rows"] == RAW_RESULT["rows"], "脱敏不得改数"
    assert find_sensitive_hits(text) == [], "脱敏后的结果必须过得了出站守卫"


# ── 3. 纵深防御：漏剥的物理表清单在出口整条拒发 ───────────────────────────
def test_outbound_guard_rejects_resolved_tables():
    from backend.modules.mind.execution.outbound_guard import (
        assert_no_sensitive, find_sensitive_hits,
    )

    text = json.dumps({"rows": [], "resolved_tables": ["dwd_rum_events"]}, ensure_ascii=False)
    assert find_sensitive_hits(text), "漏剥的物理表清单必须在出口被拦下"

    blocked = assert_no_sensitive({"content": [{"type": "text", "text": text}]}, "query_dataset")
    assert blocked.get("isError") is True
    assert "dwd_rum_events" not in blocked["content"][0]["text"], "拒发文案不得回显原文"


# ── 4. 负例：不存在 / 越权必须报错，不得退化成空结果 ──────────────────────
def test_unknown_dataset_is_error_not_empty_result(ctx, monkeypatch):
    monkeypatch.setattr(ds, "get_dataset_by_name", lambda name: None)
    monkeypatch.setattr(ds, "get_dataset", lambda ds_id: None)

    envelope = _call({"name": "不存在的数据集"})
    assert envelope.get("isError") is True
    assert "数据集不存在" in envelope["content"][0]["text"]


def test_denied_dataset_surfaces_as_error_not_empty_rows(ctx, monkeypatch):
    monkeypatch.setattr(ds, "get_dataset_by_name", lambda name: DS_ROW)

    def _deny(ds_id, params, identity):
        raise PermissionError(f"当前角色未被授权数据集「{DS_NAME}」")

    monkeypatch.setattr(ds, "query_dataset", _deny)

    envelope = _call({"name": DS_NAME})
    assert envelope.get("isError") is True
    payload = _payload(envelope)
    assert "未被授权" in payload["error"]
    assert "rows" not in payload, "越权不得退化成空结果（那会被读成「没有数据」）"
