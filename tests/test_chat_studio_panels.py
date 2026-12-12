"""Studio 能力清单面板契约：选一个系统能力 → 浏览条目（服务端真分页）。

锁六件事：
1. 五项能力的域读码与 `@` 目标类型（`studio_targets.KINDS`）**同一个码** —— 侧栏能点、
   面板不 403，也不出现反向的空承诺；
2. 未知能力 400、缺码 403，均显式拒（fail-loud）；
3. 分页由服务端夹死，且 `has_more`/`total` 来自服务端 COUNT（不是当前页长度）；
4. 与 `@` 的差别是**有意的**：面板允许无关键字（用户显式打开的浏览面），但仍真分页；
5. 技能清单只列会话 AS-BOT 实际绑定的技能（与 `/slash-options` 同源），未授权 bot 显式拒；
6. 全景里单项失败如实标 `error`，不把「查不到」伪装成「共 0 条」，也不拖死其余项。
"""
import pytest
from fastapi import HTTPException

from backend.modules.mind.execution import studio_panels, studio_targets

ADMIN = {"user_id": 1778154925, "role": "admin"}
ANALYST = {"user_id": 42, "role": "analyst"}


def _patch_perm(monkeypatch, fn):
    import backend.common.api_permission as ap

    monkeypatch.setattr(ap, "role_has_perm_code", fn)


def _allow_all(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: True)


def _fake_pager(items, total=None):
    """按 kind 签名兼容的假分页器：记录收到的参数，返回固定条目。"""
    seen = {}

    def pager(q, *, user, workspace_id, page, page_size, as_bot_key=None):
        seen.update(q=q, page=page, page_size=page_size, as_bot_key=as_bot_key,
                    workspace_id=workspace_id)
        return list(items), int(total if total is not None else len(items)), []

    return pager, seen


# ── 1. 权限码与 `@` 目标类型同源 ─────────────────────────────────────────────

def test_capability_perm_codes_match_target_kinds():
    for cap, meta in studio_panels.CAPABILITIES.items():
        if meta["kind"] in studio_targets.KINDS:
            assert meta["perm_code"] == studio_targets.KINDS[meta["kind"]]["perm_code"], cap
    assert studio_panels.CAPABILITIES["system:skills"]["perm_code"] == "skill:read"
    # 五项齐全（与侧栏 Studio 菜单一一对应），不多不少
    assert set(studio_panels.CAPABILITIES) == {
        "data:ontology", "system:dashboards", "data:datasets",
        "system:knowledge-base", "system:skills"}


# ── 2. 失败显式暴露 ─────────────────────────────────────────────────────────

def test_unknown_capability_rejected_with_candidates(monkeypatch):
    _allow_all(monkeypatch)
    with pytest.raises(ValueError) as exc:
        studio_panels.browse("data:not-a-capability", user=ANALYST, workspace_id=1)
    msg = str(exc.value)
    assert "未知的系统能力" in msg
    for label in ("语义资产", "看板", "数据集", "知识库", "技能"):
        assert label in msg


def test_missing_perm_code_rejected_fail_closed(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: False)
    with pytest.raises(PermissionError) as exc:
        studio_panels.browse("system:dashboards", user=ANALYST, workspace_id=1)
    assert "dashboard:read" in str(exc.value)


# ── 3/4. 分页口径 + 允许无关键字 ────────────────────────────────────────────

def test_browse_clamps_page_and_page_size(monkeypatch):
    _allow_all(monkeypatch)
    pager, seen = _fake_pager([{"id": 1, "name": "A"}], total=1)
    monkeypatch.setitem(studio_panels._PAGERS, "dashboard", pager)

    studio_panels.browse("system:dashboards", user=ANALYST, workspace_id=7,
                         page=0, page_size=999)
    assert seen["page"] == 1
    assert seen["page_size"] == studio_panels.MAX_PAGE_SIZE
    assert seen["workspace_id"] == 7


def test_browse_has_more_comes_from_server_total(monkeypatch):
    _allow_all(monkeypatch)
    pager, _ = _fake_pager([{"id": 1, "name": "A"}, {"id": 2, "name": "B"}], total=45)
    monkeypatch.setitem(studio_panels._PAGERS, "dataset", pager)

    res = studio_panels.browse("data:datasets", user=ANALYST, workspace_id=1,
                               page=1, page_size=20)
    assert res["total"] == 45 and res["has_more"] is True
    res2 = studio_panels.browse("data:datasets", user=ANALYST, workspace_id=1,
                                page=3, page_size=20)
    assert res2["has_more"] is False


def test_browse_allows_empty_keyword_unlike_at_panel(monkeypatch):
    """面板是用户显式打开的浏览面：无关键字也放行（`@` 那条 400 契约只管 `@`）。"""
    _allow_all(monkeypatch)
    pager, seen = _fake_pager([{"id": 7, "name": "交易本体"}], total=1)
    monkeypatch.setitem(studio_panels._PAGERS, "ontology_model", pager)

    res = studio_panels.browse("data:ontology", user=ANALYST, workspace_id=1,
                               as_bot_key="studio")
    assert seen["q"] == "" and seen["as_bot_key"] == "studio"
    assert res["keyword"] == "" and res["items"][0]["name"] == "交易本体"
    # 展示名是「语义资产」（本体 + 指标 + 维度），默认落到第一个可用子类型
    assert res["label"] == "语义资产" and res["kind"] == "ontology_model"


# ── 语义资产：本体 / 指标 / 维度三类同项，按子类型切换、各按自己的码裁决 ────────

def test_semantic_assets_switch_sub_kind_and_report_pickable(monkeypatch):
    """三类同项：`kind` 选哪类就列哪类；指标/维度不在 `@` 的类型里 → 不可挂成目标。"""
    _allow_all(monkeypatch)
    pager, seen = _fake_pager([{"id": 3, "name": "订单金额"}], total=1)
    monkeypatch.setitem(studio_panels._PAGERS, "metric", pager)

    res = studio_panels.browse("data:ontology", user=ANALYST, workspace_id=1, kind="metric")
    assert res["kind"] == "metric" and res["kind_label"] == "指标"
    assert [s["kind"] for s in res["sub_kinds"]] == ["ontology_model", "metric", "dimension"]
    assert all(s["available"] for s in res["sub_kinds"])
    # 指标不能挂成本轮目标（`@` 不认这个类型）：前端据此不渲染「对话」按钮
    assert res["pickable"] is False
    # 本体子类型仍可挂（`@` 认得）
    ontology_pager, _ = _fake_pager([{"id": 7, "name": "交易本体"}], total=1)
    monkeypatch.setitem(studio_panels._PAGERS, "ontology_model", ontology_pager)
    res2 = studio_panels.browse("data:ontology", user=ANALYST, workspace_id=1, kind="ontology_model")
    assert res2["pickable"] is True and res2["kind_label"] == "本体"
    assert seen["page"] == 1


def test_semantic_assets_unknown_sub_kind_rejected(monkeypatch):
    _allow_all(monkeypatch)
    with pytest.raises(ValueError) as exc:
        studio_panels.browse("data:ontology", user=ANALYST, workspace_id=1, kind="nope")
    assert "本体" in str(exc.value) and "指标" in str(exc.value)


def test_semantic_assets_each_sub_kind_uses_its_own_perm_code(monkeypatch):
    """只持 metrics:read：默认落到可用的指标类，本体类如实标不可用 + 原因（不借用码）。"""
    _patch_perm(monkeypatch, lambda role, code: code == "metrics:read")
    pager, _ = _fake_pager([{"id": 3, "name": "订单金额"}], total=1)
    monkeypatch.setitem(studio_panels._PAGERS, "metric", pager)

    res = studio_panels.browse("data:ontology", user=ANALYST, workspace_id=1)
    assert res["kind"] == "metric"
    subs = {s["kind"]: s for s in res["sub_kinds"]}
    assert subs["ontology_model"]["available"] is False
    assert "ontology:read" in subs["ontology_model"]["reason"]
    assert subs["metric"]["available"] is True and subs["dimension"]["available"] is True

    # 显式点不可用的那一类：显式拒（403），不静默回落到别的类
    with pytest.raises(PermissionError):
        studio_panels.browse("data:ontology", user=ANALYST, workspace_id=1, kind="ontology_model")


def test_semantic_assets_all_sub_kinds_denied_fails_loud(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: False)
    with pytest.raises(PermissionError) as exc:
        studio_panels.browse("data:ontology", user=ANALYST, workspace_id=1)
    assert "ontology:read" in str(exc.value) and "metrics:read" in str(exc.value)


def test_metric_and_dimension_pagers_reuse_dict_services(monkeypatch):
    """指标/维度清单复用字典服务层（不另写 SQL），且只列启用行。"""
    from backend.modules.catalog.services import metrics_service

    seen = {}

    def _list_metrics(**kw):
        seen["metrics"] = kw
        return {"total": 1, "items": [{"id": 3, "name": "订单金额", "description": "GMV"}]}

    def _list_all_dimensions(**kw):
        seen["dimensions"] = kw
        return {"total": 2, "items": [
            {"id": 9, "name": "渠道", "description": "投放渠道"},
            {"id": 10, "name": "地区", "description": ""},
        ]}

    monkeypatch.setattr(metrics_service, "list_metrics", _list_metrics)
    monkeypatch.setattr(metrics_service, "list_all_dimensions", _list_all_dimensions)

    items, total, notes = studio_panels._page_metric(
        "", user=ANALYST, workspace_id=1, page=1, page_size=20)
    assert items == [{"id": 3, "name": "订单金额", "extra": "GMV"}] and total == 1
    # 只列启用口径（停用/草稿行不在资产清单里）
    assert seen["metrics"]["is_active"] == "1" and notes == [studio_panels._DICT_SCOPE_NOTE]

    items2, total2, _ = studio_panels._page_dimension(
        "渠道", user=ANALYST, workspace_id=1, page=1, page_size=20)
    assert [i["name"] for i in items2] == ["渠道"] and total2 == 1
    # 维度服务层不分页：关键字过滤与切片都在服务端做（前端只拿一页）
    items3, total3, _ = studio_panels._page_dimension(
        "", user=ANALYST, workspace_id=1, page=2, page_size=1)
    assert [i["name"] for i in items3] == ["地区"] and total3 == 2


# ── 5. 技能清单与 `/slash-options` 同源 ────────────────────────────────────

def test_skill_pager_lists_only_bound_skills(monkeypatch):
    from backend.modules.mind.execution import as_bots as as_bot_service

    seen = {}

    def _collect(resolved):
        seen["resolved"] = resolved
        return ["data-analysis"]

    def _load(names):
        seen["names"] = names
        return [{"name": "data-analysis", "display_name": "数据分析师",
                 "description": "语义层取数剧本"}]

    monkeypatch.setattr(as_bot_service, "resolve_as_bots",
                        lambda ws, role, as_bot_key="", user_id=0: {"studio"})
    monkeypatch.setattr(as_bot_service, "collect_skill_names", _collect)
    monkeypatch.setattr(as_bot_service, "load_skills", _load)
    items, total, notes = studio_panels._page_skill(
        "", user=ANALYST, workspace_id=1, as_bot_key="studio", page=1, page_size=20)
    # 只按会话 AS-BOT 实际绑定的技能名去装载（与 `/slash-options` 同一入口）
    assert seen["resolved"] == {"studio"} and seen["names"] == ["data-analysis"]
    assert [i["id"] for i in items] == ["data-analysis"] and total == 1
    # 过滤按业务显示名生效
    items2, total2, _ = studio_panels._page_skill(
        "分析师", user=ANALYST, workspace_id=1, as_bot_key="studio", page=1, page_size=20)
    assert [i["name"] for i in items2] == ["数据分析师"] and total2 == 1
    items3, total3, _ = studio_panels._page_skill(
        "不存在", user=ANALYST, workspace_id=1, as_bot_key="studio", page=1, page_size=20)
    assert items3 == [] and total3 == 0


def test_skill_pager_propagates_unauthorized_as_bot(monkeypatch):
    from backend.modules.mind.execution import as_bots as as_bot_service

    def _deny(ws, role, as_bot_key="", user_id=0):
        raise PermissionError("当前角色未授权该 AS-BOT")

    monkeypatch.setattr(as_bot_service, "resolve_as_bots", _deny)
    with pytest.raises(PermissionError):
        studio_panels._page_skill("", user=ANALYST, workspace_id=1,
                                  as_bot_key="studio", page=1, page_size=20)


# ── 可见性：本体清单按主体授权派生、内容条目空归属 fail-closed ────────────────

def _patch_ontology(monkeypatch, allowed, catalog):
    from backend.core import scenario_access

    monkeypatch.setattr(scenario_access, "visible_subject_keys",
                        lambda uid, ws, role="", system_scope=False: set(allowed))
    monkeypatch.setattr(scenario_access, "subject_catalog", lambda: list(catalog))


def test_ontology_pager_lists_models_with_their_visible_objects(monkeypatch):
    """一个条目 = 一个本体；对象是它的属性，只带当前身份可见的那些。"""
    _patch_ontology(monkeypatch, {"order", "customer"}, [
        {"key": "order", "display_name": "订单", "model_id": 7, "model_name": "交易本体"},
        {"key": "customer", "display_name": "客户", "model_id": 7, "model_name": "交易本体"},
        {"key": "secret", "display_name": "不可见对象", "model_id": 8, "model_name": "薪酬本体"},
    ])
    items, total, _ = studio_panels._page_ontology_model(
        "", user=ANALYST, workspace_id=1, as_bot_key="studio", page=1, page_size=20)
    assert total == 1
    assert [i["id"] for i in items] == [7] and items[0]["name"] == "交易本体"
    assert [o["name"] for o in items[0]["objects"]] == ["订单", "客户"]
    # 一个可见对象都没有的本体不列出（fail-closed，不能被挂成本轮目标）


def test_ontology_pager_searches_model_name_only(monkeypatch):
    """对象是本体的属性，不参与检索（用户口径：搜索只按本体名）。"""
    _patch_ontology(monkeypatch, {"order"}, [
        {"key": "order", "display_name": "订单", "model_id": 7, "model_name": "交易本体"},
    ])
    items, total, _ = studio_panels._page_ontology_model(
        "交易", user=ANALYST, workspace_id=1, as_bot_key="studio", page=1, page_size=20)
    assert [i["id"] for i in items] == [7] and total == 1
    items2, total2, _ = studio_panels._page_ontology_model(
        "订单", user=ANALYST, workspace_id=1, as_bot_key="studio", page=1, page_size=20)
    assert items2 == [] and total2 == 0


def test_ontology_pager_fail_closed_without_visible_subjects(monkeypatch):
    _patch_ontology(monkeypatch, set(), [
        {"key": "order", "display_name": "订单", "model_id": 7, "model_name": "交易本体"},
    ])
    items, total, _ = studio_panels._page_ontology_model(
        "", user=ANALYST, workspace_id=1, as_bot_key="studio", page=1, page_size=20)
    assert items == [] and total == 0


def test_content_article_pager_fail_closed_without_marked_kb(monkeypatch):
    """一个内容知识库都没标记 → 空清单 + 统一说明，且**不得**去查内容库（fail-closed）。

    回退成「全部库都算」会把系统知识库里的东西当内容条目列出来 —— 那正是口径混乱的源头。
    """
    from backend.modules.platform.services import content_service, kb_docs_service

    called = {"n": 0}

    def _boom(*a, **k):
        called["n"] += 1
        raise AssertionError("没有内容知识库标记时不得查内容条目（fail-closed）")

    monkeypatch.setattr(kb_docs_service, "content_kb_names", lambda: [])
    monkeypatch.setattr(content_service, "list_articles", _boom)
    items, total, notes = studio_panels._page_content_article(
        "", user=ANALYST, workspace_id=1, page=1, page_size=20)
    assert items == [] and total == 0 and called["n"] == 0
    # 空清单是如实结果：必须把「为什么空」说给用户，而不是让人以为功能坏了
    assert notes == [kb_docs_service.NO_CONTENT_KB_NOTE]


# ── 看板清单：可看且可操作（admin 全量 / 其余仅属主），不按工作空间裁 ───────────

def test_dashboard_pager_lists_operable_boards_not_workspace_scoped(monkeypatch):
    """看板清单走可操作集单一裁决，且**不传工作空间**（看板已不按工作空间归属）。"""
    import importlib

    dash_mod = importlib.import_module("backend.modules.viz.services.dashboard_service")
    seen = {}

    class _Svc:
        def list_operable_dashboards_page(self, user_id, user_role="", *, search="",
                                          page=1, page_size=20):
            seen.update(user_id=user_id, role=user_role, search=search,
                        page=page, page_size=page_size)
            return {"items": [{"id": 5, "name": "经营看板", "description": "总览"}], "total": 1}

    monkeypatch.setattr(dash_mod, "DashboardService", _Svc)
    items, total, notes = studio_panels._page_dashboard(
        "", user=ANALYST, workspace_id=301, page=1, page_size=20)
    assert seen == {"user_id": 42, "role": "analyst", "search": "",
                    "page": 1, "page_size": 20}
    assert items == [{"id": 5, "name": "经营看板", "extra": "总览"}] and total == 1


def test_content_article_items_carry_slug_and_sync_state(monkeypatch):
    """面板列的是**内容管理条目**：每条要能就地打开编辑器（`slug`），并如实显示同步状态。

    归属判据由 ``kb_docs_service.content_kb_names`` 单一裁决，这里只断言「面板把它
    原样传给 ``content_service.list_articles(kb_names=)``」，不自己另判一套。
    """
    from backend.modules.platform.services import content_service, kb_docs_service

    seen = {}
    monkeypatch.setattr(kb_docs_service, "content_kb_names", lambda: ["AI-Datahub内容知识库"])

    def _list(**kw):
        seen.update(kw)
        return {"items": [
            {"id": 11, "title": "口内扫描精度", "slug": "scan-accuracy",
             "category_label": "技术白皮书",
             "kb_sync": {"kb_name": "AI-Datahub内容知识库", "state": "synced", "stale": False}},
            {"id": 12, "title": "上次没传上去", "slug": "failed-one", "category_label": "",
             "kb_sync": {"kb_name": "AI-Datahub内容知识库", "state": "failed",
                         "stale": True, "last_error": "timeout"}},
        ], "total": 2}

    monkeypatch.setattr(content_service, "list_articles", _list)
    items, total, notes = studio_panels._page_content_article(
        "", user=ANALYST, workspace_id=1, page=1, page_size=20)

    assert seen["kb_names"] == ["AI-Datahub内容知识库"]
    assert total == 2
    by = {i["id"]: i for i in items}
    assert by[11]["name"] == "口内扫描精度" and by[11]["slug"] == "scan-accuracy"
    assert by[11]["extra"] == "技术白皮书｜已同步"
    # 失败的那篇仍归属该库（静默丢掉会让人以为条目没了），并把原因透出去
    assert by[12]["extra"] == "上次同步失败" and by[12]["kb_sync"]["last_error"] == "timeout"
    # 存量云端文档没有反向收编：空清单是如实结果，必须常驻说明
    assert notes == [studio_panels._CONTENT_KB_SCOPE_NOTE]


# ── 6. 全景：单项失败如实标 error，不拖死其余项 ──────────────────────────────

def test_overview_marks_unavailable_and_surfaces_single_failure(monkeypatch):
    _patch_perm(monkeypatch, lambda role, code: code != "article:read")

    def _ok(items, total):
        return _fake_pager(items, total)[0]

    def _boom(q, *, user, workspace_id, page, page_size, as_bot_key=None):
        raise RuntimeError("数据库不可用")

    monkeypatch.setitem(studio_panels._PAGERS, "ontology_model", _ok([{"id": 7, "name": "A"}], 6))
    monkeypatch.setitem(studio_panels._PAGERS, "metric", _ok([{"id": 3, "name": "M"}], 348))
    monkeypatch.setitem(studio_panels._PAGERS, "dimension", _ok([{"id": 9, "name": "D"}], 405))
    monkeypatch.setitem(studio_panels._PAGERS, "dashboard", _ok([{"id": 1, "name": "D"}], 1))
    monkeypatch.setitem(studio_panels._PAGERS, "dataset", _boom)
    monkeypatch.setitem(studio_panels._PAGERS, "content_article", _ok([], 0))
    monkeypatch.setitem(studio_panels._PAGERS, "skill", _ok([{"id": "s", "name": "S"}], 3))

    rows = {r["capability"]: r for r in studio_panels.overview(user=ANALYST, workspace_id=1)}
    # 语义资产：三类计数合计，且逐子类型给出（不只给一个总数）
    assert rows["data:ontology"]["total"] == 6 + 348 + 405
    assert rows["data:ontology"]["available"] is True
    assert [s["total"] for s in rows["data:ontology"]["sub"]] == [6, 348, 405]
    assert rows["system:dashboards"]["total"] == 1
    assert rows["system:skills"]["total"] == 3
    # 单项失败：如实标 error，不伪装成 0 条
    assert rows["data:datasets"]["error"] and rows["data:datasets"]["available"] is True
    # 缺码：不可用 + 原因，且不发查询。面板列的是内容域数据，复核码是 article:read
    #（菜单码仍按 kb:read 显隐 —— 两者不一致是有意的，见 CAPABILITIES 注释）
    assert rows["system:knowledge-base"]["available"] is False
    assert "article:read" in rows["system:knowledge-base"]["reason"]


# ── 端点层 ─────────────────────────────────────────────────────────────────

def test_endpoint_returns_overview_when_capability_empty(monkeypatch):
    from backend.modules.mind.api import chat as chat_api

    _allow_all(monkeypatch)
    monkeypatch.setitem(studio_panels._PAGERS, "ontology_model", _fake_pager([], 2)[0])
    monkeypatch.setitem(studio_panels._PAGERS, "metric", _fake_pager([], 348)[0])
    monkeypatch.setitem(studio_panels._PAGERS, "dimension", _fake_pager([], 405)[0])
    monkeypatch.setitem(studio_panels._PAGERS, "dashboard", _fake_pager([], 1)[0])
    monkeypatch.setitem(studio_panels._PAGERS, "dataset", _fake_pager([], 143)[0])
    monkeypatch.setitem(studio_panels._PAGERS, "content_article", _fake_pager([], 2)[0])
    monkeypatch.setitem(studio_panels._PAGERS, "skill", _fake_pager([], 3)[0])

    body = chat_api.list_chat_studio_panel(workspace_id=301, capability="", q="",
                                           as_bot_key="studio", page=1, page_size=20,
                                           user=ADMIN)
    assert {r["capability"] for r in body["capabilities"]} == set(studio_panels.CAPABILITIES)
    assert all(r["total"] >= 0 for r in body["capabilities"])


def test_endpoint_maps_unknown_capability_to_400(monkeypatch):
    from backend.modules.mind.api import chat as chat_api

    _allow_all(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        chat_api.list_chat_studio_panel(workspace_id=301, capability="nope", q="",
                                        as_bot_key="studio", page=1, page_size=20,
                                        user=ADMIN)
    assert exc.value.status_code == 400


def test_endpoint_maps_missing_perm_to_403(monkeypatch):
    from backend.modules.mind.api import chat as chat_api

    _patch_perm(monkeypatch, lambda role, code: False)
    with pytest.raises(HTTPException) as exc:
        chat_api.list_chat_studio_panel(workspace_id=301, capability="system:dashboards",
                                        q="", as_bot_key="studio", page=1, page_size=20,
                                        user=ADMIN)
    assert exc.value.status_code == 403
