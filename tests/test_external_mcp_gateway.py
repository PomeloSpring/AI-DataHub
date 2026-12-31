"""对外 MCP 网关（`/mcp`）的回归门禁。

锁定的不变量（每条都对应一个会静默出错的失败模式）：

1. **工具面 = policy.allowed ∩ 网关白名单**：令牌只做「token → 身份」，网关面给「查询 + 建设」
   （语义检索/查询、元数据/本体/血缘、受治理只读 SQL 旁路，以及授权范围内的本体 / 指标 /
   维度 / 知识 / 看板建设）；
   会话工作区、资产、记忆、渲染与 ask/skills 机制组一律不暴露；
2. **白名单恰好是登记在册的 46 个**：多一个都要人审，不悄悄扩面；白名单里的名字必须在
   对应组的授权面里（否则登记不到 = 静默少给能力）；
3. **授权唯一裁决点仍是 tool_policy + guarded 链**：网关不重判、不绕过（源码级锁定）；
4. **`/mcp` 自带鉴权**：无 Bearer / 无效 / 吊销 / 过期一律 401，且不区分原因；
5. **无身份 = 显式拒绝**，不得回退成"默认身份"跑工具（fail-closed）；
6. **令牌管理 API 的签发人由服务端注入**，不取请求体（护栏 §2）；
7. **管理面只给可读名、不给裸 id**：清单/选项随行带用户、工作空间、AS-BOT 的 name，
   且解析不出能力面的身份**拒签**（不得发一枚永远调不通的令牌）；
8. **网关不设令牌范围档位**：签发/预览对 `tool_scope` 入参**显式拒收**（模型层
   `extra="forbid"` + `create_token` 抛 TokenError），不做“传了没反应”的静默丢弃；
9. **写入口不因开放而裸奔**：screen 组的写动作执行期必须各自过权限码把关
   （缺把关的写工具一旦经外部令牌可达，等于把全端样式/看板开放出去）；
10. **删除只对已失效令牌开放**：仍可用的必须先吊销（400 显式拒），不得替管理员
   把撤权动作与审计线索一起抹掉；不存在的令牌回 404，不假装成功；
11. **AS-BOT 候选按所选用户收窄**：只列角色绑定 + 额外授权（与 Chat 模式切换器
   同源），不给全库 active 清单 —— 否则签出来的令牌签发时就被 `resolve_profile` 拒。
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


# ── 1/2. 网关面 = 查询 + 建设的白名单 ─────────────────────────────────────
# 仍然不暴露的面：会话工作区、资产、记忆、渲染与 ask/skills 机制组 ——
# 这些名字一旦回到网关面，外部客户端就能碰到会话目录、个人产物与私密记忆。
# query 组（check_sql / execute_sql）已于 2026-12-16 开放：它经 execute_query_with_permission
# 施加敏感基线/RBAC/列级/RLS 并落审计，与 Chat 同一条受治理只读链，不是裸连数据源。
_FORBIDDEN_SERVERS = frozenset({
    "datahub_workspace", "datahub_assets", "datahub_memory",
    "datahub_render", "datahub_ask", "datahub_skills",
})
_FORBIDDEN_BARE = frozenset({
    # 工作空间 / 资产 / 记忆 / 渲染
    "asset_list", "asset_get", "disk_status", "cleanup_candidates", "asset_archive",
    "cleanup_execute", "list_memory", "save_memory", "delete_memory",
    "render_chart", "render_html", "render_report",
})

EXPECTED_GATEWAY_TOOLS = frozenset({
    # catalog
    "search_metadata", "get_table_schema", "list_datasources",
    # semantic
    "get_metrics", "get_glossary", "query_by_tags", "knowledge_search",
    "run_semantic_query", "traverse_business_network", "list_datasets", "query_dataset",
    "search_analysis_scenarios",
    # 2026-12-15：与 needs_probe 回抛成对的实时探量（不登记它，外部 agent 收到
    # 「先探量再定策略」的指引后无工具可用，只能猜或拿元数据快照当结论）
    "probe_object_scale",
    # query：受治理只读 SQL（先 check_sql 预检再 execute_sql）
    "check_sql", "execute_sql",
    # ontology：读面 + 建设面
    "search_ontology", "get_ontology_model", "list_ontology_models", "get_metadata_summary",
    "generate_ontology_draft", "save_ontology_draft", "save_ontology_model",
    "activate_ontology_model", "import_ontology_yaml", "save_metric", "save_dimension",
    "add_ontology_objects", "update_ontology_object", "publish_ontology_model",
    # lineage
    "get_lineage",
    # system
    "system_usage", "system_overview", "system_capability_plan",
    # screen
    "create_data_screen", "get_data_screen", "update_data_screen_chart",
    "list_data_screens", "update_data_screen", "delete_data_screen",
    "list_dashboard_groups", "manage_dashboard_groups",
    "list_vis_components", "get_vis_component", "save_vis_component",
    # functions（平台功能动作壳）
    "list_platform_functions", "run_platform_function",
})


def test_gateway_surface_is_exactly_the_registered_whitelist():
    """网关面必须恰好是登记在册的 46 个：多一个都要人审，不悄悄扩面。"""
    assert set(GATEWAY_TOOLS) == EXPECTED_GATEWAY_TOOLS
    assert len(GATEWAY_TOOLS) == 46
    assert ALL_BARE == set(GATEWAY_TOOLS), (
        f"多登记={sorted(ALL_BARE - set(GATEWAY_TOOLS))} "
        f"白名单未登记={sorted(set(GATEWAY_TOOLS) - ALL_BARE)}")
    leaked = ALL_BARE & _FORBIDDEN_BARE
    assert not leaked, f"不暴露的工具回到网关面：{sorted(leaked)}"
    servers = {q.split("__")[1] for q in tool_index() if q.count("__") >= 2}
    assert not (servers & _FORBIDDEN_SERVERS), (
        f"不暴露的组回到网关面：{sorted(servers & _FORBIDDEN_SERVERS)}")


def test_whitelisted_tools_are_declared_by_their_group():
    """白名单里的名字必须在对应组的授权面里，否则登记不到 = 静默少给能力。"""
    declared = set()
    for group in _GROUP_MODULES:
        _server, names = TOOL_SERVER_TOOLS.get(group, ("", []))
        declared |= set(names)
    # functions 壳不在 `TOOL_SERVER_TOOLS` 里（按角色动作惰性注册），单列声明面
    declared |= {spec["name"] for spec in function_tools.SHELL_TOOL_SPECS}
    missing = set(GATEWAY_TOOLS) - declared
    assert missing == set(), f"白名单里有授权面未声明的名字：{sorted(missing)}"


def test_query_and_build_groups_are_exposed_while_mechanism_groups_are_not():
    """查询与建设面必须真开放（否则是假放开）；机制组 / 会话工作区 / 记忆 / 渲染整组不暴露。"""
    for group in ("ask", "skills", "assets", "memory", "render"):
        _server, names = TOOL_SERVER_TOOLS.get(group, ("", []))
        assert not (set(names) & ALL_BARE), f"{group} 组不应出现在网关面"
    for group in ("catalog", "semantic", "query", "ontology", "lineage", "system", "screen"):
        _server, names = TOOL_SERVER_TOOLS.get(group, ("", []))
        assert set(names) & ALL_BARE, f"{group} 组应已开放却一个都没登记（假放开）"
    # query 组两个工具必须成对开放：只给 execute_sql 不给预检，等于教外部跳过护栏 §6
    assert {"check_sql", "execute_sql"} <= ALL_BARE
    assert {"check_sql", "execute_sql"} <= set(GATEWAY_TOOLS)
    assert {"list_platform_functions", "run_platform_function"} <= ALL_BARE


def test_scope_does_not_change_the_surface():
    """网关不设范围档位：readonly 与历史 full 令牌拿到的工具完全相同。"""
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
        if upper.startswith("DELETE"):
            return 1 if self.rows.pop(int(params[0]), None) is not None else 0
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


def test_delete_token_only_removes_dead_tokens(monkeypatch):
    """删除只对已失效令牌开放；仍可用的必须先吊销（显式拒绝，行不能被静默删掉）。"""
    from datetime import datetime, timedelta

    rows = {
        1: _row(token_store.hash_token("adh_mcp_live"), token_id=1),
        2: _row(token_store.hash_token("adh_mcp_revoked"), status="revoked", token_id=2),
        3: _row(token_store.hash_token("adh_mcp_expired"), token_id=3,
               expires_at=datetime.now() - timedelta(days=1)),
    }
    db = _FakeTokenDb(rows)
    monkeypatch.setattr(token_store, "execute_query", db.query)
    monkeypatch.setattr(token_store, "execute_write", db.write)

    with pytest.raises(token_store.TokenError) as exc:
        token_store.delete_token(1)
    assert "先吊销" in str(exc.value)
    assert 1 in rows, "仍可用的令牌不得被删"

    assert token_store.delete_token(2) is True
    assert token_store.delete_token(3) is True
    assert 2 not in rows and 3 not in rows

    assert token_store.delete_token(99) is False, "不存在的令牌不得假装删除成功"


def test_delete_endpoint_rejects_live_token_and_404s_unknown(monkeypatch):
    """端点口径：仍可用 400（带可操作原因）/ 不存在 404 / 成功回 ok。"""
    from fastapi import HTTPException

    from backend.modules.mind.api import mcp_tokens as api

    def _boom(token_id):
        raise api.TokenError("令牌仍可用，请先吊销再删除")

    monkeypatch.setattr(api, "delete_token", _boom)
    with pytest.raises(HTTPException) as exc:
        api.delete_mcp_token(1, user={"user_id": 7})
    assert exc.value.status_code == 400
    assert "先吊销" in exc.value.detail

    monkeypatch.setattr(api, "delete_token", lambda token_id: False)
    with pytest.raises(HTTPException) as exc:
        api.delete_mcp_token(1, user={"user_id": 7})
    assert exc.value.status_code == 404

    monkeypatch.setattr(api, "delete_token", lambda token_id: True)
    assert api.delete_mcp_token(1, user={"user_id": 7}) == {"ok": True}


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

    payload = api.TokenCreate(name="codex", user_id=5, workspace_id=0)
    api.issue_mcp_token(payload, user={"user_id": 7})
    assert captured["created_by"] == 7
    assert "created_by" not in api.TokenCreate.model_fields, "签发人不得由请求体提供"
    assert "tool_scope" not in captured, "签发不得再传范围档位（网关不设档位）"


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
    payload = api.TokenCreate(name="codex", user_id=5, workspace_id=1)
    with pytest.raises(HTTPException) as exc:
        api.issue_mcp_token(payload, user={"user_id": 7})
    assert exc.value.status_code == 400
    assert "未签发" in str(exc.value.detail)
    assert created == [], "拒签时不得留下令牌行"


def test_tool_scope_argument_is_rejected_explicitly():
    """网关不设范围档位：请求体传 tool_scope 必须被**显式拒收**（模型层 extra=forbid），
    不得静默丢弃后照常签发 —— 那会让人以为档位真生效（no-silent-degradation §1）。"""
    from pydantic import ValidationError

    from backend.modules.mind.api import mcp_tokens as api

    with pytest.raises(ValidationError) as exc:
        api.TokenCreate(name="codex", user_id=5, workspace_id=1, tool_scope="full")
    assert "tool_scope" in str(exc.value)
    with pytest.raises(ValidationError):
        api.TokenPreview(user_id=5, workspace_id=1, tool_scope="readonly")
    assert "tool_scope" not in api.TokenCreate.model_fields
    assert "tool_scope" not in api.TokenPreview.model_fields


def test_create_token_rejects_scope_argument(monkeypatch):
    """令牌层同样显式拒收 tool_scope（不靠上层兜底），且不写库。"""
    written = []
    monkeypatch.setattr("backend.common.db.execute_insert",
                        lambda *args, **kwargs: written.append(args) or 1)
    with pytest.raises(token_store.TokenError) as exc:
        token_store.create_token(name="codex", user_id=5, tool_scope=token_store.SCOPE_FULL)
    assert "范围档位" in str(exc.value)
    assert written == [], "拒收时不得写库"


def test_preview_hides_action_names_and_explains_each_group(monkeypatch):
    """预览不得把平台功能「动作精确名」列成未暴露（它们只能经 run_platform_function 派发），
    且未暴露的工具必须按组给真实原因，不笼统说“不提供”。"""
    from backend.modules.mind.api import mcp_tokens as api

    action = next(iter(function_tools.FUNCTION_ACTION_SPECS.values()))["tool_name"]
    action_qualified = f"mcp__{function_tools.SERVER_NAME}__{action}"
    index = tool_index()
    # 取一个仍在「不暴露」清单里的组工具做原因断言（query 组已开放，不再属于此类）
    memory_tool = "mcp__datahub_memory__save_memory"

    class _Policy:
        allowed = set(index) | {action_qualified, memory_tool}

        def manifest(self):
            return {"as_bot_key": "analyst", "unavailable_tools": [],
                    "tools": [{"name": n} for n in sorted(self.allowed)]}

    monkeypatch.setattr(api, "resolve_profile", lambda identity: {
        "policy": _Policy(), "context": SimpleNamespace(user_role="analyst"),
        "site_labels": []})

    out = api.preview_mcp_token(api.TokenPreview(user_id=5, workspace_id=0),
                                user={"user_id": 7})
    assert "tool_scope" not in out, "预览不得再回一个不参与裁决的档位字段"
    not_exposed = {t["name"]: t["reason"] for t in out["not_exposed"]}
    assert action_qualified not in not_exposed, (
        "动作精确名不可直接调用，不该被列成「网关不暴露」误导人去改授权")
    assert "个人记忆" in not_exposed[memory_tool], "未暴露原因必须按组给真实理由"
    assert all(reason for reason in not_exposed.values()), "未暴露必须给原因，不得静默少给"
    assert {t["name"] for t in out["tools"]} == set(index)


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
    """签发表单的选项一律带可读名（前端只做选择，不手输 id）。

    搜索所需的 `username` / `role` 必须随行给出：只给 `name`（display_name 优先）的话，
    display_name 一顶掉 username，管理员按登录名就搜不到人（实测缺陷）。
    """
    from backend.modules.mind.api import mcp_tokens as api

    def _fake_query(sql, params=None, fetchone=False):
        if "FROM adh_users" in sql and "IN (" in sql:
            return [{"id": 5, "username": "zhangsan", "display_name": ""}]
        if "FROM adh_users" in sql:
            return [
                {"id": 5, "username": "zhangsan", "display_name": "张三",
                 "user_role": "analyst", "status": "active",
                 "role_display_name": "数据分析师"},
                # 角色行缺失（脏数据）：可读名回退内部名，不得变成空串
                {"id": 6, "username": "lisi", "display_name": "",
                 "user_role": "ghost", "status": "active", "role_display_name": None},
            ]
        if "FROM adh_workspaces" in sql:
            return [{"id": 100, "name": "华东数据", "owner_id": 5, "is_default": 0}]
        if "FROM adh_as_bots" in sql:
            return [{"as_bot_key": "analyst", "name": "analyst", "display_name": "数据分析师"}]
        return []

    monkeypatch.setattr(api, "execute_query", _fake_query)
    options = api.mcp_token_options(user={"user_id": 7})
    assert options["users"] == [
        {"id": 5, "name": "张三", "username": "zhangsan", "role": "analyst",
         "role_name": "数据分析师", "status": "active"},
        {"id": 6, "name": "lisi", "username": "lisi", "role": "ghost",
         "role_name": "ghost", "status": "active"},
    ]
    assert options["workspaces"][0]["name"] == "华东数据"
    assert options["workspaces"][0]["owner_name"] == "zhangsan"
    # AS-BOT 候选不在这里：它取决于所选用户，给全库清单只会签出必被拒的令牌
    assert "as_bots" not in options


def test_as_bot_options_are_scoped_to_the_selected_user(monkeypatch):
    """签发表单的 AS-BOT 候选只列**该用户可达**的（角色绑定 + 额外授权），不给全库清单。

    全库 active 清单（管理员助手 / 销售 / 查看者……）会让管理员签出一枚签发时就被
    `resolve_profile` 拒的令牌 —— 缺口推迟到外部客户端首次连接才暴露。
    """
    from backend.modules.mind.api import mcp_tokens as api

    seen = {}

    def _fake_selectable(workspace_id, user_role="", user_id=0, include_unavailable=False):
        seen["args"] = (workspace_id, user_id, include_unavailable)
        return [
            {"as_bot_key": "analyst", "name": "analyst", "display_name": "数据分析师",
             "grant_source": "role"},
            {"as_bot_key": "studio", "name": "studio", "display_name": "Studio",
             "grant_source": "extra"},
            # 已授权但配置不可用：不能进候选（选了必被拒签），也不能静默消失
            {"as_bot_key": "broken", "name": "broken", "display_name": "坏配置",
             "grant_source": "extra", "available": False,
             "unavailable_reason": "模型未配置"},
        ]

    monkeypatch.setattr(api, "resolve_selectable_as_bots", _fake_selectable)
    out = api.mcp_token_as_bot_options(user_id=5, user={"user_id": 7})
    # 角色与工作空间无关：不收 workspace_id，不造第二套口径；不可用项必须一并问出来
    assert seen["args"] == (0, 5, True)
    assert out["as_bots"] == [
        {"as_bot_key": "analyst", "name": "数据分析师", "grant_source": "role"},
        {"as_bot_key": "studio", "name": "Studio", "grant_source": "extra"},
    ]
    assert out["role_default_available"] is True
    assert out["unavailable"] == [{"as_bot_key": "broken", "name": "坏配置",
                                   "grant_source": "extra", "reason": "模型未配置"}]

    # 只有额外授权、没有角色绑定项：MCP 能力面取角色可达 bot 并集，「按角色默认」同样可签
    monkeypatch.setattr(api, "resolve_selectable_as_bots", lambda *a, **k: [
        {"as_bot_key": "studio", "name": "studio", "display_name": "Studio",
         "grant_source": "extra"}])
    out = api.mcp_token_as_bot_options(user_id=6, user={"user_id": 7})
    assert out["role_default_available"] is True
    assert [b["as_bot_key"] for b in out["as_bots"]] == ["studio"]

    # 角色没配任何 AS-BOT：回空清单 + 不给默认项，由前端显式说明（不是故障）
    monkeypatch.setattr(api, "resolve_selectable_as_bots", lambda *a, **k: [])
    out = api.mcp_token_as_bot_options(user_id=8, user={"user_id": 7})
    assert out == {"as_bots": [], "role_default_available": False, "unavailable": []}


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


# ── 9. 写入口不因开放而裸奔 ──────────────────────────────────────────────
def test_screen_write_tools_are_all_permission_gated():
    """screen 组写入口经外部令牌可达后必须各自过权限码把关 —— 缺一个就是把写面裸奔出去。

    历史缺陷（2026-12-15 补）：`save_vis_component` 此前**没有任何权限码把关**（服务层
    `vis_library_service.create_component` 只校验数据形状），而字模库是全端样式的唯一事实源
    （ui-vis-library-style §1）。开放 screen 组的同时必须把这条钉住。
    """
    import ast

    from backend.modules.mind.execution.sdk_tools import screen_tools

    write_handlers = {
        "create_data_screen", "update_data_screen_chart", "update_data_screen",
        "delete_data_screen", "manage_dashboard_groups", "save_vis_component",
    }
    src = inspect.getsource(screen_tools)
    seen = set()
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        if node.name not in write_handlers:
            continue
        seen.add(node.name)
        body = ast.get_source_segment(src, node) or ""
        assert ("require_write_perm" in body or "require_screen_perms" in body), (
            f"screen 写工具 {node.name} 没有权限码把关（写面裸奔）")
    assert seen == write_handlers, f"screen 写工具清单漂移：{sorted(write_handlers - seen)}"


def test_vis_manage_is_registered_as_perm_gated_action():
    """补了 `require_write_perm` 就必须同批登记，否则角色页把它误报成“未接 AI”。"""
    from backend.core import perm_link

    assert "vis:manage" in perm_link.PERM_GATED_ACTION_PERMS


# ── 12. MCP 能力面 = 角色可达 AS-BOT 并集（不被令牌单 bot 收窄，不动 Chat 候选池） ──
def _bot(key, groups=None, kbs=None, skills=None, grant="role", default=False,
         disabled=None, external=None, mcp_ids=None):
    mcp = {g: list(names) for g, names in (groups or {}).items()}
    ext = dict(external or {})
    tools = {"groups": sorted(mcp), "standard": [], "mcp": mcp, "external": ext,
             "functions": {"disabled": list(disabled or [])}}
    if mcp_ids is None:
        mcp_ids = [int(k) for k in ext]
    return {"as_bot_key": key, "name": key, "display_name": key.upper(),
            "persona": {}, "models": [], "execution_layer_id": 0,
            "is_default": default, "grant_source": grant, "tools": tools,
            "mcp_server_ids": list(mcp_ids), "knowledge_base_ids": list(kbs or []),
            "skills": list(skills or [])}


def test_merge_as_bots_for_mcp_unions_tools_kbs_and_skills():
    from backend.modules.mind.execution import as_bots

    bots = [
        _bot("dataEngine", {"semantic": ["knowledge_search"], "query": ["check_sql"]},
             kbs=[11, 5], skills=["pro-analysis"], grant="role", default=True,
             disabled=["a", "b"]),
        _bot("studio", {"semantic": ["get_metrics", "knowledge_search"], "system": ["system_usage"]},
             kbs=[5], skills=["ontology-modeling"], grant="extra", disabled=["b", "c"],
             external={"7": ["tool_x"]}, mcp_ids=[7]),
    ]
    merged = as_bots.merge_as_bots_for_mcp(bots, token_as_bot_key="studio")
    assert merged["as_bot_key"] == "dataEngine"          # 角色绑定默认 bot 作锚点
    assert merged["knowledge_base_ids"] == [5, 11]
    assert merged["skills"] == ["ontology-modeling", "pro-analysis"]
    assert merged["tools"]["mcp"] == {
        "query": ["check_sql"],
        "semantic": ["get_metrics", "knowledge_search"],
        "system": ["system_usage"],
    }
    assert merged["tools"]["functions"]["disabled"] == ["b"]   # 关闭项取交集
    assert merged["mcp_server_ids"] == [7] and merged["tools"]["external"] == {"7": ["tool_x"]}
    # compile_policy 可直接编译且不会因 external/mcp_server_ids 不一致报错
    from backend.modules.mind.execution.tool_policy import compile_policy
    policy = compile_policy(merged, role_perms={}, menu_gates={})
    assert "mcp__datahub_semantic__knowledge_search" in policy.allowed
    assert "mcp__datahub_semantic__get_metrics" in policy.allowed


def test_merge_as_bots_for_mcp_token_key_only_checks_reachability():
    from backend.modules.mind.execution import as_bots

    bots = [
        _bot("dataEngine", {"semantic": ["knowledge_search"]}, grant="role", default=True),
        _bot("studio", {"system": ["system_usage"]}, grant="extra"),
    ]
    # 令牌指定额外授权 bot 仍可达：不收窄并集（主 bot 的 semantic 仍在）
    merged = as_bots.merge_as_bots_for_mcp(bots, token_as_bot_key="studio")
    assert "semantic" in merged["tools"]["mcp"] and "system" in merged["tools"]["mcp"]
    # 令牌 bot 已被撤权（不在可达集）：fail-closed 显式拒绝
    with pytest.raises(PermissionError):
        as_bots.merge_as_bots_for_mcp(bots, token_as_bot_key="revoked_bot")
    # 无角色绑定、只有额外授权：以令牌指定或首个可达 bot 作锚点也能合成
    only_extra = [bots[1]]
    assert as_bots.merge_as_bots_for_mcp(only_extra, "")["as_bot_key"] == "studio"


def test_resolve_policy_mcp_union_is_digest_stable_and_chat_isolation(monkeypatch):
    """首次 probe 与 check_tool 不带 inputs 的 live 重算必须得到同一 digest；
    不带 external_mcp_union 标记的 Chat 路径仍走单 bot 解析。"""
    from backend.modules.mind.execution import as_bots, tool_policy

    bots = [
        _bot("main_bot", {"semantic": ["knowledge_search"]}, kbs=[11], grant="role", default=True),
        _bot("extra_bot", {"semantic": ["get_metrics"]}, kbs=[5], grant="extra"),
    ]
    monkeypatch.setattr(as_bots, "resolve_mcp_union_bots", lambda *a, **k: bots)
    monkeypatch.setattr(as_bots, "resolve_as_bots", lambda *a, **k: [bots[0]])
    monkeypatch.setattr("backend.common.auth.resolve_execution_owner",
                        lambda uid, ws: {"user_id": uid, "username": "u", "role": "r"})
    from backend.core.role_service import role_service
    monkeypatch.setattr(role_service, "get_user_role_ai_perms", lambda *a, **k: {})
    monkeypatch.setattr(role_service, "get_menu_ai_gates", lambda *a, **k: {})

    ctx = SimpleNamespace(user_id=5, workspace_id=1, user_role="r",
                          extra={"external_mcp_union": True, "as_bot_key": "extra_bot",
                                 "external_mcp_token_key": "extra_bot"})
    p1 = tool_policy.resolve_policy(ctx, None)
    ctx.extra["as_bot_key"] = p1.as_bot["as_bot_key"]   # profile 会把 as_bot_key 覆写成锚点 key
    p2 = tool_policy.resolve_policy(ctx, None, use_cache=True, live=True)
    assert p1.digest == p2.digest
    assert p1.as_bot["knowledge_base_ids"] == [5, 11]

    chat_ctx = SimpleNamespace(user_id=5, workspace_id=1, user_role="r",
                               extra={"as_bot_key": "main_bot"})
    p_chat = tool_policy.resolve_policy(chat_ctx, None)
    assert p_chat.as_bot["knowledge_base_ids"] == [11]
