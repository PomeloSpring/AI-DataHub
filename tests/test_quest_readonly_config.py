"""Quest 只读 / Studio 可写 的**配置口径**门禁（活库；库不可用时 skip）。

为什么需要它：Quest 的「只读」是**配置约定**而不是代码硬约束 —— 代码里没有第二套裁决
（加第二套会违反单一裁决点原则），所以只能靠回归用例把**库里实际配置**锁住：
哪天有人把写工具 / `system` 组 / 14 个治理写动作改回问数 bot，这里立刻红。

范围：只读断言，不改库。模式型（Studio）相关断言在库里没有该类 AS-BOT / 没有额外授权时
skip —— 新环境还没配 Studio，不该让别人的克隆直接红。
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.common.db import execute_query
from backend.modules.mind.execution import as_bots

# Quest 不得出现的写工具与系统运营工具（plan §6 收窄表）
WRITE_OR_SYSTEM_TOOLS = frozenset({
    # ontology 写
    "generate_ontology_draft", "save_ontology_draft", "save_ontology_model",
    "activate_ontology_model", "import_ontology_yaml", "save_metric", "save_dimension",
    "add_ontology_objects", "update_ontology_object", "publish_ontology_model",
    # screen 写
    "create_data_screen", "update_data_screen_chart", "update_data_screen",
    "delete_data_screen", "manage_dashboard_groups", "save_vis_component",
    # assets 写
    "asset_archive", "cleanup_execute",
    # system 整组
    "system_usage", "system_overview", "system_capability_plan",
})

# Quest 必须显式关闭的 14 个治理与内容写动作（保留 report.*/scheduled_task.create 作分析产出）
GOVERNANCE_WRITE_ACTIONS = [
    "capability.run_flow", "content_draft.create", "content_draft.update", "content_review.submit",
    "evolution_candidate.adopt", "evolution_candidate.reject", "evolution_candidate.to_term",
    "evolution_digest.run", "evolution_dimension.create", "evolution_metric.create",
    "evolution_proposal.applied", "evolution_proposal.reject", "knowledge_proposal.create",
    "quality_rule.run_check",
]

# 模式型 AS-BOT 必须具备的写能力（用户口径：开发模式要有写的能力）
STUDIO_REQUIRED_WRITE_TOOLS = frozenset({
    "save_ontology_draft", "publish_ontology_model", "create_data_screen", "save_vis_component",
})

# Quest 必须**保留**的只读工具（plan §6「Quest 保留（读）」列，逐字照抄）。
# 历史缺陷：收窄时把 ontology / screen / assets 三组直接写成空数组，而
# `tool_policy.normalize_tools` 里 `if names: mcp[group] = names` —— 空数组等于整组不授权，
# 于是这 13 个只读能力在问数面凭空消失（违反 plan §7-3「确认无能力凭空消失」）。
QUEST_REQUIRED_READ_TOOLS = {
    "ontology": ["search_ontology", "get_ontology_model", "list_ontology_models",
                 "get_metadata_summary"],
    "screen": ["get_data_screen", "list_data_screens", "list_dashboard_groups",
               "list_vis_components", "get_vis_component"],
    "assets": ["asset_list", "asset_get", "disk_status", "cleanup_candidates"],
}


def _rows(sql, params=()):
    try:
        return execute_query(sql, params) or []
    except Exception as exc:  # noqa: BLE001 —— 库不可用不是代码缺陷，跳过而不是红
        pytest.skip(f"元数据库不可用，跳过配置口径断言: {exc}")


def _tools(row):
    tools = row.get("tools")
    if isinstance(tools, str):
        tools = json.loads(tools or "{}")
    return tools or {}


def _role_bound_rows():
    return _rows(
        "SELECT id, as_bot_key, name, role_id, tools, skills, system_prompt, persona "
        "FROM adh_as_bots "
        "WHERE role_id IS NOT NULL AND is_active = 1 ORDER BY id")


def _mode_rows():
    return _rows(
        "SELECT id, as_bot_key, name, tools, system_prompt FROM adh_as_bots "
        "WHERE role_id IS NULL AND is_active = 1 ORDER BY id")


def _json_col(row, field):
    v = row.get(field)
    if isinstance(v, str):
        try:
            return json.loads(v) if v else None
        except ValueError:
            return None
    return v


def _admin_context():
    """取 admin 身份（最宽松角色权限）用于编译 policy。

    技能能力门控（prompt_composer._select_skill_bodies）只看**会话注册的工具**：
    MCP 工具完全由 AS-BOT 的 tools.mcp 决定，功能动作（list_platform_functions /
    run_platform_function）另受角色权限码影响。这里取 admin 的权限码 = 最宽松，
    判定的是「配置层面是否可能成为空承诺」，不判角色权限本身（那是角色治理的事）。
    """
    from backend.core.role_service import role_service

    rows = _rows("SELECT id FROM adh_users WHERE username='admin' AND status='active' LIMIT 1")
    if not rows:
        pytest.skip("库里没有 admin 用户")
    uid = int(rows[0]["id"])
    ws_rows = _rows("SELECT id FROM adh_workspaces WHERE owner_id=%s ORDER BY id LIMIT 1", (uid,))
    if not ws_rows:
        pytest.skip("admin 没有工作空间")
    ws = int(ws_rows[0]["id"])
    try:
        perms = role_service.get_user_role_ai_perms(uid, ws, use_cache=False)
        gates = role_service.get_menu_ai_gates(use_cache=False)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"权限服务不可用: {exc}")
    return perms, gates


# Quest 提示词/persona 不得再承诺的系统能力口径（配置收窄后这些能力在问数面已不存在）
QUEST_FORBIDDEN_PROMPT_PHRASES = (
    "系统运营", "系统解答", "本体管理", "受治理 SQL", "平台功能清单两步走",
    "生成草案", "YAML 导入", "触发质量检核",
)


def test_role_bound_as_bots_have_no_write_or_system_tools():
    rows = _role_bound_rows()
    if not rows:
        pytest.skip("库里没有角色绑定的 AS-BOT")
    for row in rows:
        mcp = _tools(row).get("mcp") or {}
        assert "system" not in mcp, f"问数 bot「{row['name']}」仍挂着 system 组（系统能力不得留在问数面）"
        leaked = sorted({n for names in mcp.values() for n in (names or [])} & WRITE_OR_SYSTEM_TOOLS)
        assert not leaked, f"问数 bot「{row['name']}」仍授权写/系统工具: {leaked}"


def test_role_bound_as_bots_disable_governance_write_actions():
    rows = _role_bound_rows()
    if not rows:
        pytest.skip("库里没有角色绑定的 AS-BOT")
    for row in rows:
        disabled = set(((_tools(row).get("functions") or {}).get("disabled")) or [])
        missing = [a for a in GOVERNANCE_WRITE_ACTIONS if a not in disabled]
        assert not missing, f"问数 bot「{row['name']}」未关闭治理写动作: {missing}"


def test_role_bound_as_bots_keep_read_tools():
    """收窄只去写、不能连读一起去掉：plan §6 的「保留（读）」列必须在 policy 里真的生效。

    只断言配置里的 `mcp[<组>]` 不够 —— 空数组在 normalize_tools 里会被整组丢弃，
    所以这里编译出 policy.allowed 再断言，避免「库里写了名字但实际调不到」。
    """
    from backend.modules.mind.execution.tool_policy import compile_policy

    rows = _role_bound_rows()
    if not rows:
        pytest.skip("库里没有角色绑定的 AS-BOT")
    perms, gates = _admin_context()
    for row in rows:
        bot = {"as_bot_key": row["as_bot_key"], "tools": _tools(row)}
        try:
            policy = compile_policy(bot, role_perms=perms, menu_gates=gates)
        except ValueError as exc:
            pytest.skip(f"问数 bot「{row['name']}」配置无法编译: {exc}")
        allowed = {str(x).rsplit("__", 1)[-1] for x in (getattr(policy, "allowed", []) or [])}
        missing = {g: [t for t in tools if t not in allowed]
                   for g, tools in QUEST_REQUIRED_READ_TOOLS.items()}
        missing = {g: v for g, v in missing.items() if v}
        assert not missing, f"问数 bot「{row['name']}」丢了只读能力（收窄不能连读一起收）: {missing}"


def test_role_bound_skills_are_capable_under_quest_policy():
    """绑定的技能在问数 policy 下必须**能力可用**，否则是空承诺。

    历史缺陷：admin/analyst 绑着 ontology-builder / pro-analysis / screen-builder /
    system-capability，这些技能的 `requires_any` 工具在收窄后的 Quest 里一个都没注册，
    提示词仍把它们列进「已绑定技能」清单（正文被能力门控挡住）= 清单里摆着做不到的事。
    """
    from backend.modules.mind.execution.tool_policy import compile_policy

    rows = _role_bound_rows()
    if not rows:
        pytest.skip("库里没有角色绑定的 AS-BOT")
    perms, gates = _admin_context()
    for row in rows:
        bot = {"as_bot_key": row["as_bot_key"], "tools": _tools(row)}
        try:
            policy = compile_policy(bot, role_perms=perms, menu_gates=gates)
        except ValueError as exc:
            pytest.skip(f"问数 bot「{row['name']}」配置无法编译: {exc}")
        allowed = {str(x).rsplit("__", 1)[-1] for x in (getattr(policy, "allowed", []) or [])}
        empty = [
            s["name"] for s in as_bots.load_skills(_json_col(row, "skills") or [])
            if (s.get("requires_any") or []) and not (set(s["requires_any"]) & allowed)
        ]
        assert not empty, f"问数 bot「{row['name']}」绑定了能力不可用的技能（空承诺）: {empty}"


def test_role_bound_prompts_do_not_advertise_system_capability():
    """问数 bot 的提示词/persona 不得再教它已被收掉的能力。"""
    rows = _role_bound_rows()
    if not rows:
        pytest.skip("库里没有角色绑定的 AS-BOT")
    for row in rows:
        persona = _json_col(row, "persona") or {}
        text = (row.get("system_prompt") or "") + json.dumps(persona, ensure_ascii=False)
        hits = [w for w in QUEST_FORBIDDEN_PROMPT_PHRASES if w in text]
        assert not hits, f"问数 bot「{row['name']}」提示词仍在承诺系统能力: {hits}"


def test_mode_bots_have_system_prompt():
    """模式型 AS-BOT 必须有自己的作业口径 —— 空提示词等于把系统能力面交给模型瞎猜。"""
    rows = _mode_rows()
    if not rows:
        pytest.skip("库里没有模式型 AS-BOT（role_id 为空）")
    for row in rows:
        prompt = (row.get("system_prompt") or "").strip()
        assert len(prompt) >= 100, (
            f"模式型 bot「{row['name']}」的 system_prompt 为空或过短（{len(prompt)} 字）")


def test_mode_bots_carry_write_capability():
    rows = _mode_rows()
    if not rows:
        pytest.skip("库里没有模式型 AS-BOT（role_id 为空）")
    for row in rows:
        names = {n for group in (_tools(row).get("mcp") or {}).values() for n in (group or [])}
        missing = sorted(STUDIO_REQUIRED_WRITE_TOOLS - names)
        assert not missing, f"模式型 bot「{row['name']}」缺写能力: {missing}"


def test_mode_bots_stay_out_of_default_candidates_and_resolve_only_by_grant():
    rows = _mode_rows()
    if not rows:
        pytest.skip("库里没有模式型 AS-BOT（role_id 为空）")
    mode_keys = {r["as_bot_key"] for r in rows}
    grants = _rows(
        "SELECT g.role_id, g.as_bot_key FROM adh_role_as_bot_grants g "
        "JOIN adh_as_bots b ON b.as_bot_key = g.as_bot_key WHERE b.is_active = 1 "
        "ORDER BY g.role_id, g.as_bot_key")
    if not grants:
        pytest.skip("库里没有角色级额外授权")

    # **逐条**授权都验，而不是只看 grants[0]：旧写法在本仓新增一条域助手授权（委派链需要）后
    # 第一行变了，红转绿却什么也没证明——不变量的覆盖面取决于行序是用例自身缺陷。
    for grant in grants:
        role_id, granted_key = int(grant["role_id"]), grant["as_bot_key"]
        # 默认路径（不传 key）：模式型 bot 一个都不能出现 —— 否则等于无操作即获系统能力
        default_bots = as_bots._resolve_uncached([role_id], "", False)
        leaked = sorted({b["as_bot_key"] for b in default_bots} & mode_keys)
        assert not leaked, f"角色 {role_id} 的默认候选池混进了模式型 AS-BOT: {leaked}"

        # 显式 key：必须经授权表命中，且来源标成 extra
        explicit = as_bots._resolve_uncached([role_id], granted_key, False)
        assert explicit and explicit[0]["as_bot_key"] == granted_key
        assert explicit[0]["grant_source"] == "extra"

    # 未授权的角色显式点名模式型 bot：必须 fail-closed，不得回退默认 bot。
    # 靠“拿第一条别的角色”而不是行序碰运气：先排除真的拿到该 key 的那些角色。
    probe_key = sorted(mode_keys)[0]
    granted_roles = {int(g["role_id"]) for g in grants if g["as_bot_key"] == probe_key}
    candidates = [r for r in _rows("SELECT id, name FROM adh_roles ORDER BY id LIMIT 30")
                  if int(r["id"]) not in granted_roles and str(r.get("name") or "") != "admin"]
    if candidates:
        with pytest.raises(PermissionError):
            as_bots._resolve_uncached([int(candidates[0]["id"])], probe_key, False)
