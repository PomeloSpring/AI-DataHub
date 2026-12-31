"""AS-BOT 解析服务 — chat 运行时按 (工作空间 + 用户角色) 解析生效的 AS-BOT.

AS-BOT 是"角色化智能体"的统一配置单元(表 adh_as_bots),内联职责/风格/边界(persona)、
系统提示词、工具集、图表开关、skills;MCP 与数据源作为共享资源被引用(ID 列表)。
AS-BOT 与智能问数是同一载体、不同入口(见 as-bot-system-waker 规则)。

绑定关系(角色-AS-BOT 一对一):
- adh_as_bots.role_id: 每个角色有且仅有一个 AS-BOT(唯一索引)
- adh_workspace_as_bots: 工作空间可用 AS-BOT 授权(已废弃,保留兼容)

额外授权(角色 → 非绑定 AS-BOT 的多对多):
- adh_role_as_bot_grants(role_id, as_bot_key): 把 role_id = NULL 的 AS-BOT(如 Studio
  系统能力模式)额外授予指定角色。**只在显式传了 as_bot_key 时参与解析**,默认路径
  (不传 key)绝不读它 —— 否则 Studio bot 有机会顶掉默认问数 bot = 权限放大。

解析规则:
- 按用户角色直接查 adh_as_bots.role_id(一对一绑定)
- 角色无 AS-BOT 时返回空列表
- 显式传 as_bot_key 且角色绑定里未命中时,再查额外授权表;仍未命中即拒(fail-closed)

写动作(原 AS-BOT 动作矩阵/审批通道)已退役: 动作权限由菜单与功能权限码
(adh_perm_registry + adh_role_perms, 经 perm_link 裁决) + AS-BOT 工具授权直接把关,
不再有提议→审批→执行回路。
"""

import json
import logging
from typing import Optional

from backend.common import as_bot_config_cache as config_cache

logger = logging.getLogger(__name__)


def _parse_json(value, default):
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return default


def _resource_ids(raw):
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ValueError("AS-BOT 资源绑定不是合法 JSON") from exc
    if not isinstance(raw, list) or any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in raw):
        raise ValueError("AS-BOT 资源绑定必须为正整数数组")
    return list(dict.fromkeys(raw))


def _optional_int(raw):
    """DB 列 → 可选整数；NULL/空串 = 未配（沿用 Harness）。

    **0 不得被当成"未配"**：那是配错了，必须让消费点（secure_sdk.resolve_turn_limits）
    显式拒，而不是在这里悄悄吞成 None —— 吞了就回到"配了没用"的静默回落。
    """
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return raw  # 交给消费点显式拒，不在此静默丢值


def _normalize(row: dict) -> dict:
    """DB 行 → AS-BOT 配置(persona/tools/mcp_server_ids/knowledge_base_ids/skills 解析；
    数据源范围不属 AS-BOT 配置，始终由工作空间绑定∩用户角色权限决定)."""
    from backend.modules.mind.execution.tool_policy import normalize_tools
    from backend.common import i18n
    tools = normalize_tools(row.get("tools"))
    out = {
        "id": row.get("id"),
        "as_bot_key": row.get("as_bot_key"),
        "name": row.get("name") or row.get("as_bot_key"),
        "display_name": row.get("display_name") or row.get("name"),
        "description": row.get("description") or "",
        "category": row.get("category") or "custom",
        "system_prompt": row.get("system_prompt") or "",
        "persona": _parse_json(row.get("persona"), {}),
        "tools": tools,
        "mcp_server_ids": _resource_ids(row.get("mcp_server_ids")),
        "knowledge_base_ids": _resource_ids(row.get("knowledge_base_ids")),
        "skills": _parse_json(row.get("skills"), []),
        "models": _parse_json(row.get("models"), []),
        # 绑定的执行层：0/None = 跟随工作空间默认执行层（口径见
        # service.pick_layer_for_as_bot，那里统一裁决可用性与工作空间绑定）。
        "execution_layer_id": int(row.get("execution_layer_id") or 0),
        # 本 AS-BOT 的回合时限覆盖（NULL = 沿用 Harness 配置）。必须透出到 policy.as_bot，
        # 否则解析口 secure_sdk.resolve_turn_limits 读不到 —— 迁移见
        # docker/mysql/as_bot_turn_limits_migration.sql，配置面在「AS-BOT 配置」页。
        "turn_timeout_s": _optional_int(row.get("turn_timeout_s")),
        "max_tool_rounds": _optional_int(row.get("max_tool_rounds")),
        "chart_enabled": bool(row.get("chart_enabled", 1)),
        "permission_mode": row.get("permission_mode") or "inherit",
        # 会话表面（chat=问数界面 / studio=Studio 界面）。**与 grant_source 正交**：
        # 后者是“这个助手你能不能拿到”（可达性来源），本字段是“它长在哪个界面上”。
        # 过去前端拿 grant_source==='extra' 当 Studio 判据，于是新建任何问数型域助手
        # 都会错穿 Studio 外壳（暗色壳 / `@` 目标域 / 历史抽走）。缺列（未跑迁移）时
        # 回 chat：宁可回到“没有 Studio 壳”这个可见现象，不拿可达性当表面猜。
        "chat_surface": (str(row.get("chat_surface") or "").strip().lower() or "chat"),
        "workspace_id": row.get("workspace_id") or 0,
        "is_default": bool(row.get("is_default", 0)),
        "i18n": _parse_json(row.get("i18n"), {}),
    }
    # display_name/description 按请求语言下发；无英文时回落中文并在 `i18n_fallback_fields`
    # 显式记账（不静默）。persona/system_prompt 是给模型的作业指令，中文一份就是事实源，
    # 回复语言由「回复语言」段处理，不在此双语。
    missing = i18n.localize_display(out, fields=("display_name", "description"))
    if missing:
        out["i18n_fallback_fields"] = missing
    return out


def _query(sql: str, params: tuple = ()) -> list[dict]:
    from backend.common.db import execute_query

    try:
        return list(execute_query(sql, params) or [])
    except Exception as e:
        logger.exception("[AS-BOT] 权限配置查询失败")
        raise RuntimeError("AS-BOT 权限服务暂不可用") from e


def resolve_as_bots(workspace_id: int, user_role: str = "", as_bot_key: str = "", user_id: int = 0,
                    include_unavailable: bool = False, use_cache: bool = False,
                    live: bool = False) -> list[dict]:
    """解析用户角色对应的 AS-BOT 配置(角色-AS-BOT 一对一绑定).

    按用户角色直接查 adh_as_bots.role_id,返回该角色的 AS-BOT.
    as_bot_key 传入时用于严格校验/收窄(与角色绑定不符即拒绝,fail-closed,定时任务等按存储 key 走此路);
    聊天端不传(空)则不收窄,由 default_as_bot 取当前角色的默认 AS-BOT(前端不再传 asBotId).

    **两条路严格分离**(Studio/Quest 双模式,见 adh_role_as_bot_grants):
    - 不传 as_bot_key: 只读角色绑定,**绝不读额外授权表** —— 默认解析行为与改造前逐字一致;
    - 传了 as_bot_key: 角色绑定未命中时再查额外授权表(同样要求 is_active = 1),
      仍未命中即维持 PermissionError(fail-closed,不回退默认)。

    use_cache: 复用角色 id 与 AS-BOT 配置（只存配置事实，见 config_cache 模块边界）。
    live: 只与 use_cache=True 同时生效——走工具级裁决档（5s TTL + `live:` key 前缀），
    供 `check_tool` 使用；不传则为轮次起点档（60s）。两档分 key，撤权检测窗口由调用点决定。
    两个都不传时行为与改造前完全一致（每次读 DB）。
    """
    # 解析用户角色 ID
    if user_id:
        role_ids = _role_ids_of_user(user_id, workspace_id, use_cache, live)
    elif user_role:
        role_ids = _role_ids_of_name(user_role, use_cache, live)
    else:
        role_ids = []
    if not role_ids:
        return []

    if not use_cache:
        return _resolve_uncached(role_ids, as_bot_key, include_unavailable)
    key = (f"{config_cache.KEY_AS_BOTS}{','.join(str(x) for x in sorted(role_ids))}"
           f":{as_bot_key or '-'}:{'u' if include_unavailable else 'n'}")
    # 工厂内抛错（未授权使用所选 AS-BOT / 配置不可用）不落缓存，fail-loud 每轮真实生效
    return config_cache.get_or_set(
        key, lambda: _resolve_uncached(role_ids, as_bot_key, include_unavailable), live=live)


def _role_ids_of_user(user_id: int, workspace_id: int, use_cache: bool,
                      live: bool = False) -> list[int]:
    def _load():
        from backend.core.role_service import role_service
        return [r["id"] for r in (role_service.get_user_roles(user_id, workspace_id) or [])]
    if not use_cache:
        return _load()
    return config_cache.get_or_set(f"{config_cache.KEY_ROLE_IDS}{user_id}", _load, live=live)


def _role_ids_of_name(user_role: str, use_cache: bool, live: bool = False) -> list[int]:
    def _load():
        return [r["id"] for r in _query("SELECT id FROM adh_roles WHERE name = %s", (user_role,))]
    if not use_cache:
        return _load()
    return config_cache.get_or_set(f"{config_cache.KEY_ROLE_IDS}name:{user_role}", _load, live=live)


def _normalize_rows(rows: list[dict], grant_source: str, include_unavailable: bool) -> list[dict]:
    """DB 行 → 归一化 AS-BOT 列表(带 grant_source 标记)。

    两条解析路(role 绑定 / 额外授权)共用同一段归一与不可用降级逻辑,只在
    grant_source 上不同 —— 分成两段复制会让「不可用项怎么记账」出现第二套口径。
    """
    result = []
    for row in rows:
        try:
            as_bot = _normalize(row)
            if include_unavailable:
                from backend.modules.mind.execution.tool_policy import compile_policy
                compile_policy(as_bot)
            as_bot["grant_source"] = grant_source
            result.append(as_bot)
        except ValueError as exc:
            if not include_unavailable:
                raise
            logger.warning("AS-BOT 配置不可用: %s: %s", row.get("as_bot_key"), exc)
            result.append({**{k: row.get(k) for k in ("id", "as_bot_key", "name", "display_name")},
                           "available": False, "unavailable_reason": str(exc), "models": [],
                           "grant_source": grant_source})
    return result


def _extra_granted_rows(role_ids: list[int], as_bot_key: str) -> list[dict]:
    """额外授权表命中行(仅在显式传 as_bot_key 且角色绑定未命中时调用)。"""
    if not role_ids or not as_bot_key:
        return []
    placeholders = ", ".join(["%s"] * len(role_ids))
    return _query(
        f"SELECT b.* FROM adh_as_bots b "
        f"JOIN adh_role_as_bot_grants g ON g.as_bot_key = b.as_bot_key "
        f"WHERE g.role_id IN ({placeholders}) AND b.as_bot_key = %s AND b.is_active = 1 "
        f"ORDER BY b.id",
        (*role_ids, as_bot_key),
    )


def _resolve_uncached(role_ids: list[int], as_bot_key: str, include_unavailable: bool) -> list[dict]:
    """按角色 id 查 AS-BOT 并归一（无缓存原路径，语义与改造前逐行一致）。"""
    placeholders = ", ".join(["%s"] * len(role_ids))
    candidates = _query(
        f"SELECT * FROM adh_as_bots WHERE role_id IN ({placeholders}) AND is_active = 1 ORDER BY id",
        tuple(role_ids),
    )

    # as_bot_key 传入时严格收窄/校验(定时任务等按存储 key fail-closed，未知即拒不回退默认)；
    # 聊天端不传(空)则不收窄，由 default_as_bot 取当前角色的默认 AS-BOT(角色-AS-BOT 一对一)。
    if not as_bot_key:
        return _normalize_rows(candidates, "role", include_unavailable)

    effective = [w for w in candidates if w["as_bot_key"] == as_bot_key]
    if effective:
        return _normalize_rows(effective, "role", include_unavailable)

    # 角色绑定未命中 → 再查额外授权表(Studio 模式)。仍未命中一律拒,不回退默认 bot。
    extra = _extra_granted_rows(role_ids, as_bot_key)
    if extra:
        return _normalize_rows(extra, "extra", include_unavailable)
    if not candidates:
        raise PermissionError("当前角色未配置 AS-BOT")
    raise PermissionError("未授权使用所选 AS-BOT")


def resolve_selectable_as_bots(workspace_id: int, user_role: str = "", user_id: int = 0,
                               include_unavailable: bool = True) -> list[dict]:
    """Chat 端**模式切换器**候选 = 角色绑定 + 额外授权(每项带 grant_source)。

    与 `resolve_as_bots` 的关系必须分清:本函数只给 UI 列举「你能主动切到哪些」,
    **不参与任何授权裁决** —— 真正能不能用某个 key,仍由 `resolve_as_bots(..., as_bot_key=...)`
    在每次轮次起点与每次工具调用时 fail-closed 复核。

    不走 config_cache:调用方 `/chat/as-bots` 自带 conversation_cache 档,再叠一层
    只会让撤权后的清单可见性窗口变成两个 TTL 的较大者。
    """
    if user_id:
        role_ids = _role_ids_of_user(user_id, workspace_id, False, False)
    elif user_role:
        role_ids = _role_ids_of_name(user_role, False, False)
    else:
        role_ids = []
    if not role_ids:
        return []

    placeholders = ", ".join(["%s"] * len(role_ids))
    role_bound = _query(
        f"SELECT * FROM adh_as_bots WHERE role_id IN ({placeholders}) AND is_active = 1 ORDER BY id",
        tuple(role_ids),
    )
    extra = _query(
        f"SELECT b.* FROM adh_as_bots b "
        f"JOIN adh_role_as_bot_grants g ON g.as_bot_key = b.as_bot_key "
        f"WHERE g.role_id IN ({placeholders}) AND b.is_active = 1 ORDER BY b.id",
        tuple(role_ids),
    )
    # 同一 key 既角色绑定又额外授权时只留 role 那一份(两路都可达,展示两份会让人
    # 以为存在两种不同能力),额外授权不得挤进默认候选池。
    seen = {r["as_bot_key"] for r in role_bound}
    extra = [r for r in extra if r["as_bot_key"] not in seen]

    return (_normalize_rows(role_bound, "role", include_unavailable)
            + _normalize_rows(extra, "extra", include_unavailable))


def _mcp_union_rows(role_ids: list[int]) -> list[dict]:
    """MCP 网关并集候选（角色绑定 ∪ 角色额外授权启用 bot），与 Chat 默认候选池分离。"""
    placeholders = ", ".join(["%s"] * len(role_ids))
    role_bound = _query(
        f"SELECT * FROM adh_as_bots WHERE role_id IN ({placeholders}) AND is_active = 1 ORDER BY id",
        tuple(role_ids),
    )
    extra = _query(
        f"SELECT b.* FROM adh_as_bots b "
        f"JOIN adh_role_as_bot_grants g ON g.as_bot_key = b.as_bot_key "
        f"WHERE g.role_id IN ({placeholders}) AND b.is_active = 1 ORDER BY b.id",
        tuple(role_ids),
    )
    seen = {r["as_bot_key"] for r in role_bound}
    extra = [r for r in extra if r["as_bot_key"] not in seen]
    # 任一 bot 工具配置非法时 fail-loud（不静默剔掉它的能力再报并集可用）
    return (_normalize_rows(role_bound, "role", False)
            + _normalize_rows(extra, "extra", False))


def resolve_mcp_union_bots(workspace_id: int, user_role: str = "", user_id: int = 0,
                           use_cache: bool = False, live: bool = False) -> list[dict]:
    """供外部 MCP 网关合并的可达 AS-BOT 集 = 角色绑定 ∪ 角色额外授权（均须 is_active=1）。

    只给外部 MCP 网关用；Chat 默认解析 `resolve_as_bots(..., as_bot_key="")` 仍只读角色绑定。
    缓存只存配置事实（`KEY_AS_BOTS` 命名空间，写入口统一 blast invalidate），不存裁决结果。
    """
    if user_id:
        role_ids = _role_ids_of_user(user_id, workspace_id, use_cache, live)
    elif user_role:
        role_ids = _role_ids_of_name(user_role, use_cache, live)
    else:
        role_ids = []
    if not role_ids:
        return []
    if not use_cache:
        return _mcp_union_rows(role_ids)
    key = f"{config_cache.KEY_AS_BOTS}mcp_union:{','.join(str(x) for x in sorted(role_ids))}"
    return config_cache.get_or_set(key, lambda: _mcp_union_rows(role_ids), live=live)


def merge_as_bots_for_mcp(bots: list[dict], token_as_bot_key: str = "") -> dict:
    """把角色可达的多个 AS-BOT 合并成确定性的并集配置（供 `compile_policy`）。

    合并口径（用户拍板：用户角色能使用的内容决定 MCP 能开放的能力范围）：
    - 锚点 bot 提供 persona / system_prompt / models / execution_layer_id 与主键标识：优先
      角色绑定默认 bot（无角色绑定时取令牌指定 bot 或首个可达 bot），使 `ExternalMcpRuntime.verify()`
      的 `resolve_as_bots` 复核稳定命中同一锚点，同时撤掉任一来源 bot 都会改变 digest 触发重连；
    - `tools.mcp` / `standard` / `external` / `knowledge_base_ids` / `skills` 取并集；
    - `functions.disabled` 取**交集**（单 bot 的关闭只约束自己，不替别的 bot 关功能）；
    - 令牌 `as_bot_key` 非空时只校验其仍在角色可达集内（被撤权即 fail-closed 拒），**不据此收窄并集**。
    """
    bots = list(bots or [])
    if not bots:
        raise PermissionError("当前角色未绑定任何可用 AS-BOT，无法继承 MCP 能力")
    by_key = {str(b.get("as_bot_key") or ""): b for b in bots}
    token_key = str(token_as_bot_key or "").strip()
    if token_key and token_key not in by_key:
        raise PermissionError("令牌指定的 AS-BOT 不在当前角色的可用范围内（可能已撤权），请重新签发令牌")
    role_bound = [b for b in bots if b.get("grant_source") == "role"]
    if role_bound:
        anchor = default_as_bot(role_bound)
    else:
        anchor = by_key.get(token_key) or default_as_bot(bots)
    anchor_tools = anchor.get("tools") or {}

    external: dict[str, list[str]] = {}
    for b in bots:
        for sid, names in ((b.get("tools") or {}).get("external") or {}).items():
            bucket = external.setdefault(str(sid), [])
            for n in names or []:
                if n and n not in bucket:
                    bucket.append(n)
    mcp_ids = sorted(set(collect_mcp_server_ids(bots)) | {
        int(sid) for sid in external if str(sid).isdigit() and int(sid) > 0})
    for mid in mcp_ids:
        external.setdefault(str(mid), [])
    # compile_policy 要求 set(external) == {str(mcp_server_ids)}，两边键集必须对齐
    external = {sid: sorted(names) for sid, names in
                sorted(external.items(), key=lambda kv: int(kv[0]))}

    mcp = collect_mcp_tool_selection(bots)
    mcp = {g: sorted(names) for g, names in sorted(mcp.items()) if names}
    disabled_sets = [
        set(((b.get("tools") or {}).get("functions") or {}).get("disabled") or [])
        for b in bots
    ]
    disabled_common = sorted(set.intersection(*disabled_sets)) if disabled_sets else []

    tools = {
        "groups": sorted(mcp),
        "standard": sorted(set(collect_standard_tools(bots))),
        "mcp": mcp,
        "external": external,
        "functions": {"disabled": disabled_common},
        "delegates": list(anchor_tools.get("delegates") or []),
    }
    out = dict(anchor)
    out.update({
        "tools": tools,
        "mcp_server_ids": mcp_ids,
        "knowledge_base_ids": sorted(set(collect_knowledge_base_ids(bots))),
        "skills": sorted(set(collect_skill_names(bots))),
        "grant_source": "mcp_union",
    })
    return out


def resolve_delegatable_as_bots(workspace_id: int, user_role: str = "", user_id: int = 0,
                                declared_keys=None, main_key: str = "") -> list[dict]:
    """本轮**可协调**的子智能体行 = `tools.delegates` 声明 ∩ 角色可达集。

    为什么必须再求一次可达交集：声明面（管理员在这个 AS-BOT 上写了哪些 key）与
    可达面（当前用户角色能不能用那个 AS-BOT）是两个事实，只看得声明就等于把“被
    授到其他助手”当授权依据 —— 那正是 `resolve_as_bots` 两路分离要防的权限放大。
    交集外的 key 既不渲染进提示词（不承诺做不到的事），也不被 PreToolUse 接受（fail-closed）。

    自己不候选：主 AS-BOT 永远是会话归属与管理者（基线 2/9），把自己注册成子智能体
    只会得到“用子线程重跑自己”的循环。

    不走 config_cache：`resolve_selectable_as_bots` 已经定了同样的口径（调用方自带会话档
    缓存），再叠一层只会把撤权后的可见性窗口撑成两个 TTL 的较大者。
    """
    declared = [str(k or "").strip() for k in (declared_keys or []) if str(k or "").strip()]
    if not declared:
        return []
    selectable = resolve_selectable_as_bots(workspace_id, user_role, user_id=user_id,
                                           include_unavailable=False)
    by_key = {str(r.get("as_bot_key") or ""): r for r in selectable}
    # 按声明顺序返回（上限 3，不会漂成几十项）：提示词与 `Agent` 选择器都按这个顺序渲染，
    # 换一个后台查询顺序就改模型候选顺序，排查时会误以为是提示词改动带来的。
    return [by_key[k] for k in dict.fromkeys(declared)
            if k != (main_key or "") and k in by_key]


def surface_keys(user_id: int, workspace_id: int, surface: str = "studio") -> list[str]:
    """按**会话表面**取该用户可达的 AS-BOT key（Studio 历史隔离与定时任务候选都靠它）。

    取代的是旧 `extra_only_keys`（按“只能靠额外授权拿到”算）：那是**可达性**不是**表面**，
    两者在只有一个 studio 行的今天等价，一旦授了第二个域助手就会把它的会话从问数历史里
    抽走（用户视角=会话凭空消失），所以旧函数已随本批删除 —— Studio 判据只此一处。
    """
    wanted = str(surface or "studio").strip().lower()
    role_ids = _role_ids_of_user(user_id, workspace_id, False, False)
    if not role_ids:
        return []
    placeholders = ", ".join(["%s"] * len(role_ids))
    rows = _query(
        f"SELECT DISTINCT b.as_bot_key FROM adh_as_bots b "
        f"LEFT JOIN adh_role_as_bot_grants g ON g.as_bot_key = b.as_bot_key "
        f"WHERE b.is_active = 1 AND b.chat_surface = %s "
        f"AND (b.role_id IN ({placeholders}) OR g.role_id IN ({placeholders}))",
        (wanted, *tuple(role_ids), *tuple(role_ids)),
    )
    return list(dict.fromkeys(str(r["as_bot_key"]) for r in rows if r.get("as_bot_key")))


def default_as_bot(as_bots: list[dict]) -> Optional[dict]:
    """取默认 AS-BOT(is_default 优先,否则首个)."""
    if not as_bots:
        return None
    return next((w for w in as_bots if w.get("is_default")), as_bots[0])


def visible_resource_ids(user: dict, workspace_id: int, field: str) -> list[int]:
    """目录只读投影；执行权限仍由会话选定的单个 AS-BOT 决定。"""
    from backend.common.auth import authorize_workspace
    from backend.modules.mind.execution.tool_policy import compile_policy
    if field not in ("mcp_server_ids", "knowledge_base_ids"):
        raise ValueError("不支持的 AS-BOT 资源类型")
    authorize_workspace(user, workspace_id)
    resolved = resolve_as_bots(workspace_id, user.get("role", ""), user_id=user["user_id"])
    ids = set()
    for as_bot in resolved:
        policy = compile_policy(as_bot)
        if field == "mcp_server_ids":
            ids.update(int(sid) for sid, names in policy.external.items() if names)
        else:
            ids.update(_resource_ids(as_bot.get(field)))
    return sorted(ids)


def collect_mcp_server_ids(as_bots: list[dict]) -> list[int]:
    """合并去重所有生效 AS-BOT 引用的 MCP 服务 ID."""
    seen: list[int] = []
    for w in as_bots:
        for mid in w.get("mcp_server_ids") or []:
            try:
                mid = int(mid)
            except (TypeError, ValueError):
                continue
            if mid not in seen:
                seen.append(mid)
    return seen


def collect_tool_groups(as_bots: list[dict]) -> list[str]:
    """合并去重所有生效 AS-BOT 的工具组名(catalog/query/semantic)."""
    seen: list[str] = []
    for w in as_bots:
        for g in (w.get("tools") or {}).get("groups") or []:
            if g and g not in seen:
                seen.append(g)
    return seen


def collect_standard_tools(as_bots: list[dict]) -> list[str]:
    """合并去重所有生效 AS-BOT 允许的标准工具名(read/grep/...)."""
    seen: list[str] = []
    for w in as_bots:
        for t in (w.get("tools") or {}).get("standard") or []:
            if t and t not in seen:
                seen.append(t)
    return seen


def collect_mcp_tool_selection(as_bots: list[dict]) -> dict:
    """合并生效 AS-BOT 的"逐工具"MCP 选择 → {group: [tool_name, ...]}.

    返回非空 dict 时,适配器据此按细粒度注册工具(只注册被勾选的);
    返回空 dict 表示没有任何 AS-BOT 配置了 tools.mcp,适配器回退到粗粒度 groups。
    """
    merged: dict[str, list[str]] = {}
    for w in as_bots:
        mcp = (w.get("tools") or {}).get("mcp") or {}
        if not isinstance(mcp, dict):
            continue
        for group, tools in mcp.items():
            bucket = merged.setdefault(group, [])
            for t in (tools or []):
                if t and t not in bucket:
                    bucket.append(t)
    return merged


def collect_allowed_scenarios(as_bots: list[dict]) -> list[str]:
    """合并去重所有生效 AS-BOT 声明的可编排场景 key 白名单。

    存储在 `tools.scenarios`（JSON 内声明，无需迁移）或顶层 `allowed_scenarios`；
    **空清单 = 未声明 = AI 通道不得启动任何流程**（fail-closed，编排层域边界）。
    人工通道不受此限（只受 capability:run 权限码把关）。
    """
    seen: list[str] = []
    for w in as_bots or []:
        raw = w.get("allowed_scenarios") or (w.get("tools") or {}).get("scenarios") or []
        for key in raw:
            name = str(key or "").strip()
            if name and name not in seen:
                seen.append(name)
    return seen


def collect_knowledge_base_ids(as_bots: list[dict]) -> list[int]:
    """合并去重所有生效 AS-BOT 引用的知识库 ID."""
    seen: list[int] = []
    for w in as_bots:
        for kid in w.get("knowledge_base_ids") or []:
            try:
                kid = int(kid)
            except (TypeError, ValueError):
                continue
            if kid not in seen:
                seen.append(kid)
    return seen


def collect_skill_names(as_bots: list[dict]) -> list[str]:
    """合并去重所有生效 AS-BOT 勾选绑定的技能名.

    AS-BOT.skills 现为技能名列表(字符串);兼容早期内联对象 {name/key}。
    """
    seen: list[str] = []
    for w in as_bots:
        for s in w.get("skills") or []:
            if isinstance(s, str):
                name = s
            elif isinstance(s, dict):
                name = s.get("name") or s.get("key") or ""
            else:
                continue
            if name and name not in seen:
                seen.append(name)
    return seen


def _name_list(raw, skill_name: str, key: str) -> list[str]:
    """SKILL.md frontmatter 里的名字清单(triggers / requires_any)。

    YAML 直接给 list;也容忍逗号分隔字符串。解析不出时告警不静默当空
    —— 那会让技能正文“改了不展开”且无任何线索。
    """
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = [x.strip() for x in raw.split(",")]
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        logger.warning("[AS-BOT] 技能 %s 的 frontmatter %s 不是名单（%r），本轮忽略",
                       skill_name, key, raw)
        return []
    return list(dict.fromkeys(str(x).strip() for x in raw if str(x).strip()))


def load_skills(skill_names: list[str]) -> list[dict]:
    """按名加载已绑定技能(name/display_name/description/system_prompt + 装载控制元数据),供提示词注入.

    除正文外还透出 SKILL.md frontmatter 里的装载控制键(由 prompt_composer 消费):
      - `intent`:       本技能负责的**意图域**（人话标签，如「查数分析（语义层）」）：
        由 prompt_composer 渲染成提示词里的「意图识别与技能分诊」表，让**模型自己**认意图
        后先取回该技能的作业细则；服务端不参与打分路由（混合句无法用词表判准）。
      - `requires_any`: 本正文依赖的工具名(任一授权即可展开), 全未注册时不展开;
      - `triggers`:     用户问题命中词, 意图缺省或域内需细分时决定展开哪几个;
      - `attach_scope`: 作用域词(可选): 只有用户问题命中其一, 正文才随工具结果附带
        (两个域共用同一工具时的隔离阀, 如「ARMS 可观测」与「业务数据分析」都用 run_semantic_query; 未写 = 不设作用域);
      - `exclusive_group`: 互斥组名, 同组只展开得分最高的一个正文
        (两份互斥剧本同时展开 = 给模型矛盾指令, 如「先分诊取数」撞「不要取数」)。
      - `starter`:      该技能的**预制对话模板**（一句话起手式，Studio 空态技能卡片点一下就填进
        输入框，用户改完再发）。事实源是 SKILL.md frontmatter，这里只透出；没写 = 空串
        （前端据此把卡片置灰并写明原因，不编造一句）。
      - `refs`:         参考剧本清单 `[{key, file, when}]`（渐进披露第三层）：由
        `prompt_composer._skill_lines` advertise（附带 N 份参考剧本：key（when）），
        模型按 `load_skill_guide(name=..., ref=key)` 取回。结构与路径安全由
        `skill_loader._skill_refs` 在装载时就校验并告警，这里只透出已通过的项。
    description 只作清单里的定位行（不再承担“浓缩契约”职责：口径由正文常驻承担）。
    加载失败或技能不存在时跳过该项(行为容错)。
    """
    out: list[dict] = []
    if not skill_names:
        return out
    try:
        from backend.modules.mind.config.skill_loader import load_skill
    except Exception as e:  # noqa: BLE001
        logger.warning("[AS-BOT] skill_loader unavailable: %s", e)
        return out
    for name in skill_names:
        try:
            skill = load_skill(name)
        except Exception:  # noqa: BLE001
            skill = None
        if skill and skill.get("system_prompt"):
            cfg = skill.get("skill_config") or {}
            out.append({
                "name": skill.get("name") or name,
                "display_name": skill.get("display_name") or name,
                "description": skill.get("description") or "",
                "category": skill.get("category") or "",
                "intent": str((cfg.get("intent") if isinstance(cfg, dict) else "") or "").strip(),
                # 预制对话模板（Studio 空态技能卡片点一下填进输入框的那句）：事实源是
                # SKILL.md frontmatter 的 `starter`，这里只透出，不另建第二份模板清单。
                "starter": str((cfg.get("starter") if isinstance(cfg, dict) else "") or "").strip(),
                "system_prompt": skill.get("system_prompt") or "",
                "requires_any": _name_list(cfg.get("requires_any"), name, "requires_any") if isinstance(cfg, dict) else [],
                "triggers": _name_list(cfg.get("triggers"), name, "triggers") if isinstance(cfg, dict) else [],
                "attach_scope": _name_list(cfg.get("attach_scope"), name, "attach_scope") if isinstance(cfg, dict) else [],
                "exclusive_group": str((cfg.get("exclusive_group") if isinstance(cfg, dict) else "") or ""),
                # 参考剧本（渐进披露第三层）：已由 skill_loader 校验过结构与路径安全。
                "refs": [r for r in (skill.get("refs") or []) if isinstance(r, dict)],
            })
    return out


def load_knowledge_bases(kb_ids: list[int], use_cache: bool = False) -> list[dict]:
    """按 ID 加载知识库(id/name/kb_type/status),供系统提示词展示与运行时检索.

    仅返回启用(active)且命中的知识库,保持与 kb_ids 传入顺序一致的排序。

    use_cache: 同 resolve_as_bots——仅轮次起点（提示词组装）可传；知识库写入口
    （`mind/api/knowledge_bases` 增删改/状态变更）必须同批调 `config_cache.invalidate`，
    否则最长一个 TTL 窗口内按旧清单拼提示词（状态校验仍在工厂内跳时完成，不缓存异常）。
    """
    ids: list[int] = []
    for kid in kb_ids or []:
        try:
            kid = int(kid)
        except (TypeError, ValueError):
            continue
        if kid not in ids:
            ids.append(kid)
    if not ids:
        return []
    if use_cache:
        # key 用去重后的传入顺序（不按排序）：本函数对外契约是“与传入顺序一致”，
        # 排序 key 会让同一集合的不同书写顺序复用首次结果从而静默改变顺序。
        # 实际调用方的清单来自 AS-BOT 存储的固定数组，同一绑定永远同序，不影响命中。
        key = f"{config_cache.KEY_KB}{','.join(str(x) for x in ids)}"
        return config_cache.get_or_set(key, lambda: _load_knowledge_bases(ids))
    return _load_knowledge_bases(ids)


def _load_knowledge_bases(ids: list[int]) -> list[dict]:
    placeholders = ", ".join(["%s"] * len(ids))
    rows = _query(
        f"SELECT id, name, kb_type, status FROM adh_knowledge_bases "
        f"WHERE id IN ({placeholders}) AND status = 'active'",
        tuple(ids),
    )
    by_id = {r["id"]: r for r in rows}
    missing, extra = set(ids) - set(by_id), set(by_id) - set(ids)
    # 严格相等：缺失=绑定漂移；越界返回=IN 过滤失效，均 fail-loud 不静默
    if missing or extra:
        raise ValueError(
            f"AS-BOT 绑定的知识库校验失败: 缺失/未启用 {sorted(missing)}，越界返回 {sorted(extra)}，请检查绑定")
    return [by_id[kid] for kid in ids]
