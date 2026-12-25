"""目标数据源可选（无数据源模式 = 纯业务描述本体）回归。

背景：并非所有本体都对应数据源（如 ASCONNECT 桌面端软件业务本体：只描述软件模块、操作接口、
日志来源与错误类型，让 LLM 在用户反馈本地端操作报错时能定位接口并去日志中检索排查）。
因此『生成本体模型』的目标数据源改为可选：未选时（datasource_id=0）生成
kind='business', datasource_id=0 的纯业务描述本体，不采集/不绑定任何物理表元数据。

锁住的行为：
1. 空依据（无物料/无补充说明/无参考知识库）→ 400 显式拒；
2. 无数据源派发：task_binding 标记 no_datasource=True + instructions，任务消息带无数据源规范
   （domain 必填），不含内部 id / datasource_id；不做数据源授权校验；
3. 并发判定按用户+模式（无数据源任务不被普通源任务误伤）；
4. resource_guard.bind_resources 对无数据源任务不自动选定唯一授权源（会话源保持 0）；
5. build_generation_batches(no_datasource=True) 不采集元数据、空依据 fail-loud；
6. save_generated_draft(no_datasource=True)：domain 必填、kind=business、按 domain 限定替换、
   物理归属字段剔除并显式告警、不做 join 推导；append 按 domain 读旧草案；
7. 工具 generate/save_ontology_draft 透传 no_datasource 与 instructions。

纯函数 + fake DB/monkeypatch，不触碰数据库、不派发真实任务。
"""

import asyncio
import os
import sys

import pytest
from fastapi import HTTPException
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))


def _user(uid=7):
    return {"user_id": uid, "username": "u7", "role": "admin"}


def _patch_save_db(monkeypatch, existing=None):
    """save_generated_draft 落库段 fake；返回 (ops, load_calls)。"""
    import backend.modules.catalog.services.ontology_service as osvc
    from tests.test_ontology_generate_task import _Conn

    ops = []
    load_calls = []
    monkeypatch.setattr(osvc, "get_metadata_conn", lambda: _Conn(ops))

    def fake_load(ds, kind=None, *, domain_key=""):
        load_calls.append((ds, kind, domain_key))
        return (list(existing or []), "旧域", "旧述")

    monkeypatch.setattr(osvc, "_load_draft_objects", fake_load)

    def fake_get_model(mid):
        for sql, params in reversed(ops):
            if "INSERT INTO adh_ontology_models" in sql:
                return {"id": mid, "object_count": params[8],
                        "kind": params[2], "domain": params[3]}
        return {"id": mid, "object_count": 0}

    monkeypatch.setattr(osvc, "get_model", fake_get_model)
    return ops, load_calls


# ═══════════════════════════════════════════════════════════════════
# 端点：无数据源模式派发
# ═══════════════════════════════════════════════════════════════════

def test_no_datasource_without_basis_400():
    from backend.modules.catalog.api import ontology as ontology_api

    with pytest.raises(HTTPException) as exc:
        asyncio.run(ontology_api.generate_ontology(None, {}, _user()))
    assert exc.value.status_code == 400
    assert "至少需要" in str(exc.value.detail)


def test_task_message_no_datasource_spec():
    from backend.modules.catalog.api import ontology as ontology_api
    from backend.modules.catalog.services.ontology_service import ONTOLOGY_NO_DATASOURCE_SPEC

    msg = ontology_api._build_task_message(
        "未绑定数据源", 0, 1, material_notes=["接口清单.md（已提取文本）"],
        instructions="关注登录前后端交互", no_datasource=True)
    assert ONTOLOGY_NO_DATASOURCE_SPEC in msg
    assert "domain" in msg and "append=false" in msg
    assert "接口清单.md" in msg and "关注登录前后端交互" in msg
    assert "1 个业务知识库" in msg
    # 内部标识对 LLM 黑盒
    assert "datasource_id" not in msg


def test_no_datasource_dispatch_task_binding(monkeypatch):
    import backend.common.auth as auth_mod
    import backend.core.role_service as rs
    from backend.modules.catalog.api import ontology as ontology_api
    from backend.modules.mind.execution import as_bots as as_bot_resolver
    from backend.modules.mind.execution import service as exec_service
    from backend.modules.mind.execution import tool_policy
    from backend.modules.mind.services import chat_service
    from backend.core import perm_link
    from tests.test_ontology_generate_task import (
        DS_ID, _frame, _patch_meta_db, _policy)

    monkeypatch.setattr(as_bot_resolver, "surface_keys",
                        lambda uid, ws, surface="studio": ["studio"])
    monkeypatch.setattr(auth_mod, "resolve_user_default_workspace_id", lambda uid: 5)
    monkeypatch.setattr(auth_mod, "authorize_workspace", lambda *a: 0)
    perm_calls = []
    monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: perm_calls.append(a))

    # 无数据源模式不做数据源授权校验：被调用即失败
    def _no_ds(*a):
        raise AssertionError("无数据源模式不应查询数据源授权集")

    monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", _no_ds)
    monkeypatch.setattr(exec_service, "get_workspace_layers",
                        lambda ws: [{"status": "active", "is_default": True}])
    monkeypatch.setattr(exec_service, "is_healthy_layer", lambda layer: True)
    monkeypatch.setattr(tool_policy, "resolve_policy", lambda ctx: _policy())
    _patch_meta_db(monkeypatch)
    captured = {}

    def fake_stream_query(self, question=None, **kwargs):
        captured["question"] = question
        captured.update(kwargs)

        async def _gen():
            yield _frame("done", {"reply": "ok", "tool_calls": []})
        return _gen()

    monkeypatch.setattr(chat_service.ChatService, "stream_query", fake_stream_query)

    async def _scenario():
        d = await ontology_api.generate_ontology(
            None, {"instructions": "ASCONNECT 本地端桌面软件，模块/接口/日志说明"}, _user())
        await ontology_api.wait_generate_task(d["conversation_id"], timeout=5)
        return d

    dispatch = asyncio.run(_scenario())
    assert dispatch["datasource_id"] == 0
    binding = captured["task_binding"]
    assert binding["no_datasource"] is True
    assert binding["datasource_id"] == 0 and binding["kb_ids"] == []
    assert "ASCONNECT" in binding["instructions"]
    q = captured["question"]
    assert "无数据源模式" in q and "domain" in q
    assert "datasource_id" not in q and str(DS_ID) not in q
    assert perm_calls, "ontology:generate 权限码仍须把关"


def test_find_running_task_filters_by_mode():
    from backend.modules.catalog.api import ontology as ontology_api

    saved = dict(ontology_api._GENERATE_RUNS)
    try:
        ontology_api._GENERATE_RUNS.clear()
        ontology_api._GENERATE_RUNS[1] = {
            "status": "running", "datasource_id": 5, "user_id": 7, "conversation_id": 1,
            "task_binding": {"kind": "ontology_generate", "datasource_id": 5}}
        ontology_api._GENERATE_RUNS[2] = {
            "status": "running", "datasource_id": 0, "user_id": 7, "conversation_id": 2,
            "task_binding": {"kind": "ontology_generate", "datasource_id": 0,
                             "no_datasource": True}}
        assert ontology_api.find_running_task(
            user_id=7, no_datasource=True)["conversation_id"] == 2
        assert ontology_api.find_running_task(datasource_id=5)["conversation_id"] == 1
        assert not ontology_api.find_running_task(user_id=9, no_datasource=True)
    finally:
        ontology_api._GENERATE_RUNS.clear()
        ontology_api._GENERATE_RUNS.update(saved)


# ═══════════════════════════════════════════════════════════════════
# resource_guard：无数据源任务不得被自动选源/站点重算改写会话源
# ═══════════════════════════════════════════════════════════════════

def test_bind_resources_keeps_zero_for_no_datasource_task(monkeypatch):
    import backend.core.role_service as rs
    import backend.core.site_service as site_service
    from backend.modules.mind.execution import resource_guard as rg
    from backend.modules.mind.execution.models import ExecutionContext

    monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [5])
    monkeypatch.setattr(site_service, "authorized_sites", lambda uid, ws: ["cn"])

    def _boom(*a, **k):
        raise AssertionError("无数据源任务不得被站点重算改写会话源")

    monkeypatch.setattr(site_service, "session_source_for_site", _boom)
    ctx = ExecutionContext(user_id=7, user_role="admin", workspace_id=3, datasource_id=0,
                           extra={"site_code": "cn", "task_binding": {
                               "kind": "ontology_generate", "datasource_id": 0,
                               "no_datasource": True}})
    allowed = rg.bind_resources(ctx, SimpleNamespace(as_bot={}))
    assert allowed == {5}
    assert ctx.datasource_id == 0


def test_bind_resources_still_autoselects_for_normal_session(monkeypatch):
    import backend.core.role_service as rs
    import backend.core.site_service as site_service
    from backend.modules.mind.execution import resource_guard as rg
    from backend.modules.mind.execution.models import ExecutionContext

    monkeypatch.setattr(rs.role_service, "get_user_allowed_datasources", lambda *a: [5])
    monkeypatch.setattr(site_service, "authorized_sites", lambda uid, ws: ["cn"])
    ctx = ExecutionContext(user_id=7, user_role="admin", workspace_id=3, datasource_id=0,
                           extra={})
    rg.bind_resources(ctx, SimpleNamespace(as_bot={}))
    assert ctx.datasource_id == 5


# ═══════════════════════════════════════════════════════════════════
# build_generation_batches(no_datasource=True)
# ═══════════════════════════════════════════════════════════════════

def test_build_batches_no_datasource_requires_basis():
    import backend.modules.catalog.services.ontology_service as osvc

    with pytest.raises(ValueError, match="至少需要一项业务依据"):
        osvc.build_generation_batches(0, no_datasource=True)
    with pytest.raises(ValueError, match="不得同时指定业务数据源"):
        osvc.build_generation_batches(5, None, "", "说明", True)


def test_build_batches_no_datasource_collects_no_metadata(monkeypatch):
    import backend.modules.catalog.services.ontology_service as osvc

    def _boom(ds):
        raise AssertionError("无数据源模式不得采集物理元数据")

    monkeypatch.setattr(osvc, "_collect_metadata", _boom)
    seen = {}

    def fake_kb(question, ds, ids):
        seen.update(ds=ds, ids=ids)
        return "知识库片段"

    monkeypatch.setattr(osvc, "_kb_retrieve_one", fake_kb)
    out = osvc.build_generation_batches(
        0, kb_ids=[11], materials_text="物料正文", instructions="业务说明",
        no_datasource=True)
    assert len(out) == 1
    text = out[0]
    assert "无数据源模式" in text
    assert "业务说明" in text and "物料正文" in text and "知识库片段" in text
    assert seen == {"ds": 0, "ids": [11]}


# ═══════════════════════════════════════════════════════════════════
# save_generated_draft(no_datasource=True)
# ═══════════════════════════════════════════════════════════════════

def test_save_generated_draft_no_datasource_requires_domain(monkeypatch):
    import backend.modules.catalog.services.ontology_service as osvc
    from tests.test_ontology_generate_task import _inserted_doc

    ops, _ = _patch_save_db(monkeypatch)
    with pytest.raises(ValueError, match="domain"):
        osvc.save_generated_draft(
            0, [{"key": "query_log", "display_name": "查询日志"}],
            domain="", no_datasource=True)
    assert not ops
    with pytest.raises(ValueError, match="不得同时指定业务数据源"):
        osvc.save_generated_draft(5, [{"key": "a"}], domain="x", no_datasource=True)
    assert not ops


def test_save_generated_draft_no_datasource_strips_physical_fields(monkeypatch):
    import backend.modules.catalog.services.ontology_service as osvc
    from tests.test_ontology_generate_task import _inserted_doc

    ops, _ = _patch_save_db(monkeypatch)
    res = osvc.save_generated_draft(
        0,
        [{
            "key": "query_api",
            "display_name": "查询接口",
            "primary_table": "t_query_log",
            "execution_dataset": "ds_query",
            "properties": [{"column": "t_query_log.err_code", "name": "错误码"}],
            "links": [{"target": "log_source", "type": "references",
                       "join": "a.id = b.id", "join_on": "id", "join_type": "left"}],
        }],
        domain="ASCONNECT 本地端软件", description="桌面端业务描述",
        no_datasource=True)
    doc, params = _inserted_doc(ops)
    obj = doc["objects"][0]
    assert "primary_table" not in obj and "execution_dataset" not in obj
    assert "column" not in obj["properties"][0]
    link = obj["links"][0]
    assert not ({"join", "join_on", "join_type"} & set(link))
    assert link["target"] == "log_source"
    assert params[2] == "business" and params[3] == "ASCONNECT 本地端软件"
    warnings = res.get("generation_warnings") or []
    assert any("物理归属字段" in w for w in warnings)
    assert not res.get("links_without_join")
    deletes = [(s, p) for s, p in ops if "DELETE FROM adh_ontology_models" in s]
    assert len(deletes) == 1
    sql, dparams = deletes[0]
    assert "domain = %s" in sql and "datasource_id = 0" in sql
    assert dparams == ("ASCONNECT 本地端软件",)


def test_save_generated_draft_no_datasource_append_loads_domain_draft(monkeypatch):
    import backend.modules.catalog.services.ontology_service as osvc
    from tests.test_ontology_generate_task import _inserted_doc

    ops, load_calls = _patch_save_db(
        monkeypatch, existing=[{"key": "existing_obj", "display_name": "已有对象"}])
    osvc.save_generated_draft(
        0, [{"key": "new_obj", "display_name": "新对象"}],
        domain="ASCONNECT 本地端软件", append=True, no_datasource=True)
    assert load_calls == [(0, "business", "ASCONNECT 本地端软件")]
    doc, _ = _inserted_doc(ops)
    assert {o["key"] for o in doc["objects"]} == {"existing_obj", "new_obj"}


# ═══════════════════════════════════════════════════════════════════
# 工具：透传 no_datasource / instructions
# ═══════════════════════════════════════════════════════════════════

def test_generate_tool_passes_no_datasource(monkeypatch):
    import backend.core.role_service as rs
    import backend.modules.catalog.services.ontology_service as osvc
    from backend.modules.mind.execution.sdk_tools import ontology_tools as ot
    from backend.modules.mind.execution.sdk_tools.context import (
        ExecutionContextVar, set_execution_context)
    from tests.test_ontology_generate_task import _ctx, _payload

    monkeypatch.setattr(rs.role_service, "get_user_role_ai_perms",
                        lambda *a: {"ontology:generate": {"ai_access": "write", "ai_note": ""}})
    seen = {}

    def fake_batches(ds, kb_ids=None, materials_text="", instructions="", no_datasource=False):
        seen.update(dict(ds=ds, kb_ids=kb_ids, materials_text=materials_text,
                         instructions=instructions, no_datasource=no_datasource))
        return ["NO-SRC-MATERIAL"]

    monkeypatch.setattr(osvc, "build_generation_batches", fake_batches)
    binding = {"kind": "ontology_generate", "datasource_id": 0, "kb_ids": [11],
               "no_datasource": True, "materials_text": "物料", "instructions": "补充"}
    token = set_execution_context(_ctx(0, binding=binding))
    try:
        p = _payload(asyncio.run(ot.generate_ontology_draft({"batch": 0})))
    finally:
        ExecutionContextVar.reset(token)
    assert p["material"] == "NO-SRC-MATERIAL"
    assert "无数据源模式" in p["spec"] and "domain" in p["note"]
    assert seen == {"ds": 0, "kb_ids": [11], "materials_text": "物料",
                    "instructions": "补充", "no_datasource": True}


def test_save_tool_passes_no_datasource(monkeypatch):
    import backend.core.role_service as rs
    import backend.modules.catalog.services.ontology_service as osvc
    from backend.modules.mind.execution.sdk_tools import ontology_tools as ot
    from backend.modules.mind.execution.sdk_tools.context import (
        ExecutionContextVar, set_execution_context)
    from tests.test_ontology_generate_task import _ctx, _payload

    monkeypatch.setattr(rs.role_service, "get_user_role_ai_perms",
                        lambda *a: {"ontology:generate": {"ai_access": "write", "ai_note": ""}})
    seen = {}

    def fake_save(target, objects, **kwargs):
        seen.update(target=target, objects=objects, kwargs=kwargs)
        return {"id": 1, "object_count": len(objects)}

    monkeypatch.setattr(osvc, "save_generated_draft", fake_save)
    binding = {"kind": "ontology_generate", "datasource_id": 0, "kb_ids": [],
               "no_datasource": True}
    token = set_execution_context(_ctx(0, binding=binding))
    try:
        p = _payload(asyncio.run(ot.save_ontology_draft({
            "objects": [{"key": "query_api", "display_name": "查询接口"}],
            "domain": "ASCONNECT 本地端软件", "append": False})))
    finally:
        ExecutionContextVar.reset(token)
    assert p["success"] is True
    assert "纯业务描述本体草案已落库" in p["note"]
    assert seen["target"] == 0
    assert seen["kwargs"].get("no_datasource") is True
    assert seen["kwargs"]["domain"] == "ASCONNECT 本地端软件"
