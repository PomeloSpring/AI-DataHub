"""嵌入后端签名内核：平台 Ed25519（EdDSA）JWT 密钥对 + JWKS + 应用级 HMAC-SHA256 请求验签。

口径（与 docker/mysql/embed_backend_sign_migration.sql 对齐）：
- 终端身份恒为应用绑定角色 bound_role_id（数据权限按该角色实时裁决）；后端签名（HMAC App Secret）只用于换取/自省受限 token，
  按次授权（grant）只能在应用 allowed_dashboards / allowed_datasets 范围内收窄，绝不扩大。
- 平台令牌用专用 Ed25519 密钥对签发（私钥 AES-256-GCM 加密存 adh_embed_signing_keys），
  公钥经 JWKS 公开供集成方后端离线验签；绝不复用或外泄 ADH_SECRET_KEY。
- fail-loud：密钥/私钥解密失败、防重放存储异常均抛 EmbedSignConfigError（对外 503 配置异常），
  绝不把服务端配置故障伪装成 401 签名错误，也绝不自动重生成密钥覆盖存量私钥。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta

import jwt
import pymysql
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
)

from backend.common import crypto
from backend.common.db.metadata_db import get_metadata_conn

logger = logging.getLogger(__name__)

JWT_ALG = "EdDSA"
JWT_ISSUER = "ai-datahub"
JWT_AUDIENCE = "ai-datahub-embed"

AUTH_MODE_LEGACY = "key_legacy"
AUTH_MODE_HMAC = "hmac"
AUTH_MODES = (AUTH_MODE_LEGACY, AUTH_MODE_HMAC)

TIMESTAMP_TOLERANCE_SEC = 60
NONCE_TTL_SEC = 300
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_SIGNATURE_PREFIX_RE = re.compile(r"^sha256=", re.IGNORECASE)

_KEY_CACHE_TTL_SEC = 30.0


class EmbedSignConfigError(Exception):
    """服务端签名密钥/密文/存储配置异常：对外返回 503，绝不自动覆盖密钥或回退放行。"""


class HmacAuthError(Exception):
    """集成方请求签名/参数不合法：携带对外可读 code/message/status_code。"""

    def __init__(self, code: str, message: str, status_code: int = 401):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _public_jwk_from_x(x_b64url: str, kid: str) -> dict:
    return {
        "kty": "OKP",
        "crv": "Ed25519",
        "x": x_b64url,
        "alg": JWT_ALG,
        "use": "sig",
        "kid": kid,
    }


def jwk_kid(jwk: dict) -> str:
    """按 RFC 7638 对 OKP 公钥计算确定性 kid（同一公钥指纹恒定）。"""
    canonical = json.dumps(
        {"crv": jwk.get("crv"), "kty": jwk.get("kty"), "x": jwk.get("x")},
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return _b64url_encode(hashlib.sha256(canonical).digest())


def generate_ed25519_keypair() -> tuple[dict, str]:
    """生成 Ed25519 密钥对，返回 (public_jwk, PKCS8 PEM 明文字符串)。"""
    priv = Ed25519PrivateKey.generate()
    x_b64 = _b64url_encode(priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    kid = jwk_kid({"kty": "OKP", "crv": "Ed25519", "x": x_b64})
    jwk = _public_jwk_from_x(x_b64, kid)
    pem = priv.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode("ascii")
    return jwk, pem


# ── 密钥缓存（私钥对象与公钥 JWK，30s TTL）─────────────────────────────────
_cache_lock = threading.Lock()
_signer_cache: dict[str, tuple[float, dict]] = {}
_pub_cache: dict[str, tuple[float, tuple[Ed25519PublicKey, dict]]] = {}


def clear_key_cache() -> None:
    """清空进程内密钥缓存（密钥轮换/测试隔离用）。"""
    with _cache_lock:
        _signer_cache.clear()
        _pub_cache.clear()


def _load_private_key(pem_text: str) -> Ed25519PrivateKey:
    key = load_pem_private_key(pem_text.encode("utf-8"), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise EmbedSignConfigError("嵌入签名密钥不是 Ed25519 类型")
    return key


def _load_signer_row(row: dict) -> dict:
    kid = str(row["kid"])
    now = time.monotonic()
    with _cache_lock:
        hit = _signer_cache.get(kid)
        if hit and now - hit[0] < _KEY_CACHE_TTL_SEC:
            return hit[1]
    try:
        pem = crypto.decrypt_password(str(row["private_key_enc"] or ""))
    except Exception as e:
        logger.error("嵌入签名私钥解密失败 kid=%s: %s", kid, e)
        raise EmbedSignConfigError(
            "平台嵌入签名私钥解密失败：请确认当前 ADH_SECRET_KEY 与密钥生成时一致"
        ) from e
    try:
        priv = _load_private_key(pem)
        jwk = json.loads(row["public_jwk"])
        if not isinstance(jwk, dict):
            raise ValueError("public_jwk not object")
    except EmbedSignConfigError:
        raise
    except Exception as e:
        logger.error("嵌入签名密钥解析失败 kid=%s: %s", kid, e)
        raise EmbedSignConfigError(f"平台嵌入签名密钥格式损坏（kid={kid}）") from e
    signer = {"kid": kid, "private_key": priv, "public_jwk": jwk}
    with _cache_lock:
        _signer_cache[kid] = (time.monotonic(), signer)
    return signer


def ensure_active_signing_key() -> dict:
    """获取当前 active 签名密钥（无私钥行时生成；并发多 active 行收敛为一行签发、其余仅验签）。"""
    try:
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT kid, public_jwk, private_key_enc, status, created_at "
                    "FROM adh_embed_signing_keys WHERE status = 'active' "
                    "ORDER BY created_at ASC, kid ASC"
                )
                actives = list(cur.fetchall() or [])
                if not actives:
                    jwk, pem = generate_ed25519_keypair()
                    kid = jwk["kid"]
                    enc = crypto.encrypt_password(pem)
                    cur.execute(
                        "INSERT IGNORE INTO adh_embed_signing_keys "
                        "(kid, alg, public_jwk, private_key_enc, status) VALUES (%s, %s, %s, %s, 'active')",
                        (kid, JWT_ALG, json.dumps(jwk, ensure_ascii=False), enc),
                    )
                    conn.commit()
                    logger.info("已生成平台嵌入 Ed25519 签名密钥 kid=%s", kid)
                    cur.execute(
                        "SELECT kid, public_jwk, private_key_enc, status, created_at "
                        "FROM adh_embed_signing_keys WHERE status = 'active' "
                        "ORDER BY created_at ASC, kid ASC"
                    )
                    actives = list(cur.fetchall() or [])
                if not actives:
                    raise EmbedSignConfigError("平台嵌入签名密钥初始化失败，请检查数据库写入权限")

                # 并发初始化/极端情况下多行 active：保留最早创建的一行用于签发，其余转 verify_only 继续可验签
                keep = actives[0]
                for extra in actives[1:]:
                    cur.execute(
                        "UPDATE adh_embed_signing_keys SET status = 'verify_only' WHERE kid = %s",
                        (extra["kid"],),
                    )
                    logger.warning("收敛多余 active 签名密钥 kid=%s 为 verify_only", extra["kid"])
            conn.commit()
        finally:
            conn.close()
    except EmbedSignConfigError:
        raise
    except Exception as e:
        logger.error("读取平台嵌入签名密钥失败: %s", e)
        raise EmbedSignConfigError("平台嵌入签名密钥读取失败，请稍后重试") from e
    return _load_signer_row(keep)


def get_public_key_for_kid(kid: str) -> tuple[Ed25519PublicKey, dict] | None:
    """按 kid 取未吊销的公钥（active / verify_only）；kid 不存在或已吊销返回 None。"""
    if not kid or not str(kid).strip():
        return None
    kid = str(kid)
    now = time.monotonic()
    with _cache_lock:
        hit = _pub_cache.get(kid)
        if hit and now - hit[0] < _KEY_CACHE_TTL_SEC:
            return hit[1]
    try:
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT kid, public_jwk FROM adh_embed_signing_keys "
                    "WHERE kid = %s AND status IN ('active', 'verify_only') LIMIT 1",
                    (kid,),
                )
                row = cur.fetchone()
        finally:
            conn.close()
    except Exception as e:
        logger.error("查询嵌入验签公钥失败 kid=%s: %s", kid, e)
        raise EmbedSignConfigError("验签公钥查询失败，请稍后重试") from e
    if not row:
        return None
    try:
        jwk = json.loads(row["public_jwk"])
        pub = Ed25519PublicKey.from_public_bytes(_b64url_decode(str(jwk["x"])))
    except Exception as e:
        logger.error("嵌入验签公钥格式损坏 kid=%s: %s", kid, e)
        raise EmbedSignConfigError("验签公钥格式损坏，请联系管理员") from e
    val = (pub, jwk)
    with _cache_lock:
        _pub_cache[kid] = (now, val)
    return val


def jwks_document() -> dict:
    """生成公开 JWKS 文档（含 active 与 verify_only 公钥；异常显式抛错，绝不回空 keys 充数）。"""
    try:
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT kid, public_jwk FROM adh_embed_signing_keys "
                    "WHERE status IN ('active', 'verify_only') ORDER BY created_at ASC, kid ASC"
                )
                rows = list(cur.fetchall() or [])
        finally:
            conn.close()
    except Exception as e:
        logger.error("读取 JWKS 公钥列表失败: %s", e)
        raise EmbedSignConfigError("公钥列表读取失败，请稍后重试") from e
    keys = []
    for r in rows:
        try:
            jwk = json.loads(r["public_jwk"])
            # 严格只输出公开 JWK 白名单字段
            keys.append({
                "kty": str(jwk["kty"]),
                "crv": str(jwk["crv"]),
                "x": str(jwk["x"]),
                "alg": JWT_ALG,
                "use": "sig",
                "kid": str(r["kid"]),
            })
        except Exception as e:
            raise EmbedSignConfigError(f"JWKS 公钥数据损坏（kid={r.get('kid')}）") from e
    if not keys:
        # 确保 JWKS 端点公开首访即有可用公钥
        ensure_active_signing_key()
        return jwks_document()
    return {"keys": keys}


def encode_eddsa_jwt(claims: dict) -> str:
    signer = ensure_active_signing_key()
    return jwt.encode(
        dict(claims), signer["private_key"], algorithm=JWT_ALG,
        headers={"kid": signer["kid"], "typ": "JWT"},
    )


# ── 应用 App Key ID / App Secret 生成与解密 ───────────────────────────────
def generate_app_key_id() -> str:
    return "ak_" + secrets.token_hex(12)


def generate_app_secret() -> str:
    return "sk_" + secrets.token_hex(32)


def app_key_prefix_of(api_key: str) -> str | None:
    key = (api_key or "").strip()
    return key[:12] if key else None


def decrypt_app_secret(app: dict) -> str:
    enc = str((app or {}).get("app_secret_enc") or "")
    if not enc:
        raise EmbedSignConfigError("该应用尚未配置 App Secret，请在「看板嵌入」管理页轮换生成后再试")
    try:
        secret = crypto.decrypt_password(enc)
    except Exception as e:
        logger.error("应用 App Secret 解密失败 app_id=%s: %s", (app or {}).get("id"), e)
        raise EmbedSignConfigError("应用 App Secret 解密失败：平台加密密钥与密文不匹配") from e
    if not secret:
        raise EmbedSignConfigError("应用 App Secret 为空，请轮换生成后再试")
    return secret


# ── HMAC-SHA256 请求签名与防重放 ─────────────────────────────────────────
def canonical_string(method: str, path_qs: str, timestamp: str, nonce: str, raw_body: bytes) -> str:
    body_hash = hashlib.sha256(raw_body or b"").hexdigest()
    return f"{(method or '').upper()}\n{path_qs}\n{timestamp}\n{nonce}\n{body_hash}"


def compute_signature(secret: str, method: str, path_qs: str,
                      timestamp: str, nonce: str, raw_body: bytes) -> str:
    msg = canonical_string(method, path_qs, timestamp, nonce, raw_body).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def normalize_signature(sig: str) -> str:
    s = (sig or "").strip().lower()
    return _SIGNATURE_PREFIX_RE.sub("", s)


def get_app_by_key_id(app_key_id: str) -> dict | None:
    if not app_key_id or not str(app_key_id).strip():
        return None
    try:
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM adh_applications WHERE app_key_id = %s LIMIT 1",
                            (str(app_key_id).strip(),))
                return cur.fetchone()
        finally:
            conn.close()
    except Exception as e:
        logger.error("按 app_key_id 查询应用失败: %s", e)
        raise EmbedSignConfigError("应用信息查询失败，请稍后重试") from e


def _consume_nonce(app_key_id: str, nonce: str) -> None:
    """验签通过后落 nonce 防重放（唯一键冲突 = 重放；存储异常显式失败，绝不放行未去重请求）。"""
    expires_at = (datetime.now() + timedelta(seconds=NONCE_TTL_SEC)).strftime("%Y-%m-%d %H:%M:%S")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO adh_embed_nonces (app_key_id, nonce, expires_at, created_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (app_key_id, nonce, expires_at, now_str),
                )
            conn.commit()
        finally:
            conn.close()
    except pymysql.err.IntegrityError as e:
        if e.args and int(e.args[0] or 0) == 1062:
            raise HmacAuthError("nonce_replayed", "nonce 已被使用，疑似重放请求，请重新生成 nonce 与 timestamp", 401) from e
        logger.error("写入防重放 nonce 数据库错误: %s", e)
        raise EmbedSignConfigError("防重放校验写入失败，请稍后重试") from e
    except Exception as e:
        logger.error("写入防重放 nonce 失败: %s", e)
        raise EmbedSignConfigError("防重放校验存储不可用，请稍后重试") from e

    # 顺手低频清理过期 nonce（旁路维护失败只记日志，不影响已完成的本请求判定）
    if secrets.randbelow(100) == 0:
        try:
            conn = get_metadata_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM adh_embed_nonces WHERE expires_at < %s LIMIT 500", (now_str,))
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.warning("清理过期嵌入 nonce 失败（不影响鉴权）: %s", e)


def verify_hmac_request(method: str, path_qs: str, headers,
                        raw_body: bytes, *, now_ts: int | None = None) -> dict:
    """校验后端 HMAC 签名请求并消费 nonce；成功返回 app 行 dict，失败抛 HmacAuthError / EmbedSignConfigError。"""
    key_id = str(headers.get("x-app-key-id") or headers.get("X-App-Key-Id") or "").strip()
    timestamp = str(headers.get("x-timestamp") or headers.get("X-Timestamp") or "").strip()
    nonce = str(headers.get("x-nonce") or headers.get("X-Nonce") or "").strip()
    signature = normalize_signature(str(headers.get("x-signature") or headers.get("X-Signature") or ""))

    if not (key_id and timestamp and nonce and signature):
        raise HmacAuthError(
            "missing_signature_headers",
            "缺少 HMAC 签名请求头（X-App-Key-Id、X-Timestamp、X-Nonce、X-Signature 均必填）", 401)
    if not NONCE_RE.match(nonce):
        raise HmacAuthError("invalid_nonce", "X-Nonce 须为 8~128 位字母/数字/-/_ 随机串", 401)
    if not re.match(r"^\d{10}$", timestamp):
        raise HmacAuthError("invalid_timestamp", "X-Timestamp 须为 Unix 秒级时间戳（10 位整数）", 401)

    app = get_app_by_key_id(key_id)
    if not app:
        # 不区分 key_id 不存在与签名错误，避免枚举有效 app_key_id
        raise HmacAuthError("invalid_signature", "请求签名验证失败", 401)
    if str(app.get("auth_mode") or AUTH_MODE_LEGACY) != AUTH_MODE_HMAC:
        raise HmacAuthError("auth_mode_mismatch", "该应用未启用后端 HMAC 签名认证，请先在管理页切换认证模式", 403)

    now = int(time.time()) if now_ts is None else int(now_ts)
    if abs(now - int(timestamp)) > TIMESTAMP_TOLERANCE_SEC:
        raise HmacAuthError(
            "timestamp_skew",
            f"请求时间戳偏差超过 {TIMESTAMP_TOLERANCE_SEC} 秒，请校准服务器时钟后重试", 401)

    secret = decrypt_app_secret(app)
    expected = compute_signature(secret, method, path_qs, timestamp, nonce, raw_body)
    if not hmac.compare_digest(expected, signature):
        raise HmacAuthError("invalid_signature", "请求签名验证失败", 401)

    if app.get("status") != "active":
        raise HmacAuthError("app_disabled", "嵌入应用已停用，请联系管理员启用", 401)

    _consume_nonce(str(app["app_key_id"]), nonce)
    return app
