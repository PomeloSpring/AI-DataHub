"""对外 MCP 网关令牌管理 API。

放在 mind 模块而不是 platform：网关本体在 `modules.mind.execution`，管理它属于
同一模块内部依赖；L2 顶层横向 import 是硬禁（`tests/test_layering_contract.py`），
不能为了省事在 platform 侧顶层引执行层。

权限由 `api_permission` 中间件按 `mcp:token` 权限码裁决（`/api/admin/mcp-tokens*`，
该码 `ai_access=none` —— 令牌即身份凭据，绝不开放给 AI）。

签发人 `created_by` 由服务端从会话身份注入，**不取请求体**（护栏 §2）。

对外展示一律给可读名：清单与选项接口都随行返回用户/工作空间/AS-BOT 的 name
（`ui-resource-display` §1/§3 —— 裸 id 当名称是缺陷，前端不得自己拼 `ID:${id}`）。
"""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from backend.common.auth import get_current_user, get_user_by_id
from backend.common.db import execute_query
from backend.modules.mind.execution.external_mcp import (
    ExternalScopeError,
    TokenError,
    create_token,
    exposed_tools,
    list_tokens,
    resolve_profile,
    revoke_token,
)

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(get_current_user)])


# 网关**不设令牌范围档位**：能不能写完全由令牌绑定身份的角色权限码 + AS-BOT 逐工具
# 授权决定（与 Chat 同一把尺）。`tool_scope` 是历史遗留列，不再参与任何裁决。
# 因此请求体**不声明**该字段，且 `extra="forbid"` —— 传了就 422 显式拒收，不做
# “传了没反应”的静默丢弃（no-silent-degradation §1）。
class TokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    user_id: int
    workspace_id: int = 0
    as_bot_key: str = ""
    expires_in_days: Optional[int] = None


class TokenPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int
    workspace_id: int = 0
    as_bot_key: str = ""


# 网关不暴露的组 → 给人看的真实原因（按组给，不笼统说“不提供”）。
# 只列会出现在 `policy.allowed` 里、但不在网关白名单的面。
_GATEWAY_EXCLUDED_REASON = {
    "datahub_workspace": "会话工作区文件/命令执行依赖会话目录归属与人在场，不出网",
    "datahub_assets": "个人资产与磁盘清理不是能力面，不出网",
    "datahub_memory": "用户个人记忆属跨会话私密内容，不出网",
    "datahub_query": "裸 SQL 入口不开放：外部走语义层与预制数据集",
    "datahub_render": "交付形态由客户端自行渲染，不出网",
    "datahub_ask": "外部客户端没有可回答的用户",
    "datahub_skills": "平台内部的技能装载机制，不出网",
}


def _not_exposed_reason(name: str, allowed: set) -> str:
    """授权了但网关不暴露的原因；按组给真实理由，不笼统。"""
    if name not in allowed:
        return "当前身份未授权该工具"
    parts = str(name).split("__")
    server = parts[1] if len(parts) >= 3 else ""
    if server.startswith("external"):
        return "那是本系统当客户端的方向，与网关无关"
    return _GATEWAY_EXCLUDED_REASON.get(
        server, "该工具不在网关白名单内（需人工审定后同批开放）")


def _identity_of(payload) -> dict:
    """请求体 → 令牌身份（仅用于签发前解析，不落库）。"""
    return {"token_id": 0, "user_id": int(payload.user_id or 0),
            "workspace_id": int(payload.workspace_id or 0),
            "as_bot_key": str(payload.as_bot_key or ""),
            "name": str(getattr(payload, "name", "") or "preview")}


def _user_label(row: dict | None) -> str:
    row = row or {}
    return str(row.get("display_name") or row.get("username") or "")


def _lookup(table: str, columns: str, key_col: str, values) -> dict:
    """按主键批量取行（一次 IN 查询；清单行多时不逐行往返）。"""
    keys = [v for v in values if v not in (0, "", None)]
    if not keys:
        return {}
    placeholders = ",".join(["%s"] * len(keys))
    rows = execute_query(
        f"SELECT {columns} FROM {table} WHERE {key_col} IN ({placeholders})", tuple(keys)) or []
    return {row.get(key_col): row for row in rows}


def _decorate(rows: list[dict]) -> list[dict]:
    """给清单行补可读名（用户 / 签发人 / 工作空间 / AS-BOT）；id 保留供排查。"""
    users = _lookup("adh_users", "id, username, display_name", "id",
                    {int(r.get("user_id") or 0) for r in rows}
                    | {int(r.get("created_by") or 0) for r in rows})
    workspaces = _lookup("adh_workspaces", "id, name", "id",
                         {int(r.get("workspace_id") or 0) for r in rows})
    bots = _lookup("adh_as_bots", "as_bot_key, name, display_name", "as_bot_key",
                   {str(r.get("as_bot_key") or "").strip() for r in rows})
    out = []
    for r in rows:
        item = dict(r)
        item["user_name"] = _user_label(users.get(int(r.get("user_id") or 0)))
        item["created_by_name"] = _user_label(users.get(int(r.get("created_by") or 0)))
        item["workspace_name"] = str((workspaces.get(int(r.get("workspace_id") or 0)) or {}).get("name") or "")
        bot = bots.get(str(r.get("as_bot_key") or "").strip()) or {}
        item["as_bot_name"] = str(bot.get("display_name") or bot.get("name") or "")
        out.append(item)
    return out


@router.get("")
def list_mcp_tokens(user: dict = Depends(get_current_user)):
    """令牌清单（不含哈希与明文）；每行带可读名与生效状态。"""
    return {"items": _decorate(list_tokens())}


@router.get("/options")
def mcp_token_options(user: dict = Depends(get_current_user)):
    """签发表单的选项清单：用户 / 工作空间 / AS-BOT，一一律带可读名。

    前端只做选择、不手输 id（`ui-resource-display` §2）；选项直接读资源表，
    不另造第二份真值。工作空间带 `owner_id`/`owner_name`，前端按所选用户收窄
    （网关侧 `authorize_workspace` 只放行属主或 admin）。
    """
    users = execute_query(
        "SELECT id, username, display_name, user_role, status FROM adh_users "
        "ORDER BY username LIMIT 500") or []
    workspaces = execute_query(
        "SELECT id, name, owner_id, is_default FROM adh_workspaces "
        "ORDER BY is_default DESC, name LIMIT 500") or []
    bots = execute_query(
        "SELECT as_bot_key, name, display_name FROM adh_as_bots "
        "WHERE is_active=1 ORDER BY id LIMIT 200") or []
    owners = _lookup("adh_users", "id, username, display_name", "id",
                    {int(w.get("owner_id") or 0) for w in workspaces})
    return {
        "users": [{"id": int(u["id"]), "name": _user_label(u),
                   "role": str(u.get("user_role") or ""),
                   "status": str(u.get("status") or "")} for u in users],
        "workspaces": [{"id": int(w["id"]), "name": str(w.get("name") or ""),
                        "owner_id": int(w.get("owner_id") or 0),
                        "owner_name": _user_label(owners.get(int(w.get("owner_id") or 0)))}
                       for w in workspaces],
        "as_bots": [{"as_bot_key": str(b.get("as_bot_key") or ""),
                     "name": str(b.get("display_name") or b.get("name") or "")} for b in bots],
    }


@router.post("")
def issue_mcp_token(payload: TokenCreate, user: dict = Depends(get_current_user)):
    """签发令牌；明文**只此一次**返回，库里只留哈希。

    先按令牌身份实跑一遍 `resolve_profile`：解析不出能力面（角色没绑 AS-BOT、
    工作空间未授权、角色无数据源授权）就**拒签**，而不是发一枚永远调不通的令牌
    —— 那是把配置缺口推迟到外部客户端首次连接才暴露。
    """
    target = get_user_by_id(int(payload.user_id or 0))
    if not target or target.get("status") != "active":
        raise HTTPException(status_code=400, detail="令牌绑定的用户不存在或已停用")
    identity = _identity_of(payload)
    try:
        resolve_profile(identity)
    except ExternalScopeError as exc:
        raise HTTPException(status_code=400, detail=f"该身份解析不出可用能力，未签发：{exc}") from exc
    try:
        created = create_token(
            name=payload.name, user_id=int(payload.user_id),
            workspace_id=int(payload.workspace_id or 0),
            as_bot_key=payload.as_bot_key,
            expires_in_days=payload.expires_in_days,
            created_by=int(user.get("user_id") or 0))
    except TokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("[external_mcp] 签发令牌 id=%s target_user=%s by=%s",
                created["id"], created["user_id"], user.get("user_id"))
    return created


@router.delete("/{token_id}")
def revoke_mcp_token(token_id: int, user: dict = Depends(get_current_user)):
    """吊销令牌：下一次外部调用即 401（网关每请求实读，不留已撤权的执行窗口）。"""
    if not revoke_token(int(token_id)):
        raise HTTPException(status_code=404, detail="令牌不存在或已吊销")
    logger.info("[external_mcp] 吊销令牌 id=%s by=%s", token_id, user.get("user_id"))
    return {"ok": True}


@router.post("/preview")
def preview_mcp_token(payload: TokenPreview, user: dict = Depends(get_current_user)):
    """签发前预览：该身份实际能拿到哪些工具（与网关 tools/list 同一解析）。"""
    identity = _identity_of(payload)
    try:
        profile = resolve_profile(identity)
    except ExternalScopeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    policy = profile["policy"]
    manifest = policy.manifest()
    exposed = {item["qualified"] for item in exposed_tools(policy)}
    # 平台功能**动作精确名**不是可直接调用的工具（只能经 run_platform_function 派发），
    # 与 prompt_composer / scheduled_analysis 同口径滤掉 —— 否则等于把一批调不了的入口
    # 列进「网关不暴露」，误导人去改授权。
    from backend.modules.mind.execution import function_tools
    allowed = set(policy.allowed)
    return {
        "as_bot_key": manifest.get("as_bot_key"),
        "user_role": profile["context"].user_role,
        "site_labels": profile.get("site_labels") or [],
        "tools": [t for t in manifest["tools"] if t["name"] in exposed],
        # 授权了但网关不暴露的：给可见原因，不静默少给。
        "not_exposed": [
            {"name": t["name"], "reason": _not_exposed_reason(t["name"], allowed)}
            for t in manifest["tools"]
            if t["name"] not in exposed
            and not function_tools.is_action_qualified_name(t["name"])],
        "unavailable_tools": manifest.get("unavailable_tools") or [],
    }
