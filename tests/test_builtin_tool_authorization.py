"""内置工具（Agent / Skill / Read / Bash…）的服务端裁决用例（阶段门 B 的出门判据）。

为什么要单独一套：实测（qodercli 1.1.65，`temp/_probe_sdk_agents_skills.py`）证明
**CLI 内置工具根本不回调 `can_use_tool`** —— 探针里 `Read` 全程没被问过就返回了文件全文。
所以现网的 `permit → check_tool` 链对内置工具是失效的，唯一拦截点是 `PreToolUse` hook
（`secure_sdk.before_tool`）。本文件锁的就是这个点：负向必须全绿，否则阶段 C/D 不允许把
`tools` 里的内置入口打开。

覆盖计划 §4 的三条裁决 + 一条纵深防御：
* `Agent` → `subagent_type` ∈ 本轮生效委派集，越界拒且文案给**候选业务名**（不裸 key）；
* `Skill` → `tool_input.skill` ∈ 本轮可见集，未入选拒；
* 其余内置工具名（`Read`/`Bash`/`Write`/`Glob`…）→ 恒拒，即使 `tools` 未开；
* 子线程内的二次委派 → 拒（委派深度硬禁）。
"""

import pytest

from backend.modules.mind.execution import agent_skills_compat as asc
from backend.modules.mind.execution.models import ExecutionContext


def _ctx(delegates=None, visible=None):
    """轮次起点算完的回合上下文（与 build_options 写进 ctx.extra 的形状一致）。"""
    return ExecutionContext(user_id=7, workspace_id=3, user_role="analyst", extra={
        "_delegates": delegates or {},
        "_native_skills": {"visible": visible or [], "reasons": {}, "materialized": [],
                           "skipped": [], "error": ""},
    })


CHATBI = {"chatbi": {"display_name": "ChatBI 问数", "name": "ChatBI 问数"}}


# ── 1. 判定"是不是内置工具"：MCP 工具一条都不许被误伤 ────────────────────
def test_mcp_tools_are_not_builtins():
    """我们的工具全带 `mcp__` 前缀 → 不进内置裁决分支，维持 compat.guarded → check_tool 原链。"""
    assert not asc.is_builtin_tool("mcp__datahub_query__execute_sql")
    assert not asc.is_builtin_tool("mcp__datahub_skills__load_skill_guide")
    assert asc.is_builtin_tool("Read")
    assert asc.is_builtin_tool("Agent")


# ── 2. 恒拒：读写执行类内置工具在任何回合都不给 ─────────────────────────
@pytest.mark.parametrize("name", ["Read", "Bash", "Write", "Edit", "Glob", "Grep",
                                  "WebFetch", "TodoWrite", "NotebookEdit"])
def test_filesystem_and_shell_builtins_are_always_denied(name):
    """F9 的唯一封堵点：`options.skills` 不是安全边界，未列入的文件仍在盘上能被 Read 读到。

    所以"不开 Read/Bash"必须由裁决兜住（纵深防御）—— 即使将来有人把 `tools` 打开了，
    这里也必须是拒，而不是"依赖 tools 列表没包含它"。
    """
    ctx = _ctx(delegates=CHATBI, visible=["data-analysis"])
    allowed, reason = asc.authorize_builtin(ctx, name, {"file_path": "/etc/passwd"})
    assert allowed is False
    assert "不在本平台的执行面内" in reason
    # 拒因要给出路（不能只说"不行"），且不得泄露路径
    assert "已授权的业务工具" in reason
    assert "/etc/passwd" not in reason


def test_denied_builtin_lists_only_the_two_open_entries():
    ctx = _ctx()
    _allowed, reason = asc.authorize_builtin(ctx, "Read", {})
    assert asc.AGENT_TOOL_NAME in reason and asc.SKILL_TOOL_NAME in reason
    assert "Bash" not in reason


# ── 3. Agent：只有本轮生效委派集内的名字能过 ────────────────────────────
def test_agent_denied_when_nothing_is_delegatable():
    """空集必须拒（fail-closed）：开关没开/后端不支持时提示词也不该出现这一段。"""
    ctx = _ctx()
    allowed, reason = asc.authorize_builtin(ctx, "Agent", {"subagent_type": "chatbi"})
    assert allowed is False
    assert "未配置可协调的子智能体" in reason


def test_agent_denied_for_unauthorized_key_and_names_candidates_in_business_terms():
    """越界拒，且文案给候选**业务名**而不是裸 key（ui-resource-display）。

    计划 §4 明写这一点：把内部 key 塞进拒因等于向 LLM 泄漏标识符，还会让它照着 key 重试。
    """
    ctx = _ctx(delegates=CHATBI, visible=["data-analysis"])
    allowed, reason = asc.authorize_builtin(ctx, "Agent", {"subagent_type": "ontology-insider"})
    assert allowed is False
    assert "ChatBI 问数" in reason
    # 候选清单里不得出现未授权那个 key（它只出现在模型自己写的引用部分）
    assert "ontology-insider" in reason.split("不在本会话")[0]
    assert reason.count("ontology-insider") == 1


def test_agent_allowed_for_effective_delegate():
    ctx = _ctx(delegates=CHATBI)
    allowed, reason = asc.authorize_builtin(ctx, "Agent", {"subagent_type": "chatbi",
                                                           "prompt": "近 7 天销售额"})
    assert allowed is True and reason == ""


def test_agent_falls_back_to_display_name_when_model_writes_label():
    """模型常把展示名当 key 传（与 load_skill_guide 同一历史缺陷）：写法归一，不报"未授权"。"""
    ctx = _ctx(delegates=CHATBI)
    allowed, _reason = asc.authorize_builtin(ctx, "Agent", {"subagent_type": "ChatBI 问数"})
    assert allowed is True


def test_agent_without_subagent_type_is_denied_with_candidates():
    """没指明是谁就不猜：拒因直接给可协调清单（模型照抄即可自纠）。"""
    ctx = _ctx(delegates=CHATBI)
    allowed, reason = asc.authorize_builtin(ctx, "Agent", {"prompt": "随便看看"})
    assert allowed is False
    assert "必须指明子智能体名" in reason and "ChatBI 问数" in reason


def test_subagent_cannot_delegate_further():
    """委派深度硬禁：子线程里再调 `Agent` 一律拒（孙代 = 成本与审计双失控）。"""
    ctx = _ctx(delegates=CHATBI)
    allowed, reason = asc.authorize_builtin(ctx, "Agent", {"subagent_type": "chatbi"},
                                            agent_type="chatbi")
    assert allowed is False
    assert "只有一层" in reason


# ── 4. Skill：本轮可见集是唯一的接受集 ─────────────────────────────────
def test_skill_denied_when_visible_set_empty():
    ctx = _ctx()
    allowed, reason = asc.authorize_builtin(ctx, "Skill", {"skill": "data-analysis"})
    assert allowed is False
    assert "没有可原生装载的技能" in reason


def test_skill_denied_for_unlisted_name_and_lists_available():
    ctx = _ctx(visible=["data-analysis"])
    allowed, reason = asc.authorize_builtin(ctx, "Skill", {"skill": "screen-builder"})
    assert allowed is False
    assert "screen-builder" in reason and "可用：data-analysis" in reason


def test_skill_allowed_for_listed_name():
    ctx = _ctx(visible=["data-analysis", "knowledge-qa"])
    assert asc.authorize_builtin(ctx, "Skill", {"skill": "knowledge-qa"}) == (True, "")


# ── 5. 回合状态缺失时的取向：宁缺勿滥 ──────────────────────────────────
def test_missing_turn_state_denies_everything(monkeypatch):
    """`_delegates` / `_native_skills` 没写进 ctx.extra（异常链路）→ 内置入口一律不可用。

    这条锁的是"授权入口不依赖调用方记得先算"：build_options 没跑完就到 hook 时，
    默认值必须是空集（拒），而不是"当作允许"。
    """
    ctx = ExecutionContext(user_id=7, workspace_id=3, extra={})
    assert asc.builtin_turn_state(ctx) == ({}, {})
    assert asc.authorize_builtin(ctx, "Agent", {"subagent_type": "chatbi"})[0] is False
    assert asc.authorize_builtin(ctx, "Skill", {"skill": "data-analysis"})[0] is False
    assert asc.authorize_builtin(ctx, "Read", {})[0] is False


# ── 6. 子智能体工具面：声明了就得真收窄（实测 CLI 不拦）───────────────────


def _narrow_ctx(face="present"):
    """造一个带工具面记账的回合上下文。

    ``face="present"`` 正常登记；``"absent"`` 模拟 delegate 行里没有 tools 键（注册与
    记账对不上）；``"empty"`` 表示该子智能体本轮没有可用业务工具。
    """
    row = {"display_name": "销售助手", "name": "销售助手"}
    if face in ("present", "empty"):
        row["tools"] = ["mcp__datahub_query__execute_sql"] if face == "present" else []
    return ExecutionContext(user_id=7, workspace_id=3,
                            extra={"_delegates": {"sales-bot": row}, "_native_skills": {}})


def test_subagent_thread_outside_its_declared_face_is_denied():
    """实测前提：`AgentDefinition.tools` 不生效（子线程 init 的工具面与主线程逐字相同），
    所以越界调用必须由服务端拒掉 —— 否则『只能收窄』只是提示词里的一句话。"""
    ctx = _narrow_ctx()
    allowed, reason = asc.authorize_delegate_tool(
        ctx, "mcp__datahub_kb__search_docs", "sales-bot")
    assert allowed is False
    assert "销售助手" in reason and "只能收窄" in reason
    assert "sales-bot" not in reason, "拒因给用户看的是业务名，不裸 key"


def test_subagent_thread_inside_its_face_passes_to_original_chain():
    ctx = _narrow_ctx()
    assert asc.authorize_delegate_tool(
        ctx, "mcp__datahub_query__execute_sql", "sales-bot") == (True, "")


def test_unregistered_subagent_thread_gets_no_business_tools():
    """F1 实测：`agents={}` 不关 CLI 内置子 agent。名字不在生效集里的线程一律不给业务工具。"""
    ctx = _narrow_ctx()
    for ghost in ("general-purpose", "Explore", "Plan"):
        allowed, reason = asc.authorize_delegate_tool(ctx, "mcp__datahub_query__execute_sql", ghost)
        assert allowed is False, ghost
        assert ghost in reason


def test_missing_tool_face_record_denies_instead_of_guessing():
    ctx = _narrow_ctx(face="absent")
    allowed, reason = asc.authorize_delegate_tool(ctx, "mcp__datahub_query__execute_sql", "sales-bot")
    assert allowed is False and "未能确定" in reason


def test_empty_tool_face_denies_every_business_tool():
    ctx = _narrow_ctx(face="empty")
    assert asc.authorize_delegate_tool(ctx, "mcp__datahub_query__execute_sql", "sales-bot")[0] is False


def test_main_thread_is_not_narrowed_here():
    """主线程（PreToolUse 无 agent_type）不在本判定内：仍由 check_tool 原链裁决。"""
    ctx = _narrow_ctx()
    assert asc.authorize_delegate_tool(ctx, "mcp__datahub_kb__search_docs", "") == (True, "")
    assert asc.authorize_delegate_tool(ctx, "mcp__datahub_kb__search_docs",
                                       asc.MAIN_AGENT_BUCKET) == (True, "")


def test_build_agent_definition_hands_back_the_same_face_it_declares():
    """note 必须把算出来的工具面交回调用方：发给 CLI 的那份与 hook 强制的那份同源。"""
    import dataclasses
    from types import SimpleNamespace

    @dataclasses.dataclass
    class _Def:
        description: str = ""
        prompt: str = ""
        tools: list = None
        maxTurns: int = 0
        model: str = ""
        skills: list = None
        permissionMode: str = ""

    sdk = SimpleNamespace(AgentDefinition=_Def)
    policy = SimpleNamespace(allowed=frozenset(
        {"mcp__datahub_query__execute_sql", "mcp__datahub_kb__search_docs", "Read", "Agent"}))
    definition, note = asc.build_agent_definition(
        sdk, {"as_bot_key": "sales-bot", "display_name": "销售助手", "name": "销售助手"},
        policy, redline="红线")
    assert definition is not None, note
    # 只有 mcp__ 前缀的进得来（Read/Agent 这类内置名即使混在授权面里也被滤掉）
    assert note["tools"] == ["mcp__datahub_kb__search_docs", "mcp__datahub_query__execute_sql"]
    assert note["tools"] == definition.tools, "声明与记账不同源就会出现两套工具面"


def test_narrowing_is_wired_into_pre_tool_hook():
    """源码级护栏：收窄判定必须挂在 before_tool 的 MCP 分支上（不是只写了一个函数）。"""
    import inspect

    from backend.modules.mind.execution import secure_sdk as ss
    assert "asc.authorize_delegate_tool(ctx, name, agent_type)" in inspect.getsource(ss)


def test_bucket_of_agent_type_main_thread_and_subagent():
    assert asc.agent_bucket_of("") == asc.MAIN_AGENT_BUCKET
    assert asc.agent_bucket_of(None) == asc.MAIN_AGENT_BUCKET
    assert asc.agent_bucket_of("chatbi") == "chatbi"
