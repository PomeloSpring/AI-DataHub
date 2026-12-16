"""审批结果回灌走**系统事件**通道（不做用户输入）的契约测试。

为什么这些用例必须存在
----------------------
用户拍板：“审批结果不要做为用户输入”。写成用户问题有两层危害：
1. **对模型**：事件正文（含“已被用户批准并执行完成”）会变成“用户新提的问题”，
   模型可能把它当新指令而不是“上一轮问题的继续”；
2. **对人**：审批结果被渲染成一条用户气泡，用户会以为是自己发的。

因此本文件锁住四条不变量：
1. **契约层**：两条发送入口（`/api/chat/send/stream` 与 `/api/pipeline/send/stream`）
   都声明 `system_event`，且都在开流前过 `_assert_turn_payload`；
2. **校验**：问题与系统事件不能同时为空（400，不得起一个空回合）；事件长度有上限（400）；
3. **注入**：`secure_sdk.build_turn_prompt` 把事件写进独立的「系统事件（不是用户输入）」段，
   **不占「用户问题」槽位**（问题槽位仍原样在前），并显式声明“不是用户说的话”；
4. **分流**：系统事件回合没有用户问题可判，必须绕过前置意图漏斗（否则空问题会被当成
   寒暄/无效输入拦掉，回灌永远到不了模型）；只关分流，不关任何取数/权限护栏。

全部用例不连库、不起服务。
"""

import inspect
import re
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.modules.mind.api import chat as chat_api
from backend.modules.mind.api import pipeline as pipeline_api
from backend.modules.mind.execution import prompt_composer, secure_sdk, sql_approval
from backend.modules.mind.services.chat_service import ChatService


class _Adapter:
    """build_turn_prompt 只用它的 `_prompt_with_attachments`（问题槽位）。"""

    def _prompt_with_attachments(self, task, include_history=False):
        return f"用户问题：{task.question}"


def _task(question="", **extra):
    return SimpleNamespace(question=question, context=SimpleNamespace(extra=dict(extra)))


# ── 1. 契约层：两条发送入口同口径 ──────────────────────────────────────────

def test_both_send_entries_declare_system_event():
    assert "system_event" in chat_api.SendMessageRequest.model_fields
    assert "system_event" in pipeline_api.PipelineExecuteRequest.model_fields
    # 缺省为空串：普通提问不带这个键
    assert chat_api.SendMessageRequest(question="q").system_event == ""
    assert pipeline_api.PipelineExecuteRequest(question="q").system_event == ""


def test_both_send_entries_validate_turn_payload():
    """两条入口都必须在开流前校验（漏一条 = 那条入口能起一个空回合）。"""
    assert "_assert_turn_payload(" in inspect.getsource(chat_api.chat_send_stream)
    src = inspect.getsource(pipeline_api.pipeline_send_stream)
    assert "_assert_turn_payload(" in src


def test_service_threads_system_event():
    """服务层签名与 ctx.extra 同源：`_system_event` 是注入回合提示词的唯一入口。"""
    assert "system_event" in inspect.signature(ChatService.stream_query).parameters
    assert "system_event" in inspect.signature(
        ChatService._try_dispatch_via_execution_layer).parameters
    src = inspect.getsource(ChatService._try_dispatch_via_execution_layer)
    assert '("_system_event", str(system_event or "").strip())' in src


# ── 2. 校验：空回合与超长事件显式拒 ────────────────────────────────────────

def test_empty_question_and_empty_event_rejected():
    with pytest.raises(HTTPException) as exc:
        chat_api._assert_turn_payload("", "")
    assert exc.value.status_code == 400


def test_blank_question_and_blank_event_rejected():
    with pytest.raises(HTTPException) as exc:
        chat_api._assert_turn_payload("   ", "  \n ")
    assert exc.value.status_code == 400


def test_question_only_ok():
    chat_api._assert_turn_payload("近30天订单数", "")


def test_event_only_ok():
    """系统事件回合没有用户问题：只有事件也必须放行（否则回灌永远发不出去）。"""
    chat_api._assert_turn_payload("", "〔SQL 审批结果〕审批单 #1 已由用户批准并执行完成。")


def test_oversized_event_rejected():
    with pytest.raises(HTTPException) as exc:
        chat_api._assert_turn_payload("", "x" * (chat_api.MAX_SYSTEM_EVENT_CHARS + 1))
    assert exc.value.status_code == 400


def test_event_at_limit_ok():
    chat_api._assert_turn_payload("", "x" * chat_api.MAX_SYSTEM_EVENT_CHARS)


# ── 3. 注入：独立段落，不占「用户问题」槽位 ───────────────────────────────

def test_turn_prompt_has_no_event_section_without_event():
    prompt = secure_sdk.build_turn_prompt(_Adapter(), _task("近30天订单数"), include_history=False)
    assert "## 系统事件（不是用户输入）" not in prompt


def test_turn_prompt_event_is_not_user_question():
    event = "〔SQL 审批结果〕审批单 #1 已由用户批准并执行完成。"
    prompt = secure_sdk.build_turn_prompt(
        _Adapter(), _task("", _system_event=event), include_history=False)
    assert "## 系统事件（不是用户输入）" in prompt
    assert event in prompt
    # 显式声明“不是用户说的话”（模型据此不把它当新指令）
    assert "不是用户说的话" in prompt
    assert "不要把它当成用户的新指令" in prompt
    # 问题槽位仍原样保留在前（事件段不覆盖、不顶替它）
    assert prompt.startswith("用户问题：")
    assert prompt.index("## 系统事件（不是用户输入）") > prompt.index("用户问题：")


def test_turn_prompt_event_does_not_leak_into_question_slot():
    """事件回合的问题槽位必须是空的：事件正文只在系统事件段出现一次。"""
    event = "〔SQL 审批结果〕审批单 #7 已被用户拒绝执行。"
    prompt = secure_sdk.build_turn_prompt(
        _Adapter(), _task("", _system_event=event), include_history=False)
    assert prompt.count(event) == 1


# ── 4. 分流：系统事件回合绕过前置意图漏斗 ─────────────────────────────────

def test_system_event_turn_bypasses_intent_gate():
    """空问题会被漏斗当寒暄/无效输入拦掉 → 系统事件回合必须强制直派 agent。

    只关分流：`force_agent` 不参与任何取数/权限裁决（护栏仍全部生效）。
    """
    src = inspect.getsource(ChatService._try_dispatch_via_execution_layer)
    assert re.search(
        r'if str\(system_event or ""\)\.strip\(\):\s*\n\s*force_agent = True', src)


# ── 5. 口径不漂移：不得把审批结果说成“用户发来的新一轮消息” ────────────────

def test_prompt_does_not_describe_result_as_a_new_user_message():
    """提示词边界段与挂起回执里的审批结果口径必须是**系统事件**。

    漂移危害（历史缺陷）：措辞写成“作为新的一轮消息进来”，模型就把系统事件当成
    用户新提的问题——正是用户拍板要避免的那件事。两处都是给模型看的，必须同口径。
    """
    src = inspect.getsource(prompt_composer._mode_boundary_lines)
    assert "新的一轮消息" not in src
    assert "新一轮消息" not in src
    assert "系统事件" in src
    assert "不是用户说的话" in src

    text = sql_approval.DEFERRED_RESULT_TEXT
    assert "新的一轮消息" not in text
    assert "系统事件" in text
    assert "不是用户说的话" in text
    # 超时不是“已执行”：文案必须显式说那条 SQL 没被执行
    assert "没有被执行" in sql_approval.EXPIRED_RESULT_TEXT
    assert "直接回到本轮" in src, "边界段必须告诉模型结果会接回本轮，否则它问完就收尾"


def test_ask_level_boundary_states_result_is_not_user_said():
    """ask 档边界段必须显式声明“结果不是用户说的话”（模型据此不把它当新指令）。"""
    lines = prompt_composer._mode_boundary_lines(
        "solo", {"tools": [{"name": "mcp__x__execute_sql"}, {"name": "mcp__x__check_sql"}]},
        sql_approval="ask")
    body = "\n".join(lines)
    assert "系统事件" in body
    assert "不是用户说的话" in body
    assert "不得原样重试同一条 SQL" in body
    assert "直接回到本轮" in body


def test_solo_skill_body_states_result_is_a_system_event():
    """SOLO 剧本正文是**本轮常驻**的作业细则，口径必须与系统事件实现一致。

    正文比边界段更容易被读到（模式选中的剧本本轮 pinned），写成“作为新的一轮普通消息
    回到对话”会让模型把系统事件当成用户新提的问题 —— 漂移危害比边界段更大。
    """
    from pathlib import Path

    body_path = (Path(sql_approval.__file__).resolve().parent.parent
                 / "config" / "skills" / "pro-analysis" / "SKILL.md")
    body = body_path.read_text(encoding="utf-8")
    assert "新的一轮普通消息" not in body
    assert "系统事件" in body
    assert "不是用户说的话" in body
