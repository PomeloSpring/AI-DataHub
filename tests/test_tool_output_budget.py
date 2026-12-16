"""工具输出预算闸门回归（离线，无 DB/CLI/SDK）。

背景（实测缺陷）：`run_platform_function` 回 139,274 字符 → SDK 报
`exceeds maximum allowed tokens. Output has been saved to ...` → 模型读不到正文，
转去 bash 找文件又因沙箱路径与宿主机不同失败，整轮答非所问（用户看到的是错误答案，
不是超限提示）。`catalog_tools.enforce_payload_budget` 就是为防这个写的，但闸门此前
只接了 `search_metadata` / `get_metrics` / `knowledge_search` 等检索工具；
`function_tools`（两个壳）与 `get_table_schema` / `list_datasources` / `system_*` 全没接。

本文件锁四件事：
1. 超限必须**显式拒绝**（带可操作提示），不得静默截断成半份 JSON、也不得落盘成文件指针；
2. 预算内的结果**原样返回** —— 闸门不得改写正常结果；
3. 加闸门不得把本来可用的功能变成不可用（功能清单必须落在自己的预算内）；
4. 每个会返回大结果的工具都真的把预算传到了 `_text`（接线层，防止"机制在、调用点漏"）。
"""
import asyncio
import json

import pytest

from backend.modules.mind.execution import function_tools as ft
from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import catalog_tools as ct
from backend.modules.mind.execution.sdk_tools import system_tools as st
from backend.modules.mind.execution.sdk_tools.context import (
    ExecutionContextVar, set_execution_context,
)


def _payload(result):
    return json.loads(result["content"][0]["text"])


def _text_len(result):
    return sum(len(str(b.get("text") or "")) for b in (result.get("content") or [])
               if isinstance(b, dict))


@pytest.fixture
def ctx():
    token = set_execution_context(ExecutionContext(user_id=7, workspace_id=3, user_role="admin"))
    yield
    ExecutionContextVar.reset(token)


# ── 机制层：预算闸门本身 ──────────────────────────────────────────────

def test_oversized_payload_is_rejected_not_truncated():
    """超限必须整份拒绝并带诊断字段，不得返回半份 JSON（模型会当成完整结果用）。"""
    big = {"rows": [{"name": "x" * 200} for _ in range(200)]}
    out = _payload(ct._text(big, compact=True, max_chars=1000, tool_name="list_datasets"))
    assert out["code"] == "TOOL_OUTPUT_BUDGET_EXCEEDED"
    assert out["truncated"] is True
    assert out["original_chars"] > 1000 and out["max_chars"] == 1000
    assert "rows" not in out, "超限不得保留半份业务数据"
    assert "list_datasets" in out["error"], "超限文案必须点名是哪个工具"


def test_within_budget_payload_is_untouched():
    """预算内不得被闸门改写（不加 budget_level 之类的标记、不换结构）。"""
    payload = {"datasets": [{"id": 1, "name": "a"}], "note": "n"}
    out = _payload(ct._text(payload, compact=True, max_chars=15000, tool_name="list_datasets"))
    assert out == payload
    assert "code" not in out


def test_text_default_shape_unchanged_for_existing_callers():
    """不传 compact/max_chars 时行为与改动前一致（既有 30 个动作 handler 不受影响）。"""
    result = ft._text({"a": 1})
    assert result["content"][0]["text"] == json.dumps({"a": 1}, ensure_ascii=False, indent=2)
    assert "isError" not in result


# ── function_tools：两个壳 + P2 内部入口 ─────────────────────────────

def test_function_list_stays_within_its_own_budget():
    """功能清单默认名表（43 个动作全放行）必须落在自己的预算内。

    默认形状已剔掉逐项 description（实测占 5,136 字 = 45%，带上就是 17,065 > 15,000，
    加了闸门等于把清单永久拒发 —— 模型连有哪些功能都拿不到）；描述归 detail=true。
    这里用 `ft._param_brief` 取参数形状，不在测试里把同一份形状抄第二遍，否则两边口径会漂移。
    不压掉 indent 同样会超：实测 indent=2 比紧凑多出几千字。
    """
    items = []
    for spec in ft.FUNCTION_ACTION_SPECS.values():
        props = (spec.get("schema") or {}).get("properties") or {}
        items.append({
            "function": spec["tool_name"], "domain": "data",
            "label": spec.get("label") or "",
            "read_only": bool(spec.get("read_only", True)),
            "params": ft._param_brief(props),
            "required": list((spec.get("schema") or {}).get("required") or []),
            "scenarios": [], "rules_hint": [],
        })
    out = {"functions": items, "unavailable": [], "how_to_call": "x", "note": "y"}
    result = ft._text(out, compact=True, max_chars=ft.MAX_FUNCTION_RESULT_CHARS)
    assert _text_len(result) <= ft.MAX_FUNCTION_RESULT_CHARS
    assert not result.get("isError"), "功能清单不得被自己的预算闸门拒发"
    assert len(_payload(result)["functions"]) == len(ft.FUNCTION_ACTION_SPECS)


def test_oversized_action_result_rejected_with_actionable_hint():
    """动作结果超限：显式拒绝 + 告诉模型怎么缩小范围（limit / domain）。"""
    big = ft._text({"datasets": [{"name": "x" * 200} for _ in range(400)]})
    guarded = ft._enforce_result_budget(big, "list_datasets")
    assert guarded.get("isError") is True
    out = _payload(guarded)
    assert out["code"] == "TOOL_OUTPUT_BUDGET_EXCEEDED"
    assert out["original_chars"] == _text_len(big)
    assert out["max_chars"] == ft.MAX_FUNCTION_RESULT_CHARS
    assert "limit" in out["error"] and "domain" in out["error"], "必须给可操作的下一步"
    assert "datasets" not in out, "不得保留半份业务数据"


def test_within_budget_action_result_returned_untouched():
    small = ft._text({"datasets": []})
    assert ft._enforce_result_budget(small, "list_datasets") is small


def test_run_action_by_key_enforces_budget(monkeypatch):
    """P2 内部入口（run_action_by_key）也必须过闸门 —— 不留第二条无闸门的路。"""
    monkeypatch.setattr("backend.modules.mind.execution.tool_policy.check_tool",
                        lambda *a, **k: None)
    monkeypatch.setattr("backend.modules.mind.execution.resource_guard.validate_tool_resources",
                        lambda _ctx, _q, args=None: args or {})
    key, spec = next(iter(ft.FUNCTION_ACTION_SPECS.items()))
    monkeypatch.setitem(ft.FUNCTION_ACTION_SPECS, key,
                        {**spec, "handler": lambda _a: ft._text({"rows": ["y" * 300] * 300})})
    out = _payload(ft.run_action_by_key(key, {}))
    assert out["code"] == "TOOL_OUTPUT_BUDGET_EXCEEDED"
    assert out["max_chars"] == ft.MAX_FUNCTION_RESULT_CHARS


def test_run_platform_function_shell_enforces_budget(monkeypatch):
    """壳工具派发也过同一道闸门（与 P2 内部入口同口径）。"""
    monkeypatch.setattr("backend.modules.mind.execution.tool_policy.check_tool",
                        lambda *a, **k: None)
    monkeypatch.setattr("backend.modules.mind.execution.resource_guard.validate_tool_resources",
                        lambda _ctx, _q, args=None: args or {})
    key, spec = next(iter(ft.FUNCTION_ACTION_SPECS.items()))
    monkeypatch.setitem(ft.FUNCTION_ACTION_SPECS, key,
                        {**spec, "handler": lambda _a: ft._text({"rows": ["z" * 300] * 300})})
    out = _payload(ft._run_platform_function({"function": spec["tool_name"], "arguments": {}}))
    assert out["code"] == "TOOL_OUTPUT_BUDGET_EXCEEDED"


# ── 接线层：每个大结果工具都真的把预算传到了 _text ────────────────────

def _spy_text(monkeypatch, module):
    """记录每次 _text 调用收到的 kwargs（判断有没有传 max_chars）。"""
    seen = []
    real = module._text

    def spy(data, is_error=False, **kw):
        seen.append({"is_error": is_error, **kw})
        return real(data, is_error=is_error, **kw)

    monkeypatch.setattr(module, "_text", spy)
    return seen


def test_catalog_metadata_tools_pass_budget(monkeypatch, ctx):
    """get_table_schema（宽表几百列）与 list_datasources 必须接预算。"""
    seen = _spy_text(monkeypatch, ct)
    monkeypatch.setattr(ct, "_ds_name_map", lambda: {})
    monkeypatch.setattr(ct, "_get_table_detail_with_global",
                        lambda *a, **k: {"table": "t", "columns": [{"name": "c"}]})

    class _DS:
        async def list_datasources(self, **_kw):
            return [{"name": "src", "db_type": "mysql"}]

    monkeypatch.setattr(
        "backend.modules.catalog.services.datasource_service.datasource_service", _DS())

    asyncio.run(ct.get_table_schema({"table_name": "t"}))
    asyncio.run(ct.list_datasources({}))

    ok = [s for s in seen if not s["is_error"]]
    assert len(ok) == 2
    for call in ok:
        assert call.get("max_chars") == ct.MAX_TOOL_PAYLOAD_CHARS, "成功分支必须带预算"
        assert call.get("tool_name") in {"get_table_schema", "list_datasources"}


def test_system_tools_pass_budget(monkeypatch, ctx):
    """system_usage / system_overview / system_capability_plan 成功分支必须接预算。"""
    seen = _spy_text(monkeypatch, st)
    monkeypatch.setattr(st, "_admin_identity", lambda: {"user_id": 7, "role": "admin"})
    monkeypatch.setattr(st, "_count", lambda *_a, **_k: 1)
    monkeypatch.setattr(st, "_active_system_doc",
                        lambda: {"scenarios": [{"key": "k", "title": "t", "aliases": []}]})
    from backend.modules.auth.services import observability_service as obs
    monkeypatch.setattr(obs, "usage_summary", lambda _p: {"summary": {}, "daily": []})

    asyncio.run(st.system_usage({}))
    asyncio.run(st.system_overview({}))
    asyncio.run(st.system_capability_plan({}))

    ok = [s for s in seen if not s["is_error"]]
    assert len(ok) == 3, f"三个 system 工具都应走到成功分支，实际 {len(ok)}"
    for call in ok:
        assert call.get("max_chars") == st.MAX_TOOL_PAYLOAD_CHARS
        assert call.get("tool_name", "").startswith("system_")


def test_shell_tools_are_budgeted_in_compat():
    """两个壳必须进 compat 的 budgeted 集合。

    content-writer / process-freeze 的 requires_any 含壳名，首次调用会把正文挂在结果尾部；
    不给总预算就是「业务结果 + 技能细则」一起撞上限（细则被静默截断）。
    """
    import inspect

    from backend.modules.mind.execution.sdk_tools import compat

    src = inspect.getsource(compat.build_guarded_handler)
    head, _, tail = src.partition("budgeted = name in {")
    assert tail, "budgeted 集合定义丢失"
    block = tail.split("}", 1)[0]
    for shell in ("list_platform_functions", "run_platform_function"):
        assert f'"{shell}"' in block, f"{shell} 未纳入工具边界总预算"
