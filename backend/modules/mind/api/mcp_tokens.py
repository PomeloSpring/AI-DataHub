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
from pydantic import BaseModel

from backend.common.auth import get_current_user, get_user_by_id
from backend.common.db import execute_query
from backend.modules.mind.execution.external_mcp import (
    ExternalScopeError,
    SCOPE_READONLY,
    TokenError,
    create_token,
    exposed_tools,
    list_tokens,
    resolve_profile,
    revoke_token,
)

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(get_current_user)])


class TokenCreate(BaseModel):
    name: str
    user_id: int
    workspace_id: int = 0
    as_bot_key: str = ""
    tool_scope: str = "readonly"
    expires_in_days: Optional[int] = None


class TokenPreview(BaseModel):
    user_id: int
    workspace_id: int = 0
    as_bot_key: str = ""
    tool_scope: str = "readonly"


def _scope_of(payload) -> str:
    """令牌范围校验：网关只给查询/检索，`full` 显式拒（不静默降级成 readonly）。"""
    scope = str(getattr(payload, "tool_scope", "") or SCOPE_READONLY)
    if scope != SCOPE_READONLY:
        raise HTTPException(
            status_code=400,
            detail="网关只提供查询与检索能力（不开放写动作），令牌范围只能是只读（readonly）")
    return scope


def _identity_of(payload, tool_scope: str) -> dict:
    """请求体 → 令牌身份（仅用于签发前解析，不落库）。"""
    return {"token_id": 0, "user_id": int(payload.user_id or 0),
            "workspace_id": int(payload.workspace_id or 0),
            "as_bot_key": str(payload.as_bot_key or ""),
            "tool_scope": tool_scope,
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
    scope = _scope_of(payload)
    identity = _identity_of(payload, scope)
    try:
        resolve_profile(identity)
    except ExternalScopeError as exc:
        raise HTTPException(status_code=400, detail=f"该身份解析不出可用能力，未签发：{exc}") from exc
    try:
        created = create_token(
            name=payload.name, user_id=int(payload.user_id),
            workspace_id=int(payload.workspace_id or 0),
            as_bot_key=payload.as_bot_key, tool_scope=scope,
            expires_in_days=payload.expires_in_days,
            created_by=int(user.get("user_id") or 0))
    except TokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("[external_mcp] 签发令牌 id=%s target_user=%s scope=%s by=%s",
                created["id"], created["user_id"], created["tool_scope"], user.get("user_id"))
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
    scope = _scope_of(payload)
    identity = _identity_of(payload, scope)
    try:
        profile = resolve_profile(identity)
    except ExternalScopeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    policy = profile["policy"]
    manifest = policy.manifest()
    exposed = {item["qualified"] for item in exposed_tools(policy, scope)}
    return {
        "as_bot_key": manifest.get("as_bot_key"),
        "user_role": profile["context"].user_role,
        "tool_scope": scope,
        "site_labels": profile.get("site_labels") or [],
        "tools": [t for t in manifest["tools"] if t["name"] in exposed],
        # 授权了但网关不暴露的：给可见原因，不静默少给。
        "not_exposed": [
            {"name": t["name"],
             "reason": ("网关只提供查询与检索能力（不暴露工作空间、AI 层与写动作）"
                        if t["name"] in policy.allowed
                        else "当前身份未授权该工具")}
            for t in manifest["tools"] if t["name"] not in exposed],
        "unavailable_tools": manifest.get("unavailable_tools") or [],
    }
