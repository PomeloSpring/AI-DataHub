"""Embed authentication — API Key verification and embed token management."""
from __future__ import annotations

import json
import logging
import secrets
import time as _time
from datetime import datetime, timedelta
from contextlib import contextmanager

import bcrypt
import pymysql
import jwt

from backend.common.config import (
    DORIS_HOST, DORIS_PORT, DORIS_USER, DORIS_PASSWORD,
    METADATA_DB_DATABASE, ADH_SECRET_KEY,
)
from backend.common.db.metadata_db import get_metadata_conn

logger = logging.getLogger(__name__)

EMBED_TOKEN_EXPIRE_MINUTES = 30
EMBED_TOKEN_REFRESH_THRESHOLD_MINUTES = 5
ALGORITHM = "HS256"

# 看板嵌入运行时令牌模型（计划 §5-3）：access 15 分钟 + refresh 7 天。
# 与旧 `type='embed'`（30 分钟、sub 存 user_id）完全隔离：运行时接口只认 typ=embed_access，
# refresh 接口只认 typ=embed_refresh，杜绝拿 access 当 refresh 无限续期。
EMBED_ACCESS_TYP = "embed_access"
EMBED_REFRESH_TYP = "embed_refresh"
EMBED_ACCESS_TTL_MINUTES = 15
EMBED_REFRESH_TTL_DAYS = 7

_UNSET = object()


class EmbedTokenError(Exception):
    """嵌入令牌校验失败：code 为对外可读错误码，detail 为可读原因（不含内部细节）。"""

    def __init__(self, code: str, message: str, status_code: int = 401):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@contextmanager
def _get_connection():
    conn = get_metadata_conn()
    try:
        yield conn
    finally:
        conn.close()


def _now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ts_id():
    return int(_time.time() * 1000)


# API Key functions
def generate_api_key() -> str:
    """Generate a new API key with ck_ prefix."""
    return "ck_" + secrets.token_hex(16)

def hash_api_key(api_key: str) -> str:
    """Hash an API key for storage."""
    return bcrypt.hashpw(api_key.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

def verify_api_key(api_key: str, key_hash: str) -> bool:
    """Verify an API key against its hash."""
    if not api_key or not key_hash:
        return False
    try:
        return bcrypt.checkpw(api_key.encode("utf-8"), key_hash.encode("utf-8"))
    except (ValueError, TypeError):
        # 历史非 bcrypt 哈希行（如旧 sha256 hex）：该行不可能匹配，跳过但不让整批校验崩溃。
        logger.warning("Skipping non-bcrypt app_key_hash row during verification")
        return False


# Embed Token functions
def create_embed_token(user_id: str, app_id: int) -> tuple[str, datetime]:
    """Create an embed JWT token. Returns (token, expires_at)."""
    expires_at = datetime.utcnow() + timedelta(minutes=EMBED_TOKEN_EXPIRE_MINUTES)
    payload = {
        "sub": user_id,
        "app_id": app_id,
        "type": "embed",
        "exp": expires_at,
    }
    token = jwt.encode(payload, ADH_SECRET_KEY, algorithm=ALGORITHM)
    return token, expires_at

def decode_embed_token(token: str) -> dict | None:
    """Decode and validate an embed token. Returns payload or None."""
    try:
        payload = jwt.decode(token, ADH_SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("type") != "embed":
            return None
        return payload
    except Exception:
        return None

def should_refresh_token(token: str) -> bool:
    """Check if token should be refreshed (within threshold of expiry)."""
    try:
        payload = jwt.decode(token, ADH_SECRET_KEY, algorithms=[ALGORITHM])
        exp = datetime.utcfromtimestamp(payload["exp"])
        remaining = (exp - datetime.utcnow()).total_seconds() / 60
        return remaining < EMBED_TOKEN_REFRESH_THRESHOLD_MINUTES
    except Exception:
        return True


# ── 看板嵌入运行时 token（typ=embed_access / typ=embed_refresh）─────────────

def peek_token_typ(token: str) -> str:
    """仅读取未验签 claims 中的 typ/type，用于中间件选择验签分支（不作身份依据）。"""
    try:
        claims = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
        return str(claims.get("typ") or claims.get("type") or "")
    except Exception:
        return ""

def _create_scoped_token(app_id: int, user_id: int | None, typ: str, delta: timedelta,
                         extra: dict | None = None, *,
                         role_id: int | None = None) -> tuple[str, datetime]:
    from backend.common import embed_sign

    now = datetime.utcnow()
    expires_at = now + delta
    payload = {
        "typ": typ,
        "type": typ,
        "app_id": int(app_id),
        "iat": now,
        "exp": expires_at,
        "jti": secrets.token_hex(8),
        "iss": embed_sign.JWT_ISSUER,
        "aud": embed_sign.JWT_AUDIENCE,
    }
    if user_id is not None:
        payload["uid"] = int(user_id)
    if role_id is not None:
        payload["role_id"] = int(role_id)
    if extra:
        # 保留字段不允许被扩展 claims 覆盖，防止调用方意外改掉身份与类型
        for k, v in extra.items():
            if k not in ("typ", "type", "app_id", "uid", "role_id", "iss", "aud"):
                payload[k] = v
    # 嵌入运行时令牌统一使用专用 Ed25519 密钥对（EdDSA）签发，公钥经 JWKS 供集成方离线验签
    token = embed_sign.encode_eddsa_jwt(payload)
    return token, expires_at

def create_embed_access_token(app_id: int, user_id: int | None,
                              ttl_minutes: int = EMBED_ACCESS_TTL_MINUTES,
                              preview: bool = False,
                              *, extra_claims: dict | None = None,
                              ttl_seconds: int | None = None,
                              role_id: int | None = None) -> tuple[str, datetime]:
    """签发嵌入访问令牌（默认 15 分钟）。嵌入按角色绑定时 role_id 为应用绑定的 bound_role_id。"""
    extra = dict(extra_claims or {})
    if preview:
        extra["preview"] = True
    delta = timedelta(seconds=int(ttl_seconds)) if ttl_seconds is not None else timedelta(minutes=int(ttl_minutes))
    return _create_scoped_token(app_id, user_id, EMBED_ACCESS_TYP, delta, extra, role_id=role_id)

def create_embed_refresh_token(app_id: int, user_id: int | None, preview: bool = False,
                               *, role_id: int | None = None) -> tuple[str, datetime]:
    """签发嵌入刷新令牌（7 天），仅可用于 /api/embed/auth/refresh。preview 标记供站内管理预览专用。"""
    extra = {"preview": True} if preview else None
    return _create_scoped_token(app_id, user_id, EMBED_REFRESH_TYP,
                                timedelta(days=EMBED_REFRESH_TTL_DAYS), extra, role_id=role_id)

def decode_scoped_token(token: str, expected_typ: str) -> dict:
    """严格验签并校验 typ（按未验签 header.alg 显式分流，杜绝算法混淆）。

    - EdDSA：按 header.kid 取平台未吊销公钥验签，强制校验 iss / aud；
    - HS256：仅兼容本次升级前已签发的旧令牌（ADH_SECRET_KEY），关闭 aud/iss 校验；
    - 其它算法（none / RS256 / ES256 等）：一律显式拒绝，绝不回退到裸 Key。
    过期抛 token_expired，类型/签名错抛 forbidden，密钥服务异常抛 503。
    """
    from backend.common import embed_sign

    if not token or not str(token).strip():
        raise EmbedTokenError("token_expired", "缺少嵌入令牌", 401)
    try:
        header = jwt.get_unverified_header(token)
    except Exception:
        raise EmbedTokenError("forbidden", "嵌入令牌格式无效", 401) from None

    alg = str(header.get("alg") or "")
    try:
        if alg == "EdDSA":
            kid = str(header.get("kid") or "")
            found = embed_sign.get_public_key_for_kid(kid) if kid else None
            if not found:
                raise EmbedTokenError("forbidden", "嵌入令牌签名密钥未知或已吊销", 401)
            payload = jwt.decode(
                token, found[0], algorithms=["EdDSA"],
                issuer=embed_sign.JWT_ISSUER, audience=embed_sign.JWT_AUDIENCE,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        elif alg == "HS256":
            # 存量旧令牌兼容分支（平台内部密钥签名，外部不可伪造）
            payload = jwt.decode(
                token, ADH_SECRET_KEY, algorithms=["HS256"],
                options={"verify_aud": False, "verify_iss": False},
            )
        else:
            raise EmbedTokenError("forbidden", "嵌入令牌签名算法不被允许", 401)
    except jwt.ExpiredSignatureError:
        raise EmbedTokenError("token_expired", "嵌入令牌已过期，请重新获取令牌", 401) from None
    except EmbedTokenError:
        raise
    except embed_sign.EmbedSignConfigError as e:
        raise EmbedTokenError("token_verify_unavailable", str(e) or "令牌验签服务暂不可用", 503) from e
    except jwt.InvalidTokenError:
        raise EmbedTokenError("forbidden", "嵌入令牌无效", 401) from None
    except Exception:
        raise EmbedTokenError("forbidden", "嵌入令牌无效", 401) from None
    typ = str(payload.get("typ") or payload.get("type") or "")
    if typ != expected_typ:
        raise EmbedTokenError("forbidden", "令牌类型不匹配，不允许用于该接口", 403)
    try:
        app_id = int(payload.get("app_id") or 0)
        uid = int(payload.get("uid") or 0)
        rid = int(payload.get("role_id") or 0)
    except (TypeError, ValueError):
        raise EmbedTokenError("forbidden", "嵌入令牌应用或身份声明非法", 401) from None
    if app_id <= 0 or (uid <= 0 and rid <= 0):
        raise EmbedTokenError("forbidden", "嵌入令牌缺少有效应用或绑定角色", 401)
    payload["app_id"] = app_id
    if uid > 0:
        payload["uid"] = uid
    if rid > 0:
        payload["role_id"] = rid
    return payload

def parse_allowed_dashboards(raw) -> list[int]:
    """把 DB 中的 allowed_dashboards（JSON 串/列表/None）解析为非空正整数列表（保序去重）。"""
    if raw is None or raw == "":
        return []
    val = raw
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except (ValueError, TypeError):
            return []
    if not isinstance(val, (list, tuple)):
        return []
    out: list[int] = []
    for x in val:
        if isinstance(x, bool):
            continue
        try:
            n = int(x)
        except (ValueError, TypeError):
            continue
        if n > 0 and n not in out:
            out.append(n)
    return out

def resolve_embed_access_user(token: str) -> dict:
    """中间件嵌入令牌身份解析：严格验 typ=embed_access + 应用启用 + 绑定角色实时 active。

    换绑/解绑 bound_role_id 后旧 token 立即失效（payload.role_id 必须等于应用当前 bound_role_id）。
    返回带 embed_app_id 的 current_user，供中间件走嵌入专用白名单；
    user_id 用负数合成身份 -role_id（非 0 以通过身份非空校验，且绝不等于任何真实用户 id）。
    """
    payload = decode_scoped_token(token, EMBED_ACCESS_TYP)
    app_id = payload["app_id"]
    role_claim = int(payload.get("role_id") or 0)
    app = get_app_by_id(app_id)
    if not app:
        raise EmbedTokenError("app_disabled", "嵌入应用不存在", 401)
    if app.get("status") != "active":
        raise EmbedTokenError("app_disabled", "嵌入应用已停用", 401)
    bound_rid = int(app.get("bound_role_id") or 0)
    if bound_rid <= 0 or role_claim != bound_rid:
        raise EmbedTokenError("forbidden", "应用绑定角色已变更或未配置，请重新获取令牌", 401)
    from backend.common.db import execute_query
    live = execute_query(
        "SELECT id, name, display_name, is_active FROM adh_roles WHERE id = %s",
        (bound_rid,), fetchone=True)
    if not live or int(live.get("is_active") or 0) != 1:
        raise EmbedTokenError("forbidden", "绑定的角色不存在或已停用", 401)
    role_key = live.get("name") or ""
    role_label = (live.get("display_name") or role_key).strip()
    user = {
        "user_id": -bound_rid,
        "username": f"嵌入角色:{role_label}",
        "role": role_key,
        "embed_app_id": app_id,
        "embed_role_id": bound_rid,
        "embed_preview": bool(payload.get("preview")),
    }
    if "grant_id" in payload or "grant_dashboards" in payload or "grant_datasets" in payload:
        user["embed_grant"] = {
            "grant_id": str(payload.get("grant_id") or ""),
            "dashboard_ids": parse_allowed_dashboards(payload.get("grant_dashboards")),
            "dataset_ids": parse_allowed_dashboards(payload.get("grant_datasets")),
            "locked_params": payload.get("locked_params") if isinstance(payload.get("locked_params"), dict) else {},
            "locked_args": payload.get("locked_args") if isinstance(payload.get("locked_args"), dict) else {},
        }
    return user


# Application CRUD
def get_app_by_id(app_id: int) -> dict | None:
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM adh_applications WHERE id = %s", (app_id,))
                return cur.fetchone()
    except Exception as e:
        logger.error("Failed to get app: %s", e)
        return None

def find_app_by_api_key(api_key: str, include_disabled: bool = False) -> dict | None:
    """Find an application by API key：先按前 12 位前缀索引粗筛（含未写前缀的存量行），再逐个 bcrypt 终验。"""
    key = (api_key or "").strip()
    if not key:
        return None
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                clauses = ["(app_key_prefix = %s OR app_key_prefix IS NULL)"]
                params: list = [key[:12]]
                if not include_disabled:
                    clauses.append("status = 'active'")
                cur.execute(
                    f"SELECT * FROM adh_applications WHERE {' AND '.join(clauses)}",
                    tuple(params),
                )
                apps = cur.fetchall()
        for app in apps:
            if verify_api_key(key, app["app_key_hash"]):
                return app
        return None
    except Exception as e:
        logger.error("Failed to find app by key: %s", e)
        return None

def create_application(
    name: str, description: str, enable_chat: bool,
    allowed_dashboards: list | None, allowed_tables: list | None,
    rate_limit: int, created_by: int,
    bound_role_id: int | None = None, rate_limit_per_min: int | None = None,
) -> tuple[bool, str, int, str]:
    """Create a new application. Returns (success, message, app_id, api_key)."""
    from backend.common import embed_sign

    api_key = generate_api_key()
    key_hash = hash_api_key(api_key)
    key_id = embed_sign.generate_app_key_id()
    key_prefix = embed_sign.app_key_prefix_of(api_key)
    now = _now_str()
    per_min = int(rate_limit_per_min or rate_limit or 60)
    dash_json = json.dumps([int(x) for x in (allowed_dashboards or [])], ensure_ascii=False)
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO adh_applications "
                    "(name, app_key_hash, app_key_id, app_key_prefix, status, enable_chat, allowed_dashboards, allowed_tables, "
                    "rate_limit, rate_limit_per_min, bound_role_id, description, created_by, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, 'active', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        name, key_hash, key_id, key_prefix, 1 if enable_chat else 0,
                        dash_json,
                        json.dumps(allowed_tables, ensure_ascii=False) if allowed_tables else None,
                        rate_limit, per_min, bound_role_id, description, created_by, now, now,
                    ),
                )
                app_id = int(cur.lastrowid)
            conn.commit()
        return True, "创建成功", app_id, api_key
    except Exception as e:
        logger.error("Failed to create application: %s", e)
        return False, "创建失败", 0, ""

def update_application(
    app_id: int, name: str = None, description: str = None,
    enable_chat: bool = None, allowed_dashboards: list = None,
    allowed_tables: list = None, rate_limit: int = None, status: str = None,
    bound_role_id=_UNSET, rate_limit_per_min=_UNSET,
) -> tuple[bool, str]:
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM adh_applications WHERE id = %s", (app_id,))
                if not cur.fetchone():
                    return False, "应用不存在"
                updates = []
                params = []
                if name is not None:
                    updates.append("name = %s")
                    params.append(name)
                if description is not None:
                    updates.append("description = %s")
                    params.append(description)
                if enable_chat is not None:
                    updates.append("enable_chat = %s")
                    params.append(1 if enable_chat else 0)
                if allowed_dashboards is not None:
                    updates.append("allowed_dashboards = %s")
                    params.append(json.dumps([int(x) for x in allowed_dashboards], ensure_ascii=False))
                if allowed_tables is not None:
                    updates.append("allowed_tables = %s")
                    params.append(json.dumps(allowed_tables, ensure_ascii=False))
                if rate_limit is not None:
                    updates.append("rate_limit = %s")
                    params.append(rate_limit)
                if rate_limit_per_min is not _UNSET:
                    updates.append("rate_limit_per_min = %s")
                    params.append(int(rate_limit_per_min) if rate_limit_per_min is not None else None)
                if bound_role_id is not _UNSET:
                    updates.append("bound_role_id = %s")
                    params.append(bound_role_id)
                if status is not None:
                    updates.append("status = %s")
                    params.append(status)
                if not updates:
                    return True, "无需更新"
                updates.append("updated_at = %s")
                params.append(_now_str())
                params.append(app_id)
                cur.execute(
                    f"UPDATE adh_applications SET {', '.join(updates)} WHERE id = %s",
                    params,
                )
            conn.commit()
        return True, "更新成功"
    except Exception as e:
        logger.error("Failed to update application: %s", e)
        return False, "更新失败"

def delete_application(app_id: int) -> tuple[bool, str]:
    """Delete an application by ID."""
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM adh_applications WHERE id = %s", (app_id,))
                if not cur.fetchone():
                    return False, "应用不存在"
                cur.execute("DELETE FROM adh_applications WHERE id = %s", (app_id,))
            conn.commit()
        return True, "删除成功"
    except Exception as e:
        logger.error("Failed to delete application: %s", e)
        return False, "删除失败"

def rotate_api_key(app_id: int) -> tuple[bool, str, str]:
    from backend.common import embed_sign

    new_key = generate_api_key()
    new_hash = hash_api_key(new_key)
    key_prefix = embed_sign.app_key_prefix_of(new_key)
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE adh_applications SET app_key_hash = %s, app_key_prefix = %s, "
                    "app_key_id = COALESCE(NULLIF(app_key_id, ''), %s), updated_at = %s WHERE id = %s",
                    (new_hash, key_prefix, embed_sign.generate_app_key_id(), _now_str(), app_id),
                )
            conn.commit()
        return True, "Key已轮换", new_key
    except Exception as e:
        logger.error("Failed to rotate key: %s", e)
        return False, "轮换失败", ""

def list_applications(page: int = 1, size: int = 50, search: str = "") -> tuple[list[dict], int]:
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                where_clauses = []
                params = []
                if search:
                    where_clauses.append("name LIKE %s")
                    params.append(f"%{search}%")
                where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
                cur.execute(f"SELECT COUNT(*) AS cnt FROM adh_applications{where_sql}", params)
                total = cur.fetchone()["cnt"]
                offset = (page - 1) * size
                cur.execute(
                    f"SELECT id, name, status, enable_chat, allowed_dashboards, allowed_tables, "
                    f"rate_limit, rate_limit_per_min, bound_role_id, description, last_used_at, "
                    f"created_by, created_at, updated_at "
                    f"FROM adh_applications{where_sql} ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
                    params + [size, offset],
                )
                items = cur.fetchall()
                return items, total
    except Exception as e:
        logger.error("Failed to list applications: %s", e)
        return [], 0

def update_last_used(app_id: int):
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE adh_applications SET last_used_at = %s WHERE id = %s",
                    (_now_str(), app_id),
                )
            conn.commit()
    except Exception as e:
        logger.warning("Failed to update last_used: %s", e)


# Embed Logs
def log_embed_action(
    app_id: int, user_id: str, user_name: str, action: str,
    detail: str = "", ip_address: str = "", status: str = "success",
    error_message: str = "",
):
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                # id 为 AUTO_INCREMENT，不显式写毫秒时间戳（同毫秒并发曾撞主键静默丢日志）。
                cur.execute(
                    "INSERT INTO adh_embed_logs "
                    "(app_id, user_id, user_name, action, detail, ip_address, "
                    "status, error_message, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        int(app_id or 0), str(user_id or ""), str(user_name or ""), str(action or "")[:64],
                        str(detail or "")[:1000], str(ip_address or "")[:64],
                        str(status or "success")[:16], str(error_message or "")[:1000], _now_str(),
                    ),
                )
            conn.commit()
    except Exception as e:
        logger.warning("Failed to write embed log: %s", e)

def list_embed_logs(
    page: int = 1, size: int = 50, app_id: int = 0,
    user_id: str = "", status: str = "",
) -> tuple[list[dict], int]:
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                where_clauses = []
                params = []
                if app_id:
                    where_clauses.append("app_id = %s")
                    params.append(app_id)
                if user_id:
                    where_clauses.append("user_id = %s")
                    params.append(user_id)
                if status:
                    where_clauses.append("status = %s")
                    params.append(status)
                where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
                cur.execute(f"SELECT COUNT(*) AS cnt FROM adh_embed_logs{where_sql}", params)
                total = cur.fetchone()["cnt"]
                offset = (page - 1) * size
                cur.execute(
                    f"SELECT id, app_id, user_id, user_name, action, detail, "
                    f"ip_address, status, error_message, created_at "
                    f"FROM adh_embed_logs{where_sql} ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
                    params + [size, offset],
                )
                return cur.fetchall(), total
    except Exception as e:
        logger.error("Failed to list embed logs: %s", e)
        return [], 0
