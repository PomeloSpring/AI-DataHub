"""Studio 输入框 `@` 的目标资源检索 —— **先选类型，再按名称搜索，不展开全量**。

为什么需要它：Studio 模式下用户要让模型操作的是**具体某个**本体/本体对象/看板/数据集/知识库。
只说「帮我改一下销售看板」，模型只能靠名字猜，猜错就是改错东西；把目标显式挂上，
模型才知道本轮的明确对象（prompt_composer 会把「本轮用户指定的目标资源」段注入）。

为什么不直接列全量：这几类资源动辄上百行，全量展开既选不动（要滚动找），
又把整份资源名灌进前端（无权限差异时还会一次拉出全部名称）。所以契约上**强制**
「类型菜单 → 输入名称关键字 → 搜索结果」两段式：`search()` 的 `q` 为空直接拒（400），
不提供「不带关键字就返回全部」的旁路。

可见性一律复用各资源**自己的唯一裁决点**，本模块不新造第二套：
* 看板   → ``dashboard_service.operable_dashboard_owner``（可看且可操作：admin 全量 / 其余仅
  本人属主，**不按工作空间裁**；与写链路 ``check_dashboard_editable`` 同源）
* 数据集 → ``dataset_service.dataset_visible_to`` / ``_list_sql``（清单与分页同源谓词）
* 本体 / 本体对象 → ``core.scenario_access.visible_subject_keys``（主体授权 ∧ 系统能力面）；
  本体粒度由 ``_visible_models`` 从同一裁决派生（至少一个可见对象的本体才列出）
* 知识库 → ``as_bots.visible_resource_ids(user, ws, "knowledge_base_ids")``
  （与 ``GET /api/knowledge-bases?workspace_id=`` 同一口径）
* 内容条目 → ``content_service.list_articles(kb_names=)`` / ``articles_by_ids``
  （只认**归属内容知识库**的已发布条目；与 Studio「知识库」面板同一份口径）

再叠一道域权限码门（``api_permission.role_has_perm_code``，与 HTTP 中间件同源、fail-closed）：
角色没有该域读码时**连类型菜单项都标不可用**、搜索直接 403 —— 否则面板能选、
模型调 ``list_dashboards`` 却被裁，就是「配了没用」的空承诺。

失败一律显式暴露（no-silent-degradation）：类型不可用给 `reason`、搜索越权抛
``PermissionError``（403）、查不到抛 ``ValueError``（400），**不返回空清单冒充「没有」**。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: 目标类型 → 展示名（面向用户）+ 域读权限码。顺序 = 菜单顺序。
#: 本体与本体对象是**两种粒度**（用户口径：面板列的是本体清单，对象只是本体的属性之一）：
#: `ontology_model` 指整个本体，`ontology_object` 指本体下的某个对象，两者都保留。
KINDS: dict[str, dict] = {
    "ontology_model": {"label": "本体", "perm_code": "ontology:read"},
    "ontology_object": {"label": "本体对象", "perm_code": "ontology:read"},
    "dashboard": {"label": "看板", "perm_code": "dashboard:read"},
    "dataset": {"label": "数据集", "perm_code": "dataset:read"},
    "knowledge_base": {"label": "知识库", "perm_code": "kb:read"},
    # 内容条目：知识库里“允许用户编辑的具体内容”。与 `knowledge_base` 并存是有意的 ——
    # `@` 仍可选知识库清单（存量会话里已挂的知识库 chip 不会在发送时突然报错），
    # 收窄 `@` 到内容知识库需单独决策。
    "content_article": {"label": "内容条目", "perm_code": "article:read"},
}

#: 一轮最多指定多少个目标（防止把整份清单当上下文塞给模型）。
MAX_TARGETS = 8
#: 单次搜索返回上限（服务端夹死；翻页由用户继续输入更精确的关键字实现，不做无限滚动）。
DEFAULT_LIMIT = 20
MAX_LIMIT = 50


def _perm_ok(user: dict, perm_code: str) -> tuple[bool, str]:
    """角色是否持有该域读码（与 HTTP 中间件同源；查不到即拒，fail-closed）。"""
    from backend.common.api_permission import role_has_perm_code

    role = str(user.get("role") or "")
    if role_has_perm_code(role, perm_code):
        return True, ""
    return False, f"当前角色未授予「{perm_code}」权限"


def list_kinds(user: dict, workspace_id: int) -> list[dict]:
    """`@` 第一段：类型菜单。

    不可用的类型**如实列出并给原因**（不静默少返），前端据此灰显，用户才知道是权限问题
    而不是「这个功能不存在」。
    """
    out: list[dict] = []
    for kind, meta in KINDS.items():
        ok, reason = _perm_ok(user, meta["perm_code"])
        out.append({"kind": kind, "label": meta["label"],
                    "available": ok, "reason": reason})
    return out


def _system_scope(user: dict, workspace_id: int, as_bot_key: str) -> tuple[bool, str]:
    """AS-BOT 是否持有 system 工具组（决定系统本体对象是否纳入）。

    与 ``/slash-options`` 的场景候选同源：拿不到策略按 False 处理（fail-closed），
    但把降级事实带回给调用方，不静默。
    """
    from backend.modules.mind.execution.models import ExecutionContext
    from backend.modules.mind.execution.tool_policy import is_system_scope, resolve_policy

    ctx = ExecutionContext(user_id=int(user["user_id"]),
                           user_role=str(user.get("role") or ""),
                           workspace_id=int(workspace_id or 0),
                           extra={"as_bot_key": as_bot_key or ""})
    try:
        return bool(is_system_scope(resolve_policy(ctx))), ""
    except Exception as e:  # noqa: BLE001 — 拿不到策略不得当"有系统能力"
        logger.warning("[StudioTargets] 系统能力面判定失败，本轮不含系统本体对象: %s", e)
        return False, "系统能力面判定失败，本轮不含系统本体对象"


def _visible_models(user: dict, workspace_id: int,
                    as_bot_key: str) -> tuple[list[dict], list[str]]:
    """当前身份可见的**本体（模型）**，每个本体带着它下面可见的对象。

    可见性**不另造第二套**：仍由 ``scenario_access.visible_subject_keys``
    （主体授权 ∧ 系统能力面）裁决，**一个本体至少要有 1 个可见对象才列出** ——
    一个对象都看不到的本体既不该出现在清单里，更不该被挂成本轮目标（fail-closed）。

    对象是本体的属性，所以随本体一起下发（``objects``），不在清单里另开条目。
    """
    from backend.core import scenario_access

    scope, note = _system_scope(user, workspace_id, as_bot_key)
    allowed = scenario_access.visible_subject_keys(
        int(user["user_id"]), int(workspace_id or 0),
        role=str(user.get("role") or ""), system_scope=scope)
    if not allowed:
        return [], ([note] if note else [])

    models: dict[int, dict] = {}
    for c in scenario_access.subject_catalog():
        key = str(c.get("key") or "")
        raw_mid = c.get("model_id")
        if not key or key not in allowed or raw_mid in (None, ""):
            continue
        try:
            mid = int(raw_mid)
        except (TypeError, ValueError):
            continue
        model = models.get(mid)
        if model is None:
            # 名称缺失不编造、也不回退成裸 id（ui-resource-display）：如实标未命名
            name = str(c.get("model_name") or "").strip() or "未命名本体"
            model = models[mid] = {"id": mid, "name": name, "objects": []}
        model["objects"].append({"id": key, "name": str(c.get("display_name") or key)})
    return list(models.values()), ([note] if note else [])


def _search_ontology_model(q: str, *, user: dict, workspace_id: int,
                           as_bot_key: str, limit: int) -> tuple[list[dict], int, list[str]]:
    """按**本体名**搜本体（对象是属性，不参与检索；要看对象展开本体即可）。"""
    models, note = _visible_models(user, workspace_id, as_bot_key)
    kw = q.lower()
    hits = [{"id": m["id"], "name": m["name"],
             "extra": f"含 {len(m['objects'])} 个对象"}
            for m in models if kw in m["name"].lower()]
    return hits[:limit], len(hits), note


def _search_ontology_object(q: str, *, user: dict, workspace_id: int,
                            as_bot_key: str, limit: int) -> tuple[list[dict], int, list[str]]:
    from backend.core import scenario_access

    scope, note = _system_scope(user, workspace_id, as_bot_key)
    allowed = scenario_access.visible_subject_keys(
        int(user["user_id"]), int(workspace_id or 0),
        role=str(user.get("role") or ""), system_scope=scope)
    if not allowed:
        return [], 0, ([note] if note else [])
    kw = q.lower()
    hits = []
    for c in scenario_access.subject_catalog():
        key = str(c.get("key") or "")
        if not key or key not in allowed:
            continue
        name = str(c.get("display_name") or key)
        if kw in name.lower() or kw in key.lower():
            hits.append({"id": key, "name": name,
                         "extra": str(c.get("model_name") or "")})
    return hits[:limit], len(hits), ([note] if note else [])


def _search_dashboard(q: str, *, user: dict, workspace_id: int,
                      limit: int) -> tuple[list[dict], int, list[str]]:
    """按名称搜「可看且可操作」的看板（admin 全量 / 其余仅本人属主），不按工作空间裁。"""
    from backend.modules.viz.services.dashboard_service import DashboardService

    page = DashboardService().list_operable_dashboards_page(
        int(user["user_id"]), str(user.get("role") or ""),
        search=q, page=1, page_size=limit)
    items = [{"id": int(d["id"]), "name": str(d.get("name") or ""),
              "extra": str(d.get("description") or "")}
             for d in (page.get("items") or [])]
    return items, int(page.get("total") or len(items)), []


def _search_dataset(q: str, *, user: dict, workspace_id: int,
                    limit: int) -> tuple[list[dict], int, list[str]]:
    from backend.modules.viz.services import dataset_service

    identity = {"user_id": int(user["user_id"]), "role": str(user.get("role") or ""),
                "workspace_id": int(workspace_id or 0)}
    page = dataset_service.list_datasets_page(identity, page=1, page_size=limit, keyword=q)
    # `executable=False`（无可用数据源）如实透出：让模型知道「指对了对象但当前取不到数」，
    # 而不是把它当成一个正常可用的目标。
    items = [{"id": int(d["id"]), "name": str(d.get("name") or ""),
              "extra": str(d.get("description") or ""),
              "executable": bool(d.get("executable", True))}
             for d in (page.get("items") or [])]
    return items, int(page.get("total") or len(items)), []


def _knowledge_base_ids(user: dict, workspace_id: int) -> list[int]:
    from backend.modules.mind.execution import as_bots as as_bot_service

    return as_bot_service.visible_resource_ids(user, int(workspace_id or 0), "knowledge_base_ids")


def _search_knowledge_base(q: str, *, user: dict, workspace_id: int,
                           limit: int) -> tuple[list[dict], int, list[str]]:
    from backend.common.db import execute_query

    ids = _knowledge_base_ids(user, workspace_id)
    if not ids:
        return [], 0, []          # 空授权 = 无可见知识库（fail-closed，不是"全部"）
    marks = ",".join(["%s"] * len(ids))
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = execute_query(
        f"SELECT id, name, kb_type, description FROM adh_knowledge_bases "
        f"WHERE status='active' AND id IN ({marks}) AND name LIKE %s "
        f"ORDER BY name, id LIMIT %s",
        tuple(ids) + (like, limit)) or []
    total_row = execute_query(
        f"SELECT COUNT(*) AS n FROM adh_knowledge_bases "
        f"WHERE status='active' AND id IN ({marks}) AND name LIKE %s",
        tuple(ids) + (like,), fetchone=True) or {}
    items = [{"id": int(r["id"]), "name": str(r.get("name") or ""),
              "extra": str(r.get("description") or "")} for r in rows]
    return items, int(total_row.get("n") or len(items)), []


def _content_article_item(a: dict) -> dict:
    """内容条目 → 目标/清单条目（面板与 `@` 共用同一份塑形，两处不各写一遍）。

    `slug` 给前端就地打开内容编辑器；`kb_sync` 让面板能显示上次同步失败的原因
    （失败的那篇仍归属该库，静默丢掉会让人以为条目没了）。
    """
    sync = a.get("kb_sync") or {}
    state = str(sync.get("state") or "")
    if state == "synced":
        sync_label = "有改动未同步" if sync.get("stale") else "已同步"
    elif state == "failed":
        sync_label = "上次同步失败"
    else:
        sync_label = "未同步"
    parts = [str(a.get("category_label") or ""), sync_label]
    return {"id": int(a["id"]), "name": str(a.get("title") or ""),
            "extra": "｜".join(p for p in parts if p),
            "slug": str(a.get("slug") or ""), "kb_sync": sync}


def _search_content_article(q: str, *, user: dict, workspace_id: int,
                            limit: int) -> tuple[list[dict], int, list[str]]:
    """按标题搜**归属内容知识库**的已发布条目（与 Studio「知识库」面板同一口径）。

    归属判据的单一真值源是 ``kb_docs_service.content_kb_names()``；一个库都没标记时
    如实回空 + 说明，不回退成「全部库都算」（那会把系统知识库里的东西当内容条目挂上）。
    """
    from backend.modules.platform.services import content_service, kb_docs_service

    names = kb_docs_service.content_kb_names()
    if not names:
        return [], 0, [kb_docs_service.NO_CONTENT_KB_NOTE]
    page = content_service.list_articles(q=q, kb_names=names, page=1, page_size=limit)
    items = [_content_article_item(a) for a in (page.get("items") or [])]
    return items, int(page.get("total") or len(items)), []


_SEARCHERS = {
    "ontology_model": _search_ontology_model,
    "ontology_object": _search_ontology_object,
    "dashboard": _search_dashboard,
    "dataset": _search_dataset,
    "knowledge_base": _search_knowledge_base,
    "content_article": _search_content_article,
}


def search(kind: str, q: str, *, user: dict, workspace_id: int,
           as_bot_key: str = "", limit: int = DEFAULT_LIMIT) -> dict:
    """`@` 第二段：按名称关键字搜索某类目标。

    `q` 必须非空 —— 这是「不要全部列表展开」的契约层强制，不提供全量旁路。
    """
    kind = str(kind or "").strip()
    meta = KINDS.get(kind)
    if meta is None:
        raise ValueError("未知的资源类型「%s」，可选：%s"
                         % (kind, "、".join(m["label"] for m in KINDS.values())))
    q = str(q or "").strip()
    if not q:
        raise ValueError(f"请输入「{meta['label']}」的名称关键字后再搜索（不提供全量列表）")
    ok, reason = _perm_ok(user, meta["perm_code"])
    if not ok:
        raise PermissionError(reason)

    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    if kind in ("ontology_model", "ontology_object"):
        items, total, notes = _SEARCHERS[kind](
            q, user=user, workspace_id=workspace_id, as_bot_key=as_bot_key or "", limit=limit)
    else:
        items, total, notes = _SEARCHERS[kind](
            q, user=user, workspace_id=workspace_id, limit=limit)

    return {"kind": kind, "label": meta["label"], "keyword": q,
            "items": items, "total": int(total),
            "truncated": bool(total > len(items)),
            "notes": [n for n in notes if n]}


# ── 发送时复验（前端递来的 id/name 一律不可信）────────────────────────────────

def _fetch_by_ids(kind: str, ids: list, *, user: dict, workspace_id: int,
                  as_bot_key: str) -> dict:
    """按 id 取权威行（含可见性裁决），返回 ``{id: {id, name}}``。"""
    if kind == "ontology_model":
        # 本体粒度：id 是模型主键；可见性 = 该本体下至少有一个当前身份可见的对象
        models, _note = _visible_models(user, workspace_id, as_bot_key)
        want = {int(i) for i in ids}
        return {m["id"]: {"id": m["id"], "name": m["name"]}
                for m in models if m["id"] in want}

    if kind == "ontology_object":
        from backend.core import scenario_access

        scope, _note = _system_scope(user, workspace_id, as_bot_key)
        allowed = scenario_access.visible_subject_keys(
            int(user["user_id"]), int(workspace_id or 0),
            role=str(user.get("role") or ""), system_scope=scope)
        out = {}
        for c in scenario_access.subject_catalog():
            key = str(c.get("key") or "")
            if key in allowed and key in {str(i) for i in ids}:
                out[key] = {"id": key, "name": str(c.get("display_name") or key)}
        return out

    if kind == "dashboard":
        from backend.common.db import execute_query
        from backend.modules.viz.services.dashboard_service import operable_dashboard_owner

        owner = operable_dashboard_owner(int(user["user_id"]), str(user.get("role") or ""))
        if owner is not None and not owner:
            return {}                      # 无可信身份：fail-closed
        marks = ",".join(["%s"] * len(ids))
        rows = execute_query(
            f"SELECT id, name, owner_id FROM adh_dashboards WHERE id IN ({marks})", tuple(ids)) or []
        out = {}
        for r in rows:
            rid = int(r["id"])
            # 与搜索清单同一裁决：admin 不裁；其余必须是本人属主 —— 前端递来的 id 不可信，
            # 不能挂上一块清单里列不出（= 写链路也改不了）的看板。
            if owner is None or int(r.get("owner_id") or 0) == owner:
                out[rid] = {"id": rid, "name": str(r.get("name") or "")}
        return out

    if kind == "dataset":
        from backend.common.db import execute_query
        from backend.modules.viz.services.dataset_service import dataset_visible_to

        identity = {"user_id": int(user["user_id"]), "role": str(user.get("role") or ""),
                    "workspace_id": int(workspace_id or 0)}
        marks = ",".join(["%s"] * len(ids))
        rows = execute_query(
            f"SELECT id, name, owner_id, visibility, status FROM adh_datasets "
            f"WHERE id IN ({marks}) AND status='active'", tuple(ids)) or []
        out = {}
        for r in rows:
            if dataset_visible_to(dict(r), identity):
                out[int(r["id"])] = {"id": int(r["id"]), "name": str(r.get("name") or "")}
        return out

    if kind == "knowledge_base":
        from backend.common.db import execute_query

        allowed = set(_knowledge_base_ids(user, workspace_id))
        if not allowed:
            return {}
        want = {int(i) for i in ids} & allowed
        if not want:
            return {}
        marks = ",".join(["%s"] * len(want))
        rows = execute_query(
            f"SELECT id, name FROM adh_knowledge_bases "
            f"WHERE status='active' AND id IN ({marks})", tuple(sorted(want))) or []
        return {int(r["id"]): {"id": int(r["id"]), "name": str(r.get("name") or "")}
                for r in rows}

    if kind == "content_article":
        from backend.modules.platform.services import content_service, kb_docs_service

        names = kb_docs_service.content_kb_names()
        if not names:
            return {}                      # 一个内容知识库都没标记：一个都不放行（fail-closed）
        # 复验与搜索清单同一套判据（已发布未下架 + 归属最新一行）；非法 id 由服务层丢弃，
        # 查不到就在 resolve 里显式拒（400），不静默丢目标。
        rows = content_service.articles_by_ids(ids, kb_names=names)
        return {int(r["id"]): {"id": int(r["id"]), "name": str(r.get("title") or "")}
                for r in rows}

    raise ValueError(f"未知的资源类型「{kind}」")


def resolve(targets, *, user: dict, workspace_id: int, as_bot_key: str = "") -> list[dict]:
    """发送时复验并归一化目标：``[{kind, id, name}]``（name 一律取服务端权威值）。

    前端递来的 id/name 都不可信（name 会被写进提示词，伪造名字等于让模型认错对象），
    所以这里重新按可见性查一遍：查不到就**显式拒**（400），不静默丢掉目标 ——
    静默丢会让模型以为「用户没指定目标」而自行猜测，比报错危害大。
    """
    if not targets:
        return []
    if not isinstance(targets, list):
        raise ValueError("studio_targets 必须是数组")
    if len(targets) > MAX_TARGETS:
        raise ValueError(f"一轮最多指定 {MAX_TARGETS} 个目标，当前 {len(targets)} 个")

    by_kind: dict[str, list] = {}
    for t in targets:
        if not isinstance(t, dict):
            raise ValueError("目标项必须是对象 {kind, id}")
        kind = str(t.get("kind") or "").strip()
        if kind not in KINDS:
            raise ValueError("未知的资源类型「%s」" % kind)
        raw_id = t.get("id")
        if raw_id is None or str(raw_id).strip() == "":
            raise ValueError(f"「{KINDS[kind]['label']}」目标缺少 id")
        ok, reason = _perm_ok(user, KINDS[kind]["perm_code"])
        if not ok:
            raise PermissionError(reason)
        by_kind.setdefault(kind, []).append(raw_id)

    out: list[dict] = []
    for kind, raw_ids in by_kind.items():
        # id 先归一化再查：本体对象用字符串 key，其余用整型主键。
        # 不归一化会让 `WHERE id IN ('12')` 依赖 MySQL 隐式转换，查不到时又分不清是
        # 「不存在」还是「类型没对上」。
        if kind == "ontology_object":
            keys: list = [str(i).strip() for i in raw_ids]
        else:
            keys = [_as_int(i) for i in raw_ids]
            if any(k is None for k in keys):
                raise ValueError(f"「{KINDS[kind]['label']}」目标的 id 无效：{raw_ids}")
        found = _fetch_by_ids(kind, keys, user=user, workspace_id=workspace_id,
                              as_bot_key=as_bot_key)
        for raw_id, key in zip(raw_ids, keys):
            row = found.get(key)
            if row is None:
                raise ValueError(
                    f"「{KINDS[kind]['label']}」目标不存在或当前无权访问（id={raw_id}），"
                    f"请在输入框用 @ 重新选择")
            out.append({"kind": kind, "id": row["id"], "name": row["name"]})
    return out


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
