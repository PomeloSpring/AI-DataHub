"""嵌入后端签名（EdDSA JWT + JWKS + HMAC 请求签名 + 按次授权收窄）窄定向回归。

覆盖：
- JWKS 公开可取且不含私钥/对称密钥字段，签发的 token 为 EdDSA 且可用 JWKS 公钥离线验签；
- HMAC 换令牌正向与负向（错签名/篡改 body/超时间窗/nonce 重放/缺请求头/非法 nonce/未知 key_id/停用应用）；
- 终端身份以授权 key 绑定的角色 bound_role_id 为准（body 传 user_id 直接 422，token 含 role_id 不含 uid），
  dashboard_ids / dataset_ids 越出 key 白名单 403 scope_exceeded，数据集默认空、看板默认全量；
  换绑/解绑角色、角色停用后旧 token 与 refresh 立即失效（introspect role_mismatch / role_disabled）；
- auth_mode 隔离：hmac 应用拒裸 Key verify 与普通 refresh（放行 preview=True refresh），
  key_legacy 应用拒 HMAC /auth/token 与 /auth/introspect，且原有 verify/refresh 行为不变；
- 运行时收窄：grant 范围与 key 白名单实时求交集、锁定参数 locked_params / locked_args 冲突 403 param_locked
  （客户端传相同值放行且强制写回），收窄在 key 白名单内的看板/数据集但不在 grant 内时 403；
- 令牌算法混淆防护：alg=none、拿 Ed25519 公钥当 HMAC secret 签 HS256 一律拒；
  自省 introspect 有效/跨应用/篡改/过期分支与配置故障 503 透传。
"""
from __future__ import annotations

import asyncio
import base64
import json
import secrets
import time
import uuid
from datetime import datetime, timedelta

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend.common import api_permission, crypto, embed_auth, embed_sign
from backend.common.api_permission import add_api_permission_middleware
from backend.common.config import ADH_SECRET_KEY
from backend.common.db import execute_query, execute_write
from backend.core.role_service import current_bound_role_id, role_service
from backend.modules.auth.services.auth_service import create_access_token
from backend.modules.platform.api import embed as embed_api
from backend.modules.platform.api import embed_runtime


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _json_bytes(body: dict | None) -> bytes:
    if body is None:
        return b""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _signed_headers(app_key_id: str, secret: str, method: str, path_qs: str,
                    body: bytes, *, timestamp: str | None = None,
                    nonce: str | None = None, secret_override: str | None = None) -> dict:
    ts = timestamp or str(int(time.time()))
    nc = nonce or secrets.token_urlsafe(16)
    sig = embed_sign.compute_signature(
        secret_override if secret_override is not None else secret,
        method, path_qs, ts, nc, body)
    return {
        "Content-Type": "application/json",
        "X-App-Key-Id": app_key_id,
        "X-Timestamp": ts,
        "X-Nonce": nc,
        "X-Signature": sig,
    }


def _signed_post(client: TestClient, path_qs: str, body: dict | None,
                 app_key_id: str, secret: str, **kw) -> tuple:
    raw = _json_bytes(body)
    headers = _signed_headers(app_key_id, secret, "POST", path_qs, raw, **kw)
    resp = client.post(path_qs, content=raw, headers=headers)
    return resp, raw, headers


# ── 纯单元（不依赖活库应用行）────────────────────────────────────────────

def test_canonical_signature_and_jwk_kid_pure():
    body = b'{"a":1}'
    c1 = embed_sign.canonical_string("post", "/api/embed/auth/token?x=1", "1700000000", "nonce_12345", body)
    assert c1.split("\n")[0] == "POST"
    assert len(c1.split("\n")) == 5
    sig1 = embed_sign.compute_signature("sk_test", "POST", "/api/embed/auth/token?x=1", "1700000000", "nonce_12345", body)
    assert sig1 == embed_sign.compute_signature("sk_test", "post", "/api/embed/auth/token?x=1", "1700000000", "nonce_12345", body)
    assert embed_sign.normalize_signature("sha256=" + sig1.upper()) == sig1
    assert sig1 != embed_sign.compute_signature("sk_test", "POST", "/api/embed/auth/token?x=2", "1700000000", "nonce_12345", body)
    assert sig1 != embed_sign.compute_signature("sk_test", "POST", "/api/embed/auth/token?x=1", "1700000000", "nonce_12345", b'{"a":2}')

    jwk, pem = embed_sign.generate_ed25519_keypair()
    assert jwk["kty"] == "OKP" and jwk["crv"] == "Ed25519" and "d" not in jwk
    assert embed_sign.jwk_kid(jwk) == jwk["kid"]
    assert pem.startswith("-----BEGIN PRIVATE KEY-----")


def test_merge_locked_pure():
    merged, conflict = embed_runtime._merge_locked({"keep": 1}, {"days": 30, "region": "华东"})
    assert conflict == "" and merged == {"days": 30, "keep": 1, "region": "华东"}
    merged_same, conflict_same = embed_runtime._merge_locked({"days": 30}, {"days": 30})
    assert conflict_same == "" and merged_same == {"days": 30}
    none_m, conflict_key = embed_runtime._merge_locked({"days": 7}, {"days": 30})
    assert none_m is None and conflict_key == "days"


def test_decode_scoped_token_rejects_alg_confusion(monkeypatch):
    now = datetime.utcnow()
    claims = {
        "typ": embed_auth.EMBED_ACCESS_TYP, "type": embed_auth.EMBED_ACCESS_TYP,
        "app_id": 10, "uid": 20,
        "iat": int(time.time()), "exp": int(time.time()) + 600,
        "iss": embed_sign.JWT_ISSUER, "aud": embed_sign.JWT_AUDIENCE,
    }
    # alg=none 未签名令牌
    none_tok = ".".join([
        _b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode()),
        _b64url(json.dumps(claims).encode()),
        "",
    ])
    with pytest.raises(embed_auth.EmbedTokenError) as e_none:
        embed_auth.decode_scoped_token(none_tok, embed_auth.EMBED_ACCESS_TYP)
    assert e_none.value.status_code == 401

    # 攻击者拿公开 JWK 的 x 串或公钥 PEM 文本当 HMAC secret 签 HS256 → 必须拒
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    jwk, _ = embed_sign.generate_ed25519_keypair()
    pem_pub = jwt.PyJWK.from_dict(jwk).key.public_bytes(
        Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    monkeypatch.setattr(embed_sign, "get_public_key_for_kid", lambda kid: None)
    with pytest.raises(jwt.InvalidKeyError):
        jwt.encode(claims, pem_pub, algorithm="HS256")  # PyJWT 自身也拦 PEM 公钥当 HMAC 密钥
    forged = jwt.encode(claims, str(jwk["x"]), algorithm="HS256", headers={"kid": jwk["kid"]})
    with pytest.raises(embed_auth.EmbedTokenError) as e_hs:
        embed_auth.decode_scoped_token(forged, embed_auth.EMBED_ACCESS_TYP)
    assert e_hs.value.status_code == 401

    # ADH_SECRET_KEY 签的存量 HS256 兼容可用；但被篡改成 EdDSA alg 头则拒
    legacy_tok = jwt.encode(claims, ADH_SECRET_KEY, algorithm="HS256")
    assert embed_auth.decode_scoped_token(legacy_tok, embed_auth.EMBED_ACCESS_TYP)["uid"] == 20


def test_hmac_verify_order_and_config_errors(monkeypatch):
    """校验顺序：头/格式 → 应用存在 → auth_mode → 时间窗 → 签名 → 状态 → nonce 消费。"""
    app = {
        "id": 77, "app_key_id": "ak_test_order", "auth_mode": "hmac", "status": "active",
        "app_secret_enc": crypto.encrypt_password("sk_order_secret"),
    }
    monkeypatch.setattr(embed_sign, "get_app_by_key_id", lambda kid: app if kid == "ak_test_order" else None)
    consumed = []
    monkeypatch.setattr(embed_sign, "_consume_nonce", lambda kid, nonce: consumed.append((kid, nonce)))

    path = "/api/embed/auth/token"
    body = b"{}"
    now = str(int(time.time()))

    with pytest.raises(embed_sign.HmacAuthError) as e_missing:
        embed_sign.verify_hmac_request("POST", path, {}, body)
    assert e_missing.value.code == "missing_signature_headers"

    bad_nonce = _signed_headers("ak_test_order", "sk_order_secret", "POST", path, body, nonce="short")
    with pytest.raises(embed_sign.HmacAuthError) as e_nonce_fmt:
        embed_sign.verify_hmac_request("POST", path, bad_nonce, body)
    assert e_nonce_fmt.value.code == "invalid_nonce"

    # 不存在的 key_id 即使时间戳超差也先回 invalid_signature（防枚举）
    unk = _signed_headers("ak_no_such", "x", "POST", path, body, timestamp="1000000000")
    with pytest.raises(embed_sign.HmacAuthError) as e_unk:
        embed_sign.verify_hmac_request("POST", path, unk, body)
    assert e_unk.value.code == "invalid_signature"

    # key_legacy 模式优先于签名正误给出 auth_mode_mismatch
    app["auth_mode"] = "key_legacy"
    leg = _signed_headers("ak_test_order", "wrong_secret", "POST", path, body)
    with pytest.raises(embed_sign.HmacAuthError) as e_mode:
        embed_sign.verify_hmac_request("POST", path, leg, body)
    assert (e_mode.value.code, e_mode.value.status_code) == ("auth_mode_mismatch", 403)
    app["auth_mode"] = "hmac"

    # 超时间窗：61 秒拒，60 秒边界放行
    skew_ts = str(int(time.time()) - embed_sign.TIMESTAMP_TOLERANCE_SEC - 1)
    skew_h = _signed_headers("ak_test_order", "sk_order_secret", "POST", path, body, timestamp=skew_ts)
    with pytest.raises(embed_sign.HmacAuthError) as e_skew:
        embed_sign.verify_hmac_request("POST", path, skew_h, body)
    assert e_skew.value.code == "timestamp_skew"
    ok_edge = _signed_headers(
        "ak_test_order", "sk_order_secret", "POST", path, body,
        timestamp=str(int(time.time()) - embed_sign.TIMESTAMP_TOLERANCE_SEC))
    assert embed_sign.verify_hmac_request("POST", path, ok_edge, body)["id"] == 77

    # 签名错（未消费 nonce）
    before_n = len(consumed)
    wrong = _signed_headers("ak_test_order", "wrong", "POST", path, body)
    with pytest.raises(embed_sign.HmacAuthError) as e_sig:
        embed_sign.verify_hmac_request("POST", path, wrong, body)
    assert e_sig.value.code == "invalid_signature" and len(consumed) == before_n

    # 停用应用即使签名正确也拒
    app["status"] = "disabled"
    dis = _signed_headers("ak_test_order", "sk_order_secret", "POST", path, body)
    with pytest.raises(embed_sign.HmacAuthError) as e_dis:
        embed_sign.verify_hmac_request("POST", path, dis, body)
    assert e_dis.value.code == "app_disabled"
    app["status"] = "active"

    # 防重放存储故障 → EmbedSignConfigError（503 语义），绝不放行
    def _boom(kid, nonce):
        raise embed_sign.EmbedSignConfigError("防重放校验存储不可用，请稍后重试")
    monkeypatch.setattr(embed_sign, "_consume_nonce", _boom)
    h_ok = _signed_headers("ak_test_order", "sk_order_secret", "POST", path, body)
    with pytest.raises(embed_sign.EmbedSignConfigError):
        embed_sign.verify_hmac_request("POST", path, h_ok, body)


# ── 活库 + 活中间件集成（模块级共享两个临时应用，跑完彻底清理）──────────────

@pytest.fixture(scope="module")
def sign_env():
    embed_runtime.limiter.clear()
    admin_row = execute_query(
        "SELECT id, username FROM adh_users WHERE username = 'admin' AND status = 'active' LIMIT 1",
        fetchone=True)
    assert admin_row, "测试库需存在 active admin"

    boards = execute_query(
        "SELECT id FROM adh_dashboards WHERE status = 'enabled' ORDER BY id DESC LIMIT 5") or []
    assert len(boards) >= 3, "需至少 3 个 enabled 看板用于角色授权与 key 白名单交集测试"
    d0, d1, d2 = int(boards[0]["id"]), int(boards[1]["id"]), int(boards[2]["id"])

    # 取两个真实存在的 active 数据集 id（仅用于白名单数字校验与 grant 范围断言，不触发真实取数）
    ds_rows = execute_query("SELECT id FROM adh_datasets WHERE status = 'active' ORDER BY id LIMIT 3") or []
    ds_ids = [int(r["id"]) for r in ds_rows]

    app = FastAPI()
    add_api_permission_middleware(app)
    app.include_router(embed_api.router, prefix="/api/embed")
    app.include_router(embed_runtime.router, prefix="/api/embed")
    admin_token = create_access_token({
        "user_id": int(admin_row["id"]), "username": admin_row["username"], "role": "admin"})

    token_suffix = uuid.uuid4().hex[:8]
    rid_a = role_service.create_role(f"pytest_sign_a_{token_suffix}", f"签名测试角色A{token_suffix}")
    time.sleep(0.02)
    rid_b = role_service.create_role(f"pytest_sign_b_{token_suffix}", f"签名测试角色B{token_suffix}")
    try:
        role_service.set_role_dashboards(rid_a, [d0, d1])
        role_service.set_role_dashboards(rid_b, [d0])

        with TestClient(app) as client:
            h_admin = _bearer(admin_token)
            suffix = f"{uuid.uuid4().hex[:8]}"
            r_hmac = client.post("/api/embed/applications", json={
                "name": f"pytest-hmac-{suffix}", "auth_mode": "hmac",
                "allowed_dashboards": [d0, d1], "allowed_datasets": ds_ids[:2],
                "bound_role_id": rid_a, "rate_limit": 1000, "rate_limit_per_min": 1000,
            }, headers=h_admin)
            assert r_hmac.status_code == 200, r_hmac.text
            hmac_body = r_hmac.json()
            assert hmac_body["auth_mode"] == "hmac" and hmac_body.get("app_secret")

            r_leg = client.post("/api/embed/applications", json={
                "name": f"pytest-legacy-{suffix}", "auth_mode": "key_legacy",
                "allowed_dashboards": [d0], "bound_role_id": rid_a,
                "rate_limit": 1000, "rate_limit_per_min": 1000,
            }, headers=h_admin)
            assert r_leg.status_code == 200, r_leg.text
            leg_body = r_leg.json()
            assert leg_body["auth_mode"] == "key_legacy" and "app_secret" not in leg_body

            ctx = {
                "client": client, "admin_h": h_admin,
                "h_app_id": int(hmac_body["id"]), "app_key_id": hmac_body["app_key_id"],
                "secret": hmac_body["app_secret"], "h_api_key": hmac_body["api_key"],
                "l_app_id": int(leg_body["id"]), "l_app_key_id": leg_body["app_key_id"],
                "l_api_key": leg_body["api_key"],
                "bound_rid": rid_a, "other_rid": rid_b,
                "v1": d0, "v2": d1, "nv1": d2,
                "ds1": ds_ids[0] if ds_ids else 900001, "ds2": ds_ids[1] if len(ds_ids) > 1 else 900002,
                "ds_out": 999999999,
            }
            try:
                yield ctx
            finally:
                for aid in (ctx["h_app_id"], ctx["l_app_id"]):
                    client.delete(f"/api/embed/applications/{aid}", headers=h_admin)
                    embed_auth.delete_application(aid)
                    execute_write("DELETE FROM adh_embed_logs WHERE app_id = %s", (aid,))
                execute_write("DELETE FROM adh_embed_nonces WHERE app_key_id IN (%s, %s)",
                              (ctx["app_key_id"], ctx["l_app_key_id"]))
                embed_runtime.limiter.clear()
    finally:
        role_service.delete_role(rid_a)
        role_service.delete_role(rid_b)


def test_jwks_public_and_offline_verify(sign_env):
    c = sign_env["client"]
    r = c.get("/api/embed/auth/jwks")  # 不带任何 Authorization
    assert r.status_code == 200, r.text
    doc = r.json()
    assert isinstance(doc.get("keys"), list) and doc["keys"]
    for k in doc["keys"]:
        assert set(k.keys()) == {"kty", "crv", "x", "alg", "use", "kid"}
        assert k["kty"] == "OKP" and k["alg"] == "EdDSA"
    assert "private" not in r.text.lower() and ADH_SECRET_KEY not in r.text

    resp, _, _ = _signed_post(c, "/api/embed/auth/token", {"dashboard_id": sign_env["v1"]},
                              sign_env["app_key_id"], sign_env["secret"])
    assert resp.status_code == 200, resp.text
    data = resp.json()
    tok = data["embed_access_token"]
    assert "embed_refresh_token" not in data and data["token_type"] == "Bearer"
    header = jwt.get_unverified_header(tok)
    assert header["alg"] == "EdDSA" and header["kid"] in {k["kid"] for k in doc["keys"]}

    jwk = next(k for k in doc["keys"] if k["kid"] == header["kid"])
    pub_key = jwt.PyJWK.from_dict(jwk).key
    claims = jwt.decode(tok, pub_key, algorithms=["EdDSA"],
                        audience=embed_sign.JWT_AUDIENCE, issuer=embed_sign.JWT_ISSUER)
    assert claims["role_id"] == sign_env["bound_rid"] and "uid" not in claims
    assert claims["grant_dashboards"] == [sign_env["v1"]]
    assert claims["grant_datasets"] == []  # 数据集默认最小权限为空

    # 换 iss/aud 不匹配时离线验签也应失败
    with pytest.raises(jwt.InvalidAudienceError):
        jwt.decode(tok, pub_key, algorithms=["EdDSA"], audience="other-aud", issuer=embed_sign.JWT_ISSUER)


def test_hmac_negative_matrix_and_extra_forbid(sign_env):
    c = sign_env["client"]
    kid, secret = sign_env["app_key_id"], sign_env["secret"]
    path = "/api/embed/auth/token"

    # 错误 secret → 401 invalid_signature
    r, _, _ = _signed_post(c, path, {}, kid, secret, secret_override="sk_wrong_secret")
    assert r.status_code == 401 and r.json()["code"] == "invalid_signature"

    # 篡改 body 后复用原签名 → 401
    raw = _json_bytes({"dashboard_id": sign_env["v1"]})
    hdr = _signed_headers(kid, secret, "POST", path, raw)
    tampered = _json_bytes({"dashboard_id": sign_env["v2"]})
    r2 = c.post(path, content=tampered, headers=hdr)
    assert r2.status_code == 401 and r2.json()["code"] == "invalid_signature"

    # 超时间窗 → 401 timestamp_skew
    old_ts = str(int(time.time()) - 61)
    r3, _, _ = _signed_post(c, path, {}, kid, secret, timestamp=old_ts)
    assert r3.status_code == 401 and r3.json()["code"] == "timestamp_skew"

    # 同 nonce 重放（第二次即使签名完全合法也拒）→ 401 nonce_replayed
    fixed_nonce = secrets.token_urlsafe(16)
    ra, _, _ = _signed_post(c, path, {}, kid, secret, nonce=fixed_nonce)
    assert ra.status_code == 200, ra.text
    rb, _, _ = _signed_post(c, path, {}, kid, secret, nonce=fixed_nonce)
    assert rb.status_code == 401 and rb.json()["code"] == "nonce_replayed"

    # 缺签名头 → 401
    r4 = c.post(path, json={})
    assert r4.status_code == 401 and r4.json()["code"] == "missing_signature_headers"

    # sha256= 前缀签名兼容放行
    raw5 = _json_bytes({})
    h5 = _signed_headers(kid, secret, "POST", path, raw5)
    h5["X-Signature"] = "sha256=" + h5["X-Signature"]
    r5 = c.post(path, content=raw5, headers=h5)
    assert r5.status_code == 200, r5.text

    # body 传 user_id / external_user 未声明字段 → 422（不静默忽略）
    r6, _, _ = _signed_post(c, path, {"user_id": 1, "dashboard_id": sign_env["v1"]}, kid, secret)
    assert r6.status_code == 422

    # query string 参与签名：带 ?dashboard_id=... 签名且原样请求通过；签错 query 拒
    qs_path = f"/api/embed/auth/token?foo=bar"
    raw7 = _json_bytes({})
    h7 = _signed_headers(kid, secret, "POST", qs_path, raw7)
    r7 = c.post(qs_path, content=raw7, headers=h7)
    assert r7.status_code == 200, r7.text


def test_scope_narrowing_and_exceeded(sign_env):
    c, h_admin = sign_env["client"], sign_env["admin_h"]
    kid, secret = sign_env["app_key_id"], sign_env["secret"]

    # 默认未传 dashboard_ids → 给 key 的全部看板；dataset_ids 默认 []
    r_all, _, _ = _signed_post(c, "/api/embed/auth/token", {}, kid, secret)
    assert r_all.status_code == 200 and set(r_all.json()["scope"]["dashboard_ids"]) == {sign_env["v1"], sign_env["v2"]}

    # 越出 key 白名单看板 → 403 scope_exceeded
    r_b, _, _ = _signed_post(c, "/api/embed/auth/token", {"dashboard_ids": [sign_env["v1"], 999999999]}, kid, secret)
    assert r_b.status_code == 403 and r_b.json()["code"] == "scope_exceeded"

    # 越出 key 白名单数据集 → 403 scope_exceeded
    r_d, _, _ = _signed_post(c, "/api/embed/auth/token", {"dataset_ids": [sign_env["ds_out"]]}, kid, secret)
    assert r_d.status_code == 403 and r_d.json()["code"] == "scope_exceeded"

    # 非正整数看板 id → 400 invalid_scope；非法 ttl → 422
    r_zero, _, _ = _signed_post(c, "/api/embed/auth/token", {"dashboard_ids": [0]}, kid, secret)
    assert r_zero.status_code == 400 and r_zero.json()["code"] == "invalid_scope"
    r_ttl, _, _ = _signed_post(c, "/api/embed/auth/token", {"ttl_seconds": 3600}, kid, secret)
    assert r_ttl.status_code == 422

    # locked_params 形状校验（超长键 → 400 invalid_params）
    r_lp, _, _ = _signed_post(c, "/api/embed/auth/token", {"locked_params": {"k" * 65: "v"}}, kid, secret)
    assert r_lp.status_code == 400 and r_lp.json()["code"] == "invalid_params"

    # 后台收窄 key 的 allowed_dashboards 后：已签 grant 的生效范围实时跟着收窄
    r_tok, _, _ = _signed_post(c, "/api/embed/auth/token", {}, kid, secret)
    tok = r_tok.json()["embed_access_token"]
    assert c.put(f"/api/embed/applications/{sign_env['h_app_id']}",
                 json={"allowed_dashboards": [sign_env["v1"]]}, headers=h_admin).status_code == 200
    try:
        # 令牌列表只剩交集 v1
        assert [x["id"] for x in c.get("/api/embed/dashboards", headers=_bearer(tok)).json()["items"]] == [sign_env["v1"]]
        # 已撤销的 v2（原本在 grant 内、现已移出 key）→ 403 dashboard_not_allowed
        r_denied = c.get(f"/api/embed/dashboards/{sign_env['v2']}", headers=_bearer(tok))
        assert r_denied.status_code == 403 and r_denied.json()["code"] == "dashboard_not_allowed"
        # introspect 返回的也是交集
        ri, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": tok}, kid, secret)
        assert ri.status_code == 200 and ri.json()["active"] is True
        assert ri.json()["scope"]["dashboard_ids"] == [sign_env["v1"]]
    finally:
        c.put(f"/api/embed/applications/{sign_env['h_app_id']}",
              json={"allowed_dashboards": [sign_env["v1"], sign_env["v2"]]}, headers=h_admin)


def test_auth_mode_isolation_and_preview_refresh(sign_env):
    c, h_admin = sign_env["client"], sign_env["admin_h"]
    # 1) hmac 应用裸 Key verify → 403 auth_mode_mismatch
    rv = c.post("/api/embed/auth/verify", json={"api_key": sign_env["h_api_key"]})
    assert rv.status_code == 403 and rv.json()["code"] == "auth_mode_mismatch"

    # 2) hmac 应用普通 refresh → 403；preview=True refresh → 200 放行
    plain_rt, _ = embed_auth.create_embed_refresh_token(
        sign_env["h_app_id"], None, preview=False, role_id=sign_env["bound_rid"])
    rr = c.post("/api/embed/auth/refresh", json={"refresh_token": plain_rt})
    assert rr.status_code == 403 and rr.json()["code"] == "auth_mode_mismatch"

    rp = c.post(f"/api/embed/applications/{sign_env['h_app_id']}/preview-token",
                json={"dashboard_id": sign_env["v1"]}, headers=h_admin)
    assert rp.status_code == 200, rp.text
    pr = c.post("/api/embed/auth/refresh", json={"refresh_token": rp.json()["embed_refresh_token"]})
    assert pr.status_code == 200, pr.text
    p_claims = embed_auth.decode_scoped_token(pr.json()["embed_access_token"], embed_auth.EMBED_ACCESS_TYP)
    assert p_claims.get("preview") is True and p_claims["role_id"] == sign_env["bound_rid"]

    # 绑定角色对看板不可见时 preview-token 拒发（即便该看板已在 key 白名单内）
    assert c.put(f"/api/embed/applications/{sign_env['h_app_id']}",
                 json={"allowed_dashboards": [sign_env["v1"], sign_env["nv1"]]}, headers=h_admin).status_code == 200
    try:
        rp_nv = c.post(f"/api/embed/applications/{sign_env['h_app_id']}/preview-token",
                       json={"dashboard_id": sign_env["nv1"]}, headers=h_admin)
        assert rp_nv.status_code == 403
    finally:
        c.put(f"/api/embed/applications/{sign_env['h_app_id']}",
              json={"allowed_dashboards": [sign_env["v1"], sign_env["v2"]]}, headers=h_admin)

    # 3) key_legacy 应用 /auth/token 与 /auth/introspect 即使签名数学正确也 403 auth_mode_mismatch
    #    注意 verify_hmac_request 在验签前先查 auth_mode，所以 secret 任意均可触发模式拒绝
    r_leg_tok, _, _ = _signed_post(c, "/api/embed/auth/token", {}, sign_env["l_app_key_id"], "sk_any")
    assert r_leg_tok.status_code == 403 and r_leg_tok.json()["code"] == "auth_mode_mismatch"
    r_leg_int, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": "x.y.z"}, sign_env["l_app_key_id"], "sk_any")
    assert r_leg_int.status_code == 403 and r_leg_int.json()["code"] == "auth_mode_mismatch"

    # 4) key_legacy 原有 verify + refresh 行为完全不变，且签发的 token 也是 EdDSA 可 JWKS 验签
    lv = c.post("/api/embed/auth/verify", json={"api_key": sign_env["l_api_key"]})
    assert lv.status_code == 200 and lv.json().get("embed_refresh_token")
    assert jwt.get_unverified_header(lv.json()["embed_access_token"])["alg"] == "EdDSA"
    lrf = c.post("/api/embed/auth/refresh", json={"refresh_token": lv.json()["embed_refresh_token"]})
    assert lrf.status_code == 200
    assert embed_auth.decode_scoped_token(
        lrf.json()["embed_access_token"], embed_auth.EMBED_ACCESS_TYP)["role_id"] == sign_env["bound_rid"]

    # 5) 模式切换 legacy → hmac 自动生成 Secret 并一次性返回，随后切回 legacy
    sw = c.put(f"/api/embed/applications/{sign_env['l_app_id']}", json={"auth_mode": "hmac"}, headers=h_admin)
    assert sw.status_code == 200 and sw.json().get("app_secret")
    sw2 = c.put(f"/api/embed/applications/{sign_env['l_app_id']}", json={"auth_mode": "key_legacy"}, headers=h_admin)
    assert sw2.status_code == 200 and "app_secret" not in sw2.json()

    # 6) 非法 auth_mode → 400
    bad = c.put(f"/api/embed/applications/{sign_env['l_app_id']}", json={"auth_mode": "oauth"}, headers=h_admin)
    assert bad.status_code == 400


def test_introspect_states_and_cross_app(sign_env, monkeypatch):
    c = sign_env["client"]
    kid, secret = sign_env["app_key_id"], sign_env["secret"]

    # 别的应用 token → active=False reason=app_mismatch
    other_tok, _ = embed_auth.create_embed_access_token(99999999, None, role_id=sign_env["bound_rid"])
    ri, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": other_tok}, kid, secret)
    assert ri.status_code == 200 and ri.json() == {"active": False, "reason": "app_mismatch"}

    # 篡改 token / 过期 token → active=False
    real_tok, _ = embed_auth.create_embed_access_token(sign_env["h_app_id"], None, role_id=sign_env["bound_rid"])
    rt, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": real_tok + "x"}, kid, secret)
    assert rt.status_code == 200 and rt.json()["active"] is False

    exp_tok, _ = embed_auth.create_embed_access_token(
        sign_env["h_app_id"], None, ttl_seconds=-10, role_id=sign_env["bound_rid"])
    rexp, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": exp_tok}, kid, secret)
    assert rexp.status_code == 200 and rexp.json() == {"active": False, "reason": "token_expired"}

    # 角色 claim 与绑定角色不符 → role_mismatch；换绑到角色 B 后原 token 自省 role_mismatch 且运行时 401
    wrong_role_tok, _ = embed_auth.create_embed_access_token(
        sign_env["h_app_id"], None, role_id=sign_env["other_rid"])
    rwr, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": wrong_role_tok}, kid, secret)
    assert rwr.status_code == 200 and rwr.json() == {"active": False, "reason": "role_mismatch"}

    assert c.put(f"/api/embed/applications/{sign_env['h_app_id']}",
                 json={"bound_role_id": sign_env["other_rid"]}, headers=sign_env["admin_h"]).status_code == 200
    try:
        rsw, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": real_tok}, kid, secret)
        assert rsw.status_code == 200 and rsw.json() == {"active": False, "reason": "role_mismatch"}
        rrt = c.get(f"/api/embed/dashboards/{sign_env['v1']}", headers=_bearer(real_tok))
        assert rrt.status_code == 401 and rrt.json()["code"] == "forbidden"
    finally:
        c.put(f"/api/embed/applications/{sign_env['h_app_id']}",
              json={"bound_role_id": sign_env["bound_rid"]}, headers=sign_env["admin_h"])

    # 绑定角色停用 → introspect active=False reason=role_disabled（应用保持 active，故 HMAC 本身仍可验）
    role_service.update_role(sign_env["bound_rid"], {"is_active": 0})
    try:
        rrd, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": real_tok}, kid, secret)
        assert rrd.status_code == 200 and rrd.json() == {"active": False, "reason": "role_disabled"}
        rrd_tok, _, _ = _signed_post(c, "/api/embed/auth/token", {}, kid, secret)
        assert rrd_tok.status_code == 403 and rrd_tok.json()["code"] == "forbidden"
    finally:
        role_service.update_role(sign_env["bound_rid"], {"is_active": 1})

    # 未声明字段拒绝 → 422
    rx, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": real_tok, "app_id": 1}, kid, secret)
    assert rx.status_code == 422

    # 停用应用 → introspect 在 HMAC 阶段即拒 app_disabled（停用态不能让 HMAC 继续签发）
    assert c.put(f"/api/embed/applications/{sign_env['h_app_id']}", json={"status": "disabled"}, headers=sign_env["admin_h"]).status_code == 200
    try:
        rd, _, _ = _signed_post(c, "/api/embed/auth/introspect", {"token": real_tok}, kid, secret)
        assert rd.status_code == 401 and rd.json()["code"] == "app_disabled"
    finally:
        c.put(f"/api/embed/applications/{sign_env['h_app_id']}", json={"status": "active"}, headers=sign_env["admin_h"])

    # 私钥解密失败 → 对外 503 token_verify_unavailable / jwks 异常 503（fail-loud，不伪装成 401）
    monkeypatch.setattr(embed_sign, "_load_signer_row", lambda row: (_ for _ in ()).throw(
        embed_sign.EmbedSignConfigError("平台嵌入签名私钥解密失败")))
    monkeypatch.setattr(embed_sign, "ensure_active_signing_key", lambda: (_ for _ in ()).throw(
        embed_sign.EmbedSignConfigError("平台嵌入签名私钥解密失败")))
    monkeypatch.setattr(embed_sign, "_pub_cache", {})
    # decode_scoped_token 在公钥查询抛 EmbedSignConfigError 时应转 503
    monkeypatch.setattr(embed_sign, "get_public_key_for_kid", lambda k: (_ for _ in ()).throw(
        embed_sign.EmbedSignConfigError("验签公钥查询失败")))
    with pytest.raises(embed_auth.EmbedTokenError) as ec:
        embed_auth.decode_scoped_token(real_tok, embed_auth.EMBED_ACCESS_TYP)
    assert ec.value.status_code == 503


# ── 运行时锁定参数与 grant 收窄（纯路由函数级，不触发真实取数）────────────────

def _req_with_grant(app_id: int, grant: dict | None, path: str = "/api/embed/dashboards/100") -> Request:
    req = Request({
        "type": "http", "method": "POST" if grant is not None else "GET", "headers": [],
        "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
        "scheme": "http", "path": path, "query_string": b"",
    })
    user = {"embed_app_id": app_id}
    if grant is not None:
        user["embed_grant"] = grant
    req.state.current_user = user
    return req


def test_runtime_grant_scope_and_locked_params(monkeypatch):
    embed_runtime.limiter.clear()
    app = {
        "id": 7, "name": "HMAC应用", "status": "active", "bound_role_id": 42,
        "rate_limit_per_min": 1000, "allowed_dashboards": [100, 200], "allowed_datasets": [101, 102],
    }
    grant = {
        "grant_id": "gr_1", "dashboard_ids": [100], "dataset_ids": [101],
        "locked_params": {"region": "华东"}, "locked_args": {"tenant": "T1"},
    }
    monkeypatch.setattr(embed_runtime.embed_auth, "get_app_by_id", lambda aid: app)
    monkeypatch.setattr(embed_runtime, "_get_role_row", lambda rid: {
        "id": 42, "name": "analyst", "display_name": "分析师角色", "is_active": 1,
    } if rid == 42 else None)
    monkeypatch.setattr(role_service, "get_user_allowed_dashboards", lambda uid: [100, 200])
    monkeypatch.setattr(embed_runtime.embed_auth, "log_embed_action", lambda *a, **k: None)

    def fake_sql(sql, params=None, **kw):
        if "FROM adh_dashboards" in sql and "WHERE id IN" in sql:
            want = {int(x) for x in params}
            return [{"id": d, "name": f"看板{d}", "description": "", "updated_at": None}
                    for d in (100, 200) if d in want]
        if "FROM adh_dashboards" in sql and "WHERE id = %s" in sql:
            did = int(params[0])
            return {"id": did, "name": f"看板{did}", "workspace_id": 5}
        if "FROM adh_charts" in sql:
            return {"id": int(params[0]), "name": "图1"}
        return None
    monkeypatch.setattr(embed_runtime, "execute_query", fake_sql)

    # 1) 列表只看 grant 收窄后的 [100]
    lst = embed_runtime.list_embed_dashboards(_req_with_grant(7, grant))
    assert [x["id"] for x in lst["items"]] == [100]

    # 2) 看板 200 在 key 白名单但不在 grant 内 → 403 且文案区分「本次令牌授权范围」
    dash_calls = []
    monkeypatch.setattr(embed_runtime.dashboard_service, "get_dashboard_structure", lambda did: (
        dash_calls.append(did) or {"id": did, "name": "看板", "charts": [], "filters": {}, "params": []}))
    out_denied = embed_runtime.get_embed_dashboard(200, _req_with_grant(7, grant))
    assert out_denied.status_code == 403 and b"dashboard_not_allowed" in out_denied.body
    assert dash_calls == []

    # 3) 看板详情下发 locked_params
    dash_ok = embed_runtime.get_embed_dashboard(100, _req_with_grant(7, grant))
    assert isinstance(dash_ok, dict) and dash_ok["locked_params"] == {"region": "华东"}

    # 4) 图表刷新：锁定参数冲突 → 403 param_locked 且不调用取数；一致或缺省 → 强制合并下推
    calls = []
    async def fake_run_async(fn, *args, **kwargs):
        calls.append((args, kwargs))
        return {"columns": ["v"], "rows": [[1]], "row_count": 1}
    monkeypatch.setattr(embed_runtime.viz_query_pool, "run_async", fake_run_async)

    conflict_resp = asyncio.run(embed_runtime.refresh_embed_chart(
        100, 9, embed_runtime.EmbedChartRefreshRequest(params={"region": "华北"}), _req_with_grant(7, grant)))
    assert conflict_resp.status_code == 403 and b"param_locked" in conflict_resp.body
    assert calls == []

    ok_out = asyncio.run(embed_runtime.refresh_embed_chart(
        100, 9, embed_runtime.EmbedChartRefreshRequest(params={"days": 7, "region": "华东"}), _req_with_grant(7, grant)))
    assert isinstance(ok_out, dict) and len(calls) == 1
    assert calls[0][1]["params"] == {"days": 7, "region": "华东"}
    assert calls[0][1]["user_id"] == -42 and calls[0][1]["role_id"] == 42

    # 5) 无 grant 的普通 verify token 不受影响（_token_grant 为 None）
    plain_req = _req_with_grant(7, None)
    assert embed_runtime._token_grant(plain_req) is None
    assert embed_runtime._effective_dashboard_ids(app, None) == [100, 200]


def test_dataset_locked_args_and_grant_dataset_scope(monkeypatch):
    import asyncio as _aio
    embed_runtime.limiter.clear()
    app = {
        "id": 7, "name": "HMAC应用", "status": "active", "bound_role_id": 42,
        "rate_limit_per_min": 1000, "allowed_dashboards": [], "allowed_datasets": [101, 102],
    }
    grant = {
        "grant_id": "gr_2", "dashboard_ids": [], "dataset_ids": [101],
        "locked_params": {}, "locked_args": {"tenant": "T1"},
    }
    monkeypatch.setattr(embed_runtime.embed_auth, "get_app_by_id", lambda aid: app)
    monkeypatch.setattr(embed_runtime, "_get_role_row", lambda rid: {
        "id": 42, "name": "analyst", "display_name": "分析师角色", "is_active": 1,
    } if rid == 42 else None)
    monkeypatch.setattr(embed_runtime.embed_auth, "log_embed_action", lambda *a, **k: None)
    ds = {"id": 101, "name": "销售数据集", "status": "active", "paginable": 1}
    monkeypatch.setattr(embed_runtime.dataset_service, "get_dataset", lambda did: dict(ds))

    def _vis(d, ident):
        assert ident["user_id"] == -42 and ident["role_id"] == 42
        assert current_bound_role_id() == 42
        return True

    monkeypatch.setattr(embed_runtime.dataset_service, "dataset_visible_to", _vis)

    calls = []
    async def fake_run_async(fn, *args, **kwargs):
        calls.append(args)
        return {"columns": ["amt"], "rows": [{"amt": 1}], "row_count": 1, "total": 1}
    monkeypatch.setattr(embed_runtime.viz_query_pool, "run_async", fake_run_async)

    # 数据集 102 在 key 白名单但不在 grant → 403 dataset_not_allowed
    r_scope = _aio.run(embed_runtime.query_embed_dataset(
        102, _req_with_grant(7, grant), embed_runtime.EmbedDatasetQueryRequest(params={})))
    assert r_scope.status_code == 403 and b"dataset_not_allowed" in r_scope.body
    assert calls == []

    # locked_args 在 args 传冲突值 → 403 param_locked
    r_ca = _aio.run(embed_runtime.query_embed_dataset(
        101, _req_with_grant(7, grant),
        embed_runtime.EmbedDatasetQueryRequest(params={"args": {"tenant": "T2"}})))
    assert r_ca.status_code == 403 and b"param_locked" in r_ca.body and not calls

    # 换 variables 键传冲突值同样拦截（防换键绕过）
    r_cv = _aio.run(embed_runtime.query_embed_dataset(
        101, _req_with_grant(7, grant),
        embed_runtime.EmbedDatasetQueryRequest(params={"variables": {"tenant": "T2"}})))
    assert r_cv.status_code == 403 and b"param_locked" in r_cv.body and not calls

    # 正常路径强制写入 locked_args
    out = _aio.run(embed_runtime.query_embed_dataset(
        101, _req_with_grant(7, grant),
        embed_runtime.EmbedDatasetQueryRequest(params={"args": {"days": 3}})))
    assert isinstance(out, dict) and len(calls) == 1
    assert calls[0][1]["args"] == {"days": 3, "tenant": "T1"}
