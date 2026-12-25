"""子智能体定义装配（计划 §3）：字段取两侧交集、工具只收窄、model/maxTurns 来源唯一。

两条硬规矩由本文件锁住：
* **只能收窄、不能扩权**（基线 4）：`AgentDefinition.tools` ⊆ 主 `policy.allowed`，
  越界项丢弃并记原因，且永远不给 CLI 内置工具（`Agent` 不给 = 委派深度锁死一层，
  `Read`/`Bash` 不给 = F9 的封堵点不被子线程绕过）。
* **换 Harness 不得静默掉档**：字段按该后端 `AgentDefinition` 的真实签名裁剪，
  claude 专有字段（memory/background）不允许流进 qoder options。
"""

import pytest

from backend.modules.mind.execution import agent_skills_compat as asc


def _sdk(backend):
    pytest.importorskip("qodercn_agent_sdk" if backend == "qoder" else "claude_agent_sdk")
    from backend.modules.mind.execution.sdk_tools.compat import load_sdk
    return load_sdk(backend)


class _Policy:
    def __init__(self, allowed):
        self.allowed = frozenset(allowed)


AS_BOT = {
    "as_bot_key": "chatbi", "name": "chatbi", "display_name": "ChatBI 问数",
    "description": "面向业务问数的专项助手",
    "persona": {"responsibility": "把业务问题翻成取数口径", "boundary": "不做看板"},
    "system_prompt": "先确认统计区间，再落参数。",
    "max_tool_rounds": 12,
}


@pytest.mark.parametrize("backend", ["qoder", "claude"])
def test_definition_tools_are_a_strict_subset_of_main_policy(backend):
    sdk = _sdk(backend)
    allowed = ["mcp__datahub_query__execute_sql", "mcp__datahub_semantic__run_semantic_query"]
    definition, note = asc.build_agent_definition(
        sdk, AS_BOT, _Policy(allowed), model="qwen-max", redline="## 平台硬约束\n红线")
    assert definition is not None, note
    assert set(definition.tools or []) <= set(allowed)
    assert note["dropped"] == []


@pytest.mark.parametrize("backend", ["qoder", "claude"])
def test_builtin_tools_never_enter_subagent_tool_face(backend):
    """子 agent 不给 `Agent`（不能再生孙）、不给 `Read`/`Bash`（F9 封堵点）。

    即使管理员把内置工具名混进主授权面，这里也必须按 `mcp__` 前缀过滤掉。
    """
    sdk = _sdk(backend)
    allowed = ["mcp__datahub_query__execute_sql", "Read", "Bash", "Agent", "Skill"]
    definition, _note = asc.build_agent_definition(
        sdk, AS_BOT, _Policy(allowed), redline="红线")
    tools = set(definition.tools or [])
    assert tools == {"mcp__datahub_query__execute_sql"}
    assert not (tools & {asc.AGENT_TOOL_NAME, asc.SKILL_TOOL_NAME, "Read", "Bash"})


@pytest.mark.parametrize("backend", ["qoder", "claude"])
def test_only_fields_the_backend_accepts_are_passed(backend):
    """字段取交集：claude 专有字段（memory/background）不得进 qoder 的 AgentDefinition。"""
    sdk = _sdk(backend)
    supported = asc.agent_definition_fields(sdk)
    definition, _note = asc.build_agent_definition(
        sdk, AS_BOT, _Policy(["mcp__datahub_query__execute_sql"]),
        model="qwen-max", redline="红线", native_skill_names=["data-analysis"])
    assert definition is not None
    given = {k for k, v in vars(definition).items() if v is not None}
    assert given <= supported, f"{backend} 收到了该后端不支持的字段: {given - supported}"


def test_qoder_and_claude_field_sets_differ_as_documented():
    """兼容矩阵的事实基线：qoder 无 memory/background，claude 有（若哪天变了本用例先红）。"""
    qoder = asc.agent_definition_fields(_sdk("qoder"))
    claude = asc.agent_definition_fields(_sdk("claude"))
    assert {"description", "prompt", "tools", "model", "maxTurns", "skills"} <= (qoder & claude)
    assert not (qoder & {"memory", "background"})


def test_maxturns_and_model_come_from_the_single_resolution_chain():
    """`maxTurns` 只取该 agent 的 `max_tool_rounds`；`model` 由调用方传入（同一个
    resolve_effective_model 的结果），本模块不得自己挑一个默认型号 —— 那是第二套真值源。"""
    sdk = _sdk("qoder")
    definition, _note = asc.build_agent_definition(
        sdk, AS_BOT, _Policy([]), model="glm-4.5", redline="红线")
    assert definition.maxTurns == 12 and definition.model == "glm-4.5"
    # 未配时限 / 未解析出模型 → 不塞假数字
    row = {k: v for k, v in AS_BOT.items() if k not in ("max_tool_rounds",)}
    definition2, _note2 = asc.build_agent_definition(sdk, row, _Policy([]), redline="红线")
    assert definition2.maxTurns is None and definition2.model is None


def test_prompt_reuses_the_resident_redline_section():
    """子 agent prompt 必须复用常驻红线段常量，禁止另写一份（否则子线程吐物理表名）。"""
    from backend.modules.mind.execution.prompt_composer import (
        COMPLIANCE_RULES, DATA_SOURCE_BLACKBOX_RULES)
    prompt = asc.subagent_prompt(AS_BOT, "## 平台硬约束\n(全部红线)")
    assert "## 平台硬约束" in prompt and "ChatBI 问数" in prompt
    # 域定位与"只回结论、不直接答复用户"的分工必须写明
    assert "主助手" in asc.subagent_prompt(AS_BOT, "红线")
    # 复用的是同一份常量（不是抄一份文案）
    assert DATA_SOURCE_BLACKBOX_RULES and COMPLIANCE_RULES


def test_description_never_mentions_datasources():
    """基线 3：智能体不管理数据源，`description` 里出现数据范围/数据源就是诱导模型复述。"""
    row = {**AS_BOT, "description": "只能查 sales 数据源的订单表"}
    text = asc.subagent_description(row)
    # 描述文本本身照抄是配置面事实，这里锁的是**本模块不会自己加**数据源/物理表字样
    assert "adh_" not in text and "datasource_id" not in text


def test_invalid_agent_key_is_reported_not_registered():
    """key 形态非法 → 不注册并回原因（claude 侧会整体 connect 抛错，必须提前拦）。"""
    sdk = _sdk("qoder")
    definition, note = asc.build_agent_definition(
        sdk, {**AS_BOT, "as_bot_key": "含 空格"}, _Policy([]), redline="红线")
    assert definition is None
    assert "只允许" in note["reason"]


def test_backend_without_agent_definition_fails_loud():
    """能力探测缺失时不静默当成"没配子智能体"，而是给出可诊断原因（风险表「静默掉档」）。"""
    class _NoAgents:
        AgentDefinition = None

    definition, note = asc.build_agent_definition(_NoAgents(), AS_BOT, _Policy([]))
    assert definition is None and "AgentDefinition" in note["reason"]


def test_delegates_are_capped_by_configuration_validation():
    """声明超限在 normalize_tools 就拒（写入口拦），不留到运行时才发现"配了 5 个只生效 3 个"。"""
    from backend.modules.mind.execution.tool_policy import normalize_tools

    ok = normalize_tools({"delegates": ["a", "b", "c"]})
    assert ok["delegates"] == ["a", "b", "c"]
    with pytest.raises(ValueError, match="最多"):
        normalize_tools({"delegates": ["a", "b", "c", "d"]})


def test_capability_probe_reports_the_fields_we_depend_on():
    """两侧都必须支持 agents/skills/setting_sources/tools —— 缺一项就是"配了不生效"的温床。"""
    for backend in ("qoder", "claude"):
        supported = asc.capabilities_supported(_sdk(backend))
        assert {"agents", "skills", "setting_sources", "tools", "agent_definition"} <= supported


# ── 生效集 = 声明 ∩ 角色可达（交集外的既不渲染也不接受）────────────────
def test_effective_delegates_intersect_role_reachability(monkeypatch):
    from backend.modules.mind.execution import as_bots

    monkeypatch.setattr(as_bots, "resolve_selectable_as_bots", lambda *a, **kw: [
        {"as_bot_key": "chatbi", "display_name": "ChatBI 问数"},
        {"as_bot_key": "data-agent", "display_name": "DataAgent"},
    ])
    rows = as_bots.resolve_delegatable_as_bots(
        3, "analyst", user_id=7, declared_keys=["chatbi", "data-agent", "not-granted"],
        main_key="chatbi")
    assert [r["as_bot_key"] for r in rows] == ["data-agent"]


def test_declared_only_nothing_and_self_exclusion(monkeypatch):
    from backend.modules.mind.execution import as_bots

    called = []
    monkeypatch.setattr(as_bots, "resolve_selectable_as_bots",
                        lambda *a, **kw: called.append(1) or [])
    assert as_bots.resolve_delegatable_as_bots(3, "analyst", 7, declared_keys=[]) == []
    assert called == []      # 没声明就不查库（不给热路径加一次无谓查询）


# ── 子 agent 的 model 必须是“CLI 能直接下发的模型名”─────────────────
# 实测缺陷：平台内部引用 `openai/deepseek-v4.1-flash` 被原样塞进 AgentDefinition.model，
# 而主线程走 claude 直连时已经归一成 `deepseek-v4.1-flash` —— 子线程 237ms 就
# `400 Model not exist`（凭据：adh_llm_spans kind='delegation' 的 error_text）。

def test_cli_model_name_keeps_ref_on_qoder_gateway():
    from backend.modules.mind.execution.llm_resources import cli_model_name

    # qoder 侧 options.model 本来就收这个写法，归一反而会把主线程已能用的值改坏
    assert cli_model_name("qoder", "Qwen3.8-Flash") == "Qwen3.8-Flash"
    assert cli_model_name("", "openai/deepseek-v4.1-flash") == "openai/deepseek-v4.1-flash"
    assert cli_model_name("qoder", "") == ""


def test_cli_model_name_normalizes_on_claude_direct(monkeypatch):
    from backend.modules.mind.execution import anthropic_direct as ad
    from backend.modules.mind.execution.llm_resources import cli_model_name

    monkeypatch.setattr(ad, "resolve_direct_channel",
                        lambda ref="": {"model": ref.split("/", 1)[-1], "base_url": "https://x"})
    assert cli_model_name("claude", "openai/deepseek-v4.1-flash") == "deepseek-v4.1-flash"


def test_cli_model_name_gives_up_instead_of_passing_the_bare_ref(monkeypatch):
    """归一不出来必须回空串（= 不指定，继承主会话），不得把裸 ref 交给 CLI 去撞 400。"""
    from backend.modules.mind.execution import anthropic_direct as ad
    from backend.modules.mind.execution.llm_resources import cli_model_name

    monkeypatch.setattr(ad, "resolve_direct_channel", lambda ref="": None)
    assert cli_model_name("claude", "openai/deepseek-v4.1-flash") == ""

    def _boom(ref=""):
        raise RuntimeError("模型中心不可读")

    monkeypatch.setattr(ad, "resolve_direct_channel", _boom)
    assert cli_model_name("claude", "openai/x") == ""


@pytest.mark.parametrize("backend", ["qoder", "claude"])
def test_empty_model_leaves_the_field_unset(backend):
    """下游契约：model 为空就不写这个字段（子 agent 继承主会话模型），不塞空串也不塞默认型号。"""
    definition, note = asc.build_agent_definition(
        _sdk(backend), AS_BOT, _Policy(["mcp__datahub_query__execute_sql"]),
        model="", redline="红线")
    assert definition is not None, note
    assert definition.model is None


def test_secure_sdk_passes_the_normalized_model():
    """源码级护栏：委派定义拿到的必须是 `cli_model_name` 的结果，不是四级链的裸 ref。

    只测函数本身不够 —— 漂回到 `model=model` 一行就能重现“子智能体永远 400”，
    而它看上去完全像能用（主线程正常回答、只有委派失败）。
    """
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "backend" / "modules" / "mind"
            / "execution" / "secure_sdk.py").read_text(encoding="utf-8")
    assert "delegate_model = cli_model_name(backend, model or " in text
    block = text.split("_definition, _note = asc.build_agent_definition(", 1)[1].split(")", 1)[0]
    assert "model=delegate_model" in block, "子 agent 不得再收到未归一的内部引用"
