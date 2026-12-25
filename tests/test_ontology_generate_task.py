"""『生成本体模型』任务链路回归 — 端点派发 AS-BOT 会话任务 + 工具提交。

背景：生成本体草案不再走 llm_client 单发（anthropic 直连退场），改为服务端
自动建 AS-BOT 会话 + 派发任务，归纳由会话内 qoder agent 完成（工具不调 LLM）。

锁住的行为：
1. 端点鉴权 fail-closed：datasource_id 必填；无 ontology:generate 权限码、
   数据源未授权、授权集为空一律 403；执行层不可用 503 显式报错（不静默回退）；
2. 任务消息只含数据源**业务名**，内部 id（含选定知识库 id）对 LLM 黑盒；
   身份/目标源服务端注入；
3. 后台静默执行：端点立即返回不等任务完成，无客户端（页面已关/面板已关）也跑完；
   进度与终态回写 AS-BOT 会话转录，状态可轮询、可取消；未提交草案一律显式 error；
4. 事件转译层契约仅 progress/done/error，done 带 model_id/reply，未落库不得假报成功；
5. 工具域约束：业务源草案仅限『生成本体模型』任务绑定会话（fail-closed）；
   无 ontology:generate 权限拒、目标源未授权拒、拒收 datasource_id 参数；
   选定知识库必须真的传到素材构建（不得只接受不使用）；
6. save_generated_draft 确定性合并：同身份同主表合并并回带 warnings，
   同名不同主表中止（宁缺勿错）。

纯函数 + fake DB/monkeypatch，不触碰数据库、不派发真实任务。
"""

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from types import SimpleNamespace

from fastapi import HTTPException

from backend.core import conversation_store as _store  # noqa: E402
from split_table_fake import SplitTable, new_state  # noqa: E402


# 目标源内部 id：只允许出现在服务端落库参数里，不得进任务消息（LLM 黑盒）。
DS_ID = 987654321
DS_NAME = "doris_prod"


def _user(uid=7):
    return {"user_id": uid, "username": "u7", "role": "admin"}


def _payload(result):
    """工具返回是 MCP 格式：content[0].text 里是 JSON 字符串。"""
    return json.loads(result["content"][0]["text"])


# 生成链路必需的两个工具（端点派发前 fail-loud 校验的对象）。
_GENERATE_TOOLS = frozenset({
    "mcp__datahub_ontology__generate_ontology_draft",
    "mcp__datahub_ontology__save_ontology_draft",
})


def _policy(allowed=_GENERATE_TOOLS, as_bot_key="admin", unavailable=None):
    """fake ToolPolicy：端点派发前会校验 allowed 是否含生成工具。"""
    return SimpleNamespace(as_bot={"as_bot_key": as_bot_key},
                           allowed=frozenset(allowed),
                           unavailable=dict(unavailable or {}))


# ── fake DB：记录 SQL/参数，按语句形态回放结果（不触碰真实库）────────

class _Cursor:
    def __init__(self, ops, table=None):
        self.ops = ops
        self.table = table          # 拆行消息表替身（写路径的唯一存储形态）
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.ops.append((sql, params))
        if self.table is not None and self.table.handle(sql, params):
            self._row = None
            return
        s = sql.lower()
        if "from adh_datasources" in s:
            self._row = {"name": DS_NAME}
        elif "from adh_table_info" in s:
            self._row = {"cnt": 42}
        elif "from adh_conversations" in s:
            self._row = {"user_id": 7, "workspace_id": 5, "datasource_id": DS_ID,
                         "datasource_name": DS_NAME}
        else:
            self._row = None

    def fetchone(self):
        return self._row if self._row is not None else self.table.fetchone()

    def fetchall(self):
        return [] if self.table is None else self.table.fetchall()

    @property
    def rowcount(self):
        return self.table.rowcount if self.table is not None else 1

    @property
    def lastrowid(self):
        return 501


class _Conn:
    def __init__(self, ops, table=None):
        self.ops = ops
        self.table = table

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _Cursor(self.ops, self.table)

    def commit(self):
        return None


def _patch_meta_db(monkeypatch, state=None):
    """端点侧 fake 元数据库（数据源简报/建会话/回写会话共用）。

    拆行消息表由 :class:`SplitTable` 接管（写路径的唯一存储形态）；``state`` 给定时
    用调用方的状态，便于用例断"回写后读回来长什么样"。其余表的 execute_query 原样
    转发真实现，不拿空结果冒充。
    """
    ops = []
    table = SplitTable(state if state is not None else new_state(conversation_id=501))
    import backend.common.db as dbpkg
    import backend.common.db.metadata_db as mdb

    real_execute_query = dbpkg.execute_query

    def _execute_query(sql, params=(), **kw):
        if _store.TABLE not in str(sql):
            return real_execute_query(sql, params, **kw)
        table.handle(sql, params)
        return table.fetchone() if kw.get("fetchone") else table.fetchall()

    monkeypatch.setattr(mdb, "get_metadata_conn", lambda: _Conn(ops, table))
    monkeypatch.setattr(dbpkg, "execute_query", _execute_query)
    return ops


def _patch_draft_db(monkeypatch, existing_objects=None):
    """save_generated_draft 落库段 fake（ontology_service 内部引用）。"""
    import backend.modules.catalog.services.ontology_service as osvc
    ops = []
    monkeypatch.setattr(osvc, "get_metadata_conn", lambda: _Conn(ops))
    monkeypatch.setattr(osvc, "_load_draft_objects",
                        lambda ds: (list(existing_objects or []), "旧域", "旧述"))

    def _fake_get_model(mid):
        for sql, params in reversed(ops):
            if "INSERT INTO adh_ontology_models" in sql:
                return {"id": mid, "object_count": params[8]}
        return {"id": mid, "object_count": 0}

    monkeypatch.setattr(osvc, "get_model", _fake_get_model)
    return ops


def _inserted_doc(ops):
    """取落库 INSERT 的 (doc, params)；未落库显式断言失败。"""
    for sql, params in ops:
        if "INSERT INTO adh_ontology_models" in sql:
            return json.loads(params[5]), params
    raise AssertionError("未执行草案落库 INSERT")


@pytest.fixture(autouse=True)
def _studio_surface_reachable(monkeypatch):
    """派发判据已按 `chat_surface` 解析（不再拿 as_bot_key 字面量 == "studio" 当判据）。

    本文件不碰真库，所以把「该角色可达的 Studio 表面 bot」钉成 studio；要改判定的用例
    在自己函数体里再 monkeypatch 一次即可（同一个 monkeypatch，后设的赢）。
    """
    from backend.modules.mind.execution import as_bots as as_bot_resolver
    monkeypatch.setattr(as_bot_resolver, "surface_keys",
                        lambda uid, ws, surface="studio": ["studio"])


# ═══════════════════════════════════════════════════════════════════
# 端点鉴权 fail-closed
# ═══════════════════════════════════════════════════════════════════

class TestGenerateEndpointFailClosed:
    def _call(self, req, user=None):
        from backend.modules.catalog.api import ontology as ontology_api
        return asyncio.run(ontology_api.generate_ontology(None, req, user or _user()))

    def test_missing_datasource_400(self):
        with pytest.raises(HTTPException) as exc:
            self._call({})
        assert exc.value.status_code == 400

    def test_no_default_workspace_422(self, monkeypatch):
        import backend.common.auth as auth_mod
        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 0)
        with pytest.raises(HTTPException) as exc:
            self._call({"datasource_id": DS_ID})
        assert exc.value.status_code == 422

    def test_missing_generate_perm_403(self, monkeypatch):
        """无 ontology:generate 权限码必须 403（fail-closed，拒绝可解释）。"""
        import backend.common.auth as auth_mod
        import backend.core.role_service as rs
        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
        monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
        monkeypatch.setattr(rs.role_service, "get_user_role_ai_perms", lambda *a: {})
        with pytest.raises(HTTPException) as exc:
            self._call({"datasource_id": DS_ID})
        assert exc.value.status_code == 403
        assert "ontology:generate" in str(exc.value.detail)

    def test_unauthorized_datasource_403(self, monkeypatch):
        """授权集为空不得当全量放行（admin 同样纯角色裁决）。"""
        import backend.common.auth as auth_mod
        import backend.core.role_service as rs
        from backend.core import perm_link
        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
        monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
        monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [])
        with pytest.raises(HTTPException) as exc:
            self._call({"datasource_id": DS_ID})
        assert exc.value.status_code == 403
        assert "数据源" in str(exc.value.detail)

    def test_datasource_outside_grant_403(self, monkeypatch):
        import backend.common.auth as auth_mod
        import backend.core.role_service as rs
        from backend.core import perm_link
        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
        monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
        monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [1, 2])
        with pytest.raises(HTTPException) as exc:
            self._call({"datasource_id": DS_ID})
        assert exc.value.status_code == 403

    def test_execution_layer_unavailable_503(self, monkeypatch):
        """执行层不可用必须 fail-loud 503，不做任何静默回退。"""
        import backend.common.auth as auth_mod
        import backend.core.role_service as rs
        from backend.core import perm_link
        from backend.modules.mind.execution import service as exec_service
        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
        monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
        monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [DS_ID])
        _patch_meta_db(monkeypatch)
        monkeypatch.setattr(exec_service, "get_workspace_layers", lambda ws: [])
        monkeypatch.setattr(exec_service, "get_default_external_layer", lambda: None)
        with pytest.raises(HTTPException) as exc:
            self._call({"datasource_id": DS_ID})
        assert exc.value.status_code == 503
        assert "Harness" in str(exc.value.detail)

    def test_generate_tools_not_authorized_422(self, monkeypatch):
        """执行任务的 AS-BOT 未授权生成工具时必须 422 显式拒，不得派发注定跑空的任务。

        历史缺陷：admin AS-BOT 的 tools.mcp.ontology 只勾了 4 个只读工具，端点仍照常派发，
        agent 拿不到 generate/save_ontology_draft 只能复述任务消息后结束，用户只看到一句
        「任务已结束，但未提交草案」，看不出是授权问题。
        """
        import backend.common.auth as auth_mod
        import backend.core.role_service as rs
        from backend.core import perm_link
        from backend.modules.mind.execution import service as exec_service
        from backend.modules.mind.execution import tool_policy
        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
        monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
        monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [DS_ID])
        monkeypatch.setattr(exec_service, "get_workspace_layers",
                            lambda ws: [{"status": "active", "is_default": True}])
        monkeypatch.setattr(exec_service, "is_healthy_layer", lambda layer: True)
        # 只读工具面（与线上 admin bot 实况同形），生成工具全缺
        monkeypatch.setattr(tool_policy, "resolve_policy", lambda ctx: _policy(allowed=[
            "mcp__datahub_ontology__search_ontology",
            "mcp__datahub_ontology__get_ontology_model",
            "mcp__datahub_ontology__list_ontology_models",
            "mcp__datahub_ontology__get_metadata_summary",
        ]))
        ops = _patch_meta_db(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            self._call({"datasource_id": DS_ID})
        assert exc.value.status_code == 422
        detail = str(exc.value.detail)
        assert "generate_ontology_draft" in detail and "save_ontology_draft" in detail
        assert "AS-BOT 管理" in detail
        # 不得建会话、不得派发：任务会话一个都不许落
        assert not [s for s, _ in ops if "insert into adh_conversations" in s.lower()]

    def test_generate_tools_partially_authorized_422(self, monkeypatch):
        """只勾了一个生成工具同样必须拒（缺任一个任务都跑不成）。"""
        import backend.common.auth as auth_mod
        import backend.core.role_service as rs
        from backend.core import perm_link
        from backend.modules.mind.execution import service as exec_service
        from backend.modules.mind.execution import tool_policy
        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
        monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
        monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [DS_ID])
        monkeypatch.setattr(exec_service, "get_workspace_layers",
                            lambda ws: [{"status": "active", "is_default": True}])
        monkeypatch.setattr(exec_service, "is_healthy_layer", lambda layer: True)
        monkeypatch.setattr(tool_policy, "resolve_policy", lambda ctx: _policy(
            allowed=["mcp__datahub_ontology__generate_ontology_draft"]))
        _patch_meta_db(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            self._call({"datasource_id": DS_ID})
        assert exc.value.status_code == 422
        missing_part = str(exc.value.detail).split("未授权本体生成工具：")[-1].split("。")[0]
        assert "save_ontology_draft" in missing_part
        assert "generate_ontology_draft" not in missing_part

    def test_task_policy_pins_studio(self, monkeypatch):
        """系统能力任务必须**显式点名 Studio**。

        不传 key 的默认解析路径只读角色绑定（永不读授权表），拿到的是问数 bot；
        授权面与执行面必须是同一个 bot，否则任务会拿不到本体生成工具后空跑。
        key 取值来自 `chat_surface` 解析（见 autouse 夹具），不是硬编码字面量。
        """
        from backend.modules.catalog.api import ontology as ontology_api
        from backend.modules.mind.execution import tool_policy
        seen = {}

        def _resolve(ctx):
            seen["key"] = (ctx.extra or {}).get("as_bot_key")
            return _policy(as_bot_key="studio")

        monkeypatch.setattr(tool_policy, "resolve_policy", _resolve)
        policy = ontology_api._resolve_task_policy(_user(), 5)
        assert seen["key"] == "studio", "未显式传 studio = 走了默认解析路径（问数 bot）"
        assert policy.as_bot["as_bot_key"] == "studio"

    def test_studio_not_authorized_403(self, monkeypatch):
        """角色未授权 Studio 必须 403 显式拒，**不得回退默认 bot**（回退 = 静默降级）。"""
        import backend.common.auth as auth_mod
        import backend.core.role_service as rs
        from backend.core import perm_link
        from backend.modules.mind.execution import service as exec_service
        from backend.modules.mind.execution import tool_policy
        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
        monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
        monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [DS_ID])
        monkeypatch.setattr(exec_service, "get_workspace_layers",
                            lambda ws: [{"status": "active", "is_default": True}])
        monkeypatch.setattr(exec_service, "is_healthy_layer", lambda layer: True)

        def _deny(ctx):
            raise PermissionError("未授权使用所选 AS-BOT")

        monkeypatch.setattr(tool_policy, "resolve_policy", _deny)
        ops = _patch_meta_db(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            self._call({"datasource_id": DS_ID})
        assert exc.value.status_code == 403
        detail = str(exc.value.detail)
        assert "Studio" in detail and "角色管理" in detail
        # 不得建会话、不得派发
        assert not [s for s, _ in ops if "insert into adh_conversations" in s.lower()]

    def test_no_studio_surface_bot_403_without_touching_policy(self, monkeypatch):
        """Studio 表面解析不到 key 时直接 403：既不回落默认 bot，也不进 resolve_policy。

        这是判据从「key == "studio" 硬编码」换成「按 chat_surface 解析」后新增的一条边：
        角色只有一个问数 bot 时，派发注定跑空（拿不到本体生成工具），必须在派发前拒掉。
        """
        import backend.common.auth as auth_mod
        import backend.core.role_service as rs
        from backend.core import perm_link
        from backend.modules.mind.execution import as_bots as as_bot_resolver
        from backend.modules.mind.execution import service as exec_service
        from backend.modules.mind.execution import tool_policy
        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
        monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
        monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [DS_ID])
        monkeypatch.setattr(exec_service, "get_workspace_layers",
                            lambda ws: [{"status": "active", "is_default": True}])
        monkeypatch.setattr(exec_service, "is_healthy_layer", lambda layer: True)
        monkeypatch.setattr(as_bot_resolver, "surface_keys",
                            lambda uid, ws, surface="studio": [])
        called = []
        monkeypatch.setattr(tool_policy, "resolve_policy",
                            lambda ctx: called.append(ctx) or _policy())
        ops = _patch_meta_db(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            self._call({"datasource_id": DS_ID})
        assert exc.value.status_code == 403
        assert "Studio" in str(exc.value.detail)
        assert not called, "解析不到 Studio 表面却仍去解析策略 = 可能已静默降级成问数 bot"
        assert not [s for s, _ in ops if "insert into adh_conversations" in s.lower()]

    def test_identity_is_server_injected(self, monkeypatch):
        """请求体伪造 created_by/身份无效：会话归属写的是服务端登录用户。"""
        cap = self._run_full(monkeypatch, frames=_DONE_FRAMES, req={
            "datasource_id": DS_ID, "created_by": "hacker", "user_id": 999})
        insert = [p for s, p in cap["ops"] if "insert into adh_conversations" in s.lower()]
        assert insert and insert[0][0] == 7   # user_id=登录用户 7，不是 999

    # ── 全流程公共脚手架（鉴权全放行，聚焦派发/转译）──────────────

    def _run_full(self, monkeypatch, frames, req=None, stream_error=None, policy=None):
        import backend.common.auth as auth_mod
        import backend.core.role_service as rs
        from backend.modules.catalog.api import ontology as ontology_api
        from backend.core import perm_link
        from backend.modules.mind.execution import service as exec_service
        from backend.modules.mind.execution import tool_policy

        monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
        monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
        monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [DS_ID])
        monkeypatch.setattr(exec_service, "get_workspace_layers",
                            lambda ws: [{"status": "active", "is_default": True}])
        monkeypatch.setattr(exec_service, "is_healthy_layer", lambda layer: True)
        monkeypatch.setattr(tool_policy, "resolve_policy", lambda ctx: policy or _policy())
        ops = _patch_meta_db(monkeypatch)
        captured = {}

        def fake_stream_query(self, question=None, **kwargs):
            captured["question"] = question
            captured.update(kwargs)

            async def _gen():
                if stream_error:
                    raise RuntimeError(stream_error)
                for f in frames:
                    yield f
            return _gen()

        from backend.modules.mind.services import chat_service
        monkeypatch.setattr(chat_service.ChatService, "stream_query", fake_stream_query)

        async def _call():
            # 端点只负责派发：立即返回任务句柄，执行在进程内后台任务里完成
            dispatch = await ontology_api.generate_ontology(
                None, req or {"datasource_id": DS_ID}, _user())
            conv_id = dispatch["conversation_id"]
            final = await ontology_api.wait_generate_task(conv_id, timeout=5)
            return dispatch, ontology_api.generate_task_status(conv_id, 7), final

        dispatch, state, final = asyncio.run(_call())
        captured["dispatch"] = dispatch
        captured["status"] = state
        captured["final"] = final
        captured["ops"] = ops
        captured["events"] = _events_from_state(state)
        return captured


def _frame(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _events_from_state(state):
    """任务状态视图 → 事件语义（让“只发 progress/done/error”的旧断言继续成立）。"""
    events = [("progress", {"stage": p["stage"], "detail": p["detail"]})
              for p in state.get("progress") or []]
    if state.get("status") == "error":
        events.append(("error", {"message": state.get("error") or "",
                                 "conversation_id": state["conversation_id"],
                                 "workspace_id": state["workspace_id"]}))
    else:
        events.append(("done", {"model_id": state.get("model_id"),
                                "object_count": state.get("object_count"),
                                "warnings": state.get("warnings"),
                                "conversation_id": state["conversation_id"],
                                "workspace_id": state["workspace_id"],
                                "completed": bool(state.get("model_id"))}))
    return events


def _parse_events(body):
    events = []
    for frame in body.strip().split("\n\n"):
        ev, data = "", {}
        for line in frame.splitlines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[6:].strip())
        events.append((ev, data))
    return events


_SAVE_OUTPUT = json.dumps({
    "success": True, "model_id": 501, "object_count": 3, "merged": 1,
    "warnings": ["对象 'case_file' 重复出现, 已合并为一份"]}, ensure_ascii=False)

_DONE_FRAMES = [
    _frame("token", {"text": "开始归纳\n"}),
    _frame("tool_start", {"tool": "mcp__datahub_ontology__save_ontology_draft"}),
    _frame("tool_result", {"tool": "mcp__datahub_ontology__save_ontology_draft",
                           "output": _SAVE_OUTPUT}),
    _frame("done", {"reply": "归纳完成", "tool_calls": [{"tool": "save_ontology_draft"}]}),
]


# ═══════════════════════════════════════════════════════════════════
# 任务消息：业务名进 prompt，内部 id 对 LLM 黑盒
# ═══════════════════════════════════════════════════════════════════

class TestTaskMessage:
    def test_message_carries_business_name_not_internal_id(self):
        from backend.modules.catalog.api import ontology as ontology_api
        msg = ontology_api._build_task_message(DS_NAME, 42)
        assert DS_NAME in msg and "42" in msg
        assert "save_ontology_draft" in msg and "append=false" in msg
        # 内部 id 与物理列名都不得进 prompt（黑盒）
        assert str(DS_ID) not in msg
        assert "datasource_id" not in msg

    def test_dispatch_flow_keeps_internal_id_out_of_message(self, monkeypatch):
        """端到端：建会话落的任务消息同样只有业务名，id 只进服务端落库参数。"""
        cap = TestGenerateEndpointFailClosed()._run_full(monkeypatch, frames=_DONE_FRAMES)
        insert = [p for s, p in cap["ops"] if "insert into adh_conversations" in s.lower()]
        assert insert, "未创建任务会话"
        user_id, title, ds_id, ws, as_bot_key = insert[0][:5]
        assert ds_id == DS_ID and ws == 5 and as_bot_key == "admin"   # 服务端注入
        assert DS_NAME in title
        # 任务正文现在落拆行消息表（不再拼进退役列 messages）
        msg_rows = [(s, p) for s, p in cap["ops"]
                    if s.lower().startswith(f"insert into {_store.TABLE}")]
        assert msg_rows, "任务消息未落拆行消息表"
        task_message = msg_rows[0][1][5]          # (cid, uid, ws, seq, role, content, ...)
        assert msg_rows[0][1][4] == "user"
        assert DS_NAME in task_message
        assert str(DS_ID) not in task_message
        # 任务派发带着任务绑定标记（工具侧业务源写入仅限该会话；kb_ids 服务端传递）
        assert cap["task_binding"] == {"kind": "ontology_generate", "datasource_id": DS_ID,
                                       "kb_ids": []}
        assert cap["pipeline_mode"] == "agent" and cap["as_bot_key"] == "admin"
        assert cap["question"] == task_message


# ═══════════════════════════════════════════════════════════════════
# 事件转译契约（progress/done/error，不经 HTTP 层）
# ═══════════════════════════════════════════════════════════════════

def _collect_events(monkeypatch, frames, stream_error=None):
    """直接驱动派发事件转译层，锁定 progress/done/error 语义。"""
    from backend.modules.catalog.api import ontology as ontology_api
    from backend.modules.mind.services import chat_service

    def fake_stream_query(self, question=None, **kwargs):
        async def _gen():
            if stream_error:
                raise RuntimeError(stream_error)
            for f in frames:
                yield f
        return _gen()

    monkeypatch.setattr(chat_service.ChatService, "stream_query", fake_stream_query)

    async def _run():
        out = []
        async for ev in ontology_api._generate_task_events(
                ontology_api._DetachedRequest(), task_message="任务", conversation_id=501,
                datasource_id=DS_ID, workspace_id=5, user=_user(), as_bot_key="admin",
                task_binding={"kind": "ontology_generate", "datasource_id": DS_ID}):
            out.append(ev)
        return out

    return asyncio.run(_run())


class TestEventTranslator:
    def test_only_contract_events_emitted(self, monkeypatch):
        events = _collect_events(monkeypatch, _DONE_FRAMES)
        assert {ev for ev, _ in events} <= {"progress", "done", "error"}
        assert any(ev == "done" for ev, _ in events)

    def test_done_carries_model_and_conversation(self, monkeypatch):
        events = _collect_events(monkeypatch, _DONE_FRAMES)
        done = [d for ev, d in events if ev == "done"]
        assert len(done) == 1
        assert done[0]["model_id"] == 501
        assert done[0]["object_count"] == 3
        assert done[0]["merged"] == 1
        assert done[0]["warnings"] and "case_file" in done[0]["warnings"][0]
        assert done[0]["conversation_id"] == 501
        assert done[0]["workspace_id"] == 5
        assert done[0]["completed"] is True
        assert done[0]["reply"] == "归纳完成"      # 正文随终态带回，供会话回写

    def test_progress_translates_agent_and_tools(self, monkeypatch):
        events = _collect_events(monkeypatch, _DONE_FRAMES)
        details = [d.get("detail", "") for ev, d in events if ev == "progress"]
        assert any("开始归纳" in d for d in details)                 # token → progress 行
        assert any("save_ontology_draft" in d for d in details)      # 工具调用可见

    def test_dispatch_failure_emits_error_with_conversation(self, monkeypatch):
        events = _collect_events(monkeypatch, [], stream_error="boom")
        errors = [d for ev, d in events if ev == "error"]
        assert not [d for ev, d in events if ev == "done"]   # 失败不得再发 done
        assert errors and "生成任务派发失败" in errors[0]["message"]
        assert errors[0]["conversation_id"] == 501
        assert errors[0]["workspace_id"] == 5


# ═══════════════════════════════════════════════════════════════════
# 后台静默执行：任务不随请求结束，进度落会话，状态可轮询/可取消
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _clean_runs():
    """任务注册表是进程内的，用例间必须隔离（否则 409 并发守卫会串干扰）。"""
    from backend.modules.catalog.api import ontology as ontology_api
    ontology_api._GENERATE_RUNS.clear()
    yield
    ontology_api._GENERATE_RUNS.clear()


def _patch_dispatch(monkeypatch, state=None):
    """放行鉴权/执行层并接上 fake 元库（用例只关注后台执行本身）。"""
    import backend.common.auth as auth_mod
    import backend.core.role_service as rs
    from backend.core import perm_link
    from backend.modules.mind.execution import service as exec_service
    from backend.modules.mind.execution import tool_policy

    monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
    monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
    monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)
    monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [DS_ID])
    monkeypatch.setattr(exec_service, "get_workspace_layers",
                        lambda ws: [{"status": "active", "is_default": True}])
    monkeypatch.setattr(exec_service, "is_healthy_layer", lambda layer: True)
    monkeypatch.setattr(tool_policy, "resolve_policy", lambda ctx: _policy())
    return _patch_meta_db(monkeypatch, state)


class TestBackgroundExecution:
    def test_endpoint_returns_before_task_finishes(self, monkeypatch):
        """端点不得等任务跑完才响应：旧行为下“离开页面 = 取消”。"""
        import backend.modules.catalog.api.ontology as ontology_api
        from backend.modules.mind.services import chat_service

        gate = asyncio.Event()
        finished = []

        def slow_stream(self, question=None, **kwargs):
            async def _gen():
                await gate.wait()
                yield _frame("tool_result", {"tool": "save_ontology_draft", "output": _SAVE_OUTPUT})
                yield _frame("done", {"reply": "归纳完成", "tool_calls": []})
                finished.append(True)
            return _gen()

        monkeypatch.setattr(chat_service.ChatService, "stream_query", slow_stream)
        _patch_dispatch(monkeypatch)

        async def _scenario():
            dispatch = await ontology_api.generate_ontology(None, {"datasource_id": DS_ID}, _user())
            # 任务还在等素材，端点已经返回（无 SSE、不等完成）
            assert dispatch["status"] == "running" and dispatch["conversation_id"] == 501
            assert dispatch["datasource_name"] == DS_NAME
            assert not finished
            state = ontology_api.generate_task_status(dispatch["conversation_id"], 7)
            assert state["status"] == "running"
            gate.set()
            final = await ontology_api.wait_generate_task(dispatch["conversation_id"], timeout=5)
            return final

        assert asyncio.run(_scenario()) == "done"
        assert finished

    def test_no_client_still_completes_and_persists(self, monkeypatch):
        """无人读取（页面已关/面板已关）时任务必须跑完，并把进度+终态回写会话。"""
        import backend.modules.catalog.api.ontology as ontology_api
        from backend.modules.mind.services import chat_service

        def fake_stream(self, question=None, **kwargs):
            async def _gen():
                for f in _DONE_FRAMES:
                    yield f
            return _gen()

        monkeypatch.setattr(chat_service.ChatService, "stream_query", fake_stream)
        table_state = new_state(conversation_id=501)
        _patch_dispatch(monkeypatch, table_state)

        async def _scenario():
            dispatch = await ontology_api.generate_ontology(None, {"datasource_id": DS_ID}, _user())
            final = await ontology_api.wait_generate_task(dispatch["conversation_id"], timeout=5)
            return final, ontology_api.generate_task_status(dispatch["conversation_id"], 7)

        final, status = asyncio.run(_scenario())
        assert final == "done" and status["model_id"] == 501 and status["object_count"] == 3
        # detail 以工具名开头（前端无 tool_calls 时取 message.split(' ')[0] 当工具名）
        assert any(p["detail"] == "save_ontology_draft 完成" for p in status["progress"])
        assert all(p["stage"] == "agent_exec" for p in status["progress"])
        # 回写后从拆行表读回来：同一任务只一条进度消息，终态与阶段都在上面
        task_msgs = [m for m in table_state["messages"]
                     if m.get("task_kind") == ontology_api._TASK_KIND]
        assert task_msgs, "任务终态未回写会话（AS-BOT 侧边栏将看不到进度）"
        assert len(task_msgs) == 1, "多轮回写不得越写越多（同一任务只一条进度消息）"
        msg = task_msgs[-1]
        assert msg["role"] == "assistant" and msg["task_state"] == "done"
        assert msg["reply"] == "归纳完成"
        assert msg["progressStages"], "进度行未随会话落库"

    def test_uncommitted_draft_is_explicit_error(self, monkeypatch):
        """agent 跑完但没提交草案：不得假报成功（旧契约靠 completed=false，现在直接错）。"""
        import backend.modules.catalog.api.ontology as ontology_api
        from backend.modules.mind.services import chat_service

        frames = [_frame("token", {"text": "想了想\n"}),
                  _frame("done", {"reply": "没提交", "tool_calls": []})]

        def fake_stream(self, question=None, **kwargs):
            async def _gen():
                for f in frames:
                    yield f
            return _gen()

        monkeypatch.setattr(chat_service.ChatService, "stream_query", fake_stream)
        _patch_dispatch(monkeypatch)

        async def _scenario():
            dispatch = await ontology_api.generate_ontology(None, {"datasource_id": DS_ID}, _user())
            final = await ontology_api.wait_generate_task(dispatch["conversation_id"], timeout=5)
            return ontology_api.generate_task_status(dispatch["conversation_id"], 7), final

        state, final = asyncio.run(_scenario())
        assert final == "error" and state["status"] == "error"
        assert state["model_id"] is None and "未提交草案" in state["error"]

    def test_duplicate_submit_on_same_datasource_409(self, monkeypatch):
        """同一数据源并发生成会互盖草案（首批 append=false）→ 宁阻断勿重复。"""
        import backend.modules.catalog.api.ontology as ontology_api
        from backend.modules.mind.services import chat_service

        gate = asyncio.Event()

        def slow_stream(self, question=None, **kwargs):
            async def _gen():
                await gate.wait()
                yield _frame("done", {"reply": "ok", "tool_calls": []})
            return _gen()

        monkeypatch.setattr(chat_service.ChatService, "stream_query", slow_stream)
        _patch_dispatch(monkeypatch)

        async def _scenario():
            first = await ontology_api.generate_ontology(None, {"datasource_id": DS_ID}, _user())
            with pytest.raises(HTTPException) as exc:
                await ontology_api.generate_ontology(None, {"datasource_id": DS_ID}, _user())
            gate.set()
            await ontology_api.wait_generate_task(first["conversation_id"], timeout=5)
            return exc.value

        err = asyncio.run(_scenario())
        assert err.status_code == 409 and DS_NAME in str(err.detail)

    def test_cancel_marks_task_cancelled(self, monkeypatch):
        import backend.modules.catalog.api.ontology as ontology_api
        from backend.modules.mind.services import chat_service

        gate = asyncio.Event()

        def slow_stream(self, question=None, **kwargs):
            async def _gen():
                await gate.wait()
                yield _frame("done", {"reply": "ok", "tool_calls": []})
            return _gen()

        monkeypatch.setattr(chat_service.ChatService, "stream_query", slow_stream)
        ops = _patch_dispatch(monkeypatch)

        async def _scenario():
            dispatch = await ontology_api.generate_ontology(None, {"datasource_id": DS_ID}, _user())
            await ontology_api.cancel_generate_task(dispatch["conversation_id"], _user())
            gate.set()
            await ontology_api.wait_generate_task(dispatch["conversation_id"], timeout=5)
            return ontology_api.generate_task_status(dispatch["conversation_id"], 7)

        state = asyncio.run(_scenario())
        assert state["status"] == "cancelled" and "取消" in state["error"]
        assert [s for s, _p in ops if s.lower().startswith("update adh_conversations")]

    def test_other_user_cannot_read_task(self, monkeypatch):
        import backend.modules.catalog.api.ontology as ontology_api
        ontology_api._GENERATE_RUNS[501] = {
            "conversation_id": 501, "user_id": 7, "workspace_id": 5, "datasource_id": DS_ID,
            "datasource_name": DS_NAME, "status": "running", "progress": [], "task_message": "",
            "reply": "", "tool_calls": [], "model_id": None, "object_count": 0,
            "warnings": [], "error": "", "started_at": "", "finished_at": "", "task": None,
        }
        with pytest.raises(HTTPException) as exc:
            ontology_api.generate_task_status(501, 8)
        assert exc.value.status_code == 403

    def test_orphan_running_record_reported_interrupted(self, monkeypatch):
        """注册表无此任务但会话仍记 running → 进程重启中断，显式标注不假报成功。"""
        import backend.modules.catalog.api.ontology as ontology_api

        written = []
        monkeypatch.setattr(ontology_api, "_load_task_message", lambda cid: {
            "found": True, "owner_user_id": 7, "workspace_id": 5, "datasource_id": DS_ID,
            "datasource_name": DS_NAME,
            "message": {"role": "assistant", "task_kind": "ontology_generate",
                        "task_state": "running", "question": "任务", "progressStages": []},
        })
        monkeypatch.setattr(ontology_api, "_write_task_message", lambda run: written.append(run))

        state = ontology_api.generate_task_status(501, 7)
        assert state["status"] == "interrupted" and "重启" in state["error"]
        assert written and written[0]["status"] == "interrupted"

    def test_kb_ids_travel_in_task_binding_not_prompt(self, monkeypatch):
        """选定知识库只进服务端 task_binding；任务消息只带数量（内部 id 不进 LLM 视野）。"""
        import backend.modules.catalog.api.ontology as ontology_api
        from backend.modules.mind.execution import resource_guard
        from backend.modules.mind.services import chat_service

        monkeypatch.setattr(resource_guard, "validate_knowledge_binding", lambda ids: None)
        captured = {}

        def fake_stream(self, question=None, **kwargs):
            captured.update(kwargs)
            captured["question"] = question

            async def _gen():
                yield _frame("done", {"reply": "ok", "tool_calls": []})
            return _gen()

        monkeypatch.setattr(chat_service.ChatService, "stream_query", fake_stream)
        _patch_dispatch(monkeypatch)

        async def _scenario():
            d = await ontology_api.generate_ontology(
                None, {"datasource_id": DS_ID, "kb_ids": [11, 22]}, _user())
            await ontology_api.wait_generate_task(d["conversation_id"], timeout=5)

        asyncio.run(_scenario())
        assert captured["task_binding"]["kb_ids"] == [11, 22]
        assert "11" not in captured["question"] and "2 个业务知识库" in captured["question"]

    def test_invalid_kb_id_rejected_before_dispatch(self, monkeypatch):
        """kb_ids 越界/未启用 → 400 显式拒，不静默丢掉参考库。"""
        import backend.modules.catalog.api.ontology as ontology_api
        from backend.modules.mind.execution import resource_guard

        _patch_dispatch(monkeypatch)

        def _boom(ids):
            raise PermissionError("知识库不存在或未启用")

        monkeypatch.setattr(resource_guard, "validate_knowledge_binding", _boom)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ontology_api.generate_ontology(
                None, {"datasource_id": DS_ID, "kb_ids": [99]}, _user()))
        assert exc.value.status_code == 400 and "知识库" in str(exc.value.detail)
        assert not ontology_api._GENERATE_RUNS


# ═══════════════════════════════════════════════════════════════════
# 工具域约束：assert_ontology_draft_scope（业务源仅限任务绑定会话）
# ═══════════════════════════════════════════════════════════════════

def _ctx(datasource_id=0, binding=None, username="u7"):
    from backend.modules.mind.execution.models import ExecutionContext
    extra = {}
    if binding is not None:
        extra["task_binding"] = binding
    return ExecutionContext(user_id=7, user_role="admin", workspace_id=3,
                            datasource_id=datasource_id, username=username, extra=extra)


class TestDraftScope:
    def test_system_domain_always_allowed(self):
        from backend.modules.mind.execution.resource_guard import assert_ontology_draft_scope
        assert assert_ontology_draft_scope(_ctx(0)) == 0

    def test_business_source_without_task_binding_rejected(self):
        from backend.modules.mind.execution.resource_guard import (
            ResourceScopeError, assert_ontology_draft_scope)
        with pytest.raises(ResourceScopeError, match="任务会话"):
            assert_ontology_draft_scope(_ctx(5))

    def test_task_binding_mismatch_rejected(self):
        from backend.modules.mind.execution.resource_guard import (
            ResourceScopeError, assert_ontology_draft_scope)
        binding = {"kind": "ontology_generate", "datasource_id": 3}
        with pytest.raises(ResourceScopeError):
            assert_ontology_draft_scope(_ctx(5, binding=binding))

    def test_task_binding_but_unauthorized_source_rejected(self, monkeypatch):
        """授权集为空 fail-closed：有任务绑定也不得越权写源草案。"""
        import backend.core.role_service as rs
        from backend.modules.mind.execution.resource_guard import (
            ResourceScopeError, assert_ontology_draft_scope)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [])
        binding = {"kind": "ontology_generate", "datasource_id": 5}
        with pytest.raises(ResourceScopeError, match="无权使用该数据源"):
            assert_ontology_draft_scope(_ctx(5, binding=binding))

    def test_task_binding_authorized_passes(self, monkeypatch):
        import backend.core.role_service as rs
        from backend.modules.mind.execution.resource_guard import assert_ontology_draft_scope
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [5])
        binding = {"kind": "ontology_generate", "datasource_id": 5}
        assert assert_ontology_draft_scope(_ctx(5, binding=binding)) == 5


# ═══════════════════════════════════════════════════════════════════
# save_ontology_draft 工具：权限拒 / 参数拒 / 确定性合并落库
# ═══════════════════════════════════════════════════════════════════

class TestSaveDraftTool:
    def _run(self, monkeypatch, args, ctx):
        from backend.modules.mind.execution.sdk_tools import ontology_tools as ot
        from backend.modules.mind.execution.sdk_tools.context import (
            ExecutionContextVar, set_execution_context)
        token = set_execution_context(ctx)
        try:
            return asyncio.run(ot.save_ontology_draft(args))
        finally:
            ExecutionContextVar.reset(token)

    def _grant_generate(self, monkeypatch):
        import backend.core.role_service as rs
        monkeypatch.setattr(rs.role_service, "get_user_role_ai_perms",
                            lambda *a: {"ontology:generate": {"ai_access": "write", "ai_note": ""}})

    def test_missing_generate_perm_rejected(self, monkeypatch):
        import backend.core.role_service as rs
        monkeypatch.setattr(rs.role_service, "get_user_role_ai_perms", lambda *a: {})
        p = _payload(self._run(monkeypatch, {"objects": [{"key": "k", "primary_table": "t"}]},
                               _ctx(0)))
        assert "error" in p and "ontology:generate" in p["error"]

    def test_datasource_arg_rejected(self, monkeypatch):
        """LLM 传数据源标识必须显式报错（目标源服务端注入，不静默丢弃）。"""
        self._grant_generate(monkeypatch)
        p = _payload(self._run(monkeypatch, {
            "objects": [{"key": "k", "primary_table": "t"}], "datasource_id": 7}, _ctx(0)))
        assert "error" in p and "不接受数据源标识" in p["error"]

    def test_business_source_unauthorized_rejected(self, monkeypatch):
        """目标源未授权拒（fail-closed：空授权集不放行）。"""
        import backend.core.role_service as rs
        self._grant_generate(monkeypatch)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [])
        binding = {"kind": "ontology_generate", "datasource_id": 5}
        p = _payload(self._run(monkeypatch, {"objects": [{"key": "k", "primary_table": "t"}]},
                               _ctx(5, binding=binding)))
        assert "error" in p and "无权使用该数据源" in p["error"]

    def test_append_merges_duplicates_with_warnings(self, monkeypatch):
        """同身份同主表 → 确定性合并，合并事实随 warnings 显式带回。"""
        import backend.core.role_service as rs
        import backend.modules.catalog.services.ontology_service as osvc
        self._grant_generate(monkeypatch)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [5])
        ops = _patch_draft_db(monkeypatch)
        binding = {"kind": "ontology_generate", "datasource_id": 5}
        p = _payload(self._run(monkeypatch, {
            "objects": [
                {"key": "case_file", "primary_table": "t_case_files",
                 "properties": [{"column": "a", "name": "甲"}], "metrics": []},
                {"key": "casefile", "primary_table": "t_case_files",
                 "properties": [], "metrics": [{"name": "m1", "formula": "x", "description": ""}]},
            ],
            "domain": "案例域", "append": False,
        }, _ctx(5, binding=binding, username="u7")))
        assert p.get("success") is True and p["model_id"]
        assert p["merged"] == 1 and p["warnings"]
        doc, params = _inserted_doc(ops)
        assert len(doc["objects"]) == 1                       # 判重合并成一份
        assert doc["objects"][0]["metrics"] and doc["objects"][0]["properties"]
        assert params[2] == "business" and params[9] == "u7"    # kind(源已退役>0→business)/created_by 服务端注入

    def test_same_key_different_table_aborts(self, monkeypatch):
        """同名不同主表是真冲突：中止落库（宁缺勿错），不得静默二选一。"""
        import backend.core.role_service as rs
        self._grant_generate(monkeypatch)
        monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [5])
        ops = _patch_draft_db(monkeypatch)
        binding = {"kind": "ontology_generate", "datasource_id": 5}
        p = _payload(self._run(monkeypatch, {
            "objects": [
                {"key": "case_file", "primary_table": "t_case_files", "properties": []},
                {"key": "casefile", "primary_table": "t_other_files", "properties": []},
            ], "append": False}, _ctx(5, binding=binding)))
        assert "error" in p and "同名不同主表" in p["error"]
        assert not [s for s, _ in ops if "INSERT INTO adh_ontology_models" in s]


# ═══════════════════════════════════════════════════════════════════
# generate_ontology_draft 工具：素材提供（不调 LLM）
# ═══════════════════════════════════════════════════════════════════

class TestGenerateDraftTool:
    def _run(self, monkeypatch, args, ctx, materials=("M0", "M1"), captured=None):
        import backend.core.role_service as rs
        import backend.modules.catalog.services.ontology_service as osvc
        from backend.modules.mind.execution.sdk_tools import ontology_tools as ot
        from backend.modules.mind.execution.sdk_tools.context import (
            ExecutionContextVar, set_execution_context)
        monkeypatch.setattr(rs.role_service, "get_user_role_ai_perms",
                            lambda *a: {"ontology:generate": {"ai_access": "write", "ai_note": ""}})

        def _fake_batches(ds, kb_ids=None):
            if captured is not None:
                captured["kb_ids"] = kb_ids
                captured["datasource_id"] = ds
            return list(materials)

        monkeypatch.setattr(osvc, "build_generation_batches", _fake_batches)
        token = set_execution_context(ctx)
        try:
            return asyncio.run(ot.generate_ontology_draft(args))
        finally:
            ExecutionContextVar.reset(token)

    def test_selected_kb_reaches_retrieval(self, monkeypatch):
        """选定知识库必须真的参与素材构建（不能只在请求里“接受”不用）。"""
        cap = {}
        binding = {"kind": "ontology_generate", "datasource_id": 0, "kb_ids": [11, 22]}
        p = _payload(self._run(monkeypatch, {"batch": 0}, _ctx(0, binding=binding), captured=cap))
        assert p["material"] == "M0"
        assert cap["kb_ids"] == [11, 22] and cap["datasource_id"] == 0

    def test_without_kb_binding_passes_empty(self, monkeypatch):
        cap = {}
        self._run(monkeypatch, {"batch": 0}, _ctx(0), captured=cap)
        assert cap["kb_ids"] == []

    def test_returns_material_not_llm_result(self, monkeypatch):
        """语义变化锁死：返回的是分批素材+归纳指引，不是 LLM 生成结果。"""
        p = _payload(self._run(monkeypatch, {"batch": 1}, _ctx(0)))
        assert p["material"] == "M1" and p["total_batches"] == 2
        assert "spec" in p and "save_ontology_draft" in p["note"]
        assert "model_id" not in p and "objects" not in p   # 无落库/归纳产物

    def test_batch_out_of_range_rejected(self, monkeypatch):
        p = _payload(self._run(monkeypatch, {"batch": 5}, _ctx(0)))
        assert "error" in p and "batch 越界" in p["error"]

    def test_business_source_requires_task_session(self, monkeypatch):
        """普通会话给业务源取素材必须拒（fail-closed，不回退系统域）。"""
        p = _payload(self._run(monkeypatch, {}, _ctx(5)))
        assert "error" in p and "任务会话" in p["error"]

    def test_datasource_arg_rejected(self, monkeypatch):
        p = _payload(self._run(monkeypatch, {"datasource_id": 7}, _ctx(0)))
        assert "error" in p and "不接受数据源标识" in p["error"]


# ═══════════════════════════════════════════════════════════════════
# 进度回写契约：任务过程必须能被前端渲染
# ═══════════════════════════════════════════════════════════════════

class TestProgressRenderContract:
    """任务回写的进度必须能被前端渲染（ExecutionProcess / ToolCallTimeline 契约）。

    前端判据（ExecutionProcess.hasProcess / stepCount、ToolCallTimeline 的 fallback）
    **只认** ``stage === 'agent_exec'``；无 tool_calls 时用 ``message.split(' ')[0]`` 当工具名、
    ``step`` 当步骤号。服务端写别的 stage 或换字段名 = 执行过程整条不渲染，用户只看到任务
    消息、看不到任何过程与失败原因（历史缺陷：转译层曾写 'agent'/'tool'，前端一律丢弃）。
    """

    def test_progress_stage_is_agent_exec(self, monkeypatch):
        events = _collect_events(monkeypatch, _DONE_FRAMES)
        stages = {d.get("stage") for ev, d in events if ev == "progress"}
        assert stages == {"agent_exec"}, f"进度 stage 必须是 agent_exec，实得 {stages}"

    def test_tool_events_carry_step_and_tool_name_first(self, monkeypatch):
        frames = [
            _frame("tool_start", {"tool": "mcp__datahub_ontology__generate_ontology_draft"}),
            _frame("tool_result", {"tool": "mcp__datahub_ontology__generate_ontology_draft",
                                   "output": "{}"}),
            _frame("tool_start", {"tool": "mcp__datahub_ontology__save_ontology_draft"}),
            _frame("tool_result", {"tool": "mcp__datahub_ontology__save_ontology_draft",
                                   "output": _SAVE_OUTPUT}),
            _frame("done", {"reply": "归纳完成", "tool_calls": []}),
        ]
        tools = [d for ev, d in _collect_events(monkeypatch, frames)
                 if ev == "progress" and d.get("step")]
        assert [d["step"] for d in tools] == [1, 1, 2, 2]
        assert [d["detail"].split(" ")[0] for d in tools] == [
            "generate_ontology_draft", "generate_ontology_draft",
            "save_ontology_draft", "save_ontology_draft"]
        assert all(d["stage"] == "agent_exec" for d in tools)

    def _run_task(self, monkeypatch):
        """跑一遍完整后台任务，返回拆行表状态与任务会话 id。"""
        import backend.modules.catalog.api.ontology as ontology_api
        from backend.modules.mind.services import chat_service

        def fake_stream(self, question=None, **kwargs):
            async def _gen():
                for f in _DONE_FRAMES:
                    yield f
            return _gen()

        monkeypatch.setattr(chat_service.ChatService, "stream_query", fake_stream)
        table_state = new_state(conversation_id=501)
        _patch_dispatch(monkeypatch, table_state)

        async def _scenario():
            dispatch = await ontology_api.generate_ontology(None, {"datasource_id": DS_ID}, _user())
            await ontology_api.wait_generate_task(dispatch["conversation_id"], timeout=5)
            return dispatch["conversation_id"]

        return table_state, asyncio.run(_scenario())

    def test_persisted_progress_stages_match_frontend_shape(self, monkeypatch):
        """会话转录里的 progressStages 必须用前端 ProgressStage 的字段名(stage/message/step)。"""
        import backend.modules.catalog.api.ontology as ontology_api
        table_state, _ = self._run_task(monkeypatch)
        msg = [m for m in table_state["messages"]
               if m.get("task_kind") == ontology_api._TASK_KIND][-1]
        stages = msg["progressStages"]
        assert stages, "进度行未随会话落库（AS-BOT 侧边栏看不到过程）"
        assert all(s["stage"] == "agent_exec" for s in stages)
        assert all(s["message"] for s in stages), "前端按 message 渲染，字段名不能换"
        assert any(s.get("step") for s in stages), "工具步骤号丢失（fallback 会退成数组下标）"

    def test_polled_progress_from_persisted_message(self, monkeypatch):
        """进程内注册表已淘汰（重启/清理）时，持久态回读必须映射成轮询契约 {stage, detail}。

        不映射的话面板横幅读 .detail 永远是 undefined，只显示「正在启动…」。
        """
        import backend.modules.catalog.api.ontology as ontology_api
        _, conversation_id = self._run_task(monkeypatch)
        ontology_api._GENERATE_RUNS.clear()   # 强制走持久态回读分支
        status = ontology_api.generate_task_status(conversation_id, 7)
        assert status["status"] == "done"
        assert status["progress"], "持久态回读丢了进度行"
        assert all(p["stage"] == "agent_exec" and p["detail"] for p in status["progress"])
