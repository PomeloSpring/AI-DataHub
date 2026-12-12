"""Studio 模式两项新入口的契约：`/` 的能力项 + `@` 的两段式目标资源。

背景（用户口径）：Studio 下面向的是平台系统能力，所以
* `/` 面板不再列「场景」「定时任务」，改成**实时策略裁剪出的能力项**；
* `@` 用来把「具体哪个看板/数据集/知识库/本体对象」告诉模型 —— 数据量多，
  所以必须**先出类型菜单、选完类型再输入名称关键字搜索**，不得展开全量。

这里锁住四件事：
1. 能力 key 只有真实存在的功能动作才认（否则发送时被当未知指令拒 = 选了没生效）；
2. 能力项在**发送时**用本轮 policy 复验（面板快照与运行时可能已不一致）；
3. `@` 搜索的空关键字在**契约层**就拒（不提供「不带关键字列全部」的旁路）；
4. 发送时目标按可见性复验、name 取服务端权威值（前端递来的 name 会进提示词，不可信）。
"""
import pytest
from fastapi import HTTPException

from backend.modules.mind.execution import slash_commands, studio_targets

USER = {"user_id": 1778154925, "role": "analyst"}
ACTION = "dashboard.list"


def _patch_perm(monkeypatch, fn):
    """`studio_targets._perm_ok` 在调用期从 api_permission 取 role_has_perm_code，可直接打桩。"""
    import backend.common.api_permission as ap

    monkeypatch.setattr(ap, "role_has_perm_code", fn)


def _caps(*tool_names):
    return {"tools": [{"name": n, "description": ""} for n in tool_names],
            "unavailable_tools": []}


# ── 1. 能力 key：只认真实动作，指令文案指向真实工具 ──────────────────────────

def test_capability_key_is_known_only_for_real_actions():
    key = f"{slash_commands.CAPABILITY_PREFIX}{ACTION}"
    assert slash_commands.is_capability_key(key)
    assert slash_commands.is_known_command(key)
    assert slash_commands.command_kind(key) == "directive"
    # 不存在的动作不得被认成指令（否则模型会收到一句指向不存在工具的作业要求）
    bogus = f"{slash_commands.CAPABILITY_PREFIX}not.a.real.action"
    assert not slash_commands.is_known_command(bogus)
    assert slash_commands.command_kind(bogus) == ""
    assert slash_commands.directive_for(bogus) == ""


def test_capability_directive_points_at_the_real_tool():
    text = slash_commands.directive_for(f"{slash_commands.CAPABILITY_PREFIX}{ACTION}")
    spec = slash_commands.capability_spec(f"{slash_commands.CAPABILITY_PREFIX}{ACTION}")
    assert spec and spec["tool_name"] in text
    assert "run_platform_function" in text and "list_platform_functions" in text
    # 权限/配置拒绝必须原样转述，不许改用别的方式冒充已完成
    assert "拒绝" in text and "冒充" in text


class _Policy:
    def __init__(self, allowed=(), unavailable=None, unavailable_codes=None):
        self.allowed = set(allowed)
        self.unavailable = unavailable or {}
        self.unavailable_codes = unavailable_codes or {}


def test_capability_entry_rechecks_policy_at_send_time():
    """面板打开到点发送之间授权可能已变：用本轮 policy 再核一次，不一致就 403。"""
    from backend.modules.mind.api.chat import _assert_capability_allowed
    from backend.modules.mind.execution.function_tools import qualified_tool_name

    key = f"{slash_commands.CAPABILITY_PREFIX}{ACTION}"
    qualified = qualified_tool_name(ACTION)

    _assert_capability_allowed("", None)                       # 未选指令：不拦
    _assert_capability_allowed("create_scheduled_task", None)  # 非能力项：走既有口径
    _assert_capability_allowed(key, _Policy({qualified}))      # 授权内：放行

    with pytest.raises(HTTPException) as exc:                  # 非 Agent 模式没有策略
        _assert_capability_allowed(key, None)
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc:                  # 面板里有、运行时被裁
        _assert_capability_allowed(key, _Policy(
            unavailable={qualified: "当前角色未授权该能力"},
            unavailable_codes={qualified: "perm_denied"}))
    assert exc.value.status_code == 403
    assert "perm_denied" in exc.value.detail                   # 原因码要能到用户


# ── 2. `@` 类型菜单：不可用类型如实列出并给原因 ───────────────────────────────

def test_kind_menu_lists_every_kind_and_explains_denied_ones(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: code == "dashboard:read")
    kinds = studio_targets.list_kinds(USER, 0)
    assert [k["kind"] for k in kinds] == list(studio_targets.KINDS)   # 一个都不少返
    by = {k["kind"]: k for k in kinds}
    assert by["dashboard"]["available"] is True and by["dashboard"]["reason"] == ""
    assert by["dataset"]["available"] is False
    assert "dataset:read" in by["dataset"]["reason"]                   # 说的是权限，不是“没有这个功能”


# ── 3. `@` 搜索：空关键字在契约层就拒（不展开全量）────────────────────────────

def test_search_refuses_empty_keyword_and_unknown_kind(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: True)
    with pytest.raises(ValueError) as exc:
        studio_targets.search("dashboard", "", user=USER, workspace_id=0)
    assert "关键字" in str(exc.value)
    with pytest.raises(ValueError) as exc:
        studio_targets.search("dashboard", "   ", user=USER, workspace_id=0)
    assert "关键字" in str(exc.value)
    with pytest.raises(ValueError):
        studio_targets.search("not-a-kind", "销售", user=USER, workspace_id=0)


def test_search_denies_without_domain_read_code(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: False)
    with pytest.raises(PermissionError):
        studio_targets.search("dashboard", "销售", user=USER, workspace_id=0)


def test_search_reports_truncation_and_notes(monkeypatch):
    """命中比返回多时必须说清「还有多少没显示」，而不是静默截断成「就这些」。"""
    _patch_perm(monkeypatch, lambda role, code: True)
    monkeypatch.setitem(
        studio_targets._SEARCHERS, "dashboard",
        lambda q, *, user, workspace_id, limit: (
            [{"id": 1, "name": "销售看板"}], 57, ["系统能力面判定失败，本轮不含系统本体对象"]))
    out = studio_targets.search("dashboard", "销售", user=USER, workspace_id=0, limit=20)
    assert out["keyword"] == "销售" and out["label"] == "看板"
    assert out["items"][0]["name"] == "销售看板"
    assert out["total"] == 57 and out["truncated"] is True
    assert out["notes"] == ["系统能力面判定失败，本轮不含系统本体对象"]


# ── 4. 发送复验：payload 形状、权限、权威 name ────────────────────────────────

def test_resolve_rejects_malformed_payloads(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: True)
    with pytest.raises(ValueError):
        studio_targets.resolve({"kind": "dashboard"}, user=USER, workspace_id=0)
    with pytest.raises(ValueError):
        studio_targets.resolve([{"kind": "not-a-kind", "id": 1}], user=USER, workspace_id=0)
    with pytest.raises(ValueError):
        studio_targets.resolve([{"kind": "dashboard"}], user=USER, workspace_id=0)
    with pytest.raises(ValueError) as exc:
        studio_targets.resolve([{"kind": "dashboard", "id": "abc"}], user=USER, workspace_id=0)
    assert "id 无效" in str(exc.value)
    too_many = [{"kind": "dashboard", "id": i} for i in range(studio_targets.MAX_TARGETS + 1)]
    with pytest.raises(ValueError) as exc:
        studio_targets.resolve(too_many, user=USER, workspace_id=0)
    assert str(studio_targets.MAX_TARGETS) in str(exc.value)


def test_resolve_denies_without_domain_read_code(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: False)
    with pytest.raises(PermissionError):
        studio_targets.resolve([{"kind": "dashboard", "id": 1}], user=USER, workspace_id=0)


def test_resolve_uses_server_side_name_and_rejects_invisible(monkeypatch):
    """前端递来的 name 会进提示词：必须以服务端按可见性查到的权威值为准。"""
    _patch_perm(monkeypatch, lambda role, code: True)
    monkeypatch.setattr(
        studio_targets, "_fetch_by_ids",
        lambda kind, ids, *, user, workspace_id, as_bot_key: {7: {"id": 7, "name": "权威名"}})

    out = studio_targets.resolve(
        [{"kind": "dashboard", "id": "7", "name": "前端伪造名"}], user=USER, workspace_id=0)
    assert out == [{"kind": "dashboard", "id": 7, "name": "权威名"}]

    with pytest.raises(ValueError) as exc:
        studio_targets.resolve([{"kind": "dashboard", "id": 999}], user=USER, workspace_id=0)
    assert "无权访问" in str(exc.value)     # 查不到就拒，不静默丢目标


# ── 5. 提示词：目标段注入与零膨胀 ────────────────────────────────────────────

def test_studio_targets_are_injected_into_prompt():
    from backend.modules.mind.execution.prompt_composer import compose_system_prompt

    prompt = compose_system_prompt(
        None, [], username="u", user_role="admin", capabilities=_caps(),
        question="把这个看板改成按月汇总",
        studio_targets=[{"kind": "dashboard", "id": 7, "name": "销售看板"}])
    assert "## 本轮用户指定的目标资源" in prompt
    assert "看板：「销售看板」（id=7）" in prompt       # 类型名走 KINDS 单一真值源
    assert "不得用别的资源顶替" in prompt              # 取不到就如实说，不许拿近名的顶替


def test_prompt_has_no_target_section_without_targets():
    from backend.modules.mind.execution.prompt_composer import compose_system_prompt

    prompt = compose_system_prompt(None, [], username="u", user_role="admin",
                                   capabilities=_caps(), question="随便问问")
    assert "本轮用户指定的目标资源" not in prompt


def test_target_rows_without_name_are_not_injected():
    """复验后仍缺 name 的行不得进提示词（模型会拿到一个没有名字的“目标”）。"""
    from backend.modules.mind.execution.prompt_composer import _studio_target_lines

    assert _studio_target_lines([{"kind": "dashboard", "id": 7}]) == []
    assert _studio_target_lines(None) == []


# ── 6. 本体粒度：面板列本体清单，`@` 两种粒度都在 ─────────────────────────────

def _patch_ontology(monkeypatch, allowed, catalog):
    """主体授权与主体清单打桩；系统能力面判定一并打桩（不依赖库）。"""
    from backend.core import scenario_access

    monkeypatch.setattr(studio_targets, "_system_scope", lambda user, ws, key: (False, ""))
    monkeypatch.setattr(scenario_access, "visible_subject_keys",
                        lambda uid, ws, role="", system_scope=False: set(allowed))
    monkeypatch.setattr(scenario_access, "subject_catalog", lambda: list(catalog))


CATALOG = [
    {"key": "order", "display_name": "订单", "model_id": 7, "model_name": "交易本体"},
    {"key": "customer", "display_name": "客户", "model_id": 7, "model_name": "交易本体"},
    {"key": "secret", "display_name": "不可见对象", "model_id": 8, "model_name": "薪酬本体"},
]


def test_kind_menu_has_both_ontology_granularities(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: True)
    by = {k["kind"]: k for k in studio_targets.list_kinds(USER, 0)}
    assert by["ontology_model"]["label"] == "本体"
    assert by["ontology_object"]["label"] == "本体对象"
    # 两种粒度同一个域读码（不会一边能选一边 403）
    assert studio_targets.KINDS["ontology_model"]["perm_code"] == \
        studio_targets.KINDS["ontology_object"]["perm_code"] == "ontology:read"


def test_ontology_model_search_matches_model_name_only(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: True)
    _patch_ontology(monkeypatch, {"order", "customer"}, CATALOG)

    out = studio_targets.search("ontology_model", "交易", user=USER, workspace_id=0)
    assert out["label"] == "本体"
    assert out["items"] == [{"id": 7, "name": "交易本体", "extra": "含 2 个对象"}]
    assert out["total"] == 1 and out["truncated"] is False

    # 对象是本体的属性，不参与检索；一个可见对象都没有的本体不出现（fail-closed）
    out2 = studio_targets.search("ontology_model", "订单", user=USER, workspace_id=0)
    assert out2["items"] == [] and out2["total"] == 0


def test_resolve_ontology_model_uses_authoritative_name_and_rejects_invisible(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: True)
    _patch_ontology(monkeypatch, {"order"}, CATALOG)

    out = studio_targets.resolve(
        [{"kind": "ontology_model", "id": "7", "name": "前端伪造名"}], user=USER, workspace_id=0)
    assert out == [{"kind": "ontology_model", "id": 7, "name": "交易本体"}]

    with pytest.raises(ValueError) as exc:
        studio_targets.resolve([{"kind": "ontology_model", "id": 8}], user=USER, workspace_id=0)
    assert "无权访问" in str(exc.value)


def test_ontology_model_target_is_injected_with_kind_label():
    from backend.modules.mind.execution.prompt_composer import compose_system_prompt

    prompt = compose_system_prompt(
        None, [], username="u", user_role="admin", capabilities=_caps(),
        question="把这个本体里的对象补全",
        studio_targets=[{"kind": "ontology_model", "id": 7, "name": "交易本体"}])
    assert "本体：「交易本体」（id=7）" in prompt


# ── 7. 看板目标 = 可看且可操作（admin 全量 / 其余仅属主），不按工作空间裁 ───────

def test_dashboard_search_uses_operable_scope_without_workspace(monkeypatch):
    import importlib

    _patch_perm(monkeypatch, lambda role, code: True)
    dash_mod = importlib.import_module("backend.modules.viz.services.dashboard_service")
    seen = {}

    class _Svc:
        def list_operable_dashboards_page(self, user_id, user_role="", *, search="",
                                          page=1, page_size=20):
            seen.update(user_id=user_id, role=user_role, search=search,
                        page=page, page_size=page_size)
            return {"items": [{"id": 5, "name": "经营看板", "description": ""}], "total": 1}

    monkeypatch.setattr(dash_mod, "DashboardService", _Svc)
    out = studio_targets.search("dashboard", "经营", user=USER, workspace_id=301)
    # 工作空间不参与裁决（看板已不按工作空间归属）
    assert seen == {"user_id": 1778154925, "role": "analyst", "search": "经营",
                    "page": 1, "page_size": 20}
    assert out["items"] == [{"id": 5, "name": "经营看板", "extra": ""}]
    assert out["total"] == 1 and out["truncated"] is False


def test_dashboard_resolve_rechecks_operable_scope(monkeypatch):
    """发送复验与搜索清单同一裁决：非 admin 只认本人属主，admin 不裁。"""
    import backend.common.db as db

    _patch_perm(monkeypatch, lambda role, code: True)
    monkeypatch.setattr(db, "execute_query", lambda sql, params=None, fetchone=False: [
        {"id": 5, "name": "经营看板", "owner_id": 1778154925},
        {"id": 6, "name": "别人的板", "owner_id": 999}])

    got = studio_targets._fetch_by_ids("dashboard", [5, 6], user=USER,
                                      workspace_id=301, as_bot_key="")
    assert set(got) == {5}                       # 只读授权的板挂不上（写链路也改不了）

    admin = {"user_id": 1, "role": "admin"}
    got_admin = studio_targets._fetch_by_ids("dashboard", [5, 6], user=admin,
                                             workspace_id=301, as_bot_key="")
    assert set(got_admin) == {5, 6}

    # 无可信身份：fail-closed，一个都不放行
    assert studio_targets._fetch_by_ids("dashboard", [5], user={"user_id": 0, "role": ""},
                                        workspace_id=301, as_bot_key="") == {}


# ── 8. 内容条目：只认归属内容知识库的已发布条目 ───────────────────────────────

def _patch_content_kb(monkeypatch, names, items=(), total=None):
    """把「内容知识库标记 + 内容清单/按 id 取」换成替身，并记录收到的归属参数。"""
    from backend.modules.platform.services import content_service, kb_docs_service

    seen = {}

    def _list(**kw):
        seen["list"] = kw
        return {"items": [dict(a) for a in items],
                "total": int(total if total is not None else len(items))}

    def _by_ids(ids, *, kb_names=None):
        seen["by_ids"] = {"ids": list(ids), "kb_names": kb_names}
        want = {int(i) for i in ids}
        return [dict(a) for a in items if int(a["id"]) in want]

    monkeypatch.setattr(kb_docs_service, "content_kb_names", lambda: list(names))
    monkeypatch.setattr(content_service, "list_articles", _list)
    monkeypatch.setattr(content_service, "articles_by_ids", _by_ids)
    return seen


def test_content_article_search_only_returns_content_kb_articles(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: True)
    seen = _patch_content_kb(monkeypatch, ["AI-Datahub内容知识库"], items=[
        {"id": 11, "title": "口内扫描精度", "slug": "scan-accuracy",
         "category_label": "技术白皮书",
         "kb_sync": {"state": "synced", "stale": False}},
    ])
    out = studio_targets.search("content_article", "扫描", user=USER, workspace_id=0)
    # 归属判据只走 content_kb_names 单一真值源，原样传给内容服务
    assert seen["list"]["kb_names"] == ["AI-Datahub内容知识库"]
    assert out["label"] == "内容条目" and out["total"] == 1
    assert out["items"][0]["slug"] == "scan-accuracy"
    assert out["items"][0]["extra"] == "技术白皮书｜已同步"


def test_content_article_search_fails_closed_without_marked_kb(monkeypatch):
    """一个内容知识库都没标记：回空 + 说明，不得回退成「全部库都算」。"""
    from backend.modules.platform.services import kb_docs_service

    _patch_perm(monkeypatch, lambda role, code: True)
    seen = _patch_content_kb(monkeypatch, [], items=[{"id": 11, "title": "x", "slug": "x"}])
    out = studio_targets.search("content_article", "扫描", user=USER, workspace_id=0)
    assert out["items"] == [] and out["total"] == 0
    assert "list" not in seen, "没有标记时不得去查内容库"
    assert out["notes"] == [kb_docs_service.NO_CONTENT_KB_NOTE]


def test_content_article_resolve_uses_authoritative_name_and_rejects_unowned(monkeypatch):
    """发送复验与搜索清单同一判据：未发布 / 不归属内容知识库的 id 一律显式拒。"""
    _patch_perm(monkeypatch, lambda role, code: True)
    seen = _patch_content_kb(monkeypatch, ["AI-Datahub内容知识库"], items=[
        {"id": 11, "title": "权威标题", "slug": "scan-accuracy"}])

    out = studio_targets.resolve(
        [{"kind": "content_article", "id": "11", "name": "前端伪造名"}], user=USER, workspace_id=0)
    assert out == [{"kind": "content_article", "id": 11, "name": "权威标题"}]
    assert seen["by_ids"]["kb_names"] == ["AI-Datahub内容知识库"]

    with pytest.raises(ValueError) as exc:
        studio_targets.resolve([{"kind": "content_article", "id": 999}], user=USER, workspace_id=0)
    assert "无权访问" in str(exc.value)     # 查不到就拒，不静默丢目标


def test_content_article_resolve_fails_closed_without_marked_kb(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: True)
    seen = _patch_content_kb(monkeypatch, [], items=[{"id": 11, "title": "x", "slug": "x"}])
    with pytest.raises(ValueError) as exc:
        studio_targets.resolve([{"kind": "content_article", "id": 11}], user=USER, workspace_id=0)
    assert "无权访问" in str(exc.value)
    assert "by_ids" not in seen, "没有标记时一个都不放行"


def test_content_article_target_is_injected_with_kind_label():
    from backend.modules.mind.execution.prompt_composer import compose_system_prompt

    prompt = compose_system_prompt(
        None, [], username="u", user_role="admin", capabilities=_caps(),
        question="把这篇稿子的摘要改短一点",
        studio_targets=[{"kind": "content_article", "id": 11, "name": "口内扫描精度"}])
    assert "内容条目：「口内扫描精度」（id=11）" in prompt


# ── 9. 两条发送入口不得漂移 ────────────────────────────────────────────────
# 历史缺陷（2026-12）：前端实际走 /api/pipeline/send/stream，而该请求模型没声明
# studio_targets → pydantic 把目标整段吞掉：用户看着输入框上方的目标 chip，模型却
# 自己 list_ontology_models 去找别的对象，前端毫无察觉（静默降级）。


def test_both_send_models_accept_studio_targets():
    from backend.modules.mind.api.chat import SendMessageRequest
    from backend.modules.mind.api.pipeline import PipelineExecuteRequest

    for cls in (SendMessageRequest, PipelineExecuteRequest):
        assert "studio_targets" in cls.model_fields, f"{cls.__name__} 未接受 Studio 目标字段"
        assert cls.model_fields["studio_targets"].get_default() in ([], None)
    req = PipelineExecuteRequest(question="q", studio_targets=[{"kind": "dashboard", "id": 7}])
    assert req.studio_targets == [{"kind": "dashboard", "id": 7}]


def test_shared_resolver_maps_failures_to_http_errors(monkeypatch):
    """两条入口共用一个复验口：无目标零开销、越权 403、查不到 400（不静默丢目标）。"""
    from backend.modules.mind.api.chat import _resolve_studio_targets

    _patch_perm(monkeypatch, lambda role, code: True)
    monkeypatch.setattr(
        studio_targets, "_fetch_by_ids",
        lambda kind, ids, *, user, workspace_id, as_bot_key: {7: {"id": 7, "name": "权威名"}})

    assert _resolve_studio_targets(None, USER) == []
    assert _resolve_studio_targets([], USER) == []
    assert _resolve_studio_targets([{"kind": "dashboard", "id": "7", "name": "伪造名"}], USER) == [
        {"kind": "dashboard", "id": 7, "name": "权威名"}]

    with pytest.raises(HTTPException) as exc:
        _resolve_studio_targets([{"kind": "dashboard", "id": 999}], USER)
    assert exc.value.status_code == 400 and "无权访问" in exc.value.detail

    _patch_perm(monkeypatch, lambda role, code: False)
    with pytest.raises(HTTPException) as exc:
        _resolve_studio_targets([{"kind": "dashboard", "id": 7}], USER)
    assert exc.value.status_code == 403


def test_pipeline_entry_reuses_resolver_and_forwards_targets(monkeypatch):
    """pipeline 入口必须**复验后**把目标传进执行层（只声明字段不传 = 静默丢目标）。"""
    import asyncio
    import inspect

    from backend.modules.mind.api import pipeline
    from backend.modules.mind.execution import session_workspace
    from backend.modules.mind.services import chat_service as chat_service_mod

    # 复验必须在开流前（403/400 以 HTTP 错误回到用户，而不是变成“发出去了但模型不知道”）
    assert "_resolve_studio_targets(" in inspect.getsource(pipeline._pipeline_stream)

    _patch_perm(monkeypatch, lambda role, code: True)
    monkeypatch.setattr(
        studio_targets, "_fetch_by_ids",
        lambda kind, ids, *, user, workspace_id, as_bot_key: {7: {"id": 7, "name": "权威名"}})
    monkeypatch.setattr(session_workspace, "preflight_request", lambda req, user: None)
    captured = {}

    class _Svc:
        def _try_dispatch_via_execution_layer(self, **kwargs):
            captured.update(kwargs)

            async def _stream():
                yield pipeline._sse_event("token", {"text": "ok"})

            return _stream()

    monkeypatch.setattr(chat_service_mod, "ChatService", _Svc)

    req = pipeline.PipelineExecuteRequest(
        question="把这个看板改成按月汇总",
        studio_targets=[{"kind": "dashboard", "id": "7", "name": "前端伪造名"}])
    user = {"user_id": 1778154925, "username": "u", "role": "analyst"}

    async def _run():
        resp = await pipeline._pipeline_stream(req, None, user)
        async for _ in resp.body_iterator:
            pass

    asyncio.run(_run())
    # 进执行层的必须是服务端复验后的权威行（前端递来的 name 不得直通提示词）
    assert captured["studio_targets"] == [{"kind": "dashboard", "id": 7, "name": "权威名"}]


def test_pipeline_entry_rechecks_capability_before_streaming(monkeypatch):
    """pipeline 入口必须与 /api/chat 同口径复验 `/` 能力项（历史缺陷：只声明字段不复验）。

    面板清单是上一刻的策略快照；不复验 = 让模型去调一个必被 check_tool 拒的工具，
    用户看到的是「选了没生效」。复验必须排在 preflight 之后（要用本轮 policy）、
    开流之前（403 要以 HTTP 错误回到用户，而不是变成一条 SSE error）。
    """
    import asyncio
    import inspect

    from backend.modules.mind.api import pipeline
    from backend.modules.mind.execution import session_workspace
    from backend.modules.mind.execution.function_tools import qualified_tool_name

    src = inspect.getsource(pipeline._pipeline_stream)
    assert "_assert_capability_allowed(req.slash_command" in src
    assert (src.index("policy = await run_in_threadpool(preflight_request")
            < src.index("_assert_capability_allowed(req.slash_command"))

    key = f"{slash_commands.CAPABILITY_PREFIX}{ACTION}"
    qualified = qualified_tool_name(ACTION)
    monkeypatch.setattr(session_workspace, "preflight_request", lambda req, user: _Policy(
        unavailable={qualified: "当前角色未授权该能力"},
        unavailable_codes={qualified: "perm_denied"}))

    req = pipeline.PipelineExecuteRequest(question="q", slash_command=key)
    user = {"user_id": 1778154925, "username": "u", "role": "analyst"}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(pipeline._pipeline_stream(req, None, user))
    assert exc.value.status_code == 403
    assert "perm_denied" in exc.value.detail          # 裁剪原因要能到用户


# ── 10. 目标必须进**回合提示词**（只进系统提示词不够）────────────────────────────
# 历史缺陷（2026-12-12 用户实测，**所有 kind 共性，不止数据集**）：目标段只写进系统
# 提示词时，模型仍自行 list_platform_functions / list_ontology_models 去找对象 ——
# 用户看着输入框上方的目标 chip，模型却不知道指的是谁，且全程无报错（静默降级）。
# 与「场景作业行」是同一教训：系统提示词对模型是背景，回合内的指令才是当前要求。


def test_turn_directive_empty_without_targets():
    from backend.modules.mind.execution.prompt_composer import studio_target_turn_directive

    assert studio_target_turn_directive(None) == ""
    assert studio_target_turn_directive([]) == ""
    # 复验后仍缺 name 的行不算目标（模型会拿到一个没有名字的“目标”）
    assert studio_target_turn_directive([{"kind": "dataset", "id": 7}]) == ""


def test_turn_directive_carries_authoritative_target_and_blocks_listing():
    from backend.modules.mind.execution.prompt_composer import studio_target_turn_directive

    text = studio_target_turn_directive(
        [{"kind": "dataset", "id": 42, "name": "联耀设备运营 - 报警硬件模块Top8"}])
    assert "数据集：「联耀设备运营 - 报警硬件模块Top8」（id=42）" in text
    # 用户实测模型第一手就是列全量清单找对象；本轮必须显式禁止
    assert "不要先列全量清单去找对象" in text
    assert "list_platform_functions" in text
    assert "不得用别的资源顶替" in text


def test_turn_directive_covers_every_kind():
    """Studio 的每个能力都要落回合作业行（用户口径：不止数据集）。"""
    from backend.modules.mind.execution.prompt_composer import studio_target_turn_directive

    for kind, meta in studio_targets.KINDS.items():
        text = studio_target_turn_directive([{"kind": kind, "id": 1, "name": "目标A"}])
        assert meta["label"] in text, f"{kind} 没进回合作业行"
        assert "目标A" in text and "id=1" in text


def test_build_turn_prompt_appends_target_directive_at_tail():
    from backend.modules.mind.execution.models import ExecutionContext, ExecutionTask
    from backend.modules.mind.execution.secure_sdk import build_turn_prompt

    class _Adapter:
        def _prompt_with_attachments(self, task, include_history=True):
            return task.question

    def _task(extra):
        return ExecutionTask(task_id="t", question="这个数据集的默认图表类型是什么",
                             context=ExecutionContext(extra=extra))

    plain = build_turn_prompt(_Adapter(), _task({}), include_history=False)
    assert "本轮用户用 @ 指定的目标资源" not in plain      # 没指定目标不塞空指令

    directive = "〔本轮用户用 @ 指定的目标资源：数据集：「X」（id=1）〕"
    out = build_turn_prompt(
        _Adapter(),
        _task({"_scene_turn_directive": "〔本轮指定分析场景：S〕",
               "_studio_target_turn_directive": directive,
               "ui_locale": "zh-CN"}),
        include_history=False)
    # 顺序固定：问题 → 场景作业行 → 目标作业行 → 语言行
    assert (out.index("这个数据集的默认图表类型是什么")
            < out.index("〔本轮指定分析场景：S〕")
            < out.index(directive))


def test_secure_sdk_wires_target_directive_into_turn():
    """接线锁：build_options 必须把目标作业行写进 ctx.extra，build_turn_prompt 必须消费它。"""
    import inspect

    from backend.modules.mind.execution import secure_sdk

    assert ('ctx.extra["_studio_target_turn_directive"] = studio_target_turn_directive('
            in inspect.getsource(secure_sdk.build_options))
    assert "_studio_target_turn_directive" in inspect.getsource(secure_sdk.build_turn_prompt)

