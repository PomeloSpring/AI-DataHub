"""AS-BOT 授权事实源：空集合拒绝，注册与执行共享同一策略。"""
import hashlib
import json
import logging
from dataclasses import dataclass, field

from backend.modules.mind.execution.tool_catalog import CANONICAL_NAMES, LEGACY_ALIASES

logger = logging.getLogger(__name__)


def string_list(value, field):
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise ValueError(f"{field} 必须是非空字符串组成的数组")
    return list(dict.fromkeys(x.strip() for x in value))


# 展示投影字段（由请求语言决定取值）：**不得进策略 digest**，理由见 compile_policy 里的注释。
# 只这一处声明，新增语言相字段时往这里加，不要在调用点再拼一份。
LANG_PROJECTION_KEYS = frozenset({"display_name", "description", "i18n", "i18n_fallback_fields"})


def normalize_tools(raw):
    if raw is None or raw == "":
        raw = {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise ValueError("AS-BOT 工具配置不是合法 JSON") from exc
    if isinstance(raw, list):
        raw = {"groups": raw}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("AS-BOT 工具配置必须是对象")
    from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS
    groups = string_list(raw.get("groups"), "groups")
    standard = [LEGACY_ALIASES.get(x, x) for x in string_list(raw.get("standard"), "standard")]
    if set(standard) - set(CANONICAL_NAMES):
        raise ValueError("存在未知标准工具")
    if set(groups) - set(TOOL_SERVER_TOOLS):
        raise ValueError("存在未知业务工具组")
    selection = raw.get("mcp") if "mcp" in raw else {g: TOOL_SERVER_TOOLS[g][1] for g in groups}
    selection = {} if selection is None else selection
    if not isinstance(selection, dict):
        raise ValueError("mcp 必须是逐工具授权对象")
    mcp = {}
    for group, names in selection.items():
        if group not in TOOL_SERVER_TOOLS:
            raise ValueError("存在未知业务工具组")
        names = string_list(names, "mcp 工具")
        if set(names) - set(TOOL_SERVER_TOOLS[group][1]):
            raise ValueError("存在未知业务工具")
        if names:
            mcp[group] = names
    # query 组(execute_sql)是受治理只读旁路(经 execute_query_with_permission),
    # 是否启用完全下放到 AS-BOT 逐工具授权。
    external = raw.get("external") or {}
    if not isinstance(external, dict):
        raise ValueError("external 必须是 MCP 服务 ID 到工具清单的对象")
    external = {str(k): string_list(v, "外部 MCP 工具") for k, v in external.items()}
    if any(not k.isdigit() or int(k) <= 0 for k in external):
        raise ValueError("外部 MCP 服务 ID 无效")
    if "bash" in standard and "read" not in standard:
        raise ValueError("命令执行可读取会话文件，必须同时显式授权读取")
    # 功能能力（菜单/权限码背后的平台功能动作）不是在这里授权的：
    # 它们从**角色权限码自动继承**（见 perm_link），AS-BOT 仅能做减法。
    # 这里只声明 AS-BOT 显式关闭了哪些 action，不声明开启。
    functions_raw = raw.get("functions") or {}
    if not isinstance(functions_raw, dict):
        raise ValueError("functions 必须是对象")
    functions = {"disabled": string_list(functions_raw.get("disabled"), "functions.disabled")}
    # ── 可协调子智能体（委派）：JSON 内声明，零迁移，与 tools.scenarios 同套路 ──────
    # 这里只存**声明**，不是生效集：生效集还要与该用户角色可达的 AS-BOT 取交集
    # （见 as_bots.resolve_delegatable_as_bots），交集外的 key 既不渲染进提示词也不被
    # PreToolUse 接受。声明面与可达面分开是必须的 —— 否则改一次角色授权就会悄悄改配置。
    # 上限 3 的理由是 E2BIG（N 份子 prompt 进 initialize 载荷是乘法），超限显式拒。
    from backend.modules.mind.execution.agent_skills_compat import MAX_DELEGATES
    delegates = string_list(raw.get("delegates"), "delegates")
    if len(delegates) > MAX_DELEGATES:
        raise ValueError(f"可协调智能体最多 {MAX_DELEGATES} 个（提示词体积与委派成本上限）")
    return {"groups": list(mcp), "standard": standard, "mcp": mcp, "external": external,
            "functions": functions, "delegates": delegates,
            # 面板**显式写过**哪几个组（含勾成空）：与“从未配过”必须可区分 ——
            # 技能细则壳的自动接入靠它判定“管理员显式清空了 skills 组”而非“没配过”。
            # 存排序名单而不是 set：本结构会进 AS-BOT 配置缓存（RedisCache 用
            # `json.dumps(default=str)`），set 会被静默存成 `"{'skills'}"` 这类脏数据，
            # 反序列化回来就是个字符串而不是集合，判定靠 `in` 会从“成员判定”退化成“子串判定”。
            "mcp_configured": sorted({str(g) for g in (selection or {})})}


@dataclass(frozen=True)
class ToolPolicy:
    as_bot: dict
    standard: tuple
    selection: dict
    external: dict
    allowed: frozenset
    digest: str
    # 功能能力工具（继承自角色权限码）的精确名，供 build_tool_servers 注册。
    function_names: tuple = ()
    descriptions: dict = field(default_factory=dict, compare=False)
    unavailable: dict = field(default_factory=dict)
    # 功能动作被拒的**原因码**（与 unavailable 同键）：区分菜单不可见 / 域未对 AI 开放 /
    # 涉密上界 / 角色无码 / AS-BOT 关闭 / 写动作级别不足，供清单分类与测试断言。
    unavailable_codes: dict = field(default_factory=dict, compare=False)
    # 声明的可协调子智能体 key（**未**与角色可达集求交；生效集在轮次起点算，见
    # secure_sdk.build_options）。不参与 digest：digest 只覆盖「谁是这个 AS-BOT + 能调哪些
    # 工具」，委派面变化本来就随 tools JSON 一起进 digest。
    delegates: tuple = ()
    # 本次全量解析读到的 DB 事实（owner/as_bot/role_perms）：同一 HTTP 请求内下游
    # （claim_session）可作为 inputs 复用，只重编译不重读；不参与 digest/比较。
    resolved_inputs: dict = field(default_factory=dict, compare=False)

    def manifest(self):
        from backend.modules.mind.execution.tool_catalog import TOOL_CATALOG
        labels = {t["name"]: t["label"] for t in TOOL_CATALOG}
        from backend.modules.mind.execution.sdk_tools import catalog_tools, semantic_tools, ontology_tools, screen_tools, system_tools, query_tools, asset_tools, lineage_tools, memory_tools, render_tools, skill_tools, ask_tools
        for module in (catalog_tools, semantic_tools, ontology_tools, screen_tools, system_tools,
                       query_tools, asset_tools, lineage_tools, memory_tools, render_tools, skill_tools,
                       ask_tools):
            for spec in getattr(module, "TOOL_SPECS", []):
                labels[spec["name"]] = spec.get("description") or spec["name"]
        # 功能壳工具的业务描述（会话能力面板与提示词的「实际工具权限」段共用）
        from backend.modules.mind.execution import function_tools
        for spec in function_tools.SHELL_TOOL_SPECS:
            labels[spec["name"]] = spec["description"]
        return {"as_bot_key": self.as_bot["as_bot_key"], "version": self.digest,
                "tools": [{"name": name, "description": self.descriptions.get(name) or labels.get(name.rsplit("__", 1)[-1], name.rsplit("__", 1)[-1])}
                          for name in sorted(self.allowed)],
                # 声明的可协调子智能体（真值只到“这个 AS-BOT 写了哪些 key”）；
                # 本轮实际可协调谁还要过角色可达交集，由 build_options 算完后补进
                # capabilities 事件（available_delegates），不在这里冒充裁决结果。
                "declared_delegates": list(self.delegates),
                "workspace_scope": "仅当前会话", "empty": not self.allowed,
                "unavailable_tools": [{"name": name, "reason": reason,
                                      "reason_code": self.unavailable_codes.get(name, "")}
                                     for name, reason in self.unavailable.items()]}


def compile_policy(as_bot, ceiling=None, role_perms=None, menu_gates=None):
    """编译 AS-BOT 生效策略。

    两个正交维度（见 perm_link 模块顶部）：
      * **数据工具**：由 ``as_bot.tools.mcp`` 逐工具勾选，再与执行层 ceiling 取交集；
      * **功能能力**：从**角色权限码自动继承**，级别由 ``adh_perm_registry.ai_access``
        裁定，涉密项由 ``perm_link`` 硬收窄；AS-BOT 只能通过 ``tools.functions.disabled``
        做减法。

    Args:
        role_perms: ``{perm_code: {ai_access, label, ai_note, menu_key}}`` —— 当前用户角色的
            权限码集合。``None`` 表示本次调用**不参与**功能能力继承（如存量单测），
            此时不注册任何功能工具、也不产生 unavailable 条目；空 dict 表示角色
            无权限码，逐项回传不可用原因。

            生产路径必须经 :func:`resolve_policy`（恒传 role_perms）；
            "resolve_policy 必传" 的契约由 tests/test_function_ai_access.py 锁定，
            避免日后有人绕过它导致功能能力静默消失。
        menu_gates: ``{menu_key: {label, perm_code, ai_access, is_active}}`` —— 菜单登记表
            事实（``role_service.get_menu_ai_gates()``），用于**第二道裁剪**：菜单不可见
            （停用 / 角色未持显隐码，含归属反查）或菜单所在域 ``ai_access`` 上界低于动作
            所需级别时，该动作不可用并回传原因码（``menu_inactive`` / ``menu_not_visible``
            / ``menu_ai_none`` / ``menu_ai_level``）。``None`` 表示**显式不参与**菜单裁剪
            （与 role_perms=None 同语义，仅供存量单测），生产路径恒传。
    """
    from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS
    from backend.modules.mind.execution.tool_catalog import parse_allowed_tools
    tools = normalize_tools(as_bot.get("tools"))
    allowed = set()
    standard = tools["standard"]
    selection = tools["mcp"]
    external = tools["external"]
    ids = {str(x) for x in as_bot.get("mcp_server_ids", [])}
    if set(external) - ids:
        raise ValueError("外部工具引用了未绑定的 MCP 服务")
    if ids - set(external):
        raise ValueError("外部 MCP 绑定需确认逐工具授权")
    # ── 技能作业细则按需加载（渐进披露第二层）：绑定≥2 个技能才接入 `load_skill_guide` ──
    # 与平台功能惰性壳同一口径：授权依据是“这个助手绑了技能”这一事实，不新增第二套判断，
    # 也不需要迁移给每个 AS-BOT 逐个勾选。**必须放在 ceiling 交集之前** —— 执行层上限同样
    # 管得住这个壳（否则等于给新工具开了绕过 ceiling 的后门）。
    # 为何要 ≥2：只绑 1 个技能时规则 2 永远展开那份正文（单职责角色不拿口径换字数），
    # 壳工具永远只会回“已在上下文”——真机实测 analyst 因此白付 58 字符。不给模型注册一个
    # 调了也没用的入口，比“统一接入”更诚实。
    # 管理员在面板显式写过 `mcp.skills`（含清空）时尊重配置：未接入壳时 prompt_composer 那侧
    # 同时回到“按触发词自动展开正文”的老行为（决议只在一处），所以关掉它只是回到旧开销，
    # 不会出现“细则既看不到也拉不到”的能力倒退（no-silent-degradation）。
    from backend.modules.mind.execution import as_bots
    _guide_server, _guide_names = TOOL_SERVER_TOOLS["skills"]
    if (len(as_bots.collect_skill_names([as_bot])) > 1
            and "skills" not in (tools.get("mcp_configured") or ())):
        selection = {**(selection or {}), "skills": list(_guide_names)}
    # ── 向用户提问（ask_user）：该助手**本来就配了工具**时才接入 ───────────────
    # 与技能细则壳同一口径（按事实自动接入，不新增第二套授权面），判据是"有工具面"：
    # 一个工具都没配的 AS-BOT 没有"口径不明先问"可言，空配置必须保持**零授权**
    # （test_empty_as_bot_never_grants_tools）。**必须放在 ceiling 交集之前** ——
    # 执行层上限同样管得住它，否则等于给新工具开了绕过 ceiling 的后门。
    # 管理员在面板显式写过 `mcp.ask`（含清空）时尊重配置：关闭后模型回到“把候选与
    # 差别写进正文、一次问清并停下等回复”的老行为（prompt_composer 有同一句回退口径），
    # 不是能力倒退（no-silent-degradation）。
    _ask_server, _ask_names = TOOL_SERVER_TOOLS["ask"]
    if ((tools["mcp"] or tools["standard"] or tools["external"])
            and "ask" not in (tools.get("mcp_configured") or ())):
        selection = {**(selection or {}), "ask": list(_ask_names)}
    for name in standard:
        allowed.add(f"mcp__datahub_workspace__{name}")
    for group, names in selection.items():
        allowed.update(f"mcp__{TOOL_SERVER_TOOLS[group][0]}__{n}" for n in names)
    for sid, names in external.items():
        allowed.update(f"mcp__external_{sid}__{n}" for n in names)
    if ceiling is not None:
        cap = set(parse_allowed_tools(ceiling))
        allowed = {n for n in allowed if n in cap or n.rsplit("__", 1)[-1] in cap}
    # query_by_tags 已落地本体资源域隔离(见 resource_guard 注入 + tags_service 过滤)，可注册执行；
    # task(子代理) 隔离契约尚未验证，仍不注册并在会话权限中显示不可用原因。
    unsupported = {"mcp__datahub_workspace__task": "子代理隔离契约尚未验证，当前不可用"}
    unavailable = {name: reason for name, reason in unsupported.items() if name in allowed}
    allowed.difference_update(unavailable)

    # ── 功能能力（A 维度）：角色权限码自动继承，AS-BOT 仅做减法 ───────────────
    from backend.core import perm_link
    from backend.modules.mind.execution import function_tools
    function_names: tuple = ()
    unavailable_codes: dict = {}
    if role_perms is None:
        # 本次调用不参与功能能力继承（非生产路径）。不产生 unavailable 条目：
        # 这不是"某个功能被拒"，而是"功能能力本就不在这次策略范围内"。
        # 生产路径经 resolve_policy 恒传 role_perms，契约由 test_function_ai_access.py 锁定。
        logger.debug("[tool_policy] compile_policy 未传 role_perms，跳过功能能力继承")
    else:
        fn_allowed, fn_denied, fn_codes = perm_link.resolve_function_actions(
            function_tools.FUNCTION_ACTION_SPECS, role_perms,
            tools.get("functions", {}).get("disabled") or (), menu_gates=menu_gates)
        for action_key in fn_allowed:
            allowed.add(function_tools.qualified_tool_name(action_key))
        for action_key, reason in fn_denied.items():
            unavailable[function_tools.qualified_tool_name(action_key)] = reason
            unavailable_codes[function_tools.qualified_tool_name(action_key)] = fn_codes.get(
                action_key, "")
        function_names = tuple(sorted(
            function_tools.tool_name_for(a) for a in fn_allowed))
        if fn_allowed:
            # 惰性接入：向模型只注册 list/run 两个壳（功能清单按角色实时下发），
            # 不再把 N 份动作 schema 常驻上下文。**动作精确名仍留在 allowed 里**：
            # run_platform_function 内部逐动作 check_tool 用的就是它，所以授权口径
            # 与“每个动作各自注册”时完全一致（壳不是新裁决点，只是新入口）。
            for shell in function_tools.shell_tool_names():
                allowed.add(function_tools.qualified_shell_name(shell))

    standard = tuple(n for n in standard if f"mcp__datahub_workspace__{n}" in allowed)
    if "bash" in standard and "read" not in standard:
        raise ValueError("上层权限未授予读取，无法启用命令执行")
    selection = {g: [n for n in ns if f"mcp__{TOOL_SERVER_TOOLS[g][0]}__{n}" in allowed]
                 for g, ns in selection.items()}
    selection = {g: ns for g, ns in selection.items() if ns}
    external = {sid: [n for n in ns if f"mcp__external_{sid}__{n}" in allowed] for sid, ns in external.items()}
    # digest 只覆盖“授权事实”，必须剔除**按请求语言改写的展示投影**。
    # 为什么（实测缺陷）：`as_bots._normalize` 会用 `i18n.localize_display` 覆写
    # display_name/description（无英文时还加 i18n_fallback_fields）；而 `check_tool` 是在
    # `run_in_executor` 线程里重算策略的，语言上下文与轮次起点不一定一致 —— 同一份配置
    # 于是算出两个 digest，表现为“什么都没改却突然报 AS-BOT 权限已变化”（实测：同一回合
    # 内第 1/2 次工具通过、第 3 次 ask_user 被拒）。展示字段对裁决没有任何信息量（授权只看
    # tools/skills/models/allowed），留在 digest 里只会制造假变更。
    payload = {"as_bot": {k: v for k, v in as_bot.items() if k not in LANG_PROJECTION_KEYS},
               "allowed": sorted(allowed)}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    return ToolPolicy(as_bot, standard, selection, external, frozenset(allowed), digest,
                      function_names=function_names, unavailable=unavailable,
                      unavailable_codes=unavailable_codes,
                      delegates=tuple(tools.get("delegates") or ()))


def is_system_scope(policy: ToolPolicy) -> bool:
    """AS-BOT 是否拥有**系统能力面**（system 工具组被授权）。

    能力叠加语义（域规则更新：系统域只是权限的一部分，as-bot-system-waker §1）：
    授权了 system 组（system_usage/system_overview）即叠加系统资源面（系统本体/
    系统工具/系统源），**不屏蔽业务能力**；未授权仅业务域。取代旧
    ``waker_key='__system_bot__'`` 哨兵判定。
    """
    return "system" in (policy.selection or {})


def resolve_policy(ctx, ceiling=None, inputs: dict | None = None, *,
                   use_cache: bool = False, live: bool = False) -> ToolPolicy:
    """解析 AS-BOT 生效策略（生产入口，恒传 role_perms）。

    inputs: 同一请求内已取过的 DB 事实（owner/as_bot/role_perms/menu_gates，见 preflight 的
    `policy_inputs` 透传）——命中时跳过重复查询，只用当前 ceiling 重新编译。
    适用窗口限于单次 HTTP 请求内（preflight → claim）。

    use_cache: 让角色 id / AS-BOT 配置 / 角色权限码走 `config_cache`（只缓存配置事实，
    写时失效，见该模块）。轮次起点（preflight_request / claim_session）传 `live=False`
    走轮次档；工具级裁决（check_tool）传 `live=True` 走短 TTL 的 `live:` 档。
    live: 仅在 use_cache=True 时有意义，选择哪一档 TTL / key 前缀。

    不变量（为什么缓存不会放大权限）：
    * `runtime.verify()` 与 `live_ceiling()` **恒不缓存**（执行层状态/工具上限、会话领取
      版本变更即时生效）；
    * 缓存读到的配置与 SDK 领取时的 digest 不一致 → 显式 `PermissionError` 要求重发，
      所以陈旧缓存只可能造成一次可见的重发，不可能多授权（见文件末尾）；
    * 写入口必须同批 invalidate（AST 漂移守卫锁住，见 tests/test_as_bot_config_cache.py）。
    """
    from backend.modules.mind.execution import as_bots
    from backend.core.role_service import role_service
    if inputs:
        user = inputs["owner"]
        as_bot = inputs["as_bot"]
        role_perms = inputs["role_perms"]
        # 菜单门控事实必须与 role_perms 同批：缺了它就等于悄悄关掉第二道裁剪。
        menu_gates = inputs.get("menu_gates")
        if menu_gates is None:
            menu_gates = role_service.get_menu_ai_gates(use_cache=use_cache, live=live)
    else:
        from backend.common.auth import resolve_execution_owner
        user = resolve_execution_owner(ctx.user_id, ctx.workspace_id)
        extra = ctx.extra or {}
        if extra.get("external_mcp_union"):
            # 外部 MCP 网关专属：能力面 = 角色可用 AS-BOT 并集（角色绑定 ∪ 额外授权），
            # 不继承令牌单 bot 收窄；Chat 默认候选池不受此分支影响。合并逻辑放在
            # resolve_policy 内（而非只改 profile.py），保证 check_tool 不带 inputs
            # 重算 live policy 时 digest 与首次编译一致。
            union_bots = as_bots.resolve_mcp_union_bots(
                ctx.workspace_id, ctx.user_role, ctx.user_id, use_cache=use_cache, live=live)
            token_key = str(extra.get("external_mcp_token_key") or extra.get("as_bot_key") or "")
            as_bot = as_bots.merge_as_bots_for_mcp(union_bots, token_key)
            ctx.extra["mcp_union_bots"] = [
                {"as_bot_key": str(b.get("as_bot_key") or ""),
                 "name": str(b.get("display_name") or b.get("name") or b.get("as_bot_key") or ""),
                 "grant_source": str(b.get("grant_source") or "role")}
                for b in union_bots
            ]
        else:
            key = extra.get("as_bot_key", "")
            candidates = as_bots.resolve_as_bots(ctx.workspace_id, ctx.user_role, key, ctx.user_id,
                                                 use_cache=use_cache, live=live)
            as_bot = as_bots.default_as_bot(candidates)
        # 功能能力从角色权限码继承。读取失败不静默当成"无权限"：
        # 直接抛错，让调用方看到工具不可用，而不是把功能悄悄少注册一批。
        role_perms = role_service.get_user_role_ai_perms(ctx.user_id, ctx.workspace_id,
                                                         use_cache=use_cache, live=live)
        # 菜单功能权限（第二道裁剪）：菜单登记事实读取失败同样 fail-loud，
        # 不得退化成"只看权限点"的旧口径。
        menu_gates = role_service.get_menu_ai_gates(use_cache=use_cache, live=live)
    ctx.user_role = user["role"]
    ctx.username = user["username"]
    if not as_bot:
        raise PermissionError("当前工作空间未授权可用 AS-BOT")
    requested_model = ctx.extra.get("model_ref")
    models = as_bot.get("models") or []
    if requested_model and requested_model not in models:
        raise PermissionError("所选模型未授权给当前 AS-BOT")
    if not requested_model and models:
        ctx.extra["model_ref"] = models[0]
    policy = compile_policy(as_bot, ceiling, role_perms=role_perms, menu_gates=menu_gates)
    if not inputs:
        # 记录本次读到的 DB 事实，供同一请求下游（claim_session）以 inputs 复用，
        # 只重编译不重读（见 session_workspace._preflight_inputs）。
        policy.resolved_inputs.update({"owner": user, "as_bot": as_bot, "role_perms": role_perms,
                                       "menu_gates": menu_gates})
    return policy


def live_ceiling(ctx, runtime):
    """每次执行读取执行层有效性与工具上限。

    执行层全局生效(不按工作空间绑定, AS-BOT 可用点按用户角色裁决),
    工具上限取执行层配置; 执行层停用/配置变化立即生效。
    """
    if not runtime.layer_id:
        return runtime.ceiling
    from backend.modules.mind.execution import service
    from backend.modules.mind.execution.manager import _merge_allowed_tools
    row = service.get_layer(runtime.layer_id)
    if not row or row.get("status") != "active":
        raise PermissionError("Harness 已停用或删除")
    config = row.get("config") or {}
    if config.get("mode") != "sdk" or config.get("cli_name") != runtime.backend:
        raise PermissionError("Harness 后端配置已变化")
    if config.get("cwd") or config.get("allowed_dirs"):
        raise PermissionError("Harness 配置不再满足会话目录隔离要求")
    return _merge_allowed_tools(config.get("allowed_tools"), None)


def check_tool(ctx, name):
    """执行前重新裁决权限与执行层状态；旧 SDK 上下文不能携带已撤销授权。

    三块事实的实时口径不同（有意分层，不是统一“缓存”或统一“实时”）：
    * `runtime.verify()`（会话领取版本/状态）与 `live_ceiling()`（执行层有效性与工具上限）
      **每次实读 DB**——停用执行层、回收会话等变更必须立即拦住；
    * 角色 id / AS-BOT 配置 / 角色权限码走 `config_cache` 的 **live 档**（短 TTL，默认 5s，
      `AS_BOT_CFG_LIVE_TTL` 可调，置 0 即回到每调用点实读），且任何写入口同批 invalidate；
    * digest 与 SDK 领取时不一致 → 显式报错要求重发（fail-loud）。因此缓存陈旧只会造成
      一次可见的重发，**不可能多授权**；面板上“该工具未授权”的判定仍基于当次生效策略。
    """
    runtime = (ctx.extra or {}).get("secure_runtime")
    if runtime is None:
        raise PermissionError("缺少可信执行会话")
    runtime.verify()
    policy = resolve_policy(ctx, live_ceiling(ctx, runtime), use_cache=True, live=True)
    if policy.digest != runtime.policy.digest:
        raise PermissionError("AS-BOT 权限已变化，请重新发送消息")
    if name not in policy.allowed:
        raise PermissionError("当前 AS-BOT 未授权该工具")
    return runtime
