"""三档模式的**工具门控**契约测试（`PreToolUse` 硬禁 + 回合提示词复述）。

为什么这些用例必须存在
----------------------
模式只是「本轮走哪条取数通道」的开关（用户口径：三个只是模式切换，权限本来就是用户自己的），
所以它**只收窄本轮能力、绝不放大**：授权唯一裁决点仍是 `tool_policy.check_tool`。

本文件锁住三条不变量：

1. **判定只有一份** —— `slash_commands.deny_reason_for_tool` 读 `MODES[].deny_tools`，
   提示词边界段与 `secure_sdk.before_tool` 共用，不各写第二套清单；
2. **模式不放大权限** —— 授权裁决点不得出现任何模式判定；模式表外的工具一律放行到授权裁决；
3. **模式边界必须落回合提示词** —— claude 后端 `--resume` 不重新应用每轮新写的系统提示词，
   只写系统提示词会让模型停在会话首轮的档位（实测会话 f318e7c6…）。

全部用例不连库；`before_tool` 是 `build_options` 内闭包，用源码级接线断言锁住。
"""

import inspect

import pytest

from backend.modules.mind.execution import (
    prompt_composer as pc,
    secure_sdk,
    slash_commands,
    tool_policy,
)
from backend.modules.mind.execution.models import ExecutionContext


def _ctx(**extra):
    """真实 ExecutionContext（含 extra）：模式判定读 `ctx.extra["chat_mode"]`。"""
    return ExecutionContext(user_id=42, username="alice", workspace_id=7, datasource_id=8,
                            user_role="admin", extra=dict(extra))


# ── 1. 唯一判定源：deny_reason_for_tool ─────────────────────────────────────

def test_deny_reason_matches_mode_table_only():
    """禁/放行只由 `slash_commands.MODES[].deny_tools` 决定，未知模式不误禁也不放大。"""
    for mode in ("rigorous", "explore"):
        assert slash_commands.deny_reason_for_tool(mode, "execute_sql")
        assert slash_commands.deny_reason_for_tool(mode, "check_sql")
        # 模式只收窄本轮能力：表里没禁的工具一律放行（不得顺手把语义层也禁了）
        assert slash_commands.deny_reason_for_tool(mode, "run_semantic_query") == ""
        assert slash_commands.deny_reason_for_tool(mode, "search_metadata") == ""

    # SOLO 不禁任何工具
    assert slash_commands.deny_reason_for_tool("solo", "execute_sql") == ""
    assert slash_commands.deny_reason_for_tool("solo", "check_sql") == ""
    # 未知/未指定模式：不凭空禁（fail-open 到授权裁决，而不是替用户做主）
    assert slash_commands.deny_reason_for_tool("", "execute_sql") == ""
    assert slash_commands.deny_reason_for_tool("no-such-mode", "execute_sql") == ""


def test_deny_reason_handles_qualified_tool_names():
    """门控拿到的是 qualified 名（`mcp__<server>__<tool>`），判定必须按末段比对。"""
    reason = slash_commands.deny_reason_for_tool("rigorous", "mcp__datahub_query__execute_sql")
    assert reason and "execute_sql" in reason
    assert slash_commands.deny_reason_for_tool("rigorous", "mcp__datahub_query__run_semantic_query") == ""


def test_deny_reason_tells_model_not_to_fake_a_result():
    """拒绝文案必须点名「切到 SOLO」与「不得冒充已取数」，否则模型会换条路把数跑了。"""
    reason = slash_commands.deny_reason_for_tool("rigorous", "execute_sql")
    assert slash_commands.sql_mode_label() in reason
    assert "冒充已取数" in reason


def test_deny_reason_reads_the_mode_table_not_a_second_list():
    """真值源只有 `mode_deny_tools`（提示词边界段读的是同一函数）。"""
    src = inspect.getsource(slash_commands.deny_reason_for_tool)
    assert "mode_deny_tools" in src
    # 提示词边界段与门控同源：两处都走 mode_deny_tools，不各写一份"哪些模式禁哪些工具"
    assert "mode_deny_tools" in inspect.getsource(pc._mode_boundary_lines)


# ── 2. 运行期硬禁：PreToolUse ───────────────────────────────────────────────

def test_mode_denied_tool_helper_matches_the_single_source():
    """`secure_sdk.mode_denied_tool` 必须是薄封装，不得自己另写一份 deny 清单。"""
    denied, reason = secure_sdk.mode_denied_tool(_ctx(chat_mode="rigorous"),
                                                 "mcp__datahub_query__execute_sql")
    assert denied is True and reason == slash_commands.deny_reason_for_tool("rigorous", "execute_sql")

    denied, reason = secure_sdk.mode_denied_tool(_ctx(chat_mode="solo"),
                                                 "mcp__datahub_query__execute_sql")
    assert denied is False and reason == ""

    src = inspect.getsource(secure_sdk.mode_denied_tool)
    assert "deny_reason_for_tool" in src
    assert "mode_deny_tools" not in src, "门控不得绕开唯一判定源自己读模式表"


def test_pre_tool_use_denies_mode_tool_after_round_limit():
    """`PreToolUse` 的模式 deny 不能被拆掉；且排在轮次计数之后（被模式拒的调用同样占一轮）。"""
    src = inspect.getsource(secure_sdk.build_options)
    before_src = src.split("async def before_tool", 1)[1]
    assert "mode_denied_tool(ctx, name)" in before_src
    assert "permissionDecision" in before_src
    assert before_src.index("enforce_tool_round_limit") < before_src.index("mode_denied_tool(ctx, name)")


# ── 3. 模式不放大权限：授权裁决点不得含模式判定 ─────────────────────────────

def test_authorization_decision_point_has_no_mode_logic():
    """授权唯一裁决点是 `tool_policy.check_tool`：它出现模式判定 = 第二套授权。"""
    src = inspect.getsource(tool_policy.check_tool)
    for forbidden in ("chat_mode", "deny_tools", "slash_commands"):
        assert forbidden not in src, f"授权裁决点混进了模式判定: {forbidden}"


def test_mode_never_denies_tools_outside_its_table():
    """模式不得凭空扩禁：任何模式下，模式表外的工具都放行到授权裁决。"""
    known = {t for spec in slash_commands.MODES for t in (spec.get("deny_tools") or [])}
    for mode in ("rigorous", "explore", "solo"):
        for tool in ("search_metadata", "get_table_schema", "list_datasources",
                     "run_semantic_query", "knowledge_search", "save_memory"):
            assert tool not in known
            assert slash_commands.deny_reason_for_tool(mode, tool) == ""


# ── 4. 模式边界落回合提示词（修「切换不生效」） ─────────────────────────────

def _caps(*names):
    return {"tools": [{"name": f"mcp__datahub_x__{n}"} for n in names]}


def test_turn_directive_states_this_turn_mode_and_denied_tools():
    """回合提示词必须复述本轮档位与禁用工具，且声明覆盖历史里的旧模式说明。"""
    text = pc.mode_turn_directive("rigorous", _caps("run_semantic_query", "check_sql", "execute_sql"))

    assert "本轮模式" in text and "覆盖会话历史里的旧模式说明" in text
    assert "严谨" in text
    assert "check_sql" in text and "execute_sql" in text
    # 不写"见下方《技能详细指引》"这种在回合语境里悬空的指路
    assert "技能详细指引" not in text


def test_turn_directive_carries_explore_disambiguation():
    """探索档的回合提示词末尾必须带上消歧口径（只复述通道 = 模型仍按“先问”跑）。

    历史缺陷：mode_turn_directive 只拼「能力边界」行，放宽措辞全在系统提示词中部，
    而 claude 后端 --resume 不重新应用每轮新写的系统提示词 → 切了探索仍逐项反问。
    """
    caps = _caps("run_semantic_query", "check_sql", "execute_sql")
    explore = pc.mode_turn_directive("explore", caps)

    assert "探索档消歧" in explore and "ask_user" in explore
    # 自包含：不得写“见某段”这种在 --resume 回合语境里可能悬空的指路
    assert "技能详细指引" not in explore
    # 其余档位不拿探索条款
    assert "探索档消歧" not in pc.mode_turn_directive("rigorous", caps)
    assert "探索档消歧" not in pc.mode_turn_directive("solo", caps)


def test_turn_directive_differs_per_mode():
    """切档必须真的换内容：严谨与 SOLO 的回合提示词不能长得一样。"""
    caps = _caps("run_semantic_query", "check_sql", "execute_sql", "list_datasources",
                 "get_table_schema", "search_metadata")
    rigorous = pc.mode_turn_directive("rigorous", caps)
    solo_ask = pc.mode_turn_directive("solo", caps, sql_approval="ask")
    solo_auto = pc.mode_turn_directive("solo", caps, sql_approval="auto")

    assert rigorous != solo_ask and solo_ask != solo_auto
    assert "每次询问" in solo_ask and "自动审批" in solo_auto
    # SOLO 不禁工具：回合提示词里不得出现「本轮禁用工具」段（否则模型以为 SQL 通道被没收）
    assert "本轮禁用工具" in rigorous
    assert "本轮禁用工具" not in solo_ask and "本轮禁用工具" not in solo_auto


def test_turn_directive_is_empty_for_unknown_mode():
    """未指定/未知模式不拼空行（回合提示词不被无意义段落污染）。"""
    assert pc.mode_turn_directive("", _caps("execute_sql")) == ""
    assert pc.mode_turn_directive("no-such-mode", _caps("execute_sql")) == ""


def test_turn_directive_is_wired_into_build_options_and_turn_prompt():
    """接线锁：build_options 写 ctx.extra，build_turn_prompt 必须消费它。"""
    options_src = inspect.getsource(secure_sdk.build_options)
    assert 'ctx.extra["_mode_turn_directive"] = mode_turn_directive(' in options_src
    assert "_mode_turn_directive" in inspect.getsource(secure_sdk.build_turn_prompt)


def test_turn_directive_shares_generator_with_system_prompt_section():
    """回合复述与系统提示词段必须同一函数生成（不写第二套措辞）。"""
    src = inspect.getsource(pc.mode_turn_directive)
    assert "_mode_boundary_lines" in src
    assert "include_body_hint=False" in src


def test_unknown_approval_level_is_not_silently_normalized():
    """未知审批档位必须抛错（上游转 400），不得静默回落默认档。"""
    with pytest.raises(ValueError):
        pc.mode_turn_directive("solo", _caps("execute_sql"), sql_approval="whatever")
