"""ask_user 提问工具回归（方案 A：选项卡 + 作答作为新的一轮普通消息）。

锁定口径：
- **工具边界**：question / options 不合规一律显式拒（不静默兜底成开放式提问、不静默去重
  候选 —— 去重可能把 2 个候选变成 1 个，等于悄悄改变"能选几个"）；
- **事件面**：成功才登记一条 ``ask_user`` 事件并置"本轮已问过"；结果**不回显**问题与候选
  （避免模型在正文里再抄一遍，也避免候选文案撞 outbound_guard 的键名规则）；
- **回合级**：同一回合第二次提问被拒；提问后 ``secure_sdk`` 不再放行任何工具，
  所以不会出现"边问边按默认值跑数"；
- **授权面**：ask 是机制组 —— 该助手**本来就配了工具**才接入，空配置保持零授权，
  显式 ``mcp: {"ask": []}`` 是应急关闭阀，执行层 ceiling 同样管得住；
- **资源面**：它不是数据工具，不绑定会话数据源、不触发 ``_check_source``，
  但身份字段照旧被拒（早退不是万能放行）；
- **无人值守**：定时分析不注册它并给可见原因（口径不明改用 ``needs_clarification`` 显式失败）。

离线运行：不连库（策略编译与 server 构建都不读 DB）。
"""
from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from backend.modules.mind.execution import resource_guard
from backend.modules.mind.execution import secure_sdk
from backend.modules.mind.execution import tool_policy
from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import build_tool_servers
from backend.modules.mind.execution.sdk_tools import ask_tools as ask
from backend.modules.mind.execution.sdk_tools.context import (
    ExecutionContextVar, set_execution_context)


@pytest.fixture
def ctx():
    """注入一个普通回合上下文（ExecutionContext 每回合新建 → 事件与标记天然回合级）。"""
    c = ExecutionContext(user_id=7, workspace_id=3, user_role="analyst",
                         extra={"conversation_id": 42})
    token = set_execution_context(c)
    try:
        yield c
    finally:
        ExecutionContextVar.reset(token)


def _run(args):
    return asyncio.run(ask.ask_user(args))


def _text_of(result) -> str:
    return "\n".join(str(b.get("text", "")) for b in result.get("content", []))


# ── 参数边界：不静默兜底 ────────────────────────────────────────────────

@pytest.mark.parametrize("args, hint", [
    ({}, "question 不能为空"),
    ({"question": "   "}, "question 不能为空"),
    ({"question": "问" * (ask.MAX_QUESTION_CHARS + 1)}, f"超过 {ask.MAX_QUESTION_CHARS} 字"),
    ({"question": "按哪个口径？", "options": ["只有一个候选"]}, "只能给 2~4 个候选"),
    ({"question": "按哪个口径？", "options": ["甲", "乙", "丙", "丁", "戊"]}, "只能给 2~4 个候选"),
    ({"question": "按哪个口径？", "options": ["甲", "  "]}, "非空字符串"),
    ({"question": "按哪个口径？", "options": ["甲", 2]}, "非空字符串"),
    ({"question": "按哪个口径？", "options": ["甲", "乙" * (ask.MAX_OPTION_CHARS + 1)]},
     f"超过 {ask.MAX_OPTION_CHARS} 字"),
    ({"question": "按哪个口径？", "options": ["同一口径", "同一口径"]}, "重复候选"),
    ({"question": "按哪个口径？", "options": {"甲": 1}}, "字符串数组"),
    ({"question": "按哪个口径？", "options": "不是 JSON"}, "字符串数组"),
])
def test_invalid_args_rejected_loudly(ctx, args, hint):
    """不合规必须带错因回给模型，且不得留下事件或"已问过"标记（否则模型以为问出去了）。"""
    result = _run(args)
    assert result.get("isError") is True, result
    assert hint in _text_of(result), result
    assert ask.drain_ask_events(ctx.extra) == []
    assert ask.ask_issued(ctx) is False


def test_success_registers_one_event_and_does_not_echo(ctx):
    """成功只回固定收尾指令：问题与候选走事件下发，不回显给模型。"""
    result = _run({"question": "按哪个口径统计？", "options": [" 下单口径 ", "支付口径"]})
    assert "isError" not in result, result
    text = _text_of(result)
    assert text == ask.ASK_RESULT_TEXT
    assert "按哪个口径统计" not in text and "支付口径" not in text

    events = ask.drain_ask_events(ctx.extra)
    assert len(events) == 1, events
    ev = events[0]
    assert ev["type"] == "ask_user"
    assert ev["question"] == "按哪个口径统计？"
    assert ev["options"] == ["下单口径", "支付口径"]        # 候选去首尾空白，顺序不变
    assert ev["request_id"] and len(ev["request_id"]) == 32
    assert ask.ask_issued(ctx) is True
    assert ask.drain_ask_events(ctx.extra) == []            # 取完即清空：重试回合不重发


def test_open_question_without_options_is_allowed(ctx):
    """没有候选时开放式提问（options 缺省）合法 —— 这是"一次问清"的另一半。"""
    result = _run({"question": "你想看哪个时间段？"})
    assert "isError" not in result, result
    ev = ask.drain_ask_events(ctx.extra)[0]
    assert ev["question"] == "你想看哪个时间段？" and ev["options"] == []


def test_options_accepts_json_string(ctx):
    """模型偶尔把数组写成 JSON 字符串：能解析就按数组收（不能解析时如实拒，见参数边界用例）。"""
    result = _run({"question": "用哪个指标？", "options": '["订单量", "订单金额"]'})
    assert "isError" not in result, result
    assert ask.drain_ask_events(ctx.extra)[0]["options"] == ["订单量", "订单金额"]


def test_second_ask_in_same_round_is_rejected(ctx):
    """一次问清：同回合连环反问被拒，且不会多下发一个问题卡。"""
    _run({"question": "第一问？", "options": ["甲", "乙"]})
    result = _run({"question": "第二问？", "options": ["丙", "丁"]})
    assert result.get("isError") is True
    assert "一次问清" in _text_of(result), result
    events = ask.drain_ask_events(ctx.extra)
    assert [e["question"] for e in events] == ["第一问？"]


def test_ask_issued_tolerates_missing_extra():
    assert ask.ask_issued(SimpleNamespace()) is False
    assert ask.ask_issued(SimpleNamespace(extra=None)) is False
    assert ask.ask_issued(SimpleNamespace(extra={ask.ASK_ISSUED_KEY: True})) is True


def test_handler_without_usable_context_fails_loud():
    """拿不到上下文就如实拒（并指路写正文），不假装问题已下发。"""
    token = set_execution_context(SimpleNamespace(extra=None))
    try:
        result = _run({"question": "按哪个口径？", "options": ["甲", "乙"]})
    finally:
        ExecutionContextVar.reset(token)
    assert result.get("isError") is True
    assert "执行上下文" in _text_of(result), result


# ── 注册与授权面 ────────────────────────────────────────────────────────

def test_ask_is_registered_as_a_mechanism_group():
    from backend.modules.mind.execution.sdk_tools import MECHANISM_GROUPS, TOOL_SERVER_TOOLS

    assert "ask" in MECHANISM_GROUPS
    assert TOOL_SERVER_TOOLS["ask"] == ("datahub_ask", ["ask_user"])
    got = build_tool_servers("qoder", None, selection={"ask": ["ask_user"]})
    assert "datahub_ask" in got["servers"]
    assert got["allowed_tools"] == [ask.ASK_QUALIFIED]


def _policy(tools, **kw):
    return tool_policy.compile_policy({"as_bot_key": "test", "tools": tools}, **kw)


def test_ask_is_auto_granted_only_when_bot_already_has_tools():
    assert ask.ASK_QUALIFIED in _policy({"mcp": {"semantic": ["get_metrics"]}}).allowed
    assert ask.ASK_QUALIFIED in _policy({"standard": ["read"]}).allowed


@pytest.mark.parametrize("raw", [None, {}, [], "{}", "[]", "null", {"groups": [], "mcp": {}}])
def test_empty_bot_still_grants_nothing(raw):
    """空配置零授权是既有不变量：没有工具面就没有"口径不明先问"可言。"""
    assert not _policy(raw).allowed


def test_explicit_empty_ask_group_is_respected():
    """应急关闭阀：面板显式写过 mcp.ask（含清空）时尊重配置。"""
    p = _policy({"mcp": {"semantic": ["get_metrics"], "ask": []}})
    assert ask.ASK_QUALIFIED not in p.allowed
    assert "mcp__datahub_semantic__get_metrics" in p.allowed


def test_execution_ceiling_still_caps_ask():
    """自动接入必须在 ceiling 交集之前：执行层上限管得住它，否则等于开了后门。"""
    as_bot = {"as_bot_key": "test", "tools": {"mcp": {"semantic": ["get_metrics"]}}}
    assert ask.ASK_QUALIFIED not in tool_policy.compile_policy(as_bot, ["read"]).allowed
    assert not tool_policy.compile_policy(as_bot, []).allowed


# ── 资源面：不是数据工具，但也不是万能放行 ───────────────────────────────

def test_ask_needs_no_datasource_but_identity_is_still_rejected():
    """提问不绑会话数据源、不触发 _check_source（早退）——
    若早退被删，这里会因为 runtime 没有 policy 而炸，等于立刻暴露。
    同时身份字段照旧被拒：早退不等于放行一切参数。"""
    ctx = ExecutionContext(user_id=7, workspace_id=3, extra={"secure_runtime": SimpleNamespace()})
    args = {"question": "按哪个口径？", "options": ["甲", "乙"]}
    assert resource_guard.validate_tool_resources(ctx, ask.ASK_QUALIFIED, args) == args
    with pytest.raises(PermissionError):
        resource_guard.validate_tool_resources(ctx, ask.ASK_QUALIFIED,
                                               {"question": "按哪个口径？", "user_id": 1})


# ── 执行层接线：提问后不再放行工具、事件必须被 drain ──────────────────────

def test_ask_deny_and_drain_are_wired_into_secure_sdk():
    """接线点若缺失，工具就只是"能调但边问边跑数 / 问题卡永远不下发"。"""
    options_src = inspect.getsource(secure_sdk.build_options)
    assert "ask_issued(ctx)" in options_src and "ASK_DENY_REASON" in options_src
    # 提问后 deny 必须在轮次上限判定之前（不计入工具轮次）
    assert options_src.index("ask_issued(ctx)") < options_src.index("enforce_tool_round_limit(rounds, name)")

    stream_src = inspect.getsource(secure_sdk._execute_stream)
    # 消息循环内 + 流结束前各一次：漏掉后者会让"提问后立刻收尾"的回合丢事件
    assert stream_src.count("_drain_ask_events(task.context.extra)") == 2


def test_chat_service_forwards_ask_user_sse():
    from backend.modules.mind.services import chat_service

    src = inspect.getsource(chat_service)
    assert 'ev.get("type") == "ask_user"' in src and '_sse_event("ask_user"' in src


def test_prompt_tells_model_to_use_options_not_body_text():
    """提示词口径：选项走工具，不写进正文让用户打字；工具没注册时才回退写正文（不是能力倒退）。"""
    from backend.modules.mind.execution import prompt_composer as pc

    src = inspect.getsource(pc)
    assert "提问走 `ask_user`" in src
    assert "该工具未注册时才写正文" in src


# ── 无人值守：没有可回答的用户，就不给提问工具 ───────────────────────────

def test_unattended_profile_never_registers_ask():
    from backend.modules.mind.execution import scheduled_analysis as sa

    policy = _policy({"mcp": {"semantic": ["get_metrics", "run_semantic_query"]}})
    assert ask.ASK_QUALIFIED in policy.allowed, "前提：策略面确实带它（否则这条用例测不到剔除）"

    profile = sa._profile(ExecutionContext(user_id=7, workspace_id=3), policy)
    assert ask.ASK_QUALIFIED not in profile["tools"]
    assert "datahub_ask" not in profile["servers"]
    # 不悄悄少给：提示词据此说明"本轮没有这项能力"，口径不明改用 needs_clarification
    assert profile["unavailable"][ask.ASK_QUALIFIED] == sa.ASK_UNATTENDED_REASON
    assert "needs_clarification" in profile["unavailable"][ask.ASK_QUALIFIED]
