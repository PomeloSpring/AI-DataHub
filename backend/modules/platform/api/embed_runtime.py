"""看板嵌入运行时 API（挂 /api/embed）。

端点：
- POST /auth/verify、POST /auth/refresh：公开路由（中间件 _PUBLIC_ROUTES），bcrypt 验 App Key /
  refresh token，app active + 绑定角色 active（fail-closed，绝不回退 user_id=0/admin），按 app_id
  限流并写 adh_embed_logs。
- GET /dashboards、GET /dashboards/{dashboard_id}、
  POST /dashboards/{id}/charts/{chart_id}/refresh：仅接受中间件校验通过的 embed_access 身份
  （request.state.current_user.embed_app_id），看板须在 allowed_dashboards 内且对绑定角色可见
  （绑定 admin 角色也不走看板/数据集可见性旁路）。
  取数走 chart_service.refresh_chart（治理入口、敏感基线/RLS/列脱敏/并发闸门/审计全生效，
  persist_cache=False 不污染站内缓存），响应剥除 SQL/内部标识（护栏 §7）。
- GET /datasets、POST /datasets/{dataset_id}/query：面向不嵌 iframe 的外部调用方，
  只回授权数据集的查询结果（columns/rows/total/paging/truncated/field_formats 等），
  图表渲染由调用方自行实现。双重裁决：数据集须在应用 allowed_datasets 白名单内，
  且对绑定角色可见（dataset_service.dataset_visible_to，与列表/取数同一裁决函数）；
  取数走 dataset_service.query_dataset（行级 scope/RLS/敏感脱敏/并发闸门/审计全生效），
  不接受调用方递交 SQL、datasource_id、user_id 或未知参数键。
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from backend.common import auth as _auth
from backend.common import embed_auth, embed_sign
from backend.common.db import execute_query
from backend.core import viz_query_pool
from backend.core.role_service import role_service
from backend.modules.viz.services.dashboard_service import (
    chart_service,
    dashboard_service,
)
from backend.modules.viz.services import dataset_service
from backend.modules.viz.services.dataset_service import _EXEC_FAIL_HINT

logger = logging.getLogger(__name__)
router = APIRouter()


# ── 进程内滑动窗口限流（按 app_id；verify 失败另按来源 IP 防爆破）────────────
class _SlidingWindowLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}
        self._last_gc = 0.0

    def allow(self, key: str, limit: int, window_sec: float = 60.0) -> bool:
        now = time.time()
        limit = max(1, int(limit))
        with self._lock:
            if now - self._last_gc > 120:
                cutoff = now - 120
                stale = [k for k, ts in self._hits.items() if not ts or ts[-1] < cutoff]
                for k in stale:
                    self._hits.pop(k, None)
                self._last_gc = now
            arr = [t for t in self._hits.get(key, []) if now - t < window_sec]
            if len(arr) >= limit:
                self._hits[key] = arr
                return False
            arr.append(now)
            self._hits[key] = arr
            return True

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = _SlidingWindowLimiter()
VERIFY_FAIL_IP_LIMIT = 30


def _err(status_code: int, code: str, message: str, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(status_code=status_code,
                        content={"detail": message, "code": code},
                        headers=headers or {})


def _ok_tokens(app_id: int, bound_rid: int, ttl_minutes: int = embed_auth.EMBED_ACCESS_TTL_MINUTES,
               preview: bool = False) -> dict:
    access, expires_at = embed_auth.create_embed_access_token(
        app_id, None, ttl_minutes, preview=preview, role_id=bound_rid)
    refresh, _ = embed_auth.create_embed_refresh_token(
        app_id, None, preview=preview, role_id=bound_rid)
    embed_auth.update_last_used(app_id)
    return {
        "embed_access_token": access,
        "embed_refresh_token": refresh,
        "expires_in": int((expires_at - datetime.utcnow()).total_seconds()),
        "expires_at": expires_at.isoformat() + "Z",
        # 兼容旧 sdk/api-client.ts 字段（同一份 access token，不额外签发）
        "embed_token": access,
    }


def _app_rate_limit(app: dict) -> int:
    try:
        val = int(app.get("rate_limit_per_min") or app.get("rate_limit") or 60)
    except (TypeError, ValueError):
        val = 60
    return max(1, min(val, 100000))


def _data_rate_limit(app: dict) -> int:
    """看板/图表数据刷新的独立限流桶：一板几十张图一次刷新即几十次请求，不挤占 60 次/分的认证桶。"""
    return max(600, _app_rate_limit(app) * 10)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def _get_role_row(role_id: int) -> Optional[dict]:
    return execute_query(
        "SELECT id, name, display_name, is_active FROM adh_roles WHERE id = %s",
        (int(role_id),), fetchone=True)


def _role_log_uid(rid: Optional[int]) -> str:
    return f"role:{int(rid)}" if rid else ""


def _check_active_app_and_role(app: dict, role_hint: int = 0) -> tuple[Optional[int], str, str, Optional[JSONResponse]]:
    """校验应用 active 且 bound_role 为有效 active 角色。返回 (rid, role_key, role_label, error_response)。"""
    if not app or app.get("status") != "active":
        return None, "", "", _err(401, "app_disabled", "嵌入应用不存在或已停用")
    bound_rid = int(app.get("bound_role_id") or 0)
    if bound_rid <= 0:
        return None, "", "", _err(403, "forbidden", "应用尚未配置绑定的角色，请先在「看板嵌入」页面配置")
    if role_hint and int(role_hint) != bound_rid:
        return None, "", "", _err(401, "forbidden", "应用绑定角色已变更，请重新获取令牌")
    live = _get_role_row(bound_rid)
    if not live or int(live.get("is_active") or 0) != 1:
        return None, "", "", _err(403, "forbidden", "绑定的角色不存在或已停用")
    role_key = str(live.get("name") or "")
    role_label = (str(live.get("display_name") or "").strip() or role_key)
    return bound_rid, role_key, role_label, None


class VerifyRequest(BaseModel):
    api_key: str = ""
    # 旧 SDK 会附带 user_id/user_name：仅作兼容忽略，绝不作为身份来源（身份只取应用 bound_role_id）
    user_id: Optional[str] = None
    user_name: Optional[str] = None


class RefreshRequest(BaseModel):
    refresh_token: Optional[str] = None
    embed_token: Optional[str] = None


class GrantTokenRequest(BaseModel):
    # 未声明字段（如 user_id / uid / external_user）显式 422：身份恒为应用 bound_role_id
    model_config = ConfigDict(extra="forbid")

    dashboard_id: Optional[int] = Field(default=None, gt=0)
    dashboard_ids: Optional[list[int]] = None
    dataset_ids: Optional[list[int]] = None
    locked_params: Optional[dict] = None
    locked_args: Optional[dict] = None
    ttl_seconds: Optional[int] = Field(default=None, ge=60, le=900)


class IntrospectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(..., min_length=1, max_length=8192)


class EmbedChartRefreshRequest(BaseModel):
    params: Optional[dict] = Field(default=None)
    page_size: Optional[int] = Field(default=None, ge=1, le=100)
    page_num: Optional[int] = Field(default=None, ge=1)


class EmbedDatasetQueryRequest(BaseModel):
    # 未声明的顶层字段（如 user_id/sql）显式 422 拒绝，不静默丢弃（no-silent-degradation）
    model_config = ConfigDict(extra="forbid")

    params: Optional[dict] = Field(default=None)
    page_size: Optional[int] = Field(default=None, ge=1, le=100)
    page_num: Optional[int] = Field(default=None, ge=1)


@router.post("/auth/verify")
def verify_api_key(req: VerifyRequest, request: Request):
    ip = _client_ip(request)
    app = embed_auth.find_app_by_api_key((req.api_key or "").strip(), include_disabled=True)
    if not app:
        # 防暴力枚举 App Key：单 IP 每分钟失败超过阈值后显式 429
        if not limiter.allow(f"verify_fail_ip:{ip}", VERIFY_FAIL_IP_LIMIT):
            return _err(429, "rate_limited", "尝试过于频繁，请稍后重试")
        embed_auth.log_embed_action(
            0, "", "", "auth_verify", detail="App Key 校验失败：未匹配任何集成应用",
            ip_address=ip, status="failed", error_message="forbidden")
        return _err(401, "forbidden", "无效的 App Key")

    app_id = int(app["id"])
    if not limiter.allow(f"app:{app_id}", _app_rate_limit(app)):
        embed_auth.log_embed_action(
            app_id, "", "", "auth_verify", detail=f"应用「{app.get('name') or ''}」认证触发限流",
            ip_address=ip, status="failed", error_message="rate_limited")
        return _err(429, "rate_limited", "认证请求超过每分钟限流上限，请稍后重试")

    if str(app.get("auth_mode") or embed_sign.AUTH_MODE_LEGACY) == embed_sign.AUTH_MODE_HMAC:
        embed_auth.log_embed_action(
            app_id, "", "", "auth_verify", detail=f"应用「{app.get('name') or ''}」已启用后端 HMAC 签名模式，拒绝裸 App Key 换令牌",
            ip_address=ip, status="failed", error_message="auth_mode_mismatch")
        return _err(403, "auth_mode_mismatch",
                    "该应用已启用后端 HMAC 签名认证，裸 App Key 换令牌已关闭；请由集成方后端签名调用 POST /api/embed/auth/token")

    if app.get("status") != "active":
        embed_auth.log_embed_action(
            app_id, "", "", "auth_verify", detail=f"应用「{app.get('name') or ''}」已停用，拒绝认证",
            ip_address=ip, status="failed", error_message="app_disabled")
        return _err(401, "app_disabled", "嵌入应用已停用，请联系管理员启用")

    rid, _rkey, rlabel, err_resp = _check_active_app_and_role(app)
    if err_resp is not None:
        code = json.loads(err_resp.body).get("code", "forbidden")
        embed_auth.log_embed_action(
            app_id, _role_log_uid(rid), rlabel, "auth_verify",
            detail=f"应用「{app.get('name') or ''}」认证失败：{json.loads(err_resp.body).get('detail')}",
            ip_address=ip, status="failed", error_message=code)
        return err_resp

    data = _ok_tokens(app_id, rid)
    embed_auth.log_embed_action(
        app_id, _role_log_uid(rid), rlabel, "auth_verify", detail=f"嵌入应用「{app.get('name') or ''}」认证成功",
        ip_address=ip, status="success")
    return data


@router.post("/auth/refresh")
def refresh_embed_token(req: RefreshRequest, request: Request):
    ip = _client_ip(request)
    token = (req.refresh_token or req.embed_token or "").strip()
    try:
        payload = embed_auth.decode_scoped_token(token, embed_auth.EMBED_REFRESH_TYP)
    except embed_auth.EmbedTokenError as e:
        embed_auth.log_embed_action(
            0, "", "", "auth_refresh", detail=f"刷新令牌被拒绝：{e.message}",
            ip_address=ip, status="failed", error_message=e.code)
        return _err(e.status_code, e.code, e.message)

    app_id = payload["app_id"]
    role_claim = int(payload.get("role_id") or 0)
    log_uid = f"role:{role_claim}" if role_claim > 0 else ""
    app = embed_auth.get_app_by_id(app_id)
    if app and not limiter.allow(f"app:{app_id}", _app_rate_limit(app)):
        embed_auth.log_embed_action(
            app_id, log_uid, "", "auth_refresh", detail=f"应用「{app.get('name') or ''}」刷新令牌触发限流",
            ip_address=ip, status="failed", error_message="rate_limited")
        return _err(429, "rate_limited", "刷新请求超过每分钟限流上限，请稍后重试")

    if (app and str(app.get("auth_mode") or embed_sign.AUTH_MODE_LEGACY) == embed_sign.AUTH_MODE_HMAC
            and not payload.get("preview")):
        embed_auth.log_embed_action(
            app_id, log_uid, "", "auth_refresh", detail=f"应用「{app.get('name') or ''}」已启用后端 HMAC 签名模式，拒绝 refresh 续期",
            ip_address=ip, status="failed", error_message="auth_mode_mismatch")
        return _err(403, "auth_mode_mismatch",
                    "该应用已启用后端 HMAC 签名认证，不再支持 refresh 续期；请由集成方后端重新签名获取短期令牌")

    rid, _rkey, rlabel, err_resp = _check_active_app_and_role(app or {}, role_hint=role_claim)
    if err_resp is not None:
        body = json.loads(err_resp.body)
        embed_auth.log_embed_action(
            app_id, log_uid, "", "auth_refresh", detail=f"刷新令牌失败：{body.get('detail')}",
            ip_address=ip, status="failed", error_message=body.get("code"))
        return err_resp

    data = _ok_tokens(app_id, rid, preview=bool(payload.get("preview")))
    embed_auth.log_embed_action(
        app_id, _role_log_uid(rid), rlabel, "auth_refresh", detail=f"嵌入应用「{app.get('name') or ''}」刷新令牌成功",
        ip_address=ip, status="success")
    return data


# ── 后端签名认证：JWKS 公钥 / HMAC 换按次授权令牌 / 令牌自省 ─────────────────

DEFAULT_GRANT_TTL_SECONDS = 600


def _validate_locked_dict(value, field_label: str) -> tuple[dict, str]:
    if value is None:
        return {}, ""
    if not isinstance(value, dict):
        return {}, f"{field_label} 必须是对象（键为参数名）"
    if len(value) > 20:
        return {}, f"{field_label} 最多包含 20 个锁定参数"
    for k in value:
        if not isinstance(k, str) or not k.strip() or len(k) > 64:
            return {}, f"{field_label} 的参数名须为 1~64 字符的非空字符串"
    try:
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return {}, f"{field_label} 的值必须是可 JSON 序列化的值"
    if len(encoded.encode("utf-8")) > 4096:
        return {}, f"{field_label} 序列化后不能超过 4096 字节"
    return dict(value), ""


def _merge_locked(client_params: dict, locked_params: dict) -> tuple[Optional[dict], str]:
    """把锁定参数叠加到客户端参数上；客户端传了同键不同值返回冲突键名（不静默覆盖）。"""
    merged = dict(client_params or {})
    for k, lv in (locked_params or {}).items():
        if k in merged:
            try:
                same = json.dumps(merged[k], sort_keys=True, ensure_ascii=False, default=str) == json.dumps(
                    lv, sort_keys=True, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                same = merged[k] == lv
            if not same:
                return None, str(k)
        merged[k] = lv
    return merged, ""


def _token_grant(request: Request) -> Optional[dict]:
    user = getattr(request.state, "current_user", None) or {}
    g = user.get("embed_grant")
    return g if isinstance(g, dict) else None


def _effective_dashboard_ids(app: dict, grant: Optional[dict]) -> list[int]:
    base = embed_auth.parse_allowed_dashboards((app or {}).get("allowed_dashboards"))
    if grant is None:
        return base
    gset = set(grant.get("dashboard_ids") or [])
    return [x for x in base if x in gset]


def _effective_dataset_ids(app: dict, grant: Optional[dict]) -> list[int]:
    base = embed_auth.parse_allowed_dashboards((app or {}).get("allowed_datasets"))
    if grant is None:
        return base
    gset = set(grant.get("dataset_ids") or [])
    return [x for x in base if x in gset]


def _path_qs(request: Request) -> str:
    return request.url.path + (f"?{request.url.query}" if request.url.query else "")


async def _authenticate_hmac(request: Request, action: str) -> tuple[Optional[dict], Optional[JSONResponse]]:
    """读取原始 body 做 HMAC + 时间窗 + nonce 防重放校验；失败写审计并返回可读错误响应。"""
    raw_body = await request.body()
    key_id = str(request.headers.get("x-app-key-id") or "").strip()
    app_id = 0
    if key_id:
        row = execute_query("SELECT id FROM adh_applications WHERE app_key_id = %s LIMIT 1",
                            (key_id,), fetchone=True)
        app_id = int(row["id"]) if row else 0
    try:
        app = await run_in_threadpool(
            embed_sign.verify_hmac_request,
            request.method, _path_qs(request), request.headers, raw_body)
    except embed_sign.HmacAuthError as e:
        embed_auth.log_embed_action(
            app_id, "", "", action, detail=f"后端签名认证失败：{e.message}",
            ip_address=_client_ip(request), status="failed", error_message=e.code)
        return None, _err(e.status_code, e.code, e.message)
    except embed_sign.EmbedSignConfigError as e:
        logger.error("Embed HMAC config error action=%s: %s", action, e)
        embed_auth.log_embed_action(
            app_id, "", "", action, detail=f"后端签名服务端配置异常：{str(e)[:200]}",
            ip_address=_client_ip(request), status="failed", error_message="sign_config_error")
        return None, _err(503, "sign_config_error", str(e) or "签名认证服务配置异常，请联系管理员")

    app_id = int(app["id"])
    if not limiter.allow(f"app:{app_id}", _app_rate_limit(app)):
        embed_auth.log_embed_action(
            app_id, "", "", action, detail=f"应用「{app.get('name') or ''}」后端签名请求触发限流",
            ip_address=_client_ip(request), status="failed", error_message="rate_limited")
        return None, _err(429, "rate_limited", "请求超过每分钟限流上限，请稍后重试")
    return app, None


@router.get("/auth/jwks")
def get_embed_jwks():
    """公开 JWKS：供集成方后端离线验签 EdDSA 嵌入令牌（不含任何私钥/对称密钥）。"""
    try:
        doc = embed_sign.jwks_document()
    except embed_sign.EmbedSignConfigError as e:
        return _err(503, "jwks_unavailable", str(e) or "公钥列表暂不可用")
    return JSONResponse(status_code=200, content=doc,
                        headers={"Cache-Control": "public, max-age=60"})


@router.post("/auth/token")
async def issue_grant_token(req: GrantTokenRequest, request: Request):
    """集成方后端用 HMAC 签名换取按次授权 access token（身份恒为应用 bound_role_id，只能收窄）。

    签发 EdDSA JWT，不含 refresh token；过期后由集成方后端重新签名换取，或由宿主页面 postMessage setToken 热替换。
    """
    app, err_resp = await _authenticate_hmac(request, "auth_grant")
    if err_resp is not None:
        return err_resp
    app_id = int(app["id"])
    app_name = app.get("name") or ""
    ip = _client_ip(request)

    if str(app.get("auth_mode") or "") != embed_sign.AUTH_MODE_HMAC:
        return _err(403, "auth_mode_mismatch", "该应用未启用后端 HMAC 签名模式")

    def _reject(status_code: int, code: str, message: str):
        embed_auth.log_embed_action(
            app_id, "", "", "auth_grant", detail=f"签发受限令牌被拒绝（应用「{app_name}」）：{message}",
            ip_address=ip, status="failed", error_message=code)
        return _err(status_code, code, message)

    fields_set = getattr(req, "model_fields_set", None) or set()
    app_boards = embed_auth.parse_allowed_dashboards(app.get("allowed_dashboards"))
    app_datasets = embed_auth.parse_allowed_dashboards(app.get("allowed_datasets"))

    # 看板范围：未传默认 key 授权的全部看板；显式传了（含 []）则按申请列表（可在 key 范围内收窄）
    if "dashboard_ids" in fields_set or "dashboard_id" in fields_set:
        raw_dash: list = list(req.dashboard_ids or [])
        if req.dashboard_id is not None:
            raw_dash.append(req.dashboard_id)
        dash_ids: list[int] = []
        for x in raw_dash:
            if isinstance(x, bool) or not isinstance(x, int) or x <= 0:
                return _reject(400, "invalid_scope", "dashboard_ids 元素必须是正整数")
            if x not in dash_ids:
                dash_ids.append(x)
    else:
        dash_ids = list(app_boards)
    outside_boards = [d for d in dash_ids if d not in app_boards]
    if outside_boards:
        return _reject(403, "scope_exceeded",
                       f"申请的看板超出该应用授权范围（不在 allowed_dashboards 内）：{len(outside_boards)} 个")

    # 数据集范围：默认最小权限为空（不开放 API 查数），显式申请时才授予且必须 ⊆ app.allowed_datasets
    if "dataset_ids" in fields_set:
        raw_ds = list(req.dataset_ids or [])
    else:
        raw_ds = []
    ds_ids: list[int] = []
    for x in raw_ds:
        if isinstance(x, bool) or not isinstance(x, int) or x <= 0:
            return _reject(400, "invalid_scope", "dataset_ids 元素必须是正整数")
        if x not in ds_ids:
            ds_ids.append(x)
    outside_ds = [d for d in ds_ids if d not in app_datasets]
    if outside_ds:
        return _reject(403, "scope_exceeded",
                       f"申请的数据集超出该应用授权范围（不在 allowed_datasets 内）：{len(outside_ds)} 个")

    locked_params, lp_err = _validate_locked_dict(req.locked_params, "locked_params")
    if lp_err:
        return _reject(400, "invalid_params", lp_err)
    locked_args, la_err = _validate_locked_dict(req.locked_args, "locked_args")
    if la_err:
        return _reject(400, "invalid_params", la_err)

    rid, _rkey, rlabel, active_err = _check_active_app_and_role(app)
    if active_err is not None:
        body = json.loads(active_err.body)
        embed_auth.log_embed_action(
            app_id, "", "", "auth_grant", detail=f"签发受限令牌失败（应用「{app_name}」）：{body.get('detail')}",
            ip_address=ip, status="failed", error_message=body.get("code") or "forbidden")
        return active_err

    ttl = int(req.ttl_seconds or DEFAULT_GRANT_TTL_SECONDS)
    grant_id = "gr_" + secrets.token_hex(8)
    extra_claims = {
        "grant_id": grant_id,
        "grant_dashboards": dash_ids,
        "grant_datasets": ds_ids,
        "locked_params": locked_params,
        "locked_args": locked_args,
    }
    try:
        access, expires_at = embed_auth.create_embed_access_token(
            app_id, None, preview=False, extra_claims=extra_claims, ttl_seconds=ttl, role_id=rid)
    except embed_sign.EmbedSignConfigError as e:
        logger.error("Embed grant token signing failed app=%s: %s", app_id, e)
        return _reject(503, "sign_config_error", str(e) or "令牌签发服务异常")

    embed_auth.update_last_used(app_id)
    embed_auth.log_embed_action(
        app_id, _role_log_uid(rid), rlabel, "auth_grant",
        detail=(f"后端签名签发受限令牌（应用「{app_name}」）：看板 {len(dash_ids)} 个、数据集 {len(ds_ids)} 个、"
                f"锁定看板参数 {len(locked_params)} 个、锁定数据集参数 {len(locked_args)} 个，有效期 {ttl} 秒"),
        ip_address=ip, status="success")
    return {
        "embed_access_token": access,
        "embed_token": access,
        "token_type": "Bearer",
        "expires_in": ttl,
        "expires_at": expires_at.isoformat() + "Z",
        "scope": {"dashboard_ids": dash_ids, "dataset_ids": ds_ids},
        "jwks_url": "/api/embed/auth/jwks",
        "issuer": embed_sign.JWT_ISSUER,
        "audience": embed_sign.JWT_AUDIENCE,
    }


@router.post("/auth/introspect")
async def introspect_embed_token(req: IntrospectRequest, request: Request):
    """令牌实时自省（需本应用 HMAC 签名）：返回 active 及当前生效范围（与运行时裁决同源求交集）。

    高频只读接口不写 adh_embed_logs，避免调用方轮询自省把审计表打满；鉴权失败本身已在 _authenticate_hmac 落审计。
    """
    app, err_resp = await _authenticate_hmac(request, "token_introspect")
    if err_resp is not None:
        return err_resp
    token = (req.token or "").strip()
    try:
        payload = embed_auth.decode_scoped_token(token, embed_auth.EMBED_ACCESS_TYP)
    except embed_auth.EmbedTokenError as e:
        if e.status_code == 503:
            return _err(503, e.code, e.message)
        return {"active": False, "reason": e.code}

    if int(payload["app_id"]) != int(app["id"]):
        return {"active": False, "reason": "app_mismatch"}
    bound_rid = int(app.get("bound_role_id") or 0)
    if bound_rid <= 0 or int(payload.get("role_id") or 0) != bound_rid:
        return {"active": False, "reason": "role_mismatch"}
    if app.get("status") != "active":
        return {"active": False, "reason": "app_disabled"}
    role_row = _get_role_row(bound_rid)
    if not role_row or int(role_row.get("is_active") or 0) != 1:
        return {"active": False, "reason": "role_disabled"}

    grant = None
    if "grant_id" in payload or "grant_dashboards" in payload or "grant_datasets" in payload:
        grant = {
            "dashboard_ids": embed_auth.parse_allowed_dashboards(payload.get("grant_dashboards")),
            "dataset_ids": embed_auth.parse_allowed_dashboards(payload.get("grant_datasets")),
        }
    locked_params = payload.get("locked_params") if isinstance(payload.get("locked_params"), dict) else {}
    locked_args = payload.get("locked_args") if isinstance(payload.get("locked_args"), dict) else {}
    return {
        "active": True,
        "typ": payload.get("typ"),
        "app_id": int(app["id"]),
        "exp": payload.get("exp"),
        "iat": payload.get("iat"),
        "scope": {
            "dashboard_ids": _effective_dashboard_ids(app, grant),
            "dataset_ids": _effective_dataset_ids(app, grant),
        },
        "locked_params": locked_params,
        "locked_args": locked_args,
        "preview": bool(payload.get("preview")),
    }


# ── 运行时数据端点（仅 embed_access 身份，中间件已按白名单放行）────────────────

def _embed_caller(request: Request) -> tuple[int, Optional[JSONResponse]]:
    user = getattr(request.state, "current_user", None) or {}
    app_id = int(user.get("embed_app_id") or 0)
    if app_id <= 0:
        return 0, _err(403, "forbidden", "该端点仅供嵌入访问令牌调用")
    return app_id, None


def _authorize_dashboard(request: Request, dashboard_id: int):
    """返回 (app, rid, role_key, role_label, board_meta, None) 或 (None, ..., JSONResponse)。"""
    app_id, err_resp = _embed_caller(request)
    if err_resp is not None:
        return None, 0, "", "", None, err_resp
    app = embed_auth.get_app_by_id(app_id)
    rid, role_key, role_label, err_resp = _check_active_app_and_role(app or {})
    if err_resp is not None:
        return None, 0, "", "", None, err_resp
    app_name = app.get("name") or ""

    def _deny(reason: str, detail: str):
        row = execute_query("SELECT name FROM adh_dashboards WHERE id = %s",
                            (dashboard_id,), fetchone=True)
        bname = str(row.get("name") or "") if row else "（已删除或不存在）"
        embed_auth.log_embed_action(
            app_id, _role_log_uid(rid), role_label, "dashboard_access",
            detail=f"访问看板「{bname}」被拒绝（应用「{app_name}」）：{detail}",
            ip_address=_client_ip(request), status="failed", error_message=reason)
        return None, 0, "", "", None, _err(403, reason, detail)

    grant = _token_grant(request)
    allowed = _effective_dashboard_ids(app, grant)
    if dashboard_id not in allowed:
        if grant is not None and dashboard_id in embed_auth.parse_allowed_dashboards(app.get("allowed_dashboards")):
            return _deny("dashboard_not_allowed", "本次令牌授权范围不包含该看板")
        return _deny("dashboard_not_allowed", "该应用未被授权嵌入此看板")
    meta = execute_query("SELECT id, name, workspace_id FROM adh_dashboards WHERE id = %s",
                         (dashboard_id,), fetchone=True)
    if not meta:
        return _deny("dashboard_not_allowed", "目标看板不存在或已删除")
    # 可见性每次实时按绑定角色授权集裁决（不缓存、绑定 admin 角色也不走 admin 旁路）
    with role_service.bound_role_context(rid):
        role_boards = {int(d) for d in role_service.get_user_allowed_dashboards(-int(rid))}
    if int(dashboard_id) not in role_boards:
        return _deny("dashboard_not_allowed", "绑定的角色对该看板无查看权限")
    meta["app_name"] = app_name
    return app, rid, role_key, role_label, meta, None


# 递归剥除的物理/连接/SQL/内部标识键（护栏 §7）；不触碰 data_cache 字符串正文与业务列名。
_FORBIDDEN_NESTED_KEYS = {
    "sql_query", "sqlQuery", "raw_sql", "rawSql", "secured_sql", "base_sql", "sql",
    "datasource_id", "datasourceId", "catalog_ref", "physical_table", "physicalTable",
    "connection_string", "app_key_hash", "provenance",
}


def _strip_nested(value):
    if isinstance(value, dict):
        return {k: _strip_nested(v) for k, v in value.items() if k not in _FORBIDDEN_NESTED_KEYS}
    if isinstance(value, list):
        return [_strip_nested(x) for x in value]
    return value


def _clean_dashboard_payload(dash: dict) -> dict:
    filters = dash.get("filters") if isinstance(dash.get("filters"), dict) else {}
    page_params = dash.get("page_params")
    if not page_params and isinstance(filters, dict):
        page_params = filters.get("pageParams") or []
    out = {
        "id": int(dash["id"]),
        "name": dash.get("name") or "",
        "description": dash.get("description") or "",
        "layout": dash.get("layout") or [],
        "filters": _strip_nested(filters),
        "params": _strip_nested(dash.get("params") or []),
        "page_params": _strip_nested(page_params or []),
        "tags": dash.get("tags") or [],
        "status": dash.get("status") or "",
        "carousel_interval": dash.get("carousel_interval") or 0,
        "workspace_id": dash.get("workspace_id") or 0,
        "created_at": dash.get("created_at"),
        "updated_at": dash.get("updated_at"),
        "data_updated_at": dash.get("data_updated_at"),
        "charts": [],
    }
    if dash.get("i18n"):
        out["i18n"] = dash.get("i18n")
    if dash.get("i18n_fallback_fields"):
        out["i18n_fallback_fields"] = dash.get("i18n_fallback_fields")

    for c in dash.get("charts") or []:
        item = {
            "id": int(c["id"]),
            "dashboard_id": int(dash["id"]),
            "name": c.get("name") or "",
            "chart_type": c.get("chart_type") or "",
            "source_type": c.get("source_type") or "",
            "source_id": c.get("source_id"),
            "semantic_query": _strip_nested(c.get("semantic_query")) if c.get("semantic_query") else None,
            "query_source": c.get("query_source") or "",
            "config": _strip_nested(c.get("config") or {}),
            # 护城河：落库 data_cache 属于看板属主/定时任务上下文，未经绑定角色的
            # RLS/敏感列改写；嵌入端一律下发 None 并由前端按绑定角色实时 refresh。
            "data_cache": None,
            "data_cache_at": c.get("data_cache_at"),
            # 嵌入详情剥除了 sql_query，前端凭此标记识别可实时刷新的数据图（widget_* 仍排除）
            "can_refresh": True,
            "position": c.get("position"),
            "created_at": c.get("created_at"),
            "updated_at": c.get("updated_at"),
        }
        if c.get("i18n"):
            item["i18n"] = c.get("i18n")
        if c.get("i18n_fallback_fields"):
            item["i18n_fallback_fields"] = c.get("i18n_fallback_fields")
        out["charts"].append(item)
    return out


@router.get("/dashboards")
def list_embed_dashboards(request: Request):
    """返回该应用 allowed_dashboards ∩ 绑定角色可见的看板摘要（供宿主/旧 SDK 列表选择）。"""
    app_id, err_resp = _embed_caller(request)
    if err_resp is not None:
        return err_resp
    app = embed_auth.get_app_by_id(app_id)
    rid, _rkey, rlabel, err_resp = _check_active_app_and_role(app or {})
    if err_resp is not None:
        return err_resp
    allowed = _effective_dashboard_ids(app, _token_grant(request))
    items = []
    if allowed:
        placeholders = ",".join(["%s"] * len(allowed))
        rows = execute_query(
            f"SELECT id, name, description, updated_at FROM adh_dashboards WHERE id IN ({placeholders})",
            tuple(allowed)) or []
        by_id = {int(r["id"]): r for r in rows}
        with role_service.bound_role_context(rid):
            role_boards = {int(d) for d in role_service.get_user_allowed_dashboards(-int(rid))}
        for did in allowed:
            r = by_id.get(did)
            if not r or did not in role_boards:
                continue
            items.append({
                "id": did, "name": r.get("name") or "",
                "description": r.get("description") or "",
                "updated_at": r["updated_at"].isoformat() if hasattr(r.get("updated_at"), "isoformat") else r.get("updated_at"),
            })
    embed_auth.log_embed_action(
        app_id, _role_log_uid(rid), rlabel, "list_dashboards",
        detail=f"获取嵌入可看板列表（应用「{app.get('name') or ''}」，{len(items)} 个）",
        ip_address=_client_ip(request), status="success")
    return {"items": items}


@router.get("/dashboards/{dashboard_id}")
def get_embed_dashboard(dashboard_id: int, request: Request):
    app, rid, _rkey, rlabel, meta, err_resp = _authorize_dashboard(request, dashboard_id)
    if err_resp is not None:
        return err_resp
    # 可见性已由 _authorize_dashboard 实时裁决；嵌入载荷本就强制 data_cache=None 并丢弃
    # 刷新装饰字段，跳过 get_dashboard 内重复的可见性查询与逐图 decorate（省十余次元数据查询）。
    if not limiter.allow(f"app_data:{int(app['id'])}", _data_rate_limit(app)):
        return _err(429, "rate_limited", "看板访问请求超过限流上限，请稍后重试")
    dash = dashboard_service.get_dashboard_structure(dashboard_id)
    if not dash:
        embed_auth.log_embed_action(
            int(app["id"]), _role_log_uid(rid), rlabel, "dashboard_view",
            detail=f"加载嵌入看板失败：绑定角色不可见「{meta.get('name') or ''}」",
            ip_address=_client_ip(request), status="failed", error_message="dashboard_not_allowed")
        return _err(403, "dashboard_not_allowed", "该看板当前不可访问")
    embed_auth.log_embed_action(
        int(app["id"]), _role_log_uid(rid), rlabel, "dashboard_view",
        detail=f"加载嵌入看板「{dash.get('name') or ''}」（应用「{meta.get('app_name') or ''}」）",
        ip_address=_client_ip(request), status="success")
    out = _clean_dashboard_payload(dash)
    grant = _token_grant(request)
    if grant and grant.get("locked_params"):
        out["locked_params"] = dict(grant["locked_params"])
    return out


@router.post("/dashboards/{dashboard_id}/charts/{chart_id}/refresh")
async def refresh_embed_chart(dashboard_id: int, chart_id: int, req: EmbedChartRefreshRequest,
                              request: Request):
    app, rid, role_key, rlabel, meta, err_resp = _authorize_dashboard(request, dashboard_id)
    if err_resp is not None:
        return err_resp
    app_id = int(app["id"])
    log_uid = _role_log_uid(rid)
    board_name = meta.get("name") or ""
    if not limiter.allow(f"app_data:{app_id}", _data_rate_limit(app)):
        return _err(429, "rate_limited", "图表取数请求超过限流上限，请稍后重试")
    grant = _token_grant(request)
    merged_params, conflict_key = _merge_locked(
        req.params or {}, (grant or {}).get("locked_params") or {})
    if conflict_key:
        msg = f"参数「{conflict_key}」已被本次授权锁定，不允许修改"
        embed_auth.log_embed_action(
            app_id, log_uid, rlabel, "refresh_chart",
            detail=f"看板「{board_name}」参数冲突拒绝：{msg}",
            ip_address=_client_ip(request), status="failed", error_message="param_locked")
        return _err(403, "param_locked", msg)
    chart_row = execute_query("SELECT id, name FROM adh_charts WHERE id = %s AND dashboard_id = %s",
                              (chart_id, dashboard_id), fetchone=True)
    if not chart_row:
        embed_auth.log_embed_action(
            app_id, log_uid, rlabel, "refresh_chart",
            detail=f"图表不属于看板「{board_name}」或不存在，拒绝刷新",
            ip_address=_client_ip(request), status="failed", error_message="chart_not_found")
        return _err(404, "chart_not_found", "图表不存在或不属于该看板")

    cname = chart_row.get("name") or ""
    try:
        result = await viz_query_pool.run_async(
            chart_service.refresh_chart,
            dashboard_id, chart_id,
            params=merged_params or {},
            page_size=req.page_size,
            page_num=req.page_num,
            user_id=-int(rid),
            workspace_id=int(meta.get("workspace_id") or 0),
            username=rlabel or "",
            user_role=role_key or "",
            role_id=int(rid),
            persist_cache=False,
        )
    except (viz_query_pool.VizQueryBusy, viz_query_pool.VizQueryExpired) as e:
        msg = str(e)
        embed_auth.log_embed_action(
            app_id, log_uid, rlabel, "refresh_chart",
            detail=f"看板「{board_name}」图表「{cname}」排队未发起：{msg[:200]}",
            ip_address=_client_ip(request), status="failed", error_message=msg[:500])
        return _err(503, "capacity_queue", msg, headers={"Retry-After": "5"})
    except Exception as e:  # noqa: BLE001 — 分类后给可读文案，原始细节只进服务端日志（护栏 §7）
        from backend.semantics.contract import failure_category_of

        cat = failure_category_of(e)
        safe_flag = bool(getattr(e, "safe_business_message", False))
        if isinstance(e, PermissionError) or cat == "no_identity":
            status_code, msg = 403, str(e) or "无权执行该取数操作"
        elif safe_flag or cat in ("es_business", "capacity_queue", "mysql_partner") or isinstance(e, ValueError):
            status_code = 503 if cat == "capacity_queue" else 400
            msg = str(e) or "取数未完成，请稍后重试"
        else:
            logger.exception("Embed chart refresh failed app=%s board=%s chart=%s", app_id, dashboard_id, chart_id)
            status_code, msg = 503, _EXEC_FAIL_HINT
        embed_auth.log_embed_action(
            app_id, log_uid, rlabel, "refresh_chart",
            detail=f"看板「{board_name}」图表「{cname}」刷新未完成：{msg[:200]}",
            ip_address=_client_ip(request), status="failed", error_message=msg[:500])
        headers = {"Retry-After": "5"} if status_code == 503 and cat == "capacity_queue" else None
        return _err(status_code, cat or ("forbidden" if status_code == 403 else "query_failed"), msg, headers=headers)

    # 结果兜底剥除（正常 query_dataset 已只回行列，这里双保险确保无 sql/datasource_id 外泄）
    clean_result = _strip_nested(result) if isinstance(result, dict) else result
    embed_auth.log_embed_action(
        app_id, log_uid, rlabel, "refresh_chart",
        detail=f"看板「{board_name}」图表「{cname}」刷新成功，返回 {len((result or {}).get('rows') or [])} 行",
        ip_address=_client_ip(request), status="success")
    return clean_result


# ── 数据集 API（供外部系统直接取数自绘图，不依赖 iframe）────────────────────────

# 外部调用方允许在 params 中传递的键（与 dataset_service.query_dataset 契约对齐）；
# datasource_id / sql / count_sql / offset / user_id / preferred_datasource_id 一律不在内。
_DATASET_QUERY_PARAM_KEYS = frozenset({
    "dimensions", "measures", "metrics", "filters", "order", "limit",
    "args", "variables", "site", "datasource",
    "time_window", "time_column", "time_grain", "time_range", "time_start", "time_end",
    "page_size", "page_num",
})

# 对外返回的结果字段白名单（内部 resolved_tables / provenance / SQL / datasource_id 等一律不下发）
_DATASET_RESULT_KEYS = (
    "columns", "rows", "row_count", "total", "paging", "truncated", "unpaged",
    "field_formats", "datasource", "elapsed_ms",
)


def _positive_int(value, field: str, *, max_val: Optional[int] = None) -> tuple[Optional[int], Optional[str]]:
    if value in (None, ""):
        return None, None
    if isinstance(value, bool):
        return None, f"{field} 必须是正整数，收到 {value!r}"
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None, f"{field} 必须是正整数，收到 {value!r}"
    if n < 1 or (max_val is not None and n > max_val):
        bound = f"1 ~ {max_val}" if max_val is not None else "正整数"
        return None, f"{field} 需为 {bound}，收到 {value!r}"
    return n, None


def _build_dataset_query_params(req: Optional[EmbedDatasetQueryRequest]) -> tuple[Optional[dict], Optional[str]]:
    """把外部请求体收敛为 query_dataset 的 params（白名单键 + 显式分页校验，不静默丢参）。"""
    raw = dict((req.params or {}) if req else {})
    unknown = sorted(set(raw) - _DATASET_QUERY_PARAM_KEYS)
    if unknown:
        return None, (
            f"不支持或不允许的查询参数：{'、'.join(unknown)}。"
            "本接口不接受 SQL、datasource_id、user_id 或 offset；"
            "选源请用 site/datasource（业务名），翻页请用 page_size + page_num。")

    ps, err = _positive_int(
        req.page_size if (req and req.page_size is not None) else raw.get("page_size"),
        "page_size", max_val=100)
    if err:
        return None, err
    pn, err = _positive_int(
        req.page_num if (req and req.page_num is not None) else raw.get("page_num"),
        "page_num")
    if err:
        return None, err
    if ps is None and pn is not None:
        return None, "指定 page_num 时必须同时指定 page_size"
    if ps is not None:
        raw["page_size"] = ps
        raw["page_num"] = pn or 1

    if "args" in raw and raw["args"] is not None and not isinstance(raw["args"], dict):
        return None, "args 必须是对象（键为数据集声明的参数名）"
    if "variables" in raw and raw["variables"] is not None and not isinstance(raw["variables"], dict):
        return None, "variables 必须是对象（键为数据集声明的参数名）"
    if raw.get("limit") is not None:
        lim, err = _positive_int(raw["limit"], "limit")
        if err:
            return None, err
        raw["limit"] = lim
    return raw, None


def _dataset_field_briefs(ds: dict) -> list[dict]:
    raw = ds.get("field_config")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    if not isinstance(raw, list):
        return []
    out = []
    for entry in raw:
        if not isinstance(entry, dict) or not str(entry.get("field") or "").strip():
            continue
        field_name = str(entry["field"])
        out.append({
            "field": field_name,
            "label": str(entry.get("label") or entry.get("maps_to") or field_name),
            "role": str(entry.get("role") or ""),
        })
    return out


def _log_dataset_api(request: Request, app_id: int, uid, uname: str, action: str,
                     detail: str, ok: bool = True, error_code: str = "") -> None:
    embed_auth.log_embed_action(
        app_id, uid, uname, action, detail=detail,
        ip_address=_client_ip(request), status="success" if ok else "failed",
        error_message="" if ok else (error_code or "failed"))


@router.get("/datasets")
def list_embed_datasets(request: Request):
    """返回「应用 allowed_datasets ∩ 绑定角色可见且当前可执行」的 active 数据集及参数说明（不含 SQL）。"""
    app_id, err_resp = _embed_caller(request)
    if err_resp is not None:
        return err_resp
    app = embed_auth.get_app_by_id(app_id)
    rid, role_key, rlabel, err_resp = _check_active_app_and_role(app or {})
    if err_resp is not None:
        return err_resp
    log_uid = _role_log_uid(rid)
    if not limiter.allow(f"app:{app_id}", _app_rate_limit(app)):
        _log_dataset_api(request, app_id, log_uid, rlabel, "list_datasets",
                         f"获取授权数据集列表触发限流（应用「{app.get('name') or ''}」）", False, "rate_limited")
        return _err(429, "rate_limited", "请求超过每分钟限流上限，请稍后重试")

    allowed = _effective_dataset_ids(app, _token_grant(request))
    identity = {"user_id": -int(rid), "username": rlabel, "role": role_key, "role_id": int(rid), "workspace_id": 0}
    items = []
    if allowed:
        from backend.semantics import param_plan

        placeholders = ",".join(["%s"] * len(allowed))
        rows = execute_query(
            f"SELECT id, name, description, source_type, visibility, owner_id, tags, paginable, "
            f"datasource_id, available_datasources, field_config, variables, sql_query, sql_bodies "
            f"FROM adh_datasets WHERE status = 'active' AND id IN ({placeholders})",
            tuple(allowed)) or []
        by_id = {int(r["id"]): r for r in rows}
        with role_service.bound_role_context(rid):
            allowed_ds_ids = {int(v) for v in role_service.get_user_allowed_datasets(-int(rid))}
            allowed_src_ids = {int(v) for v in role_service.get_user_allowed_datasources(-int(rid))}
        catalog = dataset_service._load_datasource_catalog()
        for did in allowed:
            ds = by_id.get(did)
            if not ds or not dataset_service.dataset_visible_to(ds, identity, allowed_ids=allowed_ds_ids):
                continue
            usable, _missing = dataset_service.usable_scope(
                ds, identity, catalog=catalog, allowed_ds=allowed_src_ids)
            if not usable:
                continue
            summary = param_plan.param_summary(ds)
            items.append(_strip_nested({
                "id": did,
                "name": ds.get("name") or "",
                "description": ds.get("description") or "",
                "source_type": ds.get("source_type") or "",
                "tags": dataset_service.normalize_tags(ds.get("tags")),
                "paginable": dataset_service.dataset_paginable(ds),
                "usable_datasources": [
                    str(u.get("name") or dataset_service._DEFAULT_ENGINE_LABEL) for u in usable],
                "fields": _dataset_field_briefs(ds),
                "params": summary,
            }))

    _log_dataset_api(request, app_id, log_uid, rlabel, "list_datasets",
                     f"获取 API 可查询数据集列表（应用「{app.get('name') or ''}」，{len(items)} 个）")
    return {
        "items": items,
        "total": len(items),
        "usage": ("POST /api/embed/datasets/{id}/query（{id} 换成本列表各项的 id），body 示例："
                  "{\"params\": {\"args\": {...}, \"filters\": [...], \"limit\": 100}, \"page_size\": 50, \"page_num\": 1}；"
                  "args 的键取各项 params[].vars[].var（变量名，未声明的键会被拒绝），不要传 SQL/datasource_id/user_id/offset；"
                  "page_size 仅对 paginable=true 的数据集有效（1~100，须与 page_num 一起用或省略 page_num 默认第 1 页）。"
                  "返回 columns（列名数组）+ rows（按列名取值的对象数组）+ total/paging/truncated，由调用方自行绘图"),
    }


@router.post("/datasets/{dataset_id}/query")
async def query_embed_dataset(dataset_id: int, request: Request,
                              req: Optional[EmbedDatasetQueryRequest] = None):
    """查询一个授权数据集并返回行列数据（身份恒为应用绑定角色，权限/脱敏/RLS 由治理口施加）。"""
    app_id, err_resp = _embed_caller(request)
    if err_resp is not None:
        return err_resp
    app = embed_auth.get_app_by_id(app_id)
    rid, role_key, rlabel, err_resp = _check_active_app_and_role(app or {})
    if err_resp is not None:
        return err_resp
    log_uid = _role_log_uid(rid)
    app_name = app.get("name") or ""

    def _deny(reason: str, message: str, status_code: int = 403, headers: Optional[dict] = None):
        _log_dataset_api(request, app_id, log_uid, rlabel, "query_dataset",
                         f"数据集（id={dataset_id}）查询被拒（应用「{app_name}」）：{message}",
                         False, reason)
        return _err(status_code, reason, message, headers=headers)

    if not limiter.allow(f"app:{app_id}", _app_rate_limit(app)):
        return _deny("rate_limited", "查询请求超过每分钟限流上限，请稍后重试", 429)

    grant = _token_grant(request)
    allowed = _effective_dataset_ids(app, grant)
    if dataset_id not in allowed:
        if grant is not None and dataset_id in embed_auth.parse_allowed_dashboards(app.get("allowed_datasets")):
            return _deny("dataset_not_allowed", "本次令牌授权范围不包含通过 API 查询此数据集")
        return _deny("dataset_not_allowed", "该应用未被授权通过 API 查询此数据集")

    ds = dataset_service.get_dataset(dataset_id)
    if not ds or ds.get("status") != "active":
        return _deny("dataset_not_allowed", "数据集不存在或已停用")
    ds_name = str(ds.get("name") or f"数据集 {dataset_id}")

    identity = {"user_id": -int(rid), "username": rlabel, "role": role_key, "role_id": int(rid), "workspace_id": 0}
    with role_service.bound_role_context(rid):
        ds_visible = dataset_service.dataset_visible_to(ds, identity)
    if not ds_visible:
        return _deny("dataset_not_allowed",
                     f"绑定的角色未被授权数据集「{ds_name}」，请在角色权限中授权数据集（私有数据集需先共享给该角色）")

    ds_params, param_err = _build_dataset_query_params(req)
    if param_err is not None:
        return _deny("invalid_params", f"数据集「{ds_name}」查询参数不合法：{param_err}", 400)
    locked_args = (grant or {}).get("locked_args") or {}
    if locked_args:
        # query_dataset 取参优先级 args > variables：先合并调用方 variables/args 再叠锁定参数，冲突即拒
        base_vars = dict(ds_params.get("variables") or {})
        base_vars.update(ds_params.get("args") or {})
        merged_args, conflict_key = _merge_locked(base_vars, locked_args)
        if conflict_key:
            return _deny("param_locked",
                         f"数据集「{ds_name}」参数「{conflict_key}」已被本次授权锁定，不允许修改", 403)
        ds_params["args"] = dict(merged_args or {})
        if "variables" in ds_params:
            ds_params["variables"] = dict(merged_args or {})
    if ds_params.get("page_size") is not None and not dataset_service.dataset_paginable(ds):
        return _deny(
            "pagination_not_supported",
            f"数据集「{ds_name}」未开启「支持分页」，不能按 page_size/page_num 翻页；"
            "请去掉分页参数查询（如结果被截断，响应会以 truncated=true 显式标明）", 400)

    try:
        result = await viz_query_pool.run_async(
            dataset_service.query_dataset, dataset_id, ds_params, identity)
    except (viz_query_pool.VizQueryBusy, viz_query_pool.VizQueryExpired) as e:
        msg = str(e)
        return _deny("capacity_queue", msg, 503, headers={"Retry-After": "5"})
    except Exception as e:  # noqa: BLE001 — 分类给可读文案，原始栈/连接细节仅进服务端日志（护栏 §7）
        from backend.semantics.contract import failure_category_of

        cat = failure_category_of(e)
        safe_flag = bool(getattr(e, "safe_business_message", False))
        if isinstance(e, PermissionError) or cat == "no_identity":
            status_code, msg = 403, str(e) or "无权执行该取数操作"
            code = "dataset_forbidden"
        elif safe_flag or cat in ("es_business", "capacity_queue", "mysql_partner") or isinstance(e, ValueError):
            status_code = 503 if cat == "capacity_queue" else 400
            msg = str(e) or "取数未完成，请稍后重试"
            code = cat or "query_invalid"
        else:
            logger.exception("Embed dataset query failed app=%s ds=%s", app_id, dataset_id)
            status_code, msg, code = 503, _EXEC_FAIL_HINT, "query_failed"
        headers = {"Retry-After": "5"} if status_code == 503 and cat == "capacity_queue" else None
        return _deny(code, f"数据集「{ds_name}」：{msg}", status_code, headers=headers)

    if not isinstance(result, dict):
        logger.error("Embed dataset query returned non-dict app=%s ds=%s", app_id, dataset_id)
        return _deny("query_failed", f"数据集「{ds_name}」返回格式异常", 503)

    data = {k: _strip_nested(result[k]) for k in _DATASET_RESULT_KEYS if k in result}
    window = result.get("default_window") or {}
    if isinstance(window, dict) and window:
        data["default_window"] = {k: window[k] for k in ("start_time", "end_time", "days", "reason") if window.get(k)}
    data["dataset"] = ds_name
    data["dataset_id"] = dataset_id

    _log_dataset_api(request, app_id, log_uid, rlabel, "query_dataset",
                     f"查询数据集「{ds_name}」成功（应用「{app_name}」），返回 {len(data.get('rows') or [])} 行")
    return data
