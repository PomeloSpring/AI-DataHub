"""三档模式边界提示、批预算同源与 ask_user 技术选路拦截契约（方案 §7）。

离线运行：不连库、不烧 LLM；ask_user 纯业务分支用本测试扮演用户作答。
"""
from __future__ import annotations

import asyncio
import inspect
import json
from unittest.mock import patch

import pytest

from backend.modules.mind.execution import pending_interactions as pi
from backend.modules.mind.execution import prompt_composer as pc
from backend.modules.mind.execution import slash_commands as sc
from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import ask_tools as ask
from backend.modules.mind.execution.sdk_tools.context import (
    ExecutionContextVar, set_execution_context)
from backend.semantics import batch_limits as bl


def _caps(names):
    return {"tools": [{"name": n} for n in names]}


def _boundary_text(mode, names):
    lines = pc._mode_boundary_lines(mode, _caps(names))
    return "\n".join(lines)


# ── 1. 三档模式矩阵与运行期硬门控 ────────────────────────────────────────

@pytest.mark.parametrize("mode", ["rigorous", "explore"])
def test_non_sql_modes_deny_sql_tools_even_when_authorized(mode):
    # 即使 AS-BOT 授权了 SQL 工具，严谨/探索档 deny_reason 仍非空（模式只收窄）。
    reason = sc.deny_reason_for_tool(mode, "mcp__datahub_query__execute_sql")
    assert reason and "SOLO" in reason and "冒充已取数" in reason
    assert sc.deny_reason_for_tool(mode, "mcp__datahub_query__check_sql")
    assert sc.deny_reason_for_tool(mode, "run_semantic_query") == ""
    assert set(sc.mode_spec(mode)["deny_tools"]) == {"check_sql", "execute_sql"}

    txt = _boundary_text(mode, ["run_semantic_query", "bash", "write", "check_sql", "execute_sql"])
    assert "禁用" in txt and "execute_sql" in txt
    # 未授权 SQL 的机器人不会被提示词说成「被模式没收了工具」
    txt_no_sql = _boundary_text(mode, ["run_semantic_query", "bash"])
    assert "禁用自由 SQL 工具" not in txt_no_sql
    # 未授权 export_query_file 时绝不承诺落盘导出通道，也不写字面量误导
    assert "export_query_file" not in txt_no_sql


def test_solo_mode_allows_sql_channel_and_keeps_governance_boundary():
    assert sc.deny_reason_for_tool("solo", "execute_sql") == ""
    assert sc.deny_reason_for_tool("solo", "check_sql") == ""
    txt = _boundary_text("solo", ["run_semantic_query", "bash", "check_sql", "execute_sql"])
    assert "check_sql" in txt and "execute_sql" in txt and "审批" in txt
    assert "沙箱脚本内循环语义查询已就绪" in txt
    assert "预检/审批后交脚本本地加工" in txt


def test_mode_directives_carry_mode_specific_inference_rules():
    rigorous = sc.mode_directive("rigorous")
    explore = sc.mode_directive("explore")
    solo = sc.mode_directive("solo")
    assert "严禁在自写脚本里拿猜测的字段名/枚举码" in rigorous
    assert "UNRESOLVED_FIELD_NAME" in rigorous and "SemanticQueryError" in rigorous
    assert "真实候选" in explore and "回显" in explore and "假设" in explore
    assert "execute_sql" in solo and "语义" in solo
    for mode in ("rigorous", "explore", "solo"):
        d = sc.mode_directive(mode)
        assert str(bl.SEMANTIC_BATCH_MAX_ROWS) in d
        assert str(bl.SEMANTIC_PREVIEW_MAX_ROWS) in d
        assert "ask_user" in d and "纯业务" in d


# ── 2. 模式边界与授权/桥可用性同源 ───────────────────────────────────────

def test_boundary_bridge_block_only_when_semantic_and_bash_available():
    base = ["run_semantic_query", "bash", "write"]
    assert "沙箱脚本内循环语义查询已就绪" in _boundary_text("explore", base)
    assert "/workspace/.adh_sdk" in _boundary_text("explore", base)
    assert "不手拼游标" in _boundary_text("explore", base)
    for missing in ("run_semantic_query", "bash"):
        names = [n for n in base if n != missing]
        txt = _boundary_text("explore", names)
        assert "沙箱脚本内循环语义查询已就绪" not in txt


def test_boundary_batch_budget_matches_single_source_constants():
    txt = _boundary_text("explore", ["run_semantic_query"])
    assert f"limit`≤{bl.SEMANTIC_PREVIEW_MAX_ROWS}" in txt
    assert f"limit`≤{bl.SEMANTIC_BATCH_MAX_ROWS}" in txt
    assert f"{bl.SEMANTIC_IN_FILTER_MAX_KEYS} 键" in txt
    assert f"intents_json`≤{bl.SEMANTIC_INTENTS_MAX_ITEMS}" in txt
    assert f"并发≤{bl.SEMANTIC_BATCH_CONCURRENCY}" in txt


def test_prompt_composer_source_keeps_indirect_export_tool_reference():
    src = inspect.getsource(pc)
    assert "export_query_file" not in src
    assert "export_query_parquet" not in src


# ── 3. ask_user 技术选路拦截 vs 纯业务提问 ───────────────────────────────

@pytest.fixture
def ask_ctx():
    events: list = []

    async def _emit(ev):
        events.append(ev)

    c = ExecutionContext(user_id=7, workspace_id=3, user_role="analyst",
                         extra={"conversation_id": 4201, "_test_events": events,
                                pi.EMIT_KEY: _emit, pi.EXTEND_CLOCK_KEY: lambda s: None})
    token = set_execution_context(c)
    try:
        yield c, events
    finally:
        ExecutionContextVar.reset(token)
        pi.cancel_all("ask_user", conversation_id=4201)


def _payload_text(result) -> dict:
    text = "\n".join(str(b.get("text", "")) for b in result.get("content", []))
    return json.loads(text)


@pytest.mark.parametrize("args,route_kind", [
    ({"question": "是否切换到 SOLO 模式一条 SQL 跨引擎 JOIN？", "options": ["切 SOLO", "保持探索"]}, "mode_switch"),
    ({"question": "选哪条通道查这份数据？", "options": ["SQL 通道", "语义通道"]}, "channel_choice"),
    ({"question": "用 SQL 还是语义层查询更合适？"}, "sql_vs_semantic_route"),
    ({"question": "是否继续分页拉取剩余数据？", "options": ["继续", "停止"]}, "pagination_mechanics"),
    ({"question": "按什么口径统计？", "options": ["按企业类型", "改用 SQL 直接写 SQL 查"]}, "sql_vs_semantic_route"),
    ({"questions": [{"question": "企业类型选哪个？"},
                    {"question": "要不要切换模式？"}]}, "mode_switch"),
])
def test_tech_route_ask_never_blocks_or_registers(ask_ctx, args, route_kind):
    ctx, events = ask_ctx
    with patch.object(pi, "register", wraps=pi.register) as m_reg, \
         patch.object(pi, "emit_event", wraps=pi.emit_event) as m_emit, \
         patch.object(pi, "await_interaction", wraps=pi.await_interaction) as m_wait:
        result = asyncio.run(ask.ask_user(args))
    assert m_reg.call_count == 0 and m_emit.call_count == 0 and m_wait.call_count == 0
    assert events == []
    payload = _payload_text(result)
    assert result.get("isError") is True
    assert payload["error_code"] == ask.TECH_ROUTE_ERROR_CODE
    assert payload["route_kind"] == route_kind
    assert payload["retryable"] is True
    assert ctx.extra.get(ask.ASK_COUNT_KEY, 0) == 0


@pytest.mark.parametrize("args,answer", [
    ({"question": "企业用户类型按哪种口径统计？", "options": ["主表简化类型（1内部/2医院/3技工所）", "企业关系用户类型（含第三方集成）"]},
     "按企业关系用户类型"),
    ({"question": "统计区间用哪个时间窗？", "options": ["近 7 天", "近 30 天"]}, "近 30 天"),
    ({"question": "跨源合并用哪个业务键关联？", "options": ["用户编码（U 码）", "账户编码（A 码）"]}, "先用 U 码，未匹配再用 A 码"),
    ({"questions": [{"question": "活跃用户按哪个业务定义？"}, {"question": "渗透率分母含不含未登录？"}]},
     "1) 月内有过核心操作\n2) 含未登录"),
])
def test_pure_business_ask_still_waits_and_returns_answer(ask_ctx, args, answer):
    ctx, events = ask_ctx

    async def drive():
        loop = asyncio.get_running_loop()
        task = loop.create_task(ask.ask_user(args))
        for _ in range(2000):
            await asyncio.sleep(0)
            if events or task.done():
                break
        assert events, "纯业务提问应下发选项卡事件"
        assert not task.done(), "纯业务提问应在等待用户作答"
        pi.resolve("ask_user", events[0]["request_id"], user_id=7, conversation_id=4201,
                   result={"status": "answered", "answer": answer})
        return await task

    result = asyncio.run(drive())
    assert not result.get("isError")
    text = "\n".join(str(b.get("text", "")) for b in result.get("content", []))
    payload = json.loads(text)
    assert answer in payload.get("message", "") and "用户已作答" in payload.get("message", "")
    assert ask.ask_count(ctx) == 1
