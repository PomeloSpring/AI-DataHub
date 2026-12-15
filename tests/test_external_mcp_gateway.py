"""对外 MCP 网关（`/mcp`）的回归门禁。

锁定的不变量（每条都对应一个会静默出错的失败模式）：

1. **工具面 = policy.allowed ∩ 网关白名单**：令牌只做「token → 身份」，网关面只给
   查询/检索（语义检索 + 语义查询 + 元数据/本体/血缘），工作空间与 AI 层一律不暴露；
2. **白名单恰好是那 16 个查询工具**：多一个都要人审，不悄悄扩面；白名单里的名字
   必须在对应组的授权面里（否则登记不到 = 静默少给能力）；
3. **授权唯一裁决点仍是 tool_policy + guarded 链**：网关不重判、不绕过（源码级锁定）；
4. **`/mcp` 自带鉴权**：无 Bearer / 无效 / 吊销 / 过期一律 401，且不区分原因；
5. **无身份 = 显式拒绝**，不得回退成"默认身份"跑工具（fail-closed）；
6. **令牌管理 API 的签发人由服务端注入**，不取请求体（护栏 §2）；
7. **管理面只给可读名、不给裸 id**：清单/选项随行带用户、工作空间、AS-BOT 的 name，
   且解析不出能力面的身份**拒签**（不得发一枚永远调不通的令牌）；
8. **范围固定只读**：`full` 显式拒签（不静默降级），历史 full 令牌拿到的工具面与 readonly 相同。
"""
import asyncio
import importlib
import inspect
from types import SimpleNamespace

import pytest
from mcp import types

from backend.modules.mind.execution import function_tools
from backend.modules.mind.execution.external_mcp import (
    GATEWAY_TOOLS,
    ExternalMcpRuntime,
    ExternalScopeError,
    asgi_app as gateway_asgi,
    exposed_tools,
    tool_index,
)
from backend.modules.mind.execution.external_mcp import server as gateway_server
from backend.modules.mind.execution.external_mcp import tokens as token_store
from backend.modules.mind.execution.external_mcp.server import _GROUP_MODULES
from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS

# 子模块必须按 sys.modules 取：`external_mcp.__init__` 不得导出与子模块同名的名字，
# 否则 import / monkeypatch 会拿到被遮蔽的函数。
gateway_app_module = importlib.import_module(
    "backend.modules.mind.execution.external_mcp.app")

ALL_BARE = {entry["bare"] for entry in tool_index().values()}


def _policy(*qualified_names):
    return SimpleNamespace(allowed=set(qualified_names))


# ── 1/2. 网关面 = 只给查询/检索的白名单 ──────────────────────────────────
# 工作空间与 AI 层一律不暴露：这些名字一旦回到网关面，外部客户端就能碰到会话工作区、
# 工作台产物、平台功能动作与写入口。
_FORBIDDEN_BARE = frozenset({
    # 工作空间 / 工作台
    "asset_list", "asset_get", "disk_status", "cleanup_candidates", "asset_archive",
    "cleanup_execute", "get_data_screen", "list_data_screens", "list_dashboard_groups",
    "list_vis_components", "get_vis_component", "create_data_screen", "update_data_screen",
    "update_data_screen_chart", "delete_data_screen", "manage_dashboard_groups",
    "save_vis_component",
    # AI 层（记忆 / 平台功能 / 系统能力）
    "list_memory", "save_memory", "delete_memory", "list_platform_functions",
    "run_platform_function", "system_usage", "system_overview", "system_capability_plan",
    # 产出物与裸 SQL
    "render_chart", "render_html", "render_report", "check_sql", "execute_sql",
    # 本体写面
    "generate_ontology_draft", "save_ontology_draft", "save_ontology_model",
    "activate_ontology_model", "import_ontology_yaml", "save_metric", "save_dimension",
    "add_ontology_objects", "update_ontology_object", "publish_ontology_model",
})

EXPECTED_GATEWAY_TOOLS = frozenset({
    "search_metadata", "get_table_schema", "list_datasources",
    "get_metrics", "get_glossary", "query_by_tags", "knowledge_search",
    "run_semantic_query", "traverse_business_network", "list_datasets", "query_dataset",
    "search_ontology", "get_ontology_model", "list_ontology_models", "get_metadata_summary",
    "get_lineage",
})


def test_gateway_surface_is_exactly_the_query_whitelist():
    """网关面必须恰好是这 16 个查询/检索工具：多一个都要人审，不悄悄扩面。"""
    assert set(GATEWAY_TOOLS) == EXPECTED_GATEWAY_TOOLS
    assert ALL_BARE == set(GATEWAY_TOOLS), (
        f"多登记={sorted(ALL_BARE - set(GATEWAY_TOOLS))} "
        f"白名单未登记={sorted(set(GATEWAY_TOOLS) - ALL_BARE)}")
    leaked = ALL_BARE & _FORBIDDEN_BARE
    assert not leaked, f"工作空间/AI 层/写动作回到网关面：{sorted(leaked)}"


def test_whitelisted_tools_are_declared_by_their_group():
    """白名单里的名字必须在对应组的授权面里，否则登记不到 = 静默少给能力。"""
    declared = set()
    for group in _GROUP_MODULES:
        _server, names = TOOL_SERVER_TOOLS.get(group, ("", []))
        declared |= set(names)
    missing = set(GATEWAY_TOOLS) - declared
    assert missing == set(), f"白名单里有授权面未声明的名字：{sorted(missing)}"


def test_workspace_and_ai_layer_groups_are_not_exposed():
    """机制组、会话工作区、工作空间产物与 AI 层整组不暴露。"""
    for group in ("ask", "skills", "workspace", "assets", "screen", "memory",
                  "functions", "system", "render", "query"):
        _server, names = TOOL_SERVER_TOOLS.get(group, ("", []))
        assert not (set(names) & ALL_BARE), f"{group} 组不应出现在网关面"


def test_scope_no_longer_changes_the_surface():
    """网关面已无写动作：readonly 与历史 full 令牌拿到的工具完全相同。"""
    policy = _policy(*tool_index().keys())
    readonly = {item["bare"] for item in exposed_tools(policy, token_store.SCOPE_READONLY)}
    full = {item["bare"] for item in exposed_tools(policy, token_store.SCOPE_FULL)}
    assert readonly == full == set(GATEWAY_TOOLS)


def test_token_scope_cannot_grant_beyond_policy():
    """任何 scope 都不得越过 policy.allowed —— 令牌不是授权来源。"""
    only = next(q for q, e in tool_index().items() if e["bare"] in GATEWAY_TOOLS)
    for scope in (token_store.SCOPE_READONLY, token_store.SCOPE_FULL):
        assert [item["qualified"] for item in exposed_tools(_policy(only), scope)] == [only]


def test_action_qualified_names_are_not_directly_callable():
    """平台功能「动作精确名」只能经 run_platform_function 派发，不作为工具暴露。"""
    action = next(iter(function_tools.FUNCTION_ACTION_SPECS.values()))["tool_name"]
    action_qualified = f"mcp__{function_tools.SERVER_NAME}__{action}"
    assert function_tools.is_action_qualified_name(action_qualified)
    policy = _policy(action_qualified, *tool_index().keys())
    exposed = {item["qualified"] for item in exposed_tools(policy, token_store.SCOPE_FULL)}
    assert action_qualified not in exposed


# ── 3. 不绕过既有裁决链 ──────────────────────────────────────────────────
def test_gateway_reuses_the_single_guarded_chain():
    """网关必须走 compat.build_guarded_handler，不得直接调 handler（否则绕过全部守卫）。"""
    src = inspect.getsource(gateway_server)
    assert "build_guarded_handler" in src
    assert 'entry["handler"](' not in src and "entry['handler'](" not in src
    assert "check_tool(" not in src and "import check_tool" not in src, (
        "网关不得自己再判一次授权（会与交互链路漂移）")


def test_guarded_chain_is_shared_not_duplicated():
    """进程内 SDK 工具与网关必须共用同一份 guarded 实现。"""
    from backend.modules.mind.execution.sdk_tools import compat

    make_tool_src = inspect.getsource(compat.make_tool)
    assert "build_guarded_handler" in make_tool_src


# ── 4. /mcp 自带鉴权 ────────────────────────────────────────────────────
async def _call_asgi(asgi_app, headers=(), method="POST"):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": method, "path": "/mcp", "headers": list(headers),
             "query_string": b"", "state": {}, "asgi": {"version": "3.0"}}
    await asgi_app(scope, receive, send)
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    head = dict((k.decode(), v.decode()) for m in sent if m["type"] == "http.response.start"
                for k, v in m.get("headers", []))
    return status, body, head


def test_missing_bearer_is_401():
    status, body, head = asyncio.run(_call_asgi(gateway_asgi))
    assert status == 401
    assert head.get("www-authenticate") == "Bearer"
    assert "unauthorized" in body.decode("utf-8")


def test_invalid_token_is_401_and_reason_is_not_disclosed(monkeypatch):
    """无效/吊销/过期一律同一个 401，不给令牌探测面。"""
    monkeypatch.setattr(token_store, "authenticate", lambda token: None)
    first = asyncio.run(_call_asgi(gateway_asgi, headers=[(b"authorization", b"Bearer adh_mcp_x")]))
    second = asyncio.run(_call_asgi(gateway_asgi, headers=[(b"authorization", b"Bearer adh_mcp_y")]))
    assert first[0] == second[0] == 401
    assert first[1] == second[1]


def test_options_preflight_does_not_require_token():
    status, body, _head = asyncio.run(_call_asgi(gateway_asgi, method="OPTIONS"))
    assert status == 204
    assert body == b""


def test_authenticated_request_reaches_the_transport(monkeypatch):
    """鉴权通过后必须把身份写进 scope.state 与 contextvar，再交给传输层。"""
    identity = {"token_id": 9, "user_id": 3, "workspace_id": 0, "as_bot_key": "",
                "tool_scope": "readonly", "name": "t"}
    monkeypatch.setattr(token_store, "authenticate", lambda token: identity)
    seen = {}

    class _FakeManager:
        async def handle_request(self, scope, receive, send):
            seen["state"] = (scope.get("state") or {}).get("adh_mcp_identity")
            seen["ctx"] = gateway_server.current_identity()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(gateway_app_module, "session_manager", lambda: _FakeManager())
    status, _body, _head = asyncio.run(
        _call_asgi(gateway_asgi, headers=[(b"authorization", b"Bearer adh_mcp_ok")]))
    assert status == 200
    assert seen["state"] == identity and seen["ctx"] == identity
    # 身份不得跨请求残留
    assert gateway_server.current_identity() is None


# ── 5. 无身份 = 显式拒绝 ────────────────────────────────────────────────
def test_tool_call_without_identity_is_rejected_not_defaulted():
    server = gateway_server.build_server()
    handler = server.request_handlers[types.CallToolRequest]
    req = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name="mcp__datahub_query__check_sql", arguments={}))
    result = asyncio.run(handler(req))
    assert result.root.isError is True
    assert "缺少可信令牌身份" in result.root.content[0].text


# ── 令牌语义（不落权限、吊销立即生效）────────────────────────────────────
class _FakeTokenDb:
    """最小内存替身：只实现 tokens.py 用到的三条语句形态。"""

    def __init__(self, rows):
        self.rows = rows

    def query(self, sql, params=None, fetchone=False):
        if "WHERE token_hash" in sql:
            digest = params[0]
            return next((r for r in self.rows.values() if r["token_hash"] == digest), None)
        if "WHERE id" in sql:
            return self.rows.get(int(params[0]))
        return list(self.rows.values()) if not fetchone else None

    def write(self, sql, params=None):
        upper = sql.upper()
        if "SET STATUS=%S" in upper:
            status, token_id, active = params
            row = self.rows.get(int(token_id))
            if row and row["status"] == active:
                row["status"] = status
                return 1
            return 0
        return 0


def _row(token_hash, *, status="active", expires_at=None, token_id=1):
    return {"id": token_id, "name": "t", "token_hash": token_hash, "user_id": 5,
            "workspace_id": 0, "as_bot_key": "", "tool_scope": "readonly",
            "status": status, "expires_at": expires_at, "last_used_at": None}


def test_authenticate_rejects_unknown_revoked_and_expired(monkeypatch):
    from datetime import datetime, timedelta

    raw = token_store.generate_token()
    rows = {
        1: _row(token_store.hash_token(raw), token_id=1),
        2: _row(token_store.hash_token("adh_mcp_revoked"), status="revoked", token_id=2),
        3: _row(token_store.hash_token("adh_mcp_expired"), token_id=3,
               expires_at=datetime.now() - timedelta(days=1)),
    }
    db = _FakeTokenDb(rows)
    monkeypatch.setattr(token_store, "execute_query", db.query)
    monkeypatch.setattr(token_store, "execute_write", db.write)

    identity = token_store.authenticate(raw)
    assert identity and identity["user_id"] == 5 and identity["tool_scope"] == "readonly"
    assert token_store.authenticate("adh_mcp_unknown") is None
    assert token_store.authenticate("adh_mcp_revoked") is None
    assert token_store.authenticate("adh_mcp_expired") is None
    assert token_store.authenticate("not-a-token") is None


def test_revoke_takes_effect_on_the_next_call(monkeypatch):
    raw = token_store.generate_token()
    db = _FakeTokenDb({1: _row(token_store.hash_token(raw), token_id=1)})
    monkeypatch.setattr(token_store, "execute_query", db.query)
    monkeypatch.setattr(token_store, "execute_write", db.write)

    assert token_store.authenticate(raw) is not None
    assert token_store.is_active(1) is True
    assert token_store.revoke_token(1) is True
    assert token_store.is_active(1) is False
    assert token_store.authenticate(raw) is None
    assert token_store.revoke_token(1) is False, "重复吊销必须报未生效，不假装成功"


def test_runtime_verify_stops_on_revoked_token(monkeypatch):
    monkeypatch.setattr(token_store, "is_active", lambda token_id: False)
    runtime = ExternalMcpRuntime(user_id=5, workspace_id=0, token_id=1, as_bot_key="")
    with pytest.raises(ExternalScopeError) as exc:
        runtime.verify()
    assert exc.value.code == "TOKEN_REVOKED"


# ── 6. 管理 API：签发人服务端注入 ────────────────────────────────────────
def test_issue_token_injects_creator_from_session(monkeypatch):
    from backend.modules.mind.api import mcp_tokens as api

    captured = {}

    def _fake_create(**kwargs):
        captured.update(kwargs)
        return {"id": 1, **kwargs}

    monkeypatch.setattr(api, "create_token", _fake_create)
    monkeypatch.setattr(api, "get_user_by_id", lambda uid: {"user_id": uid, "status": "active"})
    monkeypatch.setattr(api, "resolve_profile", lambda identity: {"policy": None})

    payload = api.TokenCreate(name="codex", user_id=5, workspace_id=0, tool_scope="readonly")
    api.issue_mcp_token(payload, user={"user_id": 7})
    assert captured["created_by"] == 7
    assert "created_by" not in api.TokenCreate.model_fields, "签发人不得由请求体提供"


def test_issue_refuses_identity_that_cannot_resolve(monkeypatch):
    """解析不出能力面就**拒签**：不得发一枚永远调不通的令牌（把配置缺口推迟到外部连接）。"""
    from fastapi import HTTPException

    from backend.modules.mind.api import mcp_tokens as api

    created = []
    monkeypatch.setattr(api, "get_user_by_id", lambda uid: {"user_id": uid, "status": "active"})
    monkeypatch.setattr(api, "create_token", lambda **kw: created.append(kw) or {"id": 1, **kw})

    def _boom(identity):
        raise ExternalScopeError("令牌所属角色没有已授权数据源", "SOURCE_REQUIRED")

    monkeypatch.setattr(api, "resolve_profile", _boom)
    payload = api.TokenCreate(name="codex", user_id=5, workspace_id=1, tool_scope="readonly")
    with pytest.raises(HTTPException) as exc:
        api.issue_mcp_token(payload, user={"user_id": 7})
    assert exc.value.status_code == 400
    assert "未签发" in str(exc.value.detail)
    assert created == [], "拒签时不得留下令牌行"


def test_issue_refuses_full_scope(monkeypatch):
    """网关只给查询/检索：full 必须显式拒签，不得静默降级成 readonly（空承诺）。"""
    from fastapi import HTTPException

    from backend.modules.mind.api import mcp_tokens as api

    created = []
    monkeypatch.setattr(api, "get_user_by_id", lambda uid: {"user_id": uid, "status": "active"})
    monkeypatch.setattr(api, "create_token", lambda **kw: created.append(kw) or {"id": 1, **kw})
    monkeypatch.setattr(api, "resolve_profile", lambda identity: {"policy": None})

    payload = api.TokenCreate(name="codex", user_id=5, workspace_id=1, tool_scope="full")
    with pytest.raises(HTTPException) as exc:
        api.issue_mcp_token(payload, user={"user_id": 7})
    assert exc.value.status_code == 400
    assert "只读" in str(exc.value.detail)
    assert created == [], "拒签时不得留下令牌行"


def test_create_token_rejects_full_scope():
    """令牌层同样拒签 full（不靠上层兜底），且不写库。"""
    with pytest.raises(token_store.TokenError) as exc:
        token_store.create_token(name="codex", user_id=5, tool_scope=token_store.SCOPE_FULL)
    assert "只读" in str(exc.value)


def test_token_list_carries_readable_names_and_never_the_hash(monkeypatch):
    """清单行必须带用户/工作空间/AS-BOT 的可读名，且永不回哈希或明文。"""
    from backend.modules.mind.api import mcp_tokens as api

    monkeypatch.setattr(api, "list_tokens", lambda: [{
        "id": 3, "name": "codex", "token_prefix": "adh_mcp_ab", "user_id": 5,
        "workspace_id": 100, "as_bot_key": "analyst", "tool_scope": "readonly",
        "status": "active", "expires_at": "", "last_used_at": "", "created_by": 7,
        "created_at": "2026-12-15 10:00:00", "effective_status": "active"}])
    tables = {
        "adh_users": {5: {"id": 5, "username": "zhangsan", "display_name": ""},
                      7: {"id": 7, "username": "admin", "display_name": "管理员"}},
        "adh_workspaces": {100: {"id": 100, "name": "华东数据"}},
        "adh_as_bots": {"analyst": {"as_bot_key": "analyst", "name": "analyst",
                                    "display_name": "数据分析师"}},
    }

    def _fake_query(sql, params=None, fetchone=False):
        for table, by_key in tables.items():
            if f"FROM {table}" in sql:
                keys = set(params or ())
                return [row for key, row in by_key.items() if not keys or key in keys]
        return []

    monkeypatch.setattr(api, "execute_query", _fake_query)
    item = api.list_mcp_tokens(user={"user_id": 7})["items"][0]
    assert item["user_name"] == "zhangsan"
    assert item["created_by_name"] == "管理员"
    assert item["workspace_name"] == "华东数据"
    assert item["as_bot_name"] == "数据分析师"
    assert "token_hash" not in item and "token" not in item


def test_token_options_give_names_not_bare_ids(monkeypatch):
    """签发表单的选项一律带可读名（前端只做选择，不手输 id）。"""
    from backend.modules.mind.api import mcp_tokens as api

    def _fake_query(sql, params=None, fetchone=False):
        if "FROM adh_users" in sql and "IN (" in sql:
            return [{"id": 5, "username": "zhangsan", "display_name": ""}]
        if "FROM adh_users" in sql:
            return [{"id": 5, "username": "zhangsan", "display_name": "",
                     "user_role": "analyst", "status": "active"}]
        if "FROM adh_workspaces" in sql:
            return [{"id": 100, "name": "华东数据", "owner_id": 5, "is_default": 0}]
        if "FROM adh_as_bots" in sql:
            return [{"as_bot_key": "analyst", "name": "analyst", "display_name": "数据分析师"}]
        return []

    monkeypatch.setattr(api, "execute_query", _fake_query)
    options = api.mcp_token_options(user={"user_id": 7})
    assert options["users"] == [{"id": 5, "name": "zhangsan", "role": "analyst", "status": "active"}]
    assert options["workspaces"][0]["name"] == "华东数据"
    assert options["workspaces"][0]["owner_name"] == "zhangsan"
    assert options["as_bots"] == [{"as_bot_key": "analyst", "name": "数据分析师"}]


def test_list_tokens_derives_expired_status_without_selecting_the_hash(monkeypatch):
    """库里 status 只记吊销；过期必须派生出来，否则管理员以为它还能用。"""
    from datetime import datetime, timedelta

    rows = [
        {"id": 1, "status": "active", "expires_at": datetime.now() - timedelta(days=1)},
        {"id": 2, "status": "active", "expires_at": None},
        {"id": 3, "status": "revoked", "expires_at": None},
    ]
    seen = {}

    def _fake_query(sql, params=None, fetchone=False):
        seen["sql"] = sql
        return rows

    monkeypatch.setattr(token_store, "execute_query", _fake_query)
    out = token_store.list_tokens()
    assert [r["effective_status"] for r in out] == ["expired", "active", "revoked"]
    assert "token_hash" not in seen["sql"], "清单查询不得把哈希带出来"


# ── 挂载与权限码登记（真源核验）─────────────────────────────────────────
def test_gateway_endpoint_and_token_routes_are_mounted():
    from backend.app.main import _iter_effective_routes, app

    paths = {getattr(r, "path", None) for r in _iter_effective_routes(app.router.routes)}
    assert "/mcp" in paths
    assert "/api/admin/mcp-tokens" in paths


def test_mcp_token_perm_code_is_registered_and_never_ai():
    from backend.common.db import execute_query

    try:
        row = execute_query(
            "SELECT perm_code, api_pattern, api_method, menu_key, is_active, ai_access "
            "FROM adh_perm_registry WHERE perm_code='mcp:token'", fetchone=True)
    except Exception as exc:  # noqa: BLE001 — 库不可用时跳过，真源核验交给迁移流程
        pytest.skip(f"元数据库不可用: {exc}")
    assert row, "mcp:token 权限码未应用到库（迁移未生效）"
    assert row["api_pattern"] == "/api/admin/mcp-tokens*"
    assert set(str(row["api_method"]).split(",")) == {"GET", "POST", "DELETE"}
    assert row["menu_key"] == "system:mcp"
    assert int(row["is_active"]) == 1
    assert row["ai_access"] == "none", "令牌即身份凭据，绝不开放给 AI"

    granted = execute_query(
        "SELECT COUNT(*) AS n FROM adh_role_perms WHERE perm_code='mcp:token'", fetchone=True)
    holders = execute_query(
        "SELECT COUNT(DISTINCT role_id) AS n FROM adh_role_perms WHERE perm_code='mcp:manage'",
        fetchone=True)
    assert int(granted["n"]) >= int(holders["n"]), "存量能管 MCP 服务的角色漏了令牌管理权"
