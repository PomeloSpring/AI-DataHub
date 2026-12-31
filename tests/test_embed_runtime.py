"""看板嵌入运行时与权限回归（按角色绑定 bound_role_id）。

覆盖：
- 中间件 embed_access 白名单（含方法维度）与 token typ/过期/签名；
- 管理 CRUD 校验（400/422）与 preview-token；
- verify/refresh 产品路径：身份只取绑定角色 bound_role_id（请求体 user_id 忽略），
  应用停用/角色停用/换绑角色/解绑角色 fail-closed，角色看板授权撤权实时生效；
- 运行时看板详情剥除 SQL/datasource_id/owner_id，单图刷新按绑定角色裁决与结果脱敏、孤儿图表 404；
- embed token 不能访问白名单外任何接口（含绑定 admin 角色与普通 admin JWT 反向调用）；
- 非 admin 仅持 embed:read 可读写分离（读 200、写/preview 403），无码角色全 403。
"""
from __future__ import annotations

import time
import uuid

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend.common import api_permission, auth, embed_auth
from backend.common.api_permission import add_api_permission_middleware, is_embed_access_route_allowed
from backend.common.db import execute_query, execute_write
from backend.core.role_service import current_bound_role_id, role_service
from backend.modules.auth.services.auth_service import create_access_token
from backend.modules.platform.api import embed as embed_api
from backend.modules.platform.api import embed_runtime
from backend.modules.viz.services import dataset_service


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def env(monkeypatch):
    embed_runtime.limiter.clear()

    admin_row = execute_query(
        "SELECT id, username FROM adh_users WHERE username = 'admin' AND status = 'active' LIMIT 1",
        fetchone=True,
    )
    assert admin_row, "测试库需存在 active admin 用户"

    boards = execute_query("SELECT id FROM adh_dashboards WHERE status = 'enabled' ORDER BY id DESC") or []
    assert len(boards) >= 3, "需至少 3 个 enabled 看板用于角色授权/白名单交集测试"
    v1, v2, nv1 = (int(boards[0]["id"]), int(boards[1]["id"]), int(boards[2]["id"]))

    app = FastAPI()
    add_api_permission_middleware(app)
    app.include_router(embed_api.router, prefix="/api/embed")
    app.include_router(embed_runtime.router, prefix="/api/embed")

    @app.get("/api/auth/me")
    def _me():
        return {"ok": True}

    @app.get("/api/vis-library/components")
    def _vis_components():
        return {"items": []}

    admin_token = create_access_token(
        {"user_id": int(admin_row["id"]), "username": admin_row["username"], "role": "admin"}
    )

    token_suffix = uuid.uuid4().hex[:8]
    rid_a = role_service.create_role(f"pytest_emb_a_{token_suffix}", f"嵌入测试角色A{token_suffix}")
    time.sleep(0.02)
    rid_b = role_service.create_role(f"pytest_emb_b_{token_suffix}", f"嵌入测试角色B{token_suffix}")
    try:
        role_service.set_role_dashboards(rid_a, [v1, v2])
        role_service.set_role_dashboards(rid_b, [v1])

        with TestClient(app) as client:
            admin_h = _bearer(admin_token)
            suffix = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
            payload = {
                "name": f"pytest-embed-{suffix}",
                "description": "pytest 临时嵌入应用",
                "allowed_dashboards": [v1],
                "bound_role_id": rid_a,
                "rate_limit": 1000,
                "rate_limit_per_min": 1000,
            }
            r = client.post("/api/embed/applications", json=payload, headers=admin_h)
            assert r.status_code == 200, r.text
            app_id = int(r.json()["id"])
            api_key = r.json()["api_key"]

            ctx = {
                "client": client,
                "admin_h": admin_h,
                "app_id": app_id,
                "api_key": api_key,
                "app_name": payload["name"],
                "bound_rid": rid_a,
                "bound_role_label": f"嵌入测试角色A{token_suffix}",
                "other_rid": rid_b,
                "admin_uid": int(admin_row["id"]),
                "v1": v1,
                "v2": v2,
                "nv1": nv1,
            }
            try:
                yield ctx
            finally:
                app_ids = [app_id] + list(ctx.get("extra_app_ids", []))
                for aid in app_ids:
                    try:
                        client.delete(f"/api/embed/applications/{aid}", headers=admin_h)
                    finally:
                        embed_auth.delete_application(aid)
                        execute_write("DELETE FROM adh_embed_logs WHERE app_id = %s", (aid,))
    finally:
        role_service.delete_role(rid_a)
        role_service.delete_role(rid_b)
        embed_runtime.limiter.clear()


def _verify(client: TestClient, api_key: str, **extra) -> dict:
    r = client.post("/api/embed/auth/verify", json={"api_key": api_key, **extra})
    assert r.status_code == 200, r.text
    return r.json()


# ── 纯函数白名单与 token ────────────────────────────────────────────────

def test_embed_route_whitelist_pure():
    allowed = [
        ("GET", "/api/embed/dashboards"),
        ("GET", "/api/embed/dashboards/123"),
        ("GET", "/api/vis-library/components"),
        ("GET", "/api/vis-library/components/1"),
        ("GET", "/api/vis-library/categories"),
        ("POST", "/api/embed/dashboards/123/charts/456/refresh"),
        ("GET", "/api/embed/datasets"),
        ("POST", "/api/embed/datasets/123/query"),
    ]
    denied = [
        ("POST", "/api/embed/dashboards"),
        ("POST", "/api/embed/dashboards/123"),
        ("PUT", "/api/embed/dashboards/123"),
        ("DELETE", "/api/embed/dashboards/123"),
        ("POST", "/api/embed/dashboards/123/charts"),
        ("POST", "/api/embed/datasets"),
        ("GET", "/api/embed/datasets/123"),
        ("GET", "/api/embed/datasets/123/query"),
        ("POST", "/api/embed/datasets/abc/query"),
        ("POST", "/api/embed/datasets/123/query/extra"),
        ("DELETE", "/api/embed/datasets/123"),
        ("GET", "/api/embed/options/datasets"),
        ("POST", "/api/vis-library/components"),
        ("GET", "/api/embed/applications"),
        ("POST", "/api/embed/applications"),
        ("POST", "/api/embed/applications/1/preview-token"),
        ("GET", "/api/embed/logs"),
        ("GET", "/api/embed/options/users"),
        ("GET", "/api/embed/options/roles"),
        ("GET", "/api/auth/me"),
        ("GET", "/api/embed/dashboards/123/other"),
    ]
    for m, p in allowed:
        assert is_embed_access_route_allowed(m, p) is True, (m, p)
    for m, p in denied:
        assert is_embed_access_route_allowed(m, p) is False, (m, p)


def test_scoped_token_typ_and_expiry():
    at, _ = embed_auth.create_embed_access_token(10, 20)
    rt, _ = embed_auth.create_embed_refresh_token(10, 20)
    assert embed_auth.peek_token_typ(at) == embed_auth.EMBED_ACCESS_TYP
    assert embed_auth.peek_token_typ(rt) == embed_auth.EMBED_REFRESH_TYP
    assert embed_auth.decode_scoped_token(at, embed_auth.EMBED_ACCESS_TYP)["uid"] == 20

    with pytest.raises(embed_auth.EmbedTokenError) as e1:
        embed_auth.decode_scoped_token(rt, embed_auth.EMBED_ACCESS_TYP)
    assert (e1.value.code, e1.value.status_code) == ("forbidden", 403)

    expired, _ = embed_auth.create_embed_access_token(10, 20, ttl_minutes=-5)
    with pytest.raises(embed_auth.EmbedTokenError) as e2:
        embed_auth.decode_scoped_token(expired, embed_auth.EMBED_ACCESS_TYP)
    assert (e2.value.code, e2.value.status_code) == ("token_expired", 401)

    with pytest.raises(embed_auth.EmbedTokenError) as e3:
        embed_auth.decode_scoped_token(at + "tamper", embed_auth.EMBED_ACCESS_TYP)
    assert e3.value.code == "forbidden"

    # 绑定角色令牌：含 role_id、不含 uid；既无 uid 又无 role_id 的令牌拒解
    at_role, _ = embed_auth.create_embed_access_token(10, None, role_id=42)
    p_role = embed_auth.decode_scoped_token(at_role, embed_auth.EMBED_ACCESS_TYP)
    assert p_role["role_id"] == 42 and "uid" not in p_role
    at_none, _ = embed_auth.create_embed_access_token(10, None)
    with pytest.raises(embed_auth.EmbedTokenError) as e4:
        embed_auth.decode_scoped_token(at_none, embed_auth.EMBED_ACCESS_TYP)
    assert e4.value.status_code == 401


# ── 管理端校验与权限 ────────────────────────────────────────────────────

def test_management_validation_and_options(env):
    c, h = env["client"], env["admin_h"]

    r = c.get("/api/embed/options/roles", headers=h)
    assert r.status_code == 200
    roles = r.json()["items"]
    assert roles and all(x["name"] and x["display_name"] and "is_active" in x for x in roles)
    assert all("password_hash" not in x for x in roles)
    assert any(int(x["id"]) == env["bound_rid"] for x in roles)

    r = c.get("/api/embed/options/users", headers=h)
    assert r.status_code == 200
    users = r.json()["items"]
    assert users and all(u["display_name"] for u in users)
    assert all("password_hash" not in u for u in users)

    r = c.get("/api/embed/options/dashboards", headers=h)
    assert r.status_code == 200
    opts = r.json()["items"]
    assert opts and {"id", "name", "workspace_name"} <= set(opts[0].keys())

    r = c.get("/api/embed/options/datasets", headers=h)
    assert r.status_code == 200
    ds_opts = r.json()["items"]
    assert all({"id", "name"} <= set(d.keys()) for d in ds_opts)

    # allowed_datasets 显式清空与设置，读回均为正整数数组
    r = c.put(f"/api/embed/applications/{env['app_id']}", json={"allowed_datasets": None}, headers=h)
    assert r.status_code == 200
    detail = c.get(f"/api/embed/applications/{env['app_id']}", headers=h).json()
    assert detail["allowed_datasets"] == []
    if ds_opts:
        pick = [int(ds_opts[0]["id"])]
        r = c.put(f"/api/embed/applications/{env['app_id']}", json={"allowed_datasets": pick}, headers=h)
        assert r.status_code == 200, r.text
        detail = c.get(f"/api/embed/applications/{env['app_id']}", headers=h).json()
        assert detail["allowed_datasets"] == pick
        r = c.put(f"/api/embed/applications/{env['app_id']}", json={"allowed_datasets": []}, headers=h)
        assert r.status_code == 200

    r = c.get("/api/embed/applications", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 1 and isinstance(body["items"], list)
    assert "app_key_hash" not in r.text and "api_key" not in r.text
    item = next(x for x in body["items"] if x["id"] == env["app_id"])
    assert isinstance(item["allowed_dashboards"], list)
    assert item["bound_role_id"] == env["bound_rid"]
    assert item["bound_role_name"] == env["bound_role_label"]
    assert item["bound_role_inactive"] is False

    bad_payloads = [
        ({"name": "  ", "allowed_dashboards": []}, 400),
        ({"name": env["app_name"], "allowed_dashboards": []}, 400),  # 重名
        ({"name": "pytest-x", "allowed_dashboards": [999999999999]}, 400),  # 悬空看板
        ({"name": "pytest-x", "allowed_dashboards": [-1]}, 400),
        ({"name": "pytest-x", "allowed_dashboards": ["abc"]}, 400),
        ({"name": "pytest-x", "allowed_dashboards": [], "allowed_datasets": [999999999999]}, 400),  # 悬空数据集
        ({"name": "pytest-x", "allowed_dashboards": [], "allowed_datasets": [-1]}, 400),
        ({"name": "pytest-x", "allowed_dashboards": [], "allowed_datasets": ["abc"]}, 400),
        ({"name": "pytest-x", "bound_role_id": 999999999}, 400),  # 不存在角色
        ({"name": "pytest-x", "bound_role_id": -1}, 400),
        ({"name": "pytest-x", "status": "unknown"}, 400),
        ({"name": "pytest-x", "rate_limit": 0}, 422),
    ]
    for payload, want in bad_payloads:
        r = c.post("/api/embed/applications", json=payload, headers=h)
        assert r.status_code == want, (payload, r.status_code, r.text)

    # 停用角色不可绑定（400）
    assert role_service.update_role(env["other_rid"], {"is_active": 0})
    try:
        r = c.post("/api/embed/applications", json={
            "name": f"pytest-inactive-role-{uuid.uuid4().hex[:6]}",
            "allowed_dashboards": [], "bound_role_id": env["other_rid"]}, headers=h)
        assert r.status_code == 400, r.text
    finally:
        role_service.update_role(env["other_rid"], {"is_active": 1})

    # 显式清空 bound_role_id 再恢复；绑定角色被停用时回显 bound_role_inactive=True 与可读名称
    r = c.put(f"/api/embed/applications/{env['app_id']}", json={"bound_role_id": None}, headers=h)
    assert r.status_code == 200
    detail = c.get(f"/api/embed/applications/{env['app_id']}", headers=h).json()
    assert detail["bound_role_id"] is None and detail["bound_role_name"] == ""
    r = c.put(f"/api/embed/applications/{env['app_id']}", json={"bound_role_id": env["bound_rid"]}, headers=h)
    assert r.status_code == 200
    role_service.update_role(env["bound_rid"], {"is_active": 0})
    try:
        detail = c.get(f"/api/embed/applications/{env['app_id']}", headers=h).json()
        assert detail["bound_role_inactive"] is True
        assert detail["bound_role_name"] == env["bound_role_label"]
    finally:
        role_service.update_role(env["bound_rid"], {"is_active": 1})


def test_non_admin_embed_read_only(env, monkeypatch):
    """仅持 embed:read 的非 admin 角色：读通、写与 preview-token 拒；无码角色全拒。"""
    reg_rows = execute_query(
        "SELECT perm_code, api_pattern, api_method FROM adh_perm_registry "
        "WHERE perm_code IN ('embed:read', 'embed:manage') AND is_active = 1"
    )
    grants = {
        "fake_embed_reader": {"embed:read"},
        "fake_no_perm": set(),
    }

    def fake_rules(role_name):
        codes = grants.get(role_name)
        if codes is None:
            return None  # 交给原加载器
        rules = []
        for row in reg_rows:
            if row["perm_code"] not in codes:
                continue
            for pat in (row["api_pattern"] or "").split(","):
                pat = pat.strip()
                if not pat:
                    continue
                for m in (row["api_method"] or "*").split(","):
                    rules.append({"pattern": pat, "method": m.strip().upper(), "allowed": True})
        return rules

    orig_load = api_permission._load_role_apis

    def load_apis(role_name):
        r = fake_rules(role_name)
        return orig_load(role_name) if r is None else r

    def has_code(role_name, code):
        if role_name in grants:
            return code in grants[role_name]
        return code in set()

    monkeypatch.setattr(api_permission, "_load_role_apis", load_apis)
    monkeypatch.setattr(api_permission, "role_has_perm_code", has_code)
    monkeypatch.setattr(embed_api, "role_has_perm_code", has_code)

    # 使用真实中间件 role 裁决：签发 JWT 时 role 写 fake 角色名，且 monkeypatch resolve_current_user 保留该 role
    orig_resolve = auth.resolve_current_user

    def resolve(tok):
        u = orig_resolve(tok)
        if tok.startswith("fake-reader-"):
            return {**u, "role": "fake_embed_reader"}
        if tok.startswith("fake-none-"):
            return {**u, "role": "fake_no_perm"}
        return u

    monkeypatch.setattr(auth, "resolve_current_user", resolve)

    # 用 auth 的真实签名生成 token，再借前缀分流
    raw_admin = create_access_token({"user_id": 1778154925, "username": "admin", "role": "admin"})
    reader_tok = "fake-reader-" + raw_admin
    none_tok = "fake-none-" + raw_admin

    # resolve_current_user 内部 jwt.decode 会失败，因此改为按映射表返回完整用户
    def resolve2(tok):
        if tok == reader_tok:
            return {"user_id": 1791022918038, "username": "zhangsan", "role": "fake_embed_reader"}
        if tok == none_tok:
            return {"user_id": 1791022918038, "username": "zhangsan", "role": "fake_no_perm"}
        return orig_resolve(tok)

    monkeypatch.setattr(auth, "resolve_current_user", resolve2)

    c = env["client"]
    rh = _bearer(reader_tok)
    nh = _bearer(none_tok)
    assert c.get("/api/embed/applications", headers=rh).status_code == 200
    assert c.get("/api/embed/options/dashboards", headers=rh).status_code == 200
    assert c.get("/api/embed/options/users", headers=rh).status_code == 200
    assert c.get("/api/embed/options/roles", headers=rh).status_code == 200
    assert c.get("/api/embed/options/datasets", headers=rh).status_code == 200
    assert c.get("/api/embed/options/datasets", headers=nh).status_code == 403
    assert c.get("/api/embed/datasets", headers=rh).status_code == 403
    assert c.get("/api/embed/logs", headers=rh).status_code == 200
    assert c.post("/api/embed/applications", json={"name": "no"}, headers=rh).status_code == 403
    assert c.put(f"/api/embed/applications/{env['app_id']}", json={"description": "x"}, headers=rh).status_code == 403
    assert c.post(f"/api/embed/applications/{env['app_id']}/preview-token", json={}, headers=rh).status_code == 403
    assert c.delete(f"/api/embed/applications/{env['app_id']}", headers=rh).status_code == 403

    assert c.get("/api/embed/applications", headers=nh).status_code == 403
    assert c.get("/api/embed/logs", headers=nh).status_code == 403


# ── verify / refresh 与运行时正向 ──────────────────────────────────────

def test_verify_refresh_and_runtime_positive(env):
    c = env["client"]
    tokens = _verify(c, env["api_key"], user_id="1", user_name="spoofed")
    at, rt = tokens["embed_access_token"], tokens["embed_refresh_token"]
    assert tokens["expires_in"] > 800 and tokens["embed_token"] == at

    # 身份只取 bound_role_id，body 传的 user_id=1 被忽略
    payload = embed_auth.decode_scoped_token(at, embed_auth.EMBED_ACCESS_TYP)
    assert payload["role_id"] == env["bound_rid"] and "uid" not in payload

    h = _bearer(at)
    r = c.get("/api/embed/dashboards", headers=h)
    assert r.status_code == 200
    assert [x["id"] for x in r.json()["items"]] == [env["v1"]]

    r = c.get(f"/api/embed/dashboards/{env['v1']}", headers=h)
    assert r.status_code == 200, r.text
    dash = r.json()
    assert dash["id"] == env["v1"] and "params" in dash and "page_params" in dash
    # 不透露主持久化缓存（避免绕过绑定角色 RLS/脱敏），改由前端实时按绑定身份刷新
    assert all(c["data_cache"] is None and c["can_refresh"] is True for c in dash["charts"])
    forbidden_keys = {
        "sql_query", "sqlQuery", "raw_sql", "rawSql", "secured_sql", "base_sql",
        "datasource_id", "datasourceId", "physical_table", "physicalTable",
        "catalog_ref", "owner_id", "editable", "app_key_hash",
    }

    def _all_keys(node):
        if isinstance(node, dict):
            for k, v in node.items():
                yield k
                yield from _all_keys(v)
        elif isinstance(node, list):
            for x in node:
                yield from _all_keys(x)

    leaked = forbidden_keys & set(_all_keys(dash))
    assert not leaked, leaked

    assert c.get("/api/vis-library/components", headers=h).status_code == 200

    # refresh 轮换出新 access
    r = c.post("/api/embed/auth/refresh", json={"refresh_token": rt})
    assert r.status_code == 200, r.text
    new_at = r.json()["embed_access_token"]
    assert embed_auth.decode_scoped_token(new_at, embed_auth.EMBED_ACCESS_TYP)["role_id"] == env["bound_rid"]

    # preview-token（管理端签发，不向浏览器暴露 App Key）
    r = c.post(f"/api/embed/applications/{env['app_id']}/preview-token",
               json={"dashboard_id": env["v1"]}, headers=env["admin_h"])
    assert r.status_code == 200, r.text
    pdata = r.json()
    assert pdata["dashboard_id"] == env["v1"] and "api_key" not in pdata
    assert embed_auth.peek_token_typ(pdata["embed_access_token"]) == embed_auth.EMBED_ACCESS_TYP

    # preview-token 传不在白名单的看板 → 403
    r = c.post(f"/api/embed/applications/{env['app_id']}/preview-token",
               json={"dashboard_id": env["v2"]}, headers=env["admin_h"])
    assert r.status_code == 403

    # 日志按应用名与可读 detail 返回
    r = c.get("/api/embed/logs", params={"app_id": env["app_id"]}, headers=env["admin_h"])
    assert r.status_code == 200
    logs = r.json()["items"]
    assert logs and all(x["app_name"] == env["app_name"] for x in logs)
    assert all(x["detail"] for x in logs)


def test_chart_refresh_bound_identity_strip_and_orphan(env, monkeypatch):
    c = env["client"]
    tokens = _verify(c, env["api_key"])
    h = _bearer(tokens["embed_access_token"])
    dash = c.get(f"/api/embed/dashboards/{env['v1']}", headers=h).json()
    chart_id = int(dash["charts"][0]["id"])
    other_chart = execute_query(
        "SELECT id FROM adh_charts WHERE dashboard_id <> %s LIMIT 1", (env["v1"],), fetchone=True
    )

    called = {}

    def fake_refresh(did, cid, **kwargs):
        called.update(did=did, cid=cid, **kwargs)
        return {"columns": ["v"], "rows": [[1]], "row_count": 1,
                "sql_query": "SELECT secret FROM physical_tbl", "datasource_id": 99}

    monkeypatch.setattr(embed_runtime.chart_service, "refresh_chart", fake_refresh)
    r = c.post(f"/api/embed/dashboards/{env['v1']}/charts/{chart_id}/refresh",
               json={"params": {"days": 7}}, headers=h)
    assert r.status_code == 200, r.text
    assert called["user_id"] == -env["bound_rid"] and called["role_id"] == env["bound_rid"]
    assert called["persist_cache"] is False
    assert called["user_role"]
    assert '"sql_query":' not in r.text and '"datasource_id":' not in r.text and "secret" not in r.text

    # 其它看板的图表 → 404 且不触发取数
    called.clear()
    if other_chart:
        r = c.post(f"/api/embed/dashboards/{env['v1']}/charts/{other_chart['id']}/refresh",
                   json={}, headers=h)
        assert r.status_code == 404 and r.json()["code"] == "chart_not_found"
        assert not called

    # 可读错因原文透传（如容量排队），不回通用兜底
    def busy_refresh(*a, **k):
        raise ValueError("数据源并发已满，排队超时请稍后重试")

    monkeypatch.setattr(embed_runtime.chart_service, "refresh_chart", busy_refresh)
    r = c.post(f"/api/embed/dashboards/{env['v1']}/charts/{chart_id}/refresh", json={}, headers=h)
    assert r.status_code == 400 and "排队" in r.json()["detail"]


# ── 负向：越权与 fail-closed ────────────────────────────────────────────

def test_embed_token_blocked_outside_whitelist_and_cross_dashboard(env):
    c = env["client"]
    tokens = _verify(c, env["api_key"])
    at, rt = tokens["embed_access_token"], tokens["embed_refresh_token"]
    h = _bearer(at)

    for method, url in [
        ("GET", "/api/auth/me"),
        ("GET", "/api/embed/applications"),
        ("POST", "/api/embed/applications"),
        ("POST", f"/api/embed/applications/{env['app_id']}/preview-token"),
        ("GET", f"/api/embed/applications/{env['app_id']}"),
        ("GET", "/api/embed/options/users"),
        ("GET", "/api/embed/options/roles"),
        ("GET", "/api/embed/options/dashboards"),
        ("GET", "/api/embed/logs"),
        ("POST", "/api/embed/dashboards"),
    ]:
        r = c.request(method, url, headers=h, json={})
        assert r.status_code == 403, (method, url, r.status_code)
        assert r.json().get("code") == "forbidden"

    # refresh token 当 Bearer 用 → 403（类型不匹配，不触发前端刷新死循环）
    r = c.get(f"/api/embed/dashboards/{env['v1']}", headers=_bearer(rt))
    assert r.status_code == 403 and r.json()["code"] == "forbidden"

    # access token 调 refresh → 403
    r = c.post("/api/embed/auth/refresh", json={"refresh_token": at})
    assert r.status_code == 403 and r.json()["code"] == "forbidden"

    # 角色可见但未在应用 allowed_dashboards 内 → 403 dashboard_not_allowed
    r = c.get(f"/api/embed/dashboards/{env['v2']}", headers=h)
    assert r.status_code == 403 and r.json()["code"] == "dashboard_not_allowed"

    # 在 allowed_dashboards 内但绑定角色不可见 → 同样 403
    c.put(f"/api/embed/applications/{env['app_id']}",
          json={"allowed_dashboards": [env["v1"], env["nv1"]]}, headers=env["admin_h"])
    r = c.get(f"/api/embed/dashboards/{env['nv1']}", headers=h)
    assert r.status_code == 403 and r.json()["code"] == "dashboard_not_allowed"

    # 不改 key 白名单，仅实时撤销绑定角色的 v1 看板授权 → v1 立即从运行时列表与详情消失
    assert role_service.set_role_dashboards(env["bound_rid"], [env["v2"]])
    r_list = c.get("/api/embed/dashboards", headers=h)
    assert [x["id"] for x in r_list.json()["items"]] == []
    r_rev = c.get(f"/api/embed/dashboards/{env['v1']}", headers=h)
    assert r_rev.status_code == 403 and r_rev.json()["code"] == "dashboard_not_allowed"
    assert role_service.set_role_dashboards(env["bound_rid"], [env["v1"], env["v2"]])
    c.put(f"/api/embed/applications/{env['app_id']}",
          json={"allowed_dashboards": [env["v1"]]}, headers=env["admin_h"])

    # 普通 admin JWT（非 embed token）也不能调运行时看板接口
    r = c.get(f"/api/embed/dashboards/{env['v1']}", headers=env["admin_h"])
    assert r.status_code == 403 and r.json()["code"] == "forbidden"

    # 换绑其它角色后 embed token 依然调不了管理接口
    c.put(f"/api/embed/applications/{env['app_id']}",
          json={"bound_role_id": env["other_rid"]}, headers=env["admin_h"])
    t_other_bound = _verify(c, env["api_key"])
    ha = _bearer(t_other_bound["embed_access_token"])
    assert c.get("/api/embed/applications", headers=ha).status_code == 403
    assert c.get("/api/auth/me", headers=ha).status_code == 403


def test_fail_closed_disabled_unbound_rebound_and_bad_key(env):
    c = env["client"]
    h_admin = env["admin_h"]
    old_at = _verify(c, env["api_key"])["embed_access_token"]

    # 停用应用：verify 与存量 access 全部失效
    assert c.put(f"/api/embed/applications/{env['app_id']}", json={"status": "disabled"}, headers=h_admin).status_code == 200
    r = c.post("/api/embed/auth/verify", json={"api_key": env["api_key"]})
    assert r.status_code == 401 and r.json()["code"] == "app_disabled"
    r = c.get(f"/api/embed/dashboards/{env['v1']}", headers=_bearer(old_at))
    assert r.status_code == 401 and r.json()["code"] == "app_disabled"

    assert c.put(f"/api/embed/applications/{env['app_id']}", json={"status": "active"}, headers=h_admin).status_code == 200

    # 解绑角色：verify 403，存量 access 401
    tokens_before_unbind = _verify(c, env["api_key"])
    at_before_unbind = tokens_before_unbind["embed_access_token"]
    old_rt = tokens_before_unbind["embed_refresh_token"]
    c.put(f"/api/embed/applications/{env['app_id']}", json={"bound_role_id": None}, headers=h_admin)
    r = c.post("/api/embed/auth/verify", json={"api_key": env["api_key"]})
    assert r.status_code == 403 and r.json()["code"] == "forbidden"
    r = c.get(f"/api/embed/dashboards/{env['v1']}", headers=_bearer(at_before_unbind))
    assert r.status_code == 401 and r.json()["code"] == "forbidden"

    # 换绑到其它角色后，原 access 立即失效，refresh 也失效
    c.put(f"/api/embed/applications/{env['app_id']}", json={"bound_role_id": env["other_rid"]}, headers=h_admin)
    r = c.get(f"/api/embed/dashboards/{env['v1']}", headers=_bearer(at_before_unbind))
    assert r.status_code == 401 and r.json()["code"] == "forbidden"
    r = c.post("/api/embed/auth/refresh", json={"refresh_token": old_rt})
    assert r.status_code == 401 and r.json()["code"] == "forbidden"
    c.put(f"/api/embed/applications/{env['app_id']}", json={"bound_role_id": env["bound_rid"]}, headers=h_admin)

    # 绑定角色停用：verify 403、存量 access 401、refresh 拒绝；重新启用后恢复
    at_before_role_disable = _verify(c, env["api_key"])["embed_access_token"]
    role_service.update_role(env["bound_rid"], {"is_active": 0})
    try:
        r = c.post("/api/embed/auth/verify", json={"api_key": env["api_key"]})
        assert r.status_code == 403 and r.json()["code"] == "forbidden"
        r = c.get(f"/api/embed/dashboards/{env['v1']}", headers=_bearer(at_before_role_disable))
        assert r.status_code == 401 and r.json()["code"] == "forbidden"
    finally:
        role_service.update_role(env["bound_rid"], {"is_active": 1})
    assert _verify(c, env["api_key"])["embed_access_token"]

    # 错误 App Key：401 + 可读 code，且不泄露内部细节
    r = c.post("/api/embed/auth/verify", json={"api_key": "ck_definitely_wrong_key_000"})
    assert r.status_code == 401 and r.json()["code"] == "forbidden"


def test_app_rate_limit_returns_429(env):
    c = env["client"]
    h_admin = env["admin_h"]
    name = f"pytest-rl-{uuid.uuid4().hex[:8]}"
    r = c.post("/api/embed/applications", json={
        "name": name, "allowed_dashboards": [env["v1"]], "bound_role_id": env["bound_rid"],
        "rate_limit_per_min": 2, "rate_limit": 2,
    }, headers=h_admin)
    assert r.status_code == 200
    app_id = int(r.json()["id"])
    key = r.json()["api_key"]
    env.setdefault("extra_app_ids", []).append(app_id)
    try:
        embed_runtime.limiter.clear()
        assert c.post("/api/embed/auth/verify", json={"api_key": key}).status_code == 200
        assert c.post("/api/embed/auth/verify", json={"api_key": key}).status_code == 200
        r3 = c.post("/api/embed/auth/verify", json={"api_key": key})
        assert r3.status_code == 429 and r3.json()["code"] == "rate_limited"
    finally:
        embed_runtime.limiter.clear()


# ── 嵌入结构接口提速与同参并发合并（纯单元，不依赖活库/外部源）────────────────

def _embed_request(app_id: int = 7) -> Request:
    req = Request({
        "type": "http", "method": "GET", "headers": [],
        "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
        "scheme": "http", "path": "/api/embed/dashboards/100", "query_string": b"",
    })
    req.state.current_user = {"embed_app_id": app_id}
    return req


def test_get_dashboard_structure_skips_decoration_and_deepcopies(monkeypatch):
    import importlib
    dsm = importlib.import_module("backend.modules.viz.services.dashboard_service")
    from backend.modules.viz.services import dashboard_refresh_service

    shared = {
        "id": 123, "name": "设备健康", "charts": [
            {"id": 1, "name": "在线数", "data_cache": {"rows": [[5]]}, "sql_query": "SELECT secret"},
        ], "layout": [], "filters": {},
    }
    monkeypatch.setattr(dsm.dashboard_cache, "get_or_set", lambda key, fn, ttl=None: shared)
    monkeypatch.setattr(type(dsm.dashboard_service), "_fetch_dashboard_payload", lambda self, did: shared)

    def _forbid_decorate(*a, **k):
        raise AssertionError("结构载荷不得调用 decorate_dashboard_payload")

    monkeypatch.setattr(dashboard_refresh_service, "decorate_dashboard_payload", _forbid_decorate)
    svc = type(dsm.dashboard_service)()
    first = svc.get_dashboard_structure(123)
    assert first is not None and first["charts"][0]["name"] == "在线数"
    first["charts"][0]["name"] = "被改写"
    first["charts"][0]["data_cache"]["rows"][0][0] = -1
    second = svc.get_dashboard_structure(123)
    assert second["charts"][0]["name"] == "在线数"
    assert second["charts"][0]["data_cache"]["rows"][0][0] == 5


def test_embed_authorize_reuses_meta_but_keeps_visibility_live(monkeypatch):
    from backend.core.role_service import current_bound_role_id

    monkeypatch.setattr(embed_runtime.embed_auth, "get_app_by_id", lambda aid: {
        "id": aid, "name": "测试嵌入应用", "status": "active", "bound_role_id": 42,
        "allowed_dashboards": [100],
    })
    monkeypatch.setattr(embed_runtime, "_get_role_row", lambda rid: {
        "id": 42, "name": "analyst", "display_name": "数据分析师", "is_active": 1,
    } if rid == 42 else None)
    monkeypatch.setattr(embed_runtime.embed_auth, "log_embed_action", lambda *a, **k: None)
    meta_calls = []

    def fake_sql(sql, params=None, **kwargs):
        if "FROM adh_dashboards" in sql and "WHERE id = %s" in sql and "SELECT id," in sql:
            meta_calls.append(params)
            return {"id": 100, "name": "设备健康", "workspace_id": 5}
        if "FROM adh_dashboards" in sql and "SELECT name" in sql:
            return {"name": "设备健康"}
        raise AssertionError(f"未预期的 SQL: {sql}")

    monkeypatch.setattr(embed_runtime, "execute_query", fake_sql)
    visible = {"ok": True}
    vis_calls = []

    def fake_allowed_boards(uid, workspace_id=0):
        vis_calls.append((uid, current_bound_role_id()))
        return [100] if visible["ok"] else []

    monkeypatch.setattr(role_service, "get_user_allowed_dashboards", fake_allowed_boards)
    req = _embed_request(app_id=7)

    app, rid, role, rlabel, meta, err = embed_runtime._authorize_dashboard(req, 100)
    assert err is None and rid == 42 and role == "analyst" and rlabel == "数据分析师"
    assert meta["name"] == "设备健康"
    assert len(meta_calls) == 1, "详情元数据只查一次"
    assert vis_calls == [(-42, 42)], "可见性必须在 bound_role_context(42) 内实时按角色授权裁决"

    # 撤权实时生效（不做可见性缓存）
    visible["ok"] = False
    *_, err2 = embed_runtime._authorize_dashboard(req, 100)
    assert err2 is not None and err2.status_code == 403
    assert err2.body and b"dashboard_not_allowed" in err2.body

    # 不在应用白名单：先被 allowed_dashboards 拒，不调用可见性/详情查询
    vis_calls.clear()
    meta_calls.clear()
    *_, err3 = embed_runtime._authorize_dashboard(req, 999)
    assert err3 is not None and err3.status_code == 403
    assert not vis_calls and not meta_calls


def test_get_embed_dashboard_uses_structure_payload_and_strips_cache(monkeypatch):
    req = _embed_request(app_id=7)
    monkeypatch.setattr(embed_runtime, "_authorize_dashboard", lambda r, did: (
        {"id": 7}, 42, "analyst", "embed_user",
        {"id": did, "name": "设备健康", "workspace_id": 5, "app_name": "测试应用"}, None))

    def _forbid_get_dashboard(*a, **k):
        raise AssertionError("嵌入详情不得走带 decorate 的 get_dashboard")

    monkeypatch.setattr(embed_runtime.dashboard_service, "get_dashboard", _forbid_get_dashboard)
    monkeypatch.setattr(embed_runtime.dashboard_service, "get_dashboard_structure", lambda did: {
        "id": did, "name": "设备健康", "layout": [], "filters": {}, "params": [],
        "charts": [{"id": 9, "name": "KPI", "chart_type": "kpi", "data_cache": {"rows": [[88]]},
                    "sql_query": "SELECT secret", "config": {"yCol": "在线数"}}],
    })
    monkeypatch.setattr(embed_runtime.embed_auth, "log_embed_action", lambda *a, **k: None)
    out = embed_runtime.get_embed_dashboard(100, req)
    assert out["charts"][0]["data_cache"] is None
    assert out["charts"][0]["can_refresh"] is True
    assert "sql_query" not in out["charts"][0]


# ── 数据集 API（外部调用方直接取数自绘图，不嵌 iframe）────────────────────

def test_dataset_api_live_default_closed_and_route_scope(env):
    """活中间件+路由：未配置 allowed_datasets 默认 fail-closed；embed 白名单与普通 JWT 边界。"""
    c = env["client"]
    at = _verify(c, env["api_key"])["embed_access_token"]
    h = _bearer(at)

    # 存量默认 allowed_datasets=NULL：列表 200 但为空，查任意数据集 403 dataset_not_allowed
    r = c.get("/api/embed/datasets", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["items"] == [] and r.json()["total"] == 0

    r = c.post("/api/embed/datasets/12345/query", json={"params": {"limit": 10}}, headers=h)
    assert r.status_code == 403 and r.json()["code"] == "dataset_not_allowed"

    # embed token 不可调管理端 options 接口，也不可写数据集路径
    assert c.get("/api/embed/options/datasets", headers=h).status_code == 403
    assert c.post("/api/embed/datasets", json={}, headers=h).status_code == 403

    # 普通 admin JWT（非 embed token）即使过中间件，也被路由 _embed_caller 拒绝
    r = c.get("/api/embed/datasets", headers=env["admin_h"])
    assert r.status_code == 403 and r.json()["code"] == "forbidden"
    # body 传 user_id 先被 extra=forbid 422 拒绝；合法 body 也在进路由前/入口处被身份门槛拒绝
    r = c.post("/api/embed/datasets/12345/query", json={"user_id": 1}, headers=env["admin_h"])
    assert r.status_code == 422
    r = c.post("/api/embed/datasets/12345/query", json={}, headers=env["admin_h"])
    assert r.status_code == 403 and r.json()["code"] == "forbidden"

    # embed token 传 user_id / datasource_id 同样 422/400 显式拒绝，不进入执行
    r = c.post("/api/embed/datasets/12345/query", json={"user_id": 1}, headers=h)
    assert r.status_code == 422
    r = c.post("/api/embed/datasets/12345/query", json={"params": {"datasource_id": 1}}, headers=h)
    assert r.status_code == 403 and r.json()["code"] == "dataset_not_allowed"


def test_dataset_query_params_validation_pure():
    from pydantic import ValidationError

    # 顶层 user_id/sql 等未声明字段直接 schema 拒绝（不静默丢弃）
    for bad_top in ({"user_id": 1}, {"sql": "SELECT 1"}, {"datasource_id": 3}):
        with pytest.raises(ValidationError):
            embed_runtime.EmbedDatasetQueryRequest(**bad_top)

    for bad_params in (
        {"sql": "SELECT 1"}, {"datasource_id": 5}, {"offset": 10}, {"user_id": 9},
        {"count_sql": "SELECT COUNT(1)"}, {"preferred_datasource_id": 3}, {"model_id": 2},
        {"page_num": 2}, {"page_size": 101}, {"page_size": 0}, {"page_size": True},
        {"args": "not-a-dict"}, {"limit": -5},
    ):
        req = embed_runtime.EmbedDatasetQueryRequest(params=bad_params)
        out, err = embed_runtime._build_dataset_query_params(req)
        assert out is None and err, (bad_params, out, err)

    # 顶层分页覆盖 params 内同名值；未传 page_num 默认第 1 页
    req = embed_runtime.EmbedDatasetQueryRequest(
        params={"page_size": 20, "limit": "50", "args": {"a": 1}}, page_size=10)
    out, err = embed_runtime._build_dataset_query_params(req)
    assert err is None
    assert out == {"page_size": 10, "page_num": 1, "limit": 50, "args": {"a": 1}}


def _patch_dataset_unit_common(monkeypatch, app_overrides=None, ds_overrides=None, visible=True):
    embed_runtime.limiter.clear()
    app = {
        "id": 7, "name": "数据接口应用", "status": "active", "bound_role_id": 42,
        "rate_limit_per_min": 1000, "allowed_datasets": [101],
    }
    app.update(app_overrides or {})
    ds = {
        "id": 101, "name": "销售日报数据集", "status": "active", "visibility": "workspace",
        "owner_id": 999, "paginable": 1, "description": "按天销售", "source_type": "sql",
        "field_config": [{"field": "dt", "label": "日期", "role": "dimension"}],
        "variables": [], "sql_query": "SELECT dt, amt FROM secret_table WHERE owner_id = ${uid}",
        "tags": "[]", "datasource_id": 88,
    }
    ds.update(ds_overrides or {})

    monkeypatch.setattr(embed_runtime.embed_auth, "get_app_by_id", lambda aid: app)
    monkeypatch.setattr(embed_runtime, "_get_role_row", lambda rid: {
        "id": 42, "name": "analyst", "display_name": "绑定角色", "is_active": 1,
    } if rid == 42 else None)
    logs = []
    monkeypatch.setattr(embed_runtime.embed_auth, "log_embed_action",
                        lambda *a, **k: logs.append((a, k)))
    monkeypatch.setattr(embed_runtime.dataset_service, "get_dataset", lambda did: dict(ds))

    def _visible(d, ident, allowed_ids=None):
        # 验证 dataset_visible_to 在 bound_role_context(42) 内执行
        assert current_bound_role_id() == 42
        return visible

    monkeypatch.setattr(embed_runtime.dataset_service, "dataset_visible_to", _visible)
    return app, ds, logs


def test_embed_dataset_query_double_gate_params_and_sanitize(monkeypatch):
    import asyncio

    app, ds, logs = _patch_dataset_unit_common(monkeypatch)
    calls = []

    def fake_query_dataset(dataset_id, params, identity):
        calls.append((dataset_id, params, identity))
        return {
            "columns": ["日期", "金额"],
            "rows": [{"日期": "2026-12-30", "金额": 12.5, "nested": {"datasource_id": 88}}],
            "row_count": 1, "total": 1,
            "paging": {"mode": "offset", "page_size": params.get("page_size"), "page_num": params.get("page_num")},
            "sql_query": "SELECT secret", "base_sql": "SELECT secret", "datasource_id": 88,
            "resolved_tables": ["secret_table"], "provenance": {"internal": 1},
            "datasource": "业务数据源A", "elapsed_ms": 12,
        }

    async def fake_run_async(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(embed_runtime.dataset_service, "query_dataset", fake_query_dataset)
    monkeypatch.setattr(embed_runtime.viz_query_pool, "run_async", fake_run_async)

    req = _embed_request(app_id=7)

    # 1) 应用白名单未包含：403，且绝不进入取数
    app["allowed_datasets"] = [202]
    resp = asyncio.run(embed_runtime.query_embed_dataset(
        101, req, embed_runtime.EmbedDatasetQueryRequest(params={"limit": 5})))
    assert resp.status_code == 403 and b"dataset_not_allowed" in resp.body
    assert calls == []

    # 2) 应用白名单包含，但绑定角色不可见：403，且绝不进入取数
    app["allowed_datasets"] = [101]
    monkeypatch.setattr(embed_runtime.dataset_service, "dataset_visible_to", lambda d, ident: False)
    resp = asyncio.run(embed_runtime.query_embed_dataset(
        101, req, embed_runtime.EmbedDatasetQueryRequest(params={"limit": 5})))
    assert resp.status_code == 403 and b"dataset_not_allowed" in resp.body
    assert calls == []
    monkeypatch.setattr(embed_runtime.dataset_service, "dataset_visible_to", lambda d, ident: True)

    # 3) 非分页数据集传 page_size：400 显式拒绝（不静默忽略）
    ds["paginable"] = 0
    resp = asyncio.run(embed_runtime.query_embed_dataset(
        101, req, embed_runtime.EmbedDatasetQueryRequest(page_size=10, page_num=1)))
    assert resp.status_code == 400 and b"pagination_not_supported" in resp.body
    assert calls == []
    ds["paginable"] = 1

    # 4) 参数含 datasource_id：400 显式拒绝，且不进入取数
    resp = asyncio.run(embed_runtime.query_embed_dataset(
        101, req, embed_runtime.EmbedDatasetQueryRequest(params={"datasource_id": 1})))
    assert resp.status_code == 400 and b"invalid_params" in resp.body
    assert calls == []

    # 5) 正常路径：身份恒取绑定角色（user_id=-42 合成身份、role_id=42），结果白名单脱敏
    out = asyncio.run(embed_runtime.query_embed_dataset(
        101, req, embed_runtime.EmbedDatasetQueryRequest(
            params={"limit": 50}, page_size=2, page_num=1)))
    assert isinstance(out, dict), out
    assert len(calls) == 1
    did_arg, params_arg, identity_arg = calls[0]
    assert did_arg == 101 and identity_arg["user_id"] == -42 and identity_arg["role_id"] == 42
    assert identity_arg["role"] == "analyst"
    assert params_arg == {"limit": 50, "page_size": 2, "page_num": 1}
    assert out["columns"] == ["日期", "金额"] and out["dataset"] == "销售日报数据集"
    assert out["dataset_id"] == 101 and out["total"] == 1
    assert "sql_query" not in out and "base_sql" not in out and "resolved_tables" not in out
    assert "provenance" not in out and "datasource_id" not in out
    assert out["datasource"] == "业务数据源A"
    assert "datasource_id" not in out["rows"][0]["nested"]

    # 6) 非 embed 身份直调（无 embed_app_id）→ 403 forbidden
    bad_req = _embed_request(app_id=0)
    bad_req.state.current_user = {"user_id": 1, "role": "admin"}
    resp = asyncio.run(embed_runtime.query_embed_dataset(101, bad_req, None))
    assert resp.status_code == 403 and b"forbidden" in resp.body
    embed_runtime.limiter.clear()


def test_list_embed_datasets_only_intersection_and_no_sql(monkeypatch):
    from backend.core.role_service import role_service

    _patch_dataset_unit_common(monkeypatch, app_overrides={"allowed_datasets": [101, 102, 103]})
    rows = [
        {"id": 101, "name": "可见且授权", "status": "active", "visibility": "workspace",
         "source_type": "sql", "description": "d1", "tags": "[\"销售\"]", "paginable": 1,
         "datasource_id": 88, "field_config": [{"field": "amt", "label": "金额"}],
         "sql_query": "SELECT secret_col FROM t", "variables": []},
        {"id": 102, "name": "应用授权但用户不可见", "status": "active", "visibility": "workspace",
         "source_type": "sql", "datasource_id": 88, "sql_query": "SELECT 1"},
        {"id": 103, "name": "用户可见但源不在可用范围", "status": "active", "visibility": "workspace",
         "source_type": "sql", "datasource_id": 89, "sql_query": "SELECT 1"},
    ]

    def fake_sql(sql, params=None, **kwargs):
        assert "sql_query" in sql  # 内部查询为算参数摘要取声明，不会原样下发
        return rows

    monkeypatch.setattr(embed_runtime, "execute_query", fake_sql)

    def fake_allowed_ds(uid):
        assert current_bound_role_id() == 42 and uid == -42
        return [101, 103]

    def fake_allowed_src(uid, workspace_id=0):
        assert current_bound_role_id() == 42 and uid == -42
        return [88]

    monkeypatch.setattr(role_service, "get_user_allowed_datasets", fake_allowed_ds)
    monkeypatch.setattr(role_service, "get_user_allowed_datasources", fake_allowed_src)
    monkeypatch.setattr(embed_runtime.dataset_service, "dataset_visible_to",
                        lambda d, ident, allowed_ids=None: int(d["id"]) in {101, 103})
    monkeypatch.setattr(embed_runtime.dataset_service, "usable_scope",
                        lambda d, ident, catalog=None, allowed_ds=None: (
                            ([{"id": 88, "name": "业务数据源A"}] if int(d["id"]) == 101 else []), []))
    monkeypatch.setattr(embed_runtime.dataset_service, "_load_datasource_catalog", lambda: {})

    from backend.semantics import param_plan
    monkeypatch.setattr(param_plan, "param_summary", lambda row: [
        {"key": "time_window", "label": "时间窗", "vars": [{"var": "start_time"}, {"var": "end_time"}]}])

    out = embed_runtime.list_embed_datasets(_embed_request(app_id=7))
    assert out["total"] == 1 and [x["id"] for x in out["items"]] == [101]
    item = out["items"][0]
    assert item["name"] == "可见且授权" and item["paginable"] is True
    assert item["usable_datasources"] == ["业务数据源A"]
    assert item["tags"] == ["销售"] and item["params"][0]["vars"][0]["var"] == "start_time"
    assert "sql_query" not in item and "datasource_id" not in item


# ── 按角色绑定：ContextVar 角色裁决与数据集可见性无 admin/属主旁路 ──────────

def test_bound_role_context_ignores_user_id_and_enforces_active(env):
    rid_a, rid_b, admin_uid = env["bound_rid"], env["other_rid"], env["admin_uid"]
    assert current_bound_role_id() is None

    with role_service.bound_role_context(rid_a):
        assert current_bound_role_id() == rid_a
        roles = role_service.get_user_roles(admin_uid, 0)
        assert [int(r["id"]) for r in roles] == [rid_a]
        assert set(role_service.get_user_allowed_dashboards(admin_uid)) == {env["v1"], env["v2"]}
        # 内层嵌套切换绑定角色（如内层调用覆盖）退出后恢复原绑定
        with role_service.bound_role_context(rid_b):
            assert set(role_service.get_user_allowed_dashboards(-999)) == {env["v1"]}
        assert current_bound_role_id() == rid_a

    # 退出上下文后不泄漏：未授权用户身份按原 uid 解析
    assert current_bound_role_id() is None
    assert not role_service.get_user_roles(env["admin_uid"] + 999999999, 0)

    # 角色停用后 ContextVar 分支强制 is_active=1，返回空角色与空授权（fail-closed）
    role_service.update_role(rid_b, {"is_active": 0})
    try:
        with role_service.bound_role_context(rid_b):
            assert not role_service.get_user_roles(admin_uid)
            assert role_service.get_user_allowed_dashboards(admin_uid) == []
            assert role_service.get_user_allowed_datasets(admin_uid) == []
            assert role_service.get_user_allowed_datasources(admin_uid) == []
    finally:
        role_service.update_role(rid_b, {"is_active": 1})


def test_dataset_visible_to_bound_role_no_admin_or_owner_bypass():
    ws_ds = {"id": 501, "visibility": "workspace", "owner_id": 777}
    priv_ds = {"id": 502, "visibility": "private", "owner_id": 777}
    admin_ident = {"user_id": -1, "username": "admin", "role": "admin", "role_id": 1}
    owner_ident = {"user_id": -42, "username": "r42", "role": "analyst", "role_id": 42}

    # 即使 identity.role='admin' 或角色 id 恰好等于 admin(1)，也只认角色授权且要求 workspace 可见
    assert dataset_service.dataset_visible_to(ws_ds, admin_ident, allowed_ids={501}) is True
    assert dataset_service.dataset_visible_to(ws_ds, admin_ident, allowed_ids=set()) is False
    assert dataset_service.dataset_visible_to(priv_ds, admin_ident, allowed_ids={502}) is False
    # 属主身份也不旁路
    assert dataset_service.dataset_visible_to(priv_ds, owner_ident, allowed_ids={502}) is False
    assert dataset_service.dataset_visible_to(ws_ds, owner_ident, allowed_ids={501}) is True


def test_dataset_query_live_role_intersection(env, monkeypatch):
    """活产品路径：key allowed_datasets 命中但角色未授权数据集 → 403 dataset_not_allowed；
    角色授权后（visibility=workspace）进入取数且 identity 为绑定角色；私有数据集即使角色授权也不可见。"""
    c = env["client"]
    ds_row = execute_query(
        "SELECT id, name FROM adh_datasets WHERE status = 'active' AND visibility = 'workspace' ORDER BY id LIMIT 1",
        fetchone=True)
    assert ds_row, "测试库需至少一个 workspace 数据集"
    ds_id = int(ds_row["id"])

    at = _verify(c, env["api_key"])["embed_access_token"]
    h = _bearer(at)
    assert c.put(f"/api/embed/applications/{env['app_id']}",
                 json={"allowed_datasets": [ds_id]}, headers=env["admin_h"]).status_code == 200

    # key 白名单含该数据集，但角色未授权 → 403
    role_service.set_role_datasets(env["bound_rid"], [])
    r = c.post(f"/api/embed/datasets/{ds_id}/query", json={"params": {"limit": 5}}, headers=h)
    assert r.status_code == 403 and r.json()["code"] == "dataset_not_allowed"
    assert c.get("/api/embed/datasets", headers=h).json()["items"] == []

    # 角色授权该数据集后：角色维度可见（若数据源未授权给角色，usable_scope 仍可能拦列表，详情/查询看 dataset_visible_to）
    role_service.set_role_datasets(env["bound_rid"], [ds_id])
    with role_service.bound_role_context(env["bound_rid"]):
        ds_full = dataset_service.get_dataset(ds_id)
        ident = {"user_id": -env["bound_rid"], "username": "r", "role": "x",
                 "role_id": env["bound_rid"], "workspace_id": 0}
        assert dataset_service.dataset_visible_to(ds_full, ident) is True
        assert dataset_service.dataset_visible_to(dict(ds_full, visibility="private"), ident) is False

    # 私有数据集：即使写入角色数据集授权，role='admin' 也不旁路
    role_service.set_role_datasets(env["bound_rid"], [ds_id])
    ident_admin = {"user_id": -env["bound_rid"], "username": "r", "role": "admin",
                   "role_id": env["bound_rid"], "workspace_id": 0}
    assert dataset_service.dataset_visible_to(
        {"id": ds_id, "visibility": "private", "owner_id": -env["bound_rid"]}, ident_admin) is False
