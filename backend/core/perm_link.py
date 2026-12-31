"""功能能力 ↔ 角色权限码 的映射与涉密边界（AI 可调用级别的唯一裁决点）。

两个正交维度，**不得混用**：

  A. 功能能力（本模块管辖）
     对象：菜单/权限码背后的平台功能动作（报表、看板、调度任务、质量检核、数据集…）
     授权来源：``adh_role_perms``（角色权限码，AS-BOT 自动继承，AS-BOT 仅做减法）
     级别来源：``adh_perm_registry.ai_access``（none / read / write）
     动作登记：``function_tools.FUNCTION_ACTION_SPECS``（登记了才生成 LLM 工具）

  B. 系统数据工具（**不**归本模块管辖）
     对象：nl2sql / check_sql / execute_sql / 知识库检索 / run_semantic_query /
           search_metadata 等取数与检索通道
     授权来源：``adh_as_bots.tools.mcp`` 逐工具勾选（tool_policy.normalize_tools）
     管控：统一治理入口 + 数据护城河（security-guardrails §1/§6/§7）

为什么必须分开：若用 A 的菜单权限码去门控 B 的取数工具，权限语义会与
``permission_enforcer`` / ``gates`` 打架，也会让「看板页能读指标」这类授权
被误当成「可以执行 SQL」。UI 上同样分区展示，避免管理员误配。

写动作直执行把关（as-bot 统一后）
------------------------------
AS-BOT 写动作（本体保存/激活、别名回写、仪表盘发布、契约变更…）不再走
提议→审批→执行回路；执行前用 :func:`check_write_perm` 按**菜单与功能权限码**
fail-closed 把关（perm_code + ai_access='write'），拒绝原因可解释给用户。

菜单功能权限（第二道裁剪，2026-12-11 补齐）
------------------------------------------
``adh_menu_registry`` 是「菜单与功能」的真值源（menu-permission-sync §2/§3），
自带一份**域级** ``ai_access``（不开放给 AI 的域写 ``none``）。历史缺口：这列
**没有任何消费方** —— 角色页看得见、代码从不读，于是「某域不对 AI 开放」只是句
注释：只要该域下某个权限点的 ``ai_access`` 是 read/write，AI 照样能调。实测 12 个
写权限点挂在 ``ai_access=read`` 的菜单下（``ontology:save``/``publish``/``activate``
等全在 ``data:ontology``），配置与口径直接矛盾。

因此本模块按菜单再裁两道，缺一不可：

  1. **菜单可见性**：用户界面看不到的菜单，AI 不代为操作（菜单须启用 + 角色须持有
     菜单显隐码 ``adh_menu_registry.perm_code``）。否则收回菜单入口却收不回 AI 能力，
     AI 成了绕过菜单权限的后门。
  2. **菜单域级别上界**：生效级别 = ``min(权限点 ai_access, 菜单 ai_access, 涉密硬上界)``，
     只能更严、不能更松（与涉密边界的收窄哲学一致）。

``menu_gates=None`` 表示本次调用**显式不参与**菜单裁剪（与 ``role_perms=None`` 同语义），
只给存量单测/配置预览用；生产路径 ``tool_policy.resolve_policy`` 与
``require_write_perm`` 恒传，由 tests/test_function_ai_access.py 锁定。

涉密硬约束（配置不可覆盖）
--------------------------
``SECRET_BOUND_*`` 是**代码层**的上界，与 DB 里的 ``ai_access`` 取更严者：

  * ``SECRET_BOUND_NONE_PERMS``     —— 恒为 none，根本不进 LLM 工具面；
  * ``SECRET_BOUND_READ_ONLY_PERMS`` —— 上限 read，禁止一切写。

即使管理员把某个涉密项的 ``ai_access`` 配成 ``write``，有效级别仍被 cap 下来。
这不是"静默降级"：``cap_level`` 会返回收窄原因，由上层放进
``ToolPolicy.unavailable`` 与 UI 的 ``ai_note`` 显示出来（no-silent-degradation §1）。
"""

from __future__ import annotations

# ── AI 可调用级别 ────────────────────────────────────────────────────────────
AI_LEVEL_NONE = "none"
AI_LEVEL_READ = "read"
AI_LEVEL_WRITE = "write"
AI_LEVELS = (AI_LEVEL_NONE, AI_LEVEL_READ, AI_LEVEL_WRITE)

_LEVEL_RANK = {AI_LEVEL_NONE: 0, AI_LEVEL_READ: 1, AI_LEVEL_WRITE: 2}

_LEVEL_LABEL = {
    AI_LEVEL_NONE: "不开放给 AI",
    AI_LEVEL_READ: "只读可见",
    AI_LEVEL_WRITE: "可读可写",
}

# ── 涉密硬 deny-list（代码层上界，配置不可覆盖）────────────────────────────────
# 判定口径（与 docker/mysql/perm_ai_access_migration.sql 的 ai_note 一致）：
#   * 含连接凭据 / API Key / Token / 账号个人身份；
#   * 本身是安全边界（RLS / 角色权限 / 沙箱），可被 prompt injection 诱导放宽；
#   * 含系统提示词（注入面）或物理 SQL / 表列名（守 security-guardrails §7 黑盒）。
SECRET_BOUND_NONE_PERMS = frozenset({
    # 连接凭据 / 密钥 / 通知凭据
    "datasource:manage", "mcp:manage", "mcp:read",
    "model:manage", "notification:manage", "notification:read",
    # 身份与权限配置（可被诱导提权）
    "user:manage", "user:read", "role:manage", "role:read",
    "system:users", "system:roles",
    # 安全边界（可被诱导放宽）
    "rls:manage", "rls:read", "system:rls",
    "sandbox:manage", "sandbox:read", "system:sandbox",
    "asbot:manage", "asbot:read", "system:as-bots",
    "sensitive:manage",
    # 全局配置含各类密钥
    "settings:manage", "settings:read", "system:settings",
    # 注入面：全局系统提示词（技能改由 skill:read/skill:manage 功能动作 + 写前守卫校验 + 版本快照把关）
    "prompt:manage", "prompt:read",
    # 数据工程域（同步 / DAG / UDF / 定时物化）：作业影响面是一批下游，LLM 无从
    # 核验对错，属人专属运维动作（data-sync-engineering §2；配置侧 ai_access 同为 none，
    # 本清单是代码层硬上界 —— 下一批迁移或别的环境把口子抬回去也仍被 cap 住）
    "sync:read", "sync:manage", "sync:execute", "sync-logs:read",
    "dag:read", "dag:manage", "udf:read", "udf:manage",
})

# 上限 read：可见但禁止一切写（涉密域的"只读可见"边界）。
SECRET_BOUND_READ_ONLY_PERMS = frozenset({
    "datasource:read", "model:read", "sensitive:read",
    "audit:read", "observability:read",
})

# ── AI 通道（级别配置到底有没有消费方）────────────────────────────────────────
# 角色页的「AI 可调用级别」只有落在下面两类通道上才真实生效：
#   1) function_action —— 权限点在 ``function_tools.FUNCTION_ACTION_SPECS`` 里登记了
#      动作（DB 侧镜像 = ``adh_perm_registry.ai_action_key``，双侧一致由
#      tests/test_function_ai_access.py 把门），``resolve_function_actions`` 据此注册工具；
#   2) perm_gate —— 能力挂在 sdk 工具组的工具上，执行期用
#      ``require_write_perm(perm_code)`` 按码裁决。这类码的 ``ai_action_key``
#      **故意留空**（填了就是广告一个代码里不存在的功能动作），但级别真实生效。
# 两类都不是的（``none``）= 配置没有消费方，UI 必须如实标注，不得让人以为勾了就生效
# （no-silent-degradation §1：空承诺同样是缺陷）。
#
# 清单必须与代码里的 ``require_write_perm`` / ``check_write_perm`` 调用点逐字一致，漂移由
# tests/test_function_ai_access.py::test_perm_gated_action_perms_match_call_sites 拦下
# （该守卫同时扫 ``_require_write_perm`` 形态的本模块外封装，早期只扫三参形
# 式漏掉 ontology:create/activate/import，导致三个真实生效的码被当成「未接 AI」）。
# 注：``article:manage`` 同时挂了功能工具（content_* 六个动作），属于双通道；
# :func:`ai_channel` 以 function_action 优先，不重复计入。
PERM_GATED_ACTION_PERMS = frozenset({
    "ontology:generate", "ontology:save", "ontology:publish",
    "ontology:create", "ontology:activate", "ontology:import",
    "dashboard:manage", "dataset:manage", "scheduled:manage", "article:manage",
    # UI 字模库写（save_vis_component）：2026-12-15 补。字模库是全端样式的唯一事实源，
    # 而该工具此前无任何把关（服务层只校验形状），同期 ai_access 却声明为 none。
    # 开放给 AI 通道的同时必须同批登记本项，否则角色页把它误报成“未接 AI”。
    "vis:manage",
    # 知识更新提议：执行期 require_write_perm("knowledge:manage") 真把关（与 article:manage
    # 同为双通道码 —— ai_action_key 已登记，通道判定以功能动作为准）
    "knowledge:manage",
    # 进化中心审批（Chat 内处置）：双闸的第一道（能否进处置面）。
    # 动作面仍按各出口原本所属域码裁决（ontology:save / metrics:manage / knowledge:manage），
    # 因此这里只登记能力面码本身，不把“能审批”扩大成“能改任一域”。
    "evolution:manage",
    # 进化候选建指标/维度草稿：执行期 require_write_perm("metrics:manage") 真把关
    # （HTTP 端点一直是这一把尺，AI 通道沿用，不另造判断）。
    "metrics:manage",
    # 能力流程（P3）：capability:run 是编排入口码（创建/观察/取消流程），
    # 与 ai_action_key=capability.run_flow 构成双通道；每步执行仍由动作自身域码再裁。
    "capability:run",
    # 技能维护：skill.create/update/rollback 经功能动作执行，并在执行期 require_write_perm("skill:manage") 真把关
    "skill:manage",
})

AI_CHANNEL_FUNCTION_ACTION = "function_action"
AI_CHANNEL_PERM_GATE = "perm_gate"
AI_CHANNEL_NONE = "none"

# ── 菜单门控的拒绝原因码（可审计：测试与清单按码分类，不靠文案匹配）──────────
MENU_GATE_NOT_FOUND = "menu_not_found"      # 权限点归属的菜单行不存在（悬空 menu_key）
MENU_GATE_INACTIVE = "menu_inactive"        # 菜单已停用（入口不在导航、角色页也不渲染）
MENU_GATE_NOT_VISIBLE = "menu_not_visible"  # 角色未持有该菜单的显隐权限码
MENU_GATE_AI_NONE = "menu_ai_none"          # 菜单所在域未对 AI 开放（ai_access=none）
MENU_GATE_AI_LEVEL = "menu_ai_level"        # 菜单域开放级别低于动作所需级别

#: 非菜单原因的拒绝码（与菜单门控同一套分类，供清单/审计区分「谁裁的」）
DENY_AS_BOT_DISABLED = "as_bot_disabled"
DENY_NO_PERM = "no_perm"
DENY_SECRET_BOUND = "secret_bound"
DENY_AI_NONE = "ai_none"
DENY_NEED_WRITE = "need_write"


def _holds_perm(held: set[str], perm_code: str) -> bool:
    """角色是否持有某权限码（含 ``module:*`` / ``*`` 通配，与 roles.py 同一口径）。"""
    code = str(perm_code or "")
    module = code.split(":", 1)[0]
    return code in held or f"{module}:*" in held or "*" in held


def menu_gate(perm_code: str, grant: dict, role_perms: dict,
              menu_gates: dict) -> tuple[str, str, str]:
    """按菜单功能权限裁剪一个权限点。

    菜单可见性用**并集**反查（与 ``/roles/current/permissions`` 同一口径，不得只按主码）：
    ① 角色持有 ``adh_menu_registry.perm_code``（菜单主码）；或 ② 角色持有任意一个
    ``adh_perm_registry.menu_key`` 归属该菜单的权限码。只按 ① 会让「一菜单多码」的角色
    （只持非主码，如只持 ``article:review`` 的审核人）被误判为看不见菜单。

    Args:
        perm_code: 权限码（只用于文案）。
        grant: ``role_service.get_user_role_ai_perms`` 返回的该码授权事实
            （需带 ``menu_key``；缺该键视为「未登记菜单归属」）。
        role_perms: 本次角色持有的全部权限码（判菜单显隐用）。
        menu_gates: ``{menu_key: {label, perm_code, ai_access, is_active}}``（含停用行）。

    Returns:
        ``(reason_code, reason, level_cap)``。``reason_code`` 为空 = 放行，
        此时 ``level_cap`` 是该菜单域对 AI 的开放上界（``""`` = 不设上界）。
    """
    menu_key = str((grant or {}).get("menu_key") or "").strip()
    if not menu_key:
        # 权限点没登记菜单归属 = 没有菜单约束可施加（不等于「菜单不可见」）。
        return "", "", ""
    menu = (menu_gates or {}).get(menu_key)
    if not menu:
        return (MENU_GATE_NOT_FOUND,
                f"权限点「{perm_code}」归属的菜单「{menu_key}」未登记，"
                "无法确认菜单功能权限，按 fail-closed 不可用", "")
    label = str(menu.get("label") or menu_key)
    if not menu.get("is_active"):
        return (MENU_GATE_INACTIVE,
                f"菜单「{label}」已停用，该域功能不对 AI 开放", "")
    held = set(role_perms or {})
    visible = _holds_perm(held, str(menu.get("perm_code") or "").strip())
    if not visible:
        # ② 归属反查：角色持有的任意权限码声明归属本菜单即可见。
        visible = any(str((g or {}).get("menu_key") or "").strip() == menu_key
                      for g in (role_perms or {}).values())
    if not visible:
        return (MENU_GATE_NOT_VISIBLE,
                f"角色未获得菜单「{label}」的入口（既未持主权限码"
                f"「{str(menu.get('perm_code') or '').strip() or '无'}」，也未持归属该菜单的任何权限码），"
                "界面看不到的功能 AI 不代为操作", "")
    level = normalize_level(menu.get("ai_access"))
    if level == AI_LEVEL_NONE:
        return (MENU_GATE_AI_NONE,
                f"菜单「{label}」所在域未对 AI 开放（菜单 ai_access=none）", "")
    return "", "", level


def _cap_by_menu(level: str, cap: str, menu_label: str, capped_reason: str) -> tuple[str, str]:
    """把级别收窄到菜单域上界内；返回 (级别, 收窄原因)。"""
    if not cap or _LEVEL_RANK[cap] >= _LEVEL_RANK[level]:
        return level, capped_reason
    reason = (f"菜单「{menu_label}」所在域对 AI 只开放到「{_LEVEL_LABEL[cap]}」，"
              f"配置级别「{_LEVEL_LABEL[level]}」已被菜单口径收窄")
    return cap, (f"{capped_reason}；{reason}" if capped_reason else reason)


def ai_channel(perm_code: str, ai_action_key: str = "") -> str:
    """该权限点的 AI 接入通道类型（供角色页如实说明级别配置是否生效）。

    只读判定，不产生新配置面：通道 1 的真值源是 ``ai_action_key``（DB 列），
    通道 2 的真值源是本模块的 ``PERM_GATED_ACTION_PERMS``（代码调用点）。
    """
    if (ai_action_key or "").strip():
        return AI_CHANNEL_FUNCTION_ACTION
    if perm_code in PERM_GATED_ACTION_PERMS:
        return AI_CHANNEL_PERM_GATE
    return AI_CHANNEL_NONE


def normalize_level(value, field: str = "ai_access") -> str:
    """校验并归一化 AI 级别取值。未知取值直接抛错，不静默回落。"""
    if value is None or value == "":
        return AI_LEVEL_NONE
    level = str(value).strip().lower()
    if level not in _LEVEL_RANK:
        raise ValueError(f"{field} 取值必须是 {list(AI_LEVELS)} 之一")
    return level


def cap_level(perm_code: str, configured) -> str:
    """把配置级别收窄到涉密硬上界内（只能更严，不能更松）。

    Returns the **effective** level. 调用方若需要解释为什么被收窄，
    用 :func:`effective_level` 拿收窄原因。
    """
    level = normalize_level(configured)
    if perm_code in SECRET_BOUND_NONE_PERMS:
        return AI_LEVEL_NONE
    if perm_code in SECRET_BOUND_READ_ONLY_PERMS:
        return min(level, AI_LEVEL_READ, key=lambda x: _LEVEL_RANK[x])
    return level


def effective_level(perm_code: str, configured, note: str = "") -> tuple[str, str]:
    """返回 (有效级别, 收窄原因)。收窄原因非空表示配置被涉密边界压下来了。"""
    level = normalize_level(configured)
    capped = cap_level(perm_code, level)
    if capped == level:
        return level, ""
    label = note.strip() if note else "该功能涉及敏感信息"
    return capped, f"{label}；配置级别「{_LEVEL_LABEL[level]}」已被涉密边界收窄为「{_LEVEL_LABEL[capped]}」"


def resolve_function_actions(action_specs: dict, role_perms: dict,
                             disabled_actions=(), *,
                             menu_gates: dict | None = None) -> tuple[dict, dict, dict]:
    """按角色权限码 + 菜单功能权限 + AI 级别 + AS-BOT 减法开关，判定每个功能动作能否被 LLM 调用。

    Args:
        action_specs: ``function_tools.FUNCTION_ACTION_SPECS``
            ``{action_key: {"perm_code":…, "read_only": bool, "label":…, …}}``
        role_perms: 当前用户角色拥有的权限码
            ``{perm_code: {"ai_access": "none|read|write", "label": str, "ai_note": str,
            "menu_key": str}}``
        disabled_actions: AS-BOT 侧显式关闭的 action_key（仅做减法）
        menu_gates: ``{menu_key: {label, perm_code, ai_access, is_active}}``；
            ``None`` = 本次**显式不参与**菜单裁剪（生产路径恒传，见模块顶部）。

    Returns:
        (allowed, denied, denied_codes)
        allowed: ``{action_key: 有效级别}``
        denied:  ``{action_key: 可读原因}`` —— 原因必须能解释给用户看，
                 并由上层透传到 ``ToolPolicy.unavailable``，**不静默少注册**。
        denied_codes: ``{action_key: 原因码}`` —— 区分「谁裁的」（菜单不可见 / 域未对
                 AI 开放 / 涉密上界 / 角色无码 / AS-BOT 关闭 / 写动作级别不足），
                 供清单分类与测试断言，不靠文案匹配。
    """
    allowed: dict[str, str] = {}
    denied: dict[str, str] = {}
    codes: dict[str, str] = {}
    disabled = {str(a) for a in (disabled_actions or ())}

    for action_key, spec in action_specs.items():
        perm_code = spec.get("perm_code") or ""
        label = spec.get("label") or action_key

        if action_key in disabled:
            denied[action_key] = "AS-BOT 配置中已关闭该功能"
            codes[action_key] = DENY_AS_BOT_DISABLED
            continue

        grant = (role_perms or {}).get(perm_code)
        if not grant:
            denied[action_key] = f"角色未授予「{perm_code}」权限，功能「{label}」不可用"
            codes[action_key] = DENY_NO_PERM
            continue

        # ── 菜单功能权限：先裁可见性与域上界，再谈级别 ────────────────────────
        menu_cap = ""
        menu_label = ""
        if menu_gates is not None:
            gate_code, gate_reason, menu_cap = menu_gate(
                perm_code, grant, role_perms, menu_gates)
            if gate_code:
                denied[action_key] = gate_reason
                codes[action_key] = gate_code
                continue
            menu_label = str((menu_gates.get(str(grant.get("menu_key") or "").strip())
                              or {}).get("label") or "")

        level, capped_reason = effective_level(
            perm_code, grant.get("ai_access"), grant.get("ai_note") or "")
        if level == AI_LEVEL_NONE:
            denied[action_key] = capped_reason or (
                grant.get("ai_note") or "该功能未开放给 AI")
            codes[action_key] = DENY_SECRET_BOUND if capped_reason else DENY_AI_NONE
            continue

        if menu_cap:
            level, capped_reason = _cap_by_menu(level, menu_cap, menu_label, capped_reason)

        if not spec.get("read_only", True) and level != AI_LEVEL_WRITE:
            # 两层原因都要说清：它是个写动作，且当前级别不够（若被收窄也要点明是哪一道）。
            base = capped_reason or f"当前级别仅「{_LEVEL_LABEL[level]}」"
            denied[action_key] = f"「{label}」是写操作，{base}"
            codes[action_key] = (MENU_GATE_AI_LEVEL if menu_cap
                                 and _LEVEL_RANK[menu_cap] < _LEVEL_RANK[AI_LEVEL_WRITE]
                                 else DENY_NEED_WRITE)
            continue

        allowed[action_key] = level

    return allowed, denied, codes


def function_action_perms(action_specs: dict) -> dict:
    """``{action_key: perm_code}`'，供 UI/测试核对 DB 的 ai_action_key 双侧一致。"""
    return {k: (v.get("perm_code") or "") for k, v in action_specs.items()}


def check_write_perm(role_perms: dict, perm_code: str, label: str = "",
                     *, menu_gates: dict | None = None) -> tuple[bool, str]:
    """写动作直执行把关：角色须持有 perm_code、菜单须可见且域开放到 write（fail-closed）。

    Returns:
        (可否执行, 原因) —— 原因必须能解释给用户；无授权/菜单不可见/级别不足/涉密收窄均拒绝。
    """
    name = label or perm_code
    grant = (role_perms or {}).get(perm_code)
    if not grant:
        return False, f"角色未授予「{perm_code}」权限，无法执行「{name}」"
    menu_cap = ""
    menu_label = ""
    if menu_gates is not None:
        gate_code, gate_reason, menu_cap = menu_gate(perm_code, grant, role_perms, menu_gates)
        if gate_code:
            return False, f"无法执行「{name}」：{gate_reason}"
        menu_label = str((menu_gates.get(str(grant.get("menu_key") or "").strip())
                          or {}).get("label") or "")
    level, capped_reason = effective_level(
        perm_code, grant.get("ai_access"), grant.get("ai_note") or "")
    if menu_cap:
        level, capped_reason = _cap_by_menu(level, menu_cap, menu_label, capped_reason)
    if level != AI_LEVEL_WRITE:
        base = capped_reason or f"当前级别仅「{_LEVEL_LABEL[level]}」"
        return False, f"「{name}」是写操作，{base}"
    return True, ""


def require_write_perm(user_id: int, workspace_id: int, perm_code: str, label: str = "") -> None:
    """执行期把关：按用户经角色持有的权限码 + 菜单功能权限裁决写动作，不满足即 raise PermissionError。

    口径与 tool_policy 的功能能力继承一致（adh_user_roles ⋈ adh_role_perms ⋈
    adh_perm_registry.ai_access + 菜单门控 + 涉密硬上界），不新建第二套判断。
    """
    from backend.core.role_service import role_service
    role_perms = role_service.get_user_role_ai_perms(int(user_id or 0), int(workspace_id or 0))
    menu_gates = role_service.get_menu_ai_gates()
    ok, reason = check_write_perm(role_perms, perm_code, label, menu_gates=menu_gates)
    if not ok:
        raise PermissionError(reason)
