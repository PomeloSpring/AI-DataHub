"""Studio 能力清单面板 —— 选一个系统能力后**浏览**它的条目（只列条目，不做编辑）。

为什么与 ``studio_targets``（`@` 面板）分开：
* `@` 是**指向具体某个**目标的输入动作，资源动辄上百条，全量铺开既选不动又把整份
  名称灌进前端，所以契约层强制「先选类型 → 输入关键字 → 搜索」（`q` 空直接 400）。
* 清单面板是用户**显式打开**的浏览面（左侧菜单点了某个系统能力），它天然要能翻页看
  全部条目 —— 所以这里**允许无关键字**，但必须是**服务端真分页**（`{items,total,page,
  page_size}`），不得一次性返回全量把前端当缓存用。

可见性一律复用各资源**自己的唯一裁决点**（与 ``studio_targets`` 同一套，本模块不新造
第二套）：看板 ``dashboard_service.list_operable_dashboards_page``（可看且可操作：admin 全量 /
其余仅本人属主，**不按工作空间裁**）、数据集 ``dataset_service.list_datasets_page``（同源谓词）、
本体 ``studio_targets._visible_models``（由 ``core.scenario_access.visible_subject_keys`` 派生）、
知识库 → **内容条目** ``content_service.list_articles(kb_names=)``（只列归属内容知识库的已发布
条目；用户 2026-12-12 口径：知识库以内容管理为主体，面板列的是“允许用户编辑的具体内容”）、
技能 ``as_bots.resolve_as_bots`` + ``collect_skill_names``（与 `/slash-options` 的技能候选同源）。

再叠一道域读权限码门（``studio_targets._perm_ok``，与 HTTP 中间件同源、fail-closed）。
「知识库」这一项面板列的是**内容域**数据，所以复核码用 ``article:read``（与 `@` 的
``content_article`` 同码），而侧栏菜单仍按 ``kb:read`` 显隐（不动存量入口）。两者不一致是
**有意的**，风险与收敛时机写在 CAPABILITIES 注释里。

失败一律显式暴露（no-silent-degradation）：未知能力 400、越权 403；全景里单项加载失败
标 ``error`` 并保留其余项，不把「查不到」伪装成「共 0 条」。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: 系统能力菜单码 → 展示名 + 条目类型 + 域读权限码。
#: perm_code 与 ``adh_menu_registry.perm_code`` 逐条一致（侧栏显隐就是按它反查的），
#: 面板复核用同一个码，两处不会漂移。顺序 = 侧栏顺序。
#: 「语义资产」列的是**本体清单 + 指标 + 维度**（用户 2026-12-12 口径）：本体条目下挂
#: 可见对象（对象是本体的属性，不另开条目）；指标/维度按子类型切换，各按自己的码裁决。
#:
#: 「知识库」是**唯一例外**（用户 2026-12-12 拍板）：面板列的是内容管理条目（内容域数据），
#: 所以复核码用 ``article:read``，而侧栏菜单仍按 ``kb:read`` 显隐 —— 存量入口一行不动。
#: 风险：将来若出现「只持 kb:read 不持 article:read」的角色，会「侧栏能点、面板 403」；
#: 届时按 menu-permission-sync 收敛菜单码，本次不做。
CAPABILITIES: dict[str, dict] = {
    # 「语义资产」= 本体 + 指标 + 维度（用户 2026-12-12 口径）：三类都是语义口径资产，
    # 归到一项下、面板内按子类型切换。**键仍沿用既有标识 `data:ontology`** ——
    # 它是 capability 标识（chatModeStore.capability 存量会话值），不是菜单真值：
    # 2026-12-24 本体平台独立后菜单真值已迁 ontology:*（见
    # docker/mysql/ontology_platform_menu_migration.sql），前端那一项改按
    # prefixAllowed('ontology:') 显隐（见 WorkspaceLayout.studioMenuItems 的注释）。
    "data:ontology": {
        "label": "语义资产",
        "kind": "ontology_model",
        "perm_code": "ontology:read",
        "kinds": ["ontology_model", "metric", "dimension"],
    },
    "system:dashboards": {"label": "看板", "kind": "dashboard", "perm_code": "dashboard:read"},
    "data:datasets": {"label": "数据集", "kind": "dataset", "perm_code": "dataset:read"},
    "system:knowledge-base": {"label": "知识库", "kind": "content_article", "perm_code": "article:read"},
    "system:skills": {"label": "技能", "kind": "skill", "perm_code": "skill:read"},
}

#: 「语义资产」下的子类型 → 展示名 + 域读权限码。**各自按自己的码裁决**，互不借用：
#: 角色只持 metrics:read 时本体子类型如实标不可用（带原因），指标/维度照常可浏览。
#: 指标/维度**不在** ``studio_targets.KINDS`` 里（`@` 挂不了它们），所以只浏览、
#: 不可挂成本轮目标 —— ``browse`` 回 ``pickable=False``，前端据此不渲染「对话」按钮
#: （给一个挂了也发不出去的目标，比不给更糟）。
SUB_KINDS: dict[str, dict] = {
    "ontology_model": {"label": "本体", "perm_code": "ontology:read"},
    "metric": {"label": "指标", "perm_code": "metrics:read"},
    "dimension": {"label": "维度", "perm_code": "metrics:read"},
}

#: 字典面板口径说明（常驻）：只列**启用**的口径行，停用/草稿行在本体平台「指标与维度」维护。
_DICT_SCOPE_NOTE = ("这里列的是已启用的口径行；停用或草稿状态的口径不在清单里，"
                    "请到「本体平台 → 指标与维度」维护。")

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50

#: 面板口径说明（常驻）：存量云端文档不反向收编，空清单是如实结果，必须说清。
_CONTENT_KB_SCOPE_NOTE = ("这里列的是内容管理里已同步到内容知识库的已发布条目；"
                          "云端知识库中的存量文档没有纳入内容管理，"
                          "需要在「内容中心 → 内容管理」新建、发布并同步后才会出现在这里。")


def _perm_ok(user: dict, perm_code: str) -> tuple[bool, str]:
    from backend.modules.mind.execution.studio_targets import _perm_ok as _shared

    return _shared(user, perm_code)


def _page_ontology_model(q: str, *, user: dict, workspace_id: int, as_bot_key: str,
                         page: int, page_size: int) -> tuple[list[dict], int, list[str]]:
    """本体清单：一个条目 = 一个本体，它下面的对象作为属性随行下发（前端可展开看全量）。

    搜索**只按本体名**（对象是属性，不参与检索）。可见性与 `@` 的本体类型**同一个派生**
    （``studio_targets._visible_models``），本模块不新造第二套裁决。
    """
    from backend.modules.mind.execution.studio_targets import _visible_models

    models, notes = _visible_models(user, workspace_id, as_bot_key)
    kw = (q or "").lower()
    rows = [{"id": m["id"], "name": m["name"], "objects": m["objects"]}
            for m in models if not kw or kw in m["name"].lower()]
    total = len(rows)
    start = (page - 1) * page_size
    return rows[start:start + page_size], total, notes


def _page_dashboard(q: str, *, user: dict, workspace_id: int, as_bot_key: str = "",
                    page: int, page_size: int) -> tuple[list[dict], int, list[str]]:
    """看板清单 = 当前账号**可看且可操作**的那些：admin 全量 / 其余仅本人属主。

    范围由 ``dashboard_service.operable_dashboard_owner`` 单一裁决（与写链路
    ``check_dashboard_editable`` 同源），**不按工作空间裁** —— 看板已不按工作空间归属，
    遗留的 ``workspace_id = %s`` 谓词会把 admin 的清单砍成只剩本工作空间那几块。
    """
    from backend.modules.viz.services.dashboard_service import DashboardService

    res = DashboardService().list_operable_dashboards_page(
        int(user["user_id"]), str(user.get("role") or ""),
        search=q or "", page=page, page_size=page_size)
    items = [{"id": int(d["id"]), "name": str(d.get("name") or ""),
              "extra": str(d.get("description") or "")}
             for d in (res.get("items") or [])]
    return items, int(res.get("total") or len(items)), []


def _page_dataset(q: str, *, user: dict, workspace_id: int, as_bot_key: str = "",
                  page: int, page_size: int) -> tuple[list[dict], int, list[str]]:
    from backend.modules.viz.services import dataset_service

    identity = {"user_id": int(user["user_id"]), "role": str(user.get("role") or ""),
                "workspace_id": int(workspace_id or 0)}
    res = dataset_service.list_datasets_page(
        identity, page=page, page_size=page_size, keyword=q or "")
    # `executable=False`（无可用数据源）如实透出：用户点进去之前就该知道这个数据集当前取不到数。
    items = [{"id": int(d["id"]), "name": str(d.get("name") or ""),
              "extra": str(d.get("description") or ""),
              "executable": bool(d.get("executable", True))}
             for d in (res.get("items") or [])]
    return items, int(res.get("total") or len(items)), []


def _page_content_article(q: str, *, user: dict, workspace_id: int, as_bot_key: str = "",
                          page: int, page_size: int) -> tuple[list[dict], int, list[str]]:
    """「知识库」面板 = 内容管理中**归属内容知识库**的已发布条目（用户 2026-12-12 口径）。

    归属判据与同步入口收窄同源（``kb_docs_service.content_kb_names`` 单一真值源 +
    ``content_service.list_articles(kb_names=)``），本模块不新造第二套 SQL。
    行级可见性交给 ``content_service`` 裁决（只回已发布未下架），这里不再叠一层。
    """
    from backend.modules.mind.execution.studio_targets import _content_article_item
    from backend.modules.platform.services import content_service, kb_docs_service

    names = kb_docs_service.content_kb_names()
    if not names:
        # 空清单是如实结果（迁移没跑 / 标记被撤）：显式说清，不回退成「全部库都算」。
        return [], 0, [kb_docs_service.NO_CONTENT_KB_NOTE]
    res = content_service.list_articles(q=q, kb_names=names, page=page, page_size=page_size)
    items = [_content_article_item(a) for a in (res.get("items") or [])]
    # 存量云端文档**没有反向收编**（用户拍板只管增量）：空清单是如实结果，
    # 不说明就会让人以为功能坏了。
    return items, int(res.get("total") or len(items)), [_CONTENT_KB_SCOPE_NOTE]


def _page_skill(q: str, *, user: dict, workspace_id: int, as_bot_key: str,
                page: int, page_size: int) -> tuple[list[dict], int, list[str]]:
    """技能清单与 `/slash-options` 的技能候选**同源**：只列会话 AS-BOT 实际绑定的那些。

    未授权的 as_bot_key 由 ``resolve_as_bots`` 显式抛 ``PermissionError``（→403），
    不得静默回退到默认问数 bot —— 那会列出「选了也不会展开」的假技能。
    """
    from backend.modules.mind.execution import as_bots as as_bot_service

    resolved = as_bot_service.resolve_as_bots(
        int(workspace_id or 0), str(user.get("role") or ""),
        as_bot_key=as_bot_key or "", user_id=int(user["user_id"]))
    names = as_bot_service.collect_skill_names(resolved)
    kw = (q or "").lower()
    rows: list[dict] = []
    for s in as_bot_service.load_skills(names):
        key = str(s.get("name") or "")
        if not key:
            continue
        display = str(s.get("display_name") or key)
        if kw and kw not in key.lower() and kw not in display.lower():
            continue
        rows.append({"id": key, "name": display,
                     "extra": str(s.get("description") or "").strip()})
    total = len(rows)
    start = (page - 1) * page_size
    return rows[start:start + page_size], total, []


def _page_metric(q: str, *, user: dict, workspace_id: int, as_bot_key: str = "",
                 page: int, page_size: int) -> tuple[list[dict], int, list[str]]:
    """指标口径清单：复用字典服务层的分页列表（不另写 SQL、不旁路它的过滤口径）。

    只列**启用**行（`is_active=1`）：停用口径挂了也取不到数，列出来只会让人以为可用。
    """
    from backend.modules.catalog.services import metrics_service

    res = metrics_service.list_metrics(page=page, size=page_size, search=q or "", is_active="1")
    items = [{"id": int(r["id"]), "name": str(r.get("name") or ""),
              "extra": str(r.get("description") or "")}
             for r in (res.get("items") or [])]
    return items, int(res.get("total") or len(items)), [_DICT_SCOPE_NOTE]


def _page_dimension(q: str, *, user: dict, workspace_id: int, as_bot_key: str = "",
                    page: int, page_size: int) -> tuple[list[dict], int, list[str]]:
    """维度字典清单：复用 ``list_all_dimensions``（缺省只列启用行），在服务端过滤 + 切片。

    维度列表服务层不分页（全量返回，字典量级），但面板契约要求**服务端真分页**
    （不得把全量拉回前端当缓存），所以关键字过滤与切片都在这里做，前端只拿一页。
    """
    from backend.modules.catalog.services import metrics_service

    res = metrics_service.list_all_dimensions()
    kw = (q or "").lower()
    rows = [{"id": int(r["id"]), "name": str(r.get("name") or ""),
             "extra": str(r.get("description") or "")}
            for r in (res.get("items") or [])
            if not kw or kw in str(r.get("name") or "").lower()
            or kw in str(r.get("description") or "").lower()]
    total = len(rows)
    start = (page - 1) * page_size
    return rows[start:start + page_size], total, [_DICT_SCOPE_NOTE]


_PAGERS = {
    "ontology_model": _page_ontology_model,
    "metric": _page_metric,
    "dimension": _page_dimension,
    "dashboard": _page_dashboard,
    "dataset": _page_dataset,
    "content_article": _page_content_article,
    "skill": _page_skill,
}


def _sub_kinds(meta: dict) -> list[str]:
    """该能力下挂的子类型清单（未声明 `kinds` 的能力 = 单一类型，行为与旧口径一致）。"""
    return list(meta.get("kinds") or [meta["kind"]])


def _kind_perm(meta: dict, kind: str) -> str:
    """某子类型的域读权限码：子类型自己的码优先，否则用能力主码。"""
    return str((SUB_KINDS.get(kind) or {}).get("perm_code") or meta["perm_code"])


def _resolve_kind(meta: dict, kind: str, user: dict) -> tuple[str, list[dict]]:
    """解析本次要浏览的子类型，并回带全部子类型的可用性（前端渲染切换页签用）。

    未指定 kind 时取**第一个可用**的子类型；一个都不可用时显式拒（PermissionError），
    不静默回落到某个「反正也看不了」的类型。
    """
    kinds = _sub_kinds(meta)
    subs = []
    for k in kinds:
        ok, reason = _perm_ok(user, _kind_perm(meta, k))
        subs.append({"kind": k, "label": str((SUB_KINDS.get(k) or {}).get("label") or k),
                     "available": ok, "reason": reason})
    wanted = str(kind or "").strip()
    if wanted:
        if wanted not in kinds:
            raise ValueError("「%s」下没有「%s」这一类，可选：%s"
                             % (meta["label"], wanted,
                                "、".join(str((SUB_KINDS.get(k) or {}).get("label") or k) for k in kinds)))
        picked = next(s for s in subs if s["kind"] == wanted)
        if not picked["available"]:
            # 显式点名的那一类没码：显式拒（403），不静默回落到别的类 ——
            # 回落会让用户以为看到的就是他要的那一类（no-silent-degradation）。
            raise PermissionError(picked["reason"]
                                  or "当前角色未授予「%s」的读权限" % picked["label"])
        return wanted, subs
    for s in subs:
        if s["available"]:
            return s["kind"], subs
    raise PermissionError("；".join(s["reason"] for s in subs) or "当前角色未授予该能力的读权限")


def browse(capability: str, *, user: dict, workspace_id: int, as_bot_key: str = "",
           page: int = 1, page_size: int = DEFAULT_PAGE_SIZE, q: str = "",
           kind: str = "") -> dict:
    """某系统能力的条目清单（服务端真分页；`q` 可空 = 不筛名称）。

    `kind` 只对「语义资产」这类多子类型能力有意义：留空取第一个可用子类型。
    """
    cap = str(capability or "").strip()
    meta = CAPABILITIES.get(cap)
    if meta is None:
        raise ValueError("未知的系统能力「%s」，可选：%s"
                         % (cap, "、".join(m["label"] for m in CAPABILITIES.values())))

    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))
    q = str(q or "").strip()
    kind, subs = _resolve_kind(meta, kind, user)
    pager = _PAGERS[kind]
    items, total, notes = pager(q, user=user, workspace_id=workspace_id,
                                as_bot_key=as_bot_key, page=page, page_size=page_size)
    total = int(total)
    # `kind_label` = 该条目类型在 `@` 里的展示名（`studio_targets.KINDS` 单一真值源）；
    # 不在 KINDS 里的子类型（指标/维度）回退到 SUB_KINDS 的展示名，再不行才用能力名。
    # 前端挂 chip 用它，才不会与提示词里的目标段各说各的。
    from backend.modules.mind.execution.studio_targets import KINDS as _KINDS

    kind_label = str((_KINDS.get(kind) or SUB_KINDS.get(kind) or {}).get("label") or meta["label"])
    return {"capability": cap, "label": meta["label"], "kind": kind, "kind_label": kind_label,
            "keyword": q,
            # 能不能挂成本轮目标：只有 `@` 认得的类型（+ 技能 chip）才给「对话」按钮
            "pickable": bool(kind in _KINDS or kind == "skill"),
            "sub_kinds": subs,
            "items": items, "total": total, "page": page, "page_size": page_size,
            "has_more": bool(page * page_size < total),
            "notes": [n for n in notes if n]}


def overview(*, user: dict, workspace_id: int, as_bot_key: str = "") -> list[dict]:
    """五项系统能力的全景：可用性 + 条目总数。

    单项加载失败不拖死整张全景（其余项照常），但该项如实标 ``error`` ——
    不把「查不到」伪装成「共 0 条」。多子类型能力（语义资产）逐子类型给可用性与计数：
    只看得到其中一类也要能进（入口显隐是并集），不可用的那类如实写原因。
    """
    out: list[dict] = []
    for cap, meta in CAPABILITIES.items():
        kinds = _sub_kinds(meta)
        sub_rows: list[dict] = []
        for k in kinds:
            ok, reason = _perm_ok(user, _kind_perm(meta, k))
            srow = {"kind": k, "label": str((SUB_KINDS.get(k) or {}).get("label") or k),
                    "available": ok, "reason": reason, "total": 0, "error": "", "notes": []}
            if ok:
                try:
                    # page_size=1：只要服务端 COUNT，不取整页数据
                    res = browse(cap, user=user, workspace_id=workspace_id,
                                 as_bot_key=as_bot_key, page=1, page_size=1, kind=k)
                    srow["total"] = int(res["total"])
                    srow["notes"] = list(res.get("notes") or [])
                except PermissionError as exc:
                    srow["available"] = False
                    srow["reason"] = str(exc)
                except Exception as exc:  # noqa: BLE001 — 单项失败必须可诊断，不得静默成 0 条
                    logger.warning("[StudioPanels] 能力清单计数失败 cap=%s kind=%s: %s", cap, k, exc)
                    srow["error"] = "清单加载失败，请重试"
            sub_rows.append(srow)

        usable = [s for s in sub_rows if s["available"]]
        # 子类型口径说明去重保序汇总到行级（前端卡片只读 row.notes）
        notes: list[str] = []
        for s in sub_rows:
            for n in s["notes"]:
                if n and n not in notes:
                    notes.append(n)
        row = {"capability": cap, "label": meta["label"], "kind": meta["kind"],
               "available": bool(usable),
               "reason": "" if usable else "；".join(s["reason"] for s in sub_rows),
               "total": sum(int(s["total"]) for s in usable),
               "notes": notes,
               # 部分子类型加载失败：如实标 error（不伪装成「共 0 条」），其余子类型照常可用
               "error": "；".join(dict.fromkeys(s["error"] for s in sub_rows if s["error"])),
               "sub": sub_rows if len(kinds) > 1 else []}
        out.append(row)
    return out
