"""Embed API — 看板嵌入集成应用管理（/api/embed/applications|logs|options）。

Tables: adh_applications, adh_embed_logs
权限：由中间件 adh_perm_registry 的 embed:read / embed:manage 把关；
preview-token 与写接口在路由层另做 role_has_perm_code 纵深校验（防宽 pattern 误放行）。
密钥哈希统一走 backend.common.embed_auth 的 bcrypt，明文仅在创建/轮换响应里返回一次。
"""

import json
import logging
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from backend.common import auth as _auth, crypto, embed_sign
from backend.common import embed_auth
from backend.common.api_permission import role_has_perm_code
from backend.common.db import DBConnection, execute_query

logger = logging.getLogger(__name__)
router = APIRouter()


class ApplicationCreate(BaseModel):
    name: str
    description: str = ""
    enable_chat: bool = False
    allowed_dashboards: Any = None
    allowed_datasets: Any = None
    allowed_tables: Any = None
    rate_limit: int = Field(default=60, ge=1, le=100000)
    rate_limit_per_min: Optional[int] = Field(default=None, ge=1, le=100000)
    bound_role_id: Optional[int] = None
    status: str = "active"
    auth_mode: str = embed_sign.AUTH_MODE_LEGACY


class ApplicationUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    enable_chat: Optional[bool] = None
    allowed_dashboards: Any = None
    allowed_datasets: Any = None
    allowed_tables: Any = None
    rate_limit: Optional[int] = Field(default=None, ge=1, le=100000)
    rate_limit_per_min: Optional[int] = Field(default=None, ge=1, le=100000)
    bound_role_id: Optional[int] = None
    status: Optional[str] = None
    auth_mode: Optional[str] = None


class PreviewTokenRequest(BaseModel):
    dashboard_id: Optional[int] = None


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""


def _require_perm(user: dict, code: str, action: str) -> None:
    if not role_has_perm_code(str(user.get("role") or ""), code):
        raise HTTPException(status_code=403, detail=f"无权{action}（需要 {code} 权限）")


def _normalize_dashboard_ids(value: Any, *, field_name: str = "allowed_dashboards") -> list[int]:
    """接受整数列表或 JSON 数组字符串，归一为正整数列表；非法输入显式 400，不静默丢项。"""
    if value is None:
        return []
    raw = value
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{field_name} 必须是整数列表") from None
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail=f"{field_name} 必须是整数列表")
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            raise HTTPException(status_code=400, detail=f"{field_name} 元素必须是正整数")
        if isinstance(item, int):
            n = item
        elif isinstance(item, str) and item.strip().isdigit():
            n = int(item.strip())
        else:
            raise HTTPException(status_code=400, detail=f"{field_name} 元素必须是正整数")
        if n <= 0:
            raise HTTPException(status_code=400, detail=f"{field_name} 元素必须是正整数")
        if n not in out:
            out.append(n)
    return out


def _normalize_tables(value: Any) -> Optional[str]:
    if value is None:
        return None
    raw = value
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return "[]"
        try:
            raw = json.loads(text)
        except ValueError:
            raise HTTPException(status_code=400, detail="allowed_tables 必须是字符串列表") from None
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="allowed_tables 必须是字符串列表")
    return json.dumps([str(x) for x in raw if str(x).strip()], ensure_ascii=False)


def _validate_bound_role(bound_role_id: Optional[int]) -> Optional[int]:
    if bound_role_id is None:
        return None
    if isinstance(bound_role_id, bool) or int(bound_role_id) <= 0:
        raise HTTPException(status_code=400, detail="绑定的嵌入角色无效")
    rid = int(bound_role_id)
    live = execute_query(
        "SELECT id, is_active FROM adh_roles WHERE id = %s", (rid,), fetchone=True)
    if not live or int(live.get("is_active") or 0) != 1:
        raise HTTPException(status_code=400, detail="绑定的角色不存在或已停用")
    return rid


def _validate_dashboards_exist(dash_ids: list[int]) -> None:
    if not dash_ids:
        return
    placeholders = ",".join(["%s"] * len(dash_ids))
    rows = execute_query(f"SELECT id FROM adh_dashboards WHERE id IN ({placeholders})", tuple(dash_ids))
    found = {int(r["id"]) for r in (rows or [])}
    missing = [d for d in dash_ids if d not in found]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"部分所选看板不存在或已删除（{len(missing)} 个），请重新选择看板")


def _validate_datasets_exist(dataset_ids: list[int]) -> None:
    if not dataset_ids:
        return
    placeholders = ",".join(["%s"] * len(dataset_ids))
    rows = execute_query(f"SELECT id FROM adh_datasets WHERE id IN ({placeholders})", tuple(dataset_ids))
    found = {int(r["id"]) for r in (rows or [])}
    missing = [d for d in dataset_ids if d not in found]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"部分所选数据集不存在或已删除（{len(missing)} 个），请重新选择数据集")


def _validate_status(status: Optional[str]) -> Optional[str]:
    if status is None:
        return None
    if status not in ("active", "disabled"):
        raise HTTPException(status_code=400, detail="status 仅支持 active / disabled")
    return status


def _validate_auth_mode(mode: Optional[str]) -> Optional[str]:
    if mode is None:
        return None
    if mode not in embed_sign.AUTH_MODES:
        raise HTTPException(status_code=400, detail="auth_mode 仅支持 key_legacy（裸Key换token）/ hmac（后端签名）")
    return mode


def _format_app_row(r: dict) -> dict:
    out = dict(r)
    out["enable_chat"] = bool(out.get("enable_chat"))
    out["allowed_dashboards"] = embed_auth.parse_allowed_dashboards(out.get("allowed_dashboards"))
    out["allowed_datasets"] = embed_auth.parse_allowed_dashboards(out.get("allowed_datasets"))
    raw_tables = out.get("allowed_tables")
    try:
        tables = json.loads(raw_tables) if isinstance(raw_tables, str) and raw_tables.strip() else (raw_tables or [])
    except ValueError:
        tables = []
    out["allowed_tables"] = tables if isinstance(tables, list) else []
    if out.get("rate_limit_per_min") is None:
        out["rate_limit_per_min"] = out.get("rate_limit") or 60
    bname = (out.get("bound_role_display") or out.get("bound_role_key") or "").strip()
    out["bound_role_id"] = int(out["bound_role_id"]) if out.get("bound_role_id") else None
    out["bound_role_name"] = bname if out.get("bound_role_id") else ""
    out["bound_role_inactive"] = bool(
        out.get("bound_role_id")
        and (not out.get("bound_role_key") or int(out.get("bound_role_active") or 0) != 1))
    out.pop("bound_role_key", None)
    out.pop("bound_role_display", None)
    out.pop("bound_role_active", None)
    out.pop("app_key_hash", None)
    secret_enc = out.pop("app_secret_enc", None)
    out["has_app_secret"] = bool(out.get("has_app_secret") or secret_enc)
    out["auth_mode"] = out.get("auth_mode") or embed_sign.AUTH_MODE_LEGACY
    out["app_key_id"] = out.get("app_key_id") or None
    for ts in ("last_used_at", "created_at", "updated_at"):
        out[ts] = _iso(out.get(ts))
    return out


def _app_select_rows(where: str = "", params: tuple = ()) -> list[dict]:
    with DBConnection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT a.id, a.name, a.description, a.status, a.enable_chat, "
                f"a.allowed_dashboards, a.allowed_datasets, a.allowed_tables, a.rate_limit, a.rate_limit_per_min, "
                f"a.auth_mode, a.app_key_id, "
                f"(CASE WHEN a.app_secret_enc IS NOT NULL AND a.app_secret_enc <> '' THEN 1 ELSE 0 END) AS has_app_secret, "
                f"a.bound_role_id, a.last_used_at, a.created_at, a.updated_at, "
                f"r.name AS bound_role_key, r.display_name AS bound_role_display, r.is_active AS bound_role_active "
                f"FROM adh_applications a LEFT JOIN adh_roles r ON r.id = a.bound_role_id "
                f"{where} ORDER BY a.created_at DESC, a.id DESC", params)
            return [_format_app_row(r) for r in cur.fetchall()]


@router.get("/applications")
def list_applications(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    search: str = "",
):
    """分页列出集成应用（不返回 key/hash；allowed_dashboards 为整数数组）。"""
    conditions, params = [], []
    if search.strip():
        conditions.append("a.name LIKE %s")
        params.append(f"%{search.strip()}%")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with DBConnection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS total FROM adh_applications a {where}", tuple(params))
            total = int(cur.fetchone()["total"])
    with DBConnection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT a.id, a.name, a.description, a.status, a.enable_chat, "
                f"a.allowed_dashboards, a.allowed_datasets, a.allowed_tables, a.rate_limit, a.rate_limit_per_min, "
                f"a.auth_mode, a.app_key_id, "
                f"(CASE WHEN a.app_secret_enc IS NOT NULL AND a.app_secret_enc <> '' THEN 1 ELSE 0 END) AS has_app_secret, "
                f"a.bound_role_id, a.last_used_at, a.created_at, a.updated_at, "
                f"r.name AS bound_role_key, r.display_name AS bound_role_display, r.is_active AS bound_role_active "
                f"FROM adh_applications a LEFT JOIN adh_roles r ON r.id = a.bound_role_id "
                f"{where} ORDER BY a.created_at DESC, a.id DESC LIMIT %s OFFSET %s",
                tuple(params) + (size, (page - 1) * size))
            items = [_format_app_row(r) for r in cur.fetchall()]
    return {"items": items, "total": total, "page": page, "size": size, "page_size": size}


@router.get("/applications/{app_id}")
def get_application(app_id: int):
    rows = _app_select_rows("WHERE a.id = %s", (app_id,))
    if not rows:
        raise HTTPException(status_code=404, detail="应用不存在")
    return rows[0]


@router.post("/applications")
def create_application(req: ApplicationCreate, request: Request, user: dict = Depends(_auth.get_current_user)):
    _require_perm(user, "embed:manage", "创建嵌入应用")
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="应用名称不能为空")
    dup = execute_query("SELECT id FROM adh_applications WHERE name = %s LIMIT 1", (name,), fetchone=True)
    if dup:
        raise HTTPException(status_code=400, detail="同名应用已存在，请使用可区分的应用名称")
    status = _validate_status(req.status)
    bound_rid = _validate_bound_role(req.bound_role_id)
    dash_ids = _normalize_dashboard_ids(req.allowed_dashboards)
    _validate_dashboards_exist(dash_ids)
    ds_ids = _normalize_dashboard_ids(req.allowed_datasets, field_name="allowed_datasets")
    _validate_datasets_exist(ds_ids)
    tables_json = _normalize_tables(req.allowed_tables)
    per_min = int(req.rate_limit_per_min or req.rate_limit)

    auth_mode = _validate_auth_mode(req.auth_mode) or embed_sign.AUTH_MODE_LEGACY
    api_key = embed_auth.generate_api_key()
    key_hash = embed_auth.hash_api_key(api_key)
    key_prefix = embed_sign.app_key_prefix_of(api_key)
    app_key_id = embed_sign.generate_app_key_id()
    app_secret = embed_sign.generate_app_secret() if auth_mode == embed_sign.AUTH_MODE_HMAC else None
    secret_enc = crypto.encrypt_password(app_secret) if app_secret else None
    now = _now()
    from backend.common.db import execute_insert
    try:
        app_id = int(execute_insert(
            "INSERT INTO adh_applications "
            "(name, app_key_hash, app_key_id, app_key_prefix, app_secret_enc, auth_mode, "
            "status, enable_chat, allowed_dashboards, allowed_datasets, allowed_tables, "
            "rate_limit, rate_limit_per_min, bound_role_id, description, created_by, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (name, key_hash, app_key_id, key_prefix, secret_enc, auth_mode,
             status, 1 if req.enable_chat else 0,
             json.dumps(dash_ids, ensure_ascii=False), json.dumps(ds_ids, ensure_ascii=False), tables_json,
             req.rate_limit, per_min, bound_rid, req.description or "",
             int(user.get("user_id") or 0), now, now),
        ) or 0)
    except Exception as e:
        logger.error("Create application failed: %s", e)
        raise HTTPException(status_code=500, detail="创建应用失败，请稍后重试") from e
    if not app_id:
        raise HTTPException(status_code=500, detail="创建应用失败：未返回应用标识")
    embed_auth.log_embed_action(
        app_id, user.get("user_id"), user.get("username") or "", "create_application",
        detail=f"创建嵌入应用「{name}」（认证模式 {auth_mode}），授权看板 {len(dash_ids)} 个、API 数据集 {len(ds_ids)} 个",
        ip_address=_ip(request), status="success")
    resp = {
        "id": app_id, "api_key": api_key, "app_key": api_key,
        "app_key_id": app_key_id, "auth_mode": auth_mode, "success": True,
    }
    if app_secret:
        resp["app_secret"] = app_secret
    return resp


@router.put("/applications/{app_id}")
def update_application(app_id: int, req: ApplicationUpdate, request: Request,
                       user: dict = Depends(_auth.get_current_user)):
    _require_perm(user, "embed:manage", "修改嵌入应用")
    existing = embed_auth.get_app_by_id(app_id)
    if not existing:
        raise HTTPException(status_code=404, detail="应用不存在")

    fields_set = getattr(req, "model_fields_set", None) or req.__fields_set__
    updates, params, changed_names = [], [], []
    if req.name is not None:
        name = req.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="应用名称不能为空")
        dup = execute_query("SELECT id FROM adh_applications WHERE name = %s AND id <> %s LIMIT 1",
                            (name, app_id), fetchone=True)
        if dup:
            raise HTTPException(status_code=400, detail="同名应用已存在，请使用可区分的应用名称")
        updates.append("name = %s"); params.append(name); changed_names.append("应用名称")
    if req.description is not None:
        updates.append("description = %s"); params.append(req.description); changed_names.append("描述")
    if req.enable_chat is not None:
        updates.append("enable_chat = %s"); params.append(1 if req.enable_chat else 0); changed_names.append("对话开关")
    if "allowed_dashboards" in fields_set and req.allowed_dashboards is not None:
        dash_ids = _normalize_dashboard_ids(req.allowed_dashboards)
        _validate_dashboards_exist(dash_ids)
        updates.append("allowed_dashboards = %s")
        params.append(json.dumps(dash_ids, ensure_ascii=False))
        changed_names.append(f"允许看板（{len(dash_ids)} 个）")
    elif "allowed_dashboards" in fields_set and req.allowed_dashboards is None:
        updates.append("allowed_dashboards = %s"); params.append("[]"); changed_names.append("允许看板（清空）")
    if "allowed_datasets" in fields_set and req.allowed_datasets is not None:
        ds_ids = _normalize_dashboard_ids(req.allowed_datasets, field_name="allowed_datasets")
        _validate_datasets_exist(ds_ids)
        updates.append("allowed_datasets = %s")
        params.append(json.dumps(ds_ids, ensure_ascii=False))
        changed_names.append(f"API 数据集（{len(ds_ids)} 个）")
    elif "allowed_datasets" in fields_set and req.allowed_datasets is None:
        updates.append("allowed_datasets = %s"); params.append("[]"); changed_names.append("API 数据集（清空）")
    if req.allowed_tables is not None:
        updates.append("allowed_tables = %s"); params.append(_normalize_tables(req.allowed_tables)); changed_names.append("表范围")
    if req.rate_limit is not None:
        updates.append("rate_limit = %s"); params.append(req.rate_limit); changed_names.append("限流")
        if req.rate_limit_per_min is None:
            updates.append("rate_limit_per_min = %s"); params.append(req.rate_limit)
    if req.rate_limit_per_min is not None:
        updates.append("rate_limit_per_min = %s"); params.append(req.rate_limit_per_min)
        if req.rate_limit is None:
            updates.append("rate_limit = %s"); params.append(req.rate_limit_per_min)
        changed_names.append("每分钟限流")
    if "bound_role_id" in fields_set:
        updates.append("bound_role_id = %s")
        params.append(_validate_bound_role(req.bound_role_id))
        changed_names.append("绑定角色")
    if req.status is not None:
        updates.append("status = %s"); params.append(_validate_status(req.status)); changed_names.append("启停状态")

    new_secret = None
    effective_auth_mode = str(existing.get("auth_mode") or embed_sign.AUTH_MODE_LEGACY)
    if "auth_mode" in fields_set and req.auth_mode is not None:
        mode = _validate_auth_mode(req.auth_mode)
        effective_auth_mode = mode or embed_sign.AUTH_MODE_LEGACY
        updates.append("auth_mode = %s"); params.append(effective_auth_mode)
        changed_names.append(f"认证模式（{effective_auth_mode}）")

    key_id = str(existing.get("app_key_id") or "")
    if not key_id:
        key_id = embed_sign.generate_app_key_id()
        updates.append("app_key_id = %s"); params.append(key_id)

    if effective_auth_mode == embed_sign.AUTH_MODE_HMAC and not existing.get("app_secret_enc"):
        # 首次切到后端签名模式时自动生成 App Secret，仅本次响应返回一次
        new_secret = embed_sign.generate_app_secret()
        updates.append("app_secret_enc = %s"); params.append(crypto.encrypt_password(new_secret))
        changed_names.append("生成后端签名 App Secret")

    if updates:
        updates.append("updated_at = %s"); params.append(_now()); params.append(app_id)
        from backend.common.db import execute_write
        execute_write(f"UPDATE adh_applications SET {', '.join(updates)} WHERE id = %s", tuple(params))
    embed_auth.log_embed_action(
        app_id, user.get("user_id"), user.get("username") or "", "update_application",
        detail=f"修改嵌入应用「{req.name or existing.get('name') or ''}」：" + ("、".join(changed_names) or "无字段变更"),
        ip_address=_ip(request), status="success")
    resp: dict[str, Any] = {"success": True, "auth_mode": effective_auth_mode, "app_key_id": key_id}
    if new_secret:
        resp["app_secret"] = new_secret
    return resp


@router.delete("/applications/{app_id}")
def delete_application(app_id: int, request: Request, user: dict = Depends(_auth.get_current_user)):
    _require_perm(user, "embed:manage", "删除嵌入应用")
    existing = embed_auth.get_app_by_id(app_id)
    if not existing:
        raise HTTPException(status_code=404, detail="应用不存在")
    from backend.common.db import execute_write
    execute_write("DELETE FROM adh_applications WHERE id = %s", (app_id,))
    embed_auth.log_embed_action(
        app_id, user.get("user_id"), user.get("username") or "", "delete_application",
        detail=f"删除嵌入应用「{existing.get('name') or ''}」",
        ip_address=_ip(request), status="success")
    return {"success": True}


@router.post("/applications/{app_id}/rotate-key")
def rotate_application_key(app_id: int, request: Request, user: dict = Depends(_auth.get_current_user)):
    _require_perm(user, "embed:manage", "轮换应用密钥")
    existing = embed_auth.get_app_by_id(app_id)
    if not existing:
        raise HTTPException(status_code=404, detail="应用不存在")
    mode = str(existing.get("auth_mode") or embed_sign.AUTH_MODE_LEGACY)
    key_id = str(existing.get("app_key_id") or "") or embed_sign.generate_app_key_id()
    from backend.common.db import execute_write
    if mode == embed_sign.AUTH_MODE_HMAC:
        new_secret = embed_sign.generate_app_secret()
        execute_write(
            "UPDATE adh_applications SET app_secret_enc = %s, app_key_id = %s, updated_at = %s WHERE id = %s",
            (crypto.encrypt_password(new_secret), key_id, _now(), app_id))
        embed_auth.log_embed_action(
            app_id, user.get("user_id"), user.get("username") or "", "rotate_key",
            detail=f"轮换嵌入应用「{existing.get('name') or ''}」的后端签名 App Secret",
            ip_address=_ip(request), status="success")
        return {"app_key_id": key_id, "app_secret": new_secret, "auth_mode": mode, "success": True}

    new_key = embed_auth.generate_api_key()
    execute_write(
        "UPDATE adh_applications SET app_key_hash = %s, app_key_prefix = %s, app_key_id = %s, updated_at = %s WHERE id = %s",
        (embed_auth.hash_api_key(new_key), embed_sign.app_key_prefix_of(new_key), key_id, _now(), app_id))
    embed_auth.log_embed_action(
        app_id, user.get("user_id"), user.get("username") or "", "rotate_key",
        detail=f"轮换嵌入应用「{existing.get('name') or ''}」的 App Key",
        ip_address=_ip(request), status="success")
    return {"api_key": new_key, "app_key": new_key, "app_key_id": key_id, "auth_mode": mode, "success": True}


@router.post("/applications/{app_id}/preview-token")
def issue_preview_token(app_id: int, req: Optional[PreviewTokenRequest] = None,
                        request: Request = None, user: dict = Depends(_auth.get_current_user)):
    """签发站内预览用短时嵌入令牌（不向浏览器暴露 App Key）。需 embed:manage。"""
    _require_perm(user, "embed:manage", "签发嵌入预览令牌")
    app = embed_auth.get_app_by_id(app_id)
    if not app:
        raise HTTPException(status_code=404, detail="应用不存在")
    if app.get("status") != "active":
        raise HTTPException(status_code=400, detail="应用当前未启用，请先启用应用并配置绑定角色后再预览")
    from backend.core.role_service import role_service
    bound_rid = int(app.get("bound_role_id") or 0)
    live = execute_query(
        "SELECT id, is_active FROM adh_roles WHERE id = %s", (bound_rid,), fetchone=True) if bound_rid > 0 else None
    if not live or int(live.get("is_active") or 0) != 1:
        raise HTTPException(status_code=400, detail="应用未配置有效且启用中的绑定角色，请先配置绑定角色")
    allowed = embed_auth.parse_allowed_dashboards(app.get("allowed_dashboards"))
    if not allowed:
        raise HTTPException(status_code=400, detail="应用尚未配置允许嵌入的看板，请先勾选看板")

    # 预览与运行时同一口径：角色可见性严格按 adh_role_dashboard_access 裁决，绑定 admin 角色也不旁路
    with role_service.bound_role_context(bound_rid):
        role_visible = {int(d) for d in role_service.get_user_allowed_dashboards(-bound_rid)}
    dash_id = int(req.dashboard_id) if (req and req.dashboard_id) else 0
    if dash_id:
        if dash_id not in allowed:
            raise HTTPException(status_code=403, detail="所选预览看板不在该应用允许嵌入的看板范围内")
        if dash_id not in role_visible:
            raise HTTPException(status_code=403, detail="绑定角色对该预览看板无查看权限，请调整角色看板授权")
    else:
        visible = [d for d in allowed if d in role_visible]
        if not visible:
            raise HTTPException(status_code=403, detail="绑定角色对应用内全部授权看板均无查看权限，请检查角色看板授权")
        dash_id = visible[0]

    access, expires_at = embed_auth.create_embed_access_token(
        app["id"], None, preview=True, role_id=bound_rid)
    refresh, _ = embed_auth.create_embed_refresh_token(app["id"], None, preview=True, role_id=bound_rid)
    embed_auth.log_embed_action(
        app["id"], user.get("user_id"), user.get("username") or "", "preview_token",
        detail=f"签发嵌入预览令牌（应用「{app.get('name') or ''}」，看板「{_dashboard_name(dash_id)}」）",
        ip_address=_ip(request) if request else "", status="success")
    return {
        "embed_access_token": access,
        "embed_refresh_token": refresh,
        "expires_in": int((expires_at - datetime.utcnow()).total_seconds()),
        "dashboard_id": dash_id,
        "expires_at": expires_at.isoformat(),
    }


def _dashboard_name(dashboard_id: int) -> str:
    row = execute_query("SELECT name FROM adh_dashboards WHERE id = %s", (dashboard_id,), fetchone=True)
    return str(row.get("name") or "") if row else "看板已删除"


@router.get("/options/dashboards")
def option_dashboards():
    """管理页看板选择框候选：{id, name, workspace_name}（名称显示，选择用 id）。"""
    rows = execute_query(
        "SELECT d.id, d.name, w.name AS workspace_name "
        "FROM adh_dashboards d LEFT JOIN adh_workspaces w ON w.id = d.workspace_id "
        "ORDER BY d.updated_at DESC, d.id DESC")
    return {"items": [{"id": int(r["id"]), "name": r.get("name") or "",
                       "workspace_name": r.get("workspace_name") or ""} for r in rows or []]}


@router.get("/options/datasets")
def option_datasets():
    """管理页 API 数据集选择框候选：active 数据集的 {id, name, description, visibility}。"""
    rows = execute_query(
        "SELECT id, name, description, visibility FROM adh_datasets "
        "WHERE status = 'active' ORDER BY updated_at DESC, id DESC") or []
    return {"items": [{
        "id": int(r["id"]), "name": r.get("name") or "",
        "description": r.get("description") or "",
        "visibility": r.get("visibility") or "",
    } for r in rows]}


@router.get("/options/roles")
def option_roles():
    """管理页绑定角色选择框候选：全部角色（含停用标记，供回显标注），返回可读名称。"""
    rows = execute_query(
        "SELECT id, name, display_name, is_active FROM adh_roles "
        "ORDER BY is_system DESC, name") or []
    out = []
    for r in rows:
        name = r.get("name") or ""
        dname = (r.get("display_name") or "").strip() or name
        out.append({"id": int(r["id"]), "name": name, "display_name": dname,
                    "is_active": bool(r.get("is_active"))})
    return {"items": out}


@router.get("/options/users")
def option_users():
    """管理页绑定用户选择框候选：仅 active 用户，返回可读名称与角色。"""
    rows = execute_query(
        "SELECT id, username, display_name, user_role FROM adh_users "
        "WHERE status = 'active' ORDER BY username")
    out = []
    for r in rows or []:
        uname = r.get("username") or ""
        dname = (r.get("display_name") or "").strip()
        out.append({"id": int(r["id"]), "username": uname,
                    "display_name": dname or uname, "role": r.get("user_role") or ""})
    return {"items": out}


@router.get("/logs")
def list_embed_logs(
    app_id: Optional[int] = Query(None),
    status: str = Query(""),
    page: int = Query(1, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=200),
    size: Optional[int] = Query(None, ge=1, le=200),
):
    """访问日志：关联应用名，返回事件可读说明与结果/原因，不裸显 id。"""
    ps = page_size or size or 50
    conditions, params = [], []
    if app_id:
        conditions.append("l.app_id = %s")
        params.append(app_id)
    if status.strip():
        conditions.append("l.status = %s")
        params.append(status.strip())
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) as total FROM adh_embed_logs l {where}", tuple(params))
                total = cur.fetchone()["total"]
                cur.execute(
                    f"SELECT l.id, l.app_id, a.name AS app_name, l.user_name, l.action, l.detail, "
                    f"l.status, l.error_message, l.created_at "
                    f"FROM adh_embed_logs l LEFT JOIN adh_applications a ON a.id = l.app_id "
                    f"{where} ORDER BY l.created_at DESC, l.id DESC LIMIT %s OFFSET %s",
                    tuple(params) + (ps, (page - 1) * ps),
                )
                rows = cur.fetchall()
                for r in rows:
                    r["created_at"] = _iso(r.get("created_at"))
        return {"total": total, "page": page, "page_size": ps, "items": rows}
    except Exception as e:
        logger.error("List embed logs failed: %s", e)
        raise HTTPException(status_code=500, detail="查询嵌入访问日志失败，请稍后重试") from e
