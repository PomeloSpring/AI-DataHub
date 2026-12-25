"""ask_user 提问工具回归（同流挂起：选项卡 + 作答直接接回本轮思考过程）。

锁定口径：
- **工具边界**：question / options 不合规一律显式拒（不静默兜底成开放式提问、不静默去重
  候选 —— 去重可能把 2 个候选变成 1 个，等于悄悄改变"能选几个"）；
- **同流挂起**：成功时事件必须**立刻**经 emitter 下发（不能等下一条 SDK 消息 drain，
  否则挂起的 handler 永远等不到作答 = 自死锁），随后挂起等作答；
- **作答回灌**：作答作为本次工具调用的返回值交回模型，正文带用户原话（不回显 question/options）；
- **超时/取消是事实不是沉默**：等待到点回 expired 并再推一条 status=expired 事件；
  取消回 cancelled；两者都不得让模型以为"已经拿到口径"；
- **回合级**：同回合允许再次提问（取数途中发现新缺口时该能再问），但每次都是独立挂起；
- **无挂起通道**：拿不到 emitter 时显式 `deferred=true` 拒回，不静默等一个不会来的作答；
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

from backend.modules.mind.execution import pending_interactions as pi
from backend.modules.mind.execution import resource_guard
from backend.modules.mind.execution import secure_sdk
from backend.modules.mind.execution import tool_policy
from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import build_tool_servers
from backend.modules.mind.execution.sdk_tools import ask_tools as ask
from backend.modules.mind.execution.sdk_tools.context import (
    ExecutionContextVar, set_execution_context)

TEST_EVENTS_KEY = "_test_events"


def _make_emitter(sink: list):
    """测试用 emitter：记录事件（真实链路由 execute_stream 把事件推进 SSE 队列）。"""
    async def _emit(event):
        sink.append(event)
    return _emit


def _noop_clock(seconds):
    """墙钟顺延在单测里 no-op（真实实现是可变 deadline 的 CancelScope）。"""
    return None


@pytest.fixture
def ctx():
    """注入一个普通回合上下文，并接好同流挂起所需的 emitter / 墙钟顺延回调。

    ExecutionContext 每回合新建 → 挂起项与计数天然回合级。
    """
    events: list = []
    c = ExecutionContext(user_id=7, workspace_id=3, user_role="analyst",
                         extra={"conversation_id": 42, TEST_EVENTS_KEY: events,
                                pi.EMIT_KEY: _make_emitter(events),
                                pi.EXTEND_CLOCK_KEY: _noop_clock})
    token = set_execution_context(c)
    try:
        yield c
    finally:
        ExecutionContextVar.reset(token)
        # 用例中途失败也不把等待项留给下一条用例
        pi.cancel_all("ask_user", conversation_id=42)


def _events(ctx) -> list:
    return ctx.extra[TEST_EVENTS_KEY]


def _text_of(result) -> str:
    return "\n".join(str(b.get("text", "")) for b in result.get("content", []))


def _run(ctx, args, *, answer=None, action=None):
    """跑一次 ask_user：handler 挂起后由测试扮演用户作答，再取回工具返回值。

    顺序不能反：必须等 emitter 收到事件（= 已登记等待项）才能 resolve，
    否则 resolve 会因“不存在”报 LookupError —— 那正是线上“点了没反应”的形态。
    """
    async def drive():
        loop = asyncio.get_running_loop()
        task = loop.create_task(ask.ask_user(args))
        for _ in range(2000):
            await asyncio.sleep(0)
            if _events(ctx):
                break
            if task.done():
                # 参数不合规那一类根本不会下发事件（handler 当场拒）：直接拿结果
                return await task
        else:
            raise AssertionError("ask_user 既未下发事件也未返回（挂起卡住了）")
        request_id = _events(ctx)[0]["request_id"]
        if answer is not None or action == "cancel":
            pi.resolve("ask_user", request_id, user_id=7, conversation_id=42,
                       result=({"status": "cancelled"} if action == "cancel"
                               else {"status": "answered", "answer": answer}))
        return await task

    return asyncio.run(drive())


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
    # 多问题（questions）：混传 / 空 / 坏形状 / 逐项校验一律显式拒（不静默降级成单问题）
    ({"question": "按哪个口径？", "questions": [{"question": "第二问？"}]}, "只能给其中一个"),
    ({"questions": []}, "非空的对象数组"),
    ({"questions": '{"question": "写成对象"}'}, "非空的对象数组"),
    ({"questions": "不是 JSON"}, "不能解析为 JSON"),
    ({"questions": ["不是对象"]}, "第 1 项必须是对象"),
    ({"questions": [{"question": "   "}]}, "第 1 项的 question 不能为空"),
    ({"questions": [{"question": "问" * (ask.MAX_QUESTION_CHARS + 1)}]},
     f"超过 {ask.MAX_QUESTION_CHARS} 字"),
    ({"questions": [{"question": "按哪个口径？", "options": ["只有一个候选"]}]},
     "只能给 2~4 个候选"),
    ({"questions": [{"question": "按哪个口径？", "options": ["同一口径", "同一口径"]}]},
     "重复候选"),
    ({"questions": [{"question": f"第{i}问？"} for i in range(ask.MAX_QUESTIONS + 1)]},
     f"最多 {ask.MAX_QUESTIONS} 项"),
])
def test_invalid_args_rejected_loudly(ctx, args, hint):
    """不合规必须带错因回给模型，且不得下发事件或留下挂起项（否则模型以为问出去了）。"""
    result = _run(ctx, args)
    assert result.get("isError") is True, result
    assert hint in _text_of(result), result
    assert _events(ctx) == []
    assert pi.get("ask_user", "any") is None


def test_answer_goes_back_into_the_same_turn(ctx):
    """成功路径：事件立刻下发 → 挂起 → 作答作为本次调用的返回值交回模型。"""
    result = _run(ctx, {"question": "按哪个口径统计？", "options": [" 下单口径 ", "支付口径"]},
                  answer="支付口径")
    assert "isError" not in result, result

    assert len(_events(ctx)) >= 1, _events(ctx)
    ev = _events(ctx)[0]
    assert ev["type"] == "ask_user"
    assert ev["question"] == "按哪个口径统计？"
    assert ev["options"] == ["下单口径", "支付口径"]        # 候选去首尾空白，顺序不变
    assert ev["request_id"] and len(ev["request_id"]) == 32
    assert ev["wait_seconds"] == pi.ask_wait_timeout_s()    # 前端倒计时取的是服务端上限

    text = _text_of(result)
    assert "支付口径" in text, text                        # 作答原文回到本轮
    assert "继续本轮" in text, text                        # 指令是"接着做"，不是"停下等回复"
    assert "按哪个口径统计" not in text and "下单口径" not in text   # 不回显问题与其余候选


def test_status_event_marks_answered(ctx):
    """作答后必须再推一条 status=answered：卡片据此锁定，不再让用户重复提交。"""
    _run(ctx, {"question": "按哪个口径？", "options": ["甲", "乙"]}, answer="甲")
    statuses = [e.get("status") for e in _events(ctx)]
    assert "answered" in statuses, _events(ctx)


def test_open_question_without_options_is_allowed(ctx):
    """没有候选时开放式提问（options 缺省）合法 —— 这是"一次问清"的另一半。"""
    result = _run(ctx, {"question": "你想看哪个时间段？"}, answer="近 30 天")
    assert "isError" not in result, result
    ev = _events(ctx)[0]
    assert ev["question"] == "你想看哪个时间段？" and ev["options"] == []


def test_options_accepts_json_string(ctx):
    """模型偶尔把数组写成 JSON 字符串：能解析就按数组收（不能解析时如实拒，见参数边界用例）。"""
    result = _run(ctx, {"question": "用哪个指标？", "options": '["订单量", "订单金额"]'}, answer="订单量")
    assert "isError" not in result, result
    assert _events(ctx)[0]["options"] == ["订单量", "订单金额"]


# ── 多问题：逐项确认/自定义，一并提交 ──────────────────────────────────

MULTI_QUESTIONS = [
    {"question": "按哪个通道统计？", "options": ["全部渠道", "仅官网"]},
    {"question": "时间区间怎么取？", "options": ["近 7 天", "近 30 天"]},
    {"question": "要按天还是按周？"},
]


def test_multi_questions_emit_one_card_with_per_item_payload(ctx):
    """多问题必须逐项下发 questions（各自候选/开放式），顶层 question/options 留空，
    前端据此逐项渲染；逐项作答整段回到本轮（仍含「继续本轮」指令）。"""
    answer = "1) 按哪个通道统计？\n答：仅官网\n2) 时间区间怎么取？\n答：近 30 天\n3) 要按天还是按周？\n答：按天"
    result = _run(ctx, {"questions": MULTI_QUESTIONS}, answer=answer)
    assert "isError" not in result, result

    ev = _events(ctx)[0]
    assert ev["type"] == "ask_user"
    # 顶层单项字段留空：否则前端会按单问题渲染（就是本次要修的缺陷形态）
    assert ev["question"] == "" and ev["options"] == []
    assert ev["questions"] == [
        {"question": "按哪个通道统计？", "options": ["全部渠道", "仅官网"]},
        {"question": "时间区间怎么取？", "options": ["近 7 天", "近 30 天"]},
        {"question": "要按天还是按周？", "options": []},
    ]
    # 状态事件（answered）不重建卡片：前端按 request_id 合并，不丢已渲染的逐项问题
    assert [e.get("status") for e in _events(ctx)] == ["waiting", "answered"], _events(ctx)

    text = _text_of(result)
    for piece in ("仅官网", "近 30 天", "按天", "继续本轮"):
        assert piece in text, text


def test_questions_accepts_json_string(ctx):
    """模型把 questions 写成 JSON 字符串：能解析就按数组收（解析不了如实拒，见参数边界）。"""
    raw = '[{"question": "按哪个通道？", "options": ["官网", "APP"]}, {"question": "时间区间？"}]'
    result = _run(ctx, {"questions": raw}, answer="1) 按哪个通道？\n答：官网\n2) 时间区间？\n答：近 7 天")
    assert "isError" not in result, result
    ev = _events(ctx)[0]
    assert ev["questions"] == [
        {"question": "按哪个通道？", "options": ["官网", "APP"]},
        {"question": "时间区间？", "options": []},
    ]


def test_single_item_in_questions_keeps_legacy_top_level_fields(ctx):
    """questions 只含一项时等价于单问题：顶层 question/options 仍填上（旧消息/旧前端兼容）。"""
    result = _run(ctx, {"questions": [{"question": "按哪个口径？", "options": ["甲", "乙"]}]},
                  answer="甲")
    assert "isError" not in result, result
    ev = _events(ctx)[0]
    assert ev["question"] == "按哪个口径？" and ev["options"] == ["甲", "乙"]
    assert ev["questions"] == [{"question": "按哪个口径？", "options": ["甲", "乙"]}]


def test_tool_spec_documents_multi_questions():
    """工具描述与 schema 必须把「多问题走 questions」讲给模型（否则它继续把多问题塞进单个 question）。"""
    spec = next(s for s in ask.TOOL_SPECS if s["name"] == ask.ASK_TOOL)
    assert "questions" in spec["schema"]
    desc = spec["description"]
    assert "questions" in desc
    assert "禁止把几个问题塞进同一个 question" in desc
    assert "混进同一个 options" in desc

def test_cancel_is_reported_as_fact(ctx):
    """取消 ≠ 同意：回 cancelled，并明确"不要按默认值跑数"。"""
    result = _run(ctx, {"question": "按哪个口径？", "options": ["甲", "乙"]}, action="cancel")
    text = _text_of(result)
    assert "取消" in text and "不要把它当成同意" in text, text
    assert [e.get("status") for e in _events(ctx)].count("cancelled") == 1


def test_wait_timeout_returns_expired_loudly(ctx, monkeypatch):
    """等待到点：回 expired 事实 + 再推一条 status=expired 事件（卡片要显式退化）。"""
    monkeypatch.setattr(pi, "ask_wait_timeout_s", lambda: 0)
    result = _run(ctx, {"question": "按哪个口径？", "options": ["甲", "乙"]})   # 没人作答
    text = _text_of(result)
    assert "超时" in text and "不要臆测" in text, text
    assert [e.get("status") for e in _events(ctx)] == ["waiting", "expired"], _events(ctx)
    # 超时后登记项必须撤掉：否则用户稍后点确认会拿到 delivered 而没人在接（作答静默丢失）
    assert pi.get("ask_user", _events(ctx)[0]["request_id"]) is None


def test_second_ask_in_same_round_is_allowed(ctx):
    """同回合可以再问一次（取数途中发现新口径缺口时该能再问，而不是被迫猜）；
    但每次提问都是独立的一次挂起，各自有 request_id 与作答。"""
    first = _run(ctx, {"question": "第一问？", "options": ["甲", "乙"]}, answer="甲")
    assert "isError" not in first, first
    ctx.extra[TEST_EVENTS_KEY].clear()
    second = _run(ctx, {"question": "第二问？", "options": ["丙", "丁"]}, answer="丁")
    assert "丁" in _text_of(second), second
    assert _events(ctx)[0]["question"] == "第二问？"
    assert ask.ask_count(ctx) == 2, "提问次数要留痕（诊断问了一次还是三次）"


def test_handler_without_usable_context_fails_loud():
    """拿不到上下文就如实拒（并指路写正文），不假装问题已下发。"""
    token = set_execution_context(SimpleNamespace(extra=None))
    try:
        result = asyncio.run(ask.ask_user({"question": "按哪个口径？", "options": ["甲", "乙"]}))
    finally:
        ExecutionContextVar.reset(token)
    assert result.get("isError") is True
    assert "执行上下文" in _text_of(result), result


def test_no_emitter_channel_is_deferred_not_silent(ctx):
    """本链路没有可挂起的流（外部 MCP 网关等）：显式 deferred=true，绝不静默等一个不会来的作答。"""
    ctx.extra.pop(pi.EMIT_KEY)
    result = asyncio.run(ask.ask_user({"question": "按哪个口径？", "options": ["甲", "乙"]}))
    assert result.get("isError") is True, result
    text = _text_of(result)
    assert "deferred=true" in text, text
    # 事件落兜底通道（由 _execute_stream 按既有 drain 口径下发），不丢
    assert ctx.extra[pi.DEFERRED_EVENTS_KEY][0]["type"] == "ask_user"
    assert pi.get("ask_user", ctx.extra[pi.DEFERRED_EVENTS_KEY][0]["request_id"]) is None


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


# ── 执行层接线：挂起期间不放行工具、事件走同流直发 ────────────────────────

def test_pending_gate_and_emitter_are_wired_into_secure_sdk():
    """接线点若缺失，工具就只是"能调但没人收到问题卡"（自死锁）或"边问边跑数"。"""
    options_src = inspect.getsource(secure_sdk.build_options)
    assert "interactions.has_pending(ctx.extra)" in options_src
    assert "INTERACTION_PENDING_REASON" in options_src
    # 挂起中的 deny 必须在轮次上限判定之前（等待不是模型工作，不该占一轮）
    assert (options_src.index("interactions.has_pending(ctx.extra)")
            < options_src.index("enforce_tool_round_limit(rounds, name)"))

    stream_src = inspect.getsource(secure_sdk.execute_stream)
    # 回合开头必须接好 emitter 与可变墙钟顺延（缺一个就是"问题发不出去"或"等人即超时"）
    assert "interactions.EMIT_KEY" in stream_src and "interactions.EXTEND_CLOCK_KEY" in stream_src
    assert "anyio.CancelScope(deadline=" in stream_src

    deferred_src = inspect.getsource(secure_sdk._execute_stream)
    assert deferred_src.count("_drain_deferred_events(task.context.extra)") == 2
    assert "cancel_all(" in deferred_src, "回合结束必须撤销仍在等待的交互（否则作答静默丢失）"


def test_chat_service_forwards_ask_user_sse():
    from backend.modules.mind.services import chat_service

    src = inspect.getsource(chat_service)
    assert 'ev.get("type") == "ask_user"' in src and '_sse_event("ask_user"' in src
    # 前端要拿等待上限做倒计时、拿 status 切卡片状态：漏一个就是"卡片停在假状态"
    assert '"wait_seconds"' in src and '"status"' in src
    # 多问题结构化载荷必须透传（漏了前端只能看到空 question/options，卡片变空白）
    assert '"questions"' in src


def test_respond_endpoint_is_wired():
    """作答必须有 REST 唤醒口（个人自助面，属主由服务端身份判定）。"""
    from backend.modules.mind.api import chat as chat_api

    routes = {getattr(r, "path", "") for r in chat_api.router.routes}
    assert "/ask/{request_id}/respond" in routes, sorted(routes)


def test_prompt_tells_model_to_use_options_not_body_text():
    """提示词口径：选项走工具，不写进正文让用户打字；工具没注册时才回退写正文（不是能力倒退）。"""
    from backend.modules.mind.execution import prompt_composer as pc

    src = inspect.getsource(pc)
    assert "提问走 `ask_user`" in src
    assert "该工具未注册时才写正文" in src
    assert "直接回到本轮" in src, "提示词必须告诉模型作答会接回本轮，否则它问完就收尾"
    # 多问题口径：必须用 questions 逐项给，禁止塞进单个 question / 混排 options（否则前端只能整段单选）
    assert "必须用 `questions` 逐项给" in src
    assert "不得**把几个问题塞进同一个 `question` 文本" in src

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
