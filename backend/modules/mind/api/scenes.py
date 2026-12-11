"""分析场景（quick_path）用户面 API —— 挂 ``/api/chat``（`chat:use` 派生，不新增权限码）。

为什么放这里而不是 ``/api/admin/knowledge``：
  用户 2026-12-07 拍板「能问数的人就能看分析场景、并建自己的私有场景」。`chat:use` 的
  `api_pattern` 已含 ``/api/chat/*`` 且 `api_method='*'`，因此这里的端点天然按 `chat:use`
  门控，中间件零改动；管理面（`knowledge:read/manage`）仍管全部场景，两边共用同一个
  裁决点 `scenario_access.scenario_visible_to` / `visibility_sql_predicate`。

与主体授权的关系（**AND**，不是替代）：
  可见范围（private/role/public）只放开「谁能看见/选用这条场景」；命中与取数仍受主体门
  约束。普通用户**不能**勾「不限主体」（那是管理员的扩权动作），主体也必须在自己可见
  主体集合内 —— 否则公开就成了越权取数通道。

身份一律服务端解析（护栏 §2）：属主从 JWT 取，不信请求体；`owner_id` 永不由前端传。
"""
from __future__ import annotations
from backend.common.role_names import is_admin_role

import json
import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.common.auth import get_current_user
from backend.common.db import get_metadata_conn

logger = logging.getLogger(__name__)
router = APIRouter()

_KTYPE = "quick_path"
_SORTS = {
    "priority": "k.priority DESC, k.updated_at DESC, k.id DESC",
    "updated_at": "k.updated_at DESC, k.id DESC",
    "usage_count": "k.usage_count DESC, k.priority DESC, k.id DESC",
    "created_at": "k.created_at DESC, k.id DESC",
}


# ── 身份与裁决 ──────────────────────────────────────────────────────────────

def _viewer(user: dict):
    """用户面 viewer：**不传 manage_all**（否则归属可见性形同虚设）。"""
    from backend.core import scenario_access
    return scenario_access.viewer_from_user(int(user.get("user_id") or 0),
                                            str(user.get("role") or ""))


def _can_manage_all(user: dict) -> bool:
    """是否持 knowledge:manage / admin（可改他人场景、可勾「不限主体」）。"""
    if is_admin_role(user.get("role")):
        return True
    try:
        from backend.core.role_service import role_service
        codes = set(role_service.get_user_role_perm_codes(int(user.get("user_id") or 0)))
    except Exception as exc:  # noqa: BLE001 — 拿不到权限按无权限（fail-closed）
        logger.warning("[scenes] 读取角色权限码失败，按无管理权处理: %s", exc)
        return False
    return "knowledge:manage" in codes or "knowledge:*" in codes


def _allowed_subjects(user: dict) -> set[str]:
    from backend.core import scenario_access
    return scenario_access.visible_subject_keys(
        int(user.get("user_id") or 0), 0, role=str(user.get("role") or ""),
        system_scope=False)      # 用户面只给业务主体；系统能力面由 AS-BOT 配


def _assert_subjects(user: dict, metadata: dict | None, *, existing: list[str] | None = None) -> None:
    """主体声明校验：必须显式声明，且不得越出本人可见主体（已绑定的旧主体豁免，避免改不动）。"""
    from backend.core import scenario_access

    keys, all_visible = scenario_access.scenario_subjects(metadata or {})
    if all_visible and not keys:
        if not _can_manage_all(user):
            raise HTTPException(status_code=422,
                                detail="「不限主体」只能由持有「编辑分析场景」权限的角色勾选；"
                                       "请改为选择具体主体")
        return
    if not keys:
        raise HTTPException(status_code=422,
                            detail="分析场景需要至少绑定一个主体（本体对象）。未声明主体的场景"
                                   "不会命中，也不会出现在 / 候选。")
    allowed = _allowed_subjects(user) | set(existing or [])
    outside = [k for k in keys if k not in allowed]
    if outside:
        names = "、".join(scenario_access.subject_display_names(outside) or outside)
        raise HTTPException(status_code=422,
                            detail=f"以下主体当前身份无权限，不能绑定：{names}")


def _assert_template(metadata: dict | None) -> None:
    """报告模板只认业务名且必须可读（与 admin 面同一口径，写入点就拦）。"""
    name = str((metadata or {}).get("report_template") or "").strip()
    if not name:
        return
    if name.isdigit():
        raise HTTPException(status_code=422, detail="报告模板需要选业务名，不能填模板 id")
    from backend.core.task_runtime import call as runtime_call
    try:
        hit = runtime_call("report.resolve_template_by_name", name) or {}
    except Exception as e:  # noqa: BLE001 — 读不到清单就是存不了，不能假存成功
        raise HTTPException(status_code=502,
                            detail=f"报告模板清单读取失败，无法校验绑定：{e.__class__.__name__}")
    if not hit.get("found"):
        avail = "、".join(str(n) for n in (hit.get("available") or [])[:8]) or "（当前没有可用模板）"
        raise HTTPException(status_code=422,
                            detail=f"{(hit.get('reason') or '报告模板不可用')}；可用模板：{avail}")


def _invalidate() -> None:
    try:
        from backend.modules.mind.execution.quick_paths import clear_cache
        clear_cache()
    except Exception as e:  # noqa: BLE001
        logger.warning("[scenes] 分析场景缓存未失效（配置将按旧缓存命中一次）: %s", e)


def _row(row: dict) -> dict:
    """DB 行 → 前端行：metadata 解析成 dict，并补主体业务名与可见性标注。"""
    from backend.core import scenario_access

    out = dict(row)
    meta = out.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta or "{}")
        except (json.JSONDecodeError, TypeError):
            meta = {}
    meta = meta if isinstance(meta, dict) else {}
    out["metadata"] = meta
    keys, all_visible = scenario_access.scenario_subjects(meta)
    out["subject_keys"] = keys
    out["subject_all"] = all_visible
    out["subject_names"] = scenario_access.subject_display_names(keys) if keys else (
        ["不限主体"] if all_visible else [])
    out["visibility"] = scenario_access.normalize_visibility(out.get("visibility"))
    out["id"] = str(out.get("id") or "")
    out["owner_id"] = int(out.get("owner_id") or 0)
    out["owner_name"] = str(out.get("owner_name") or "").strip() or (
        "系统" if out["owner_id"] == 0 else f"用户 {out['owner_id']}")
    return out


# ── Pydantic ────────────────────────────────────────────────────────────────

class ScenarioCreate(BaseModel):
    title: str
    content: str
    metadata: Optional[dict] = None
    related_tables: str = ""
    priority: int = 0
    is_active: int = 1
    i18n: Optional[dict] = None
    # 可见范围 private/role/public；不传 = private（默认不外传）
    visibility: Optional[str] = None
    workspace_id: int = 0
    datasource_id: int = 0


class ScenarioUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    metadata: Optional[dict] = None
    related_tables: Optional[str] = None
    priority: Optional[int] = None
    is_active: Optional[int] = None
    i18n: Optional[dict] = None
    visibility: Optional[str] = None


# ── 读 ──────────────────────────────────────────────────────────────────────

@router.get("/scenarios")
def list_scenarios(
    q: str = Query("", description="关键词：命中标题 / 正文 / 触发词"),
    scope: str = Query("all", description="all=全部可见 / mine=我创建的 / private|role|public=按档"),
    subject_key: str = Query("", description="按绑定的主体（object_key）筛"),
    is_active: Optional[int] = Query(None, description="1=启用 0=停用；不传=全部"),
    owner_id: Optional[int] = Query(None, description="按创建者筛"),
    sort: str = Query("priority", description="priority|updated_at|usage_count|created_at"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    user: dict = Depends(get_current_user),
):
    """分析场景清单（服务端分页 + 筛选）。

    可见性下推到 SQL（与 COUNT 同一谓词）：Python 侧二次过滤会让 total 与渲染行数错配。
    """
    from backend.core import scenario_access

    if sort not in _SORTS:
        raise HTTPException(status_code=400,
                            detail=f"未知的排序字段：{sort}（可用：{'、'.join(_SORTS)}）")
    where = ["k.knowledge_type = %s"]
    params: list = [_KTYPE]

    vis_sql, vis_params = scenario_access.visibility_sql_predicate(_viewer(user), alias="k")
    where.append(vis_sql)
    params.extend(vis_params)

    if scope == "mine":
        where.append("k.owner_id = %s")
        params.append(int(user.get("user_id") or 0))
    elif scope in ("private", "role", "public"):
        where.append("k.visibility = %s")
        params.append(scope)
    elif scope != "all":
        raise HTTPException(status_code=400, detail=f"未知的可见范围筛选：{scope}")

    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(k.title LIKE %s OR k.content LIKE %s OR k.metadata LIKE %s)")
        params.extend([like, like, like])
    if subject_key.strip():
        key = subject_key.strip()
        # subjects 既可能是数组也可能是历史逗号串，两种形状都匹配
        where.append("(JSON_SEARCH(COALESCE(k.metadata->'$.subjects', JSON_ARRAY()), 'one', %s) IS NOT NULL"
                     " OR k.metadata->>'$.subjects' LIKE %s)")
        params.extend([key, f"%{key}%"])
    if is_active is not None:
        where.append("k.is_active = %s")
        params.append(int(is_active))
    if owner_id is not None:
        where.append("k.owner_id = %s")
        params.append(int(owner_id))

    where_sql = " AND ".join(where)
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS total FROM adh_knowledge_items k WHERE {where_sql}", params)
            total = int(cur.fetchone()["total"])
            cur.execute(
                f"""SELECT k.*, COALESCE(NULLIF(u.display_name, ''), u.username) AS owner_name
                    FROM adh_knowledge_items k
                    LEFT JOIN adh_users u ON u.id = k.owner_id
                    WHERE {where_sql}
                    ORDER BY {_SORTS[sort]}
                    LIMIT %s OFFSET %s""",
                params + [size, (page - 1) * size],
            )
            rows = [_row(r) for r in cur.fetchall()]

    allowed = _allowed_subjects(user)
    viewer = _viewer(user)
    manage_all = _can_manage_all(user)
    for r in rows:
        ok, reason = scenario_access.scenario_visible_to(r, viewer, allowed)
        r["visible_to_me"] = ok
        r["visibility_note"] = "" if ok else reason
        r["can_edit"] = bool(manage_all or (r["owner_id"] and r["owner_id"] == int(user.get("user_id") or 0)))
    return {"items": rows, "total": total, "page": page, "size": size}


@router.get("/scenarios/owners")
def list_scenario_owners(user: dict = Depends(get_current_user)):
    """创建者候选（筛选下拉用）：只列当前身份可见场景的属主，显示业务名不裸 id。"""
    from backend.core import scenario_access

    vis_sql, vis_params = scenario_access.visibility_sql_predicate(_viewer(user), alias="k")
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT k.owner_id AS owner_id,
                           COALESCE(NULLIF(u.display_name, ''), u.username) AS owner_name,
                           COUNT(*) AS c
                    FROM adh_knowledge_items k
                    LEFT JOIN adh_users u ON u.id = k.owner_id
                    WHERE k.knowledge_type = %s AND {vis_sql}
                    GROUP BY k.owner_id, owner_name
                    ORDER BY c DESC, owner_id""",
                [_KTYPE] + vis_params,
            )
            rows = cur.fetchall()
    items = [{"id": int(r["owner_id"] or 0),
              "name": str(r.get("owner_name") or "").strip() or (
                  "系统" if int(r["owner_id"] or 0) == 0 else f"用户 {r['owner_id']}"),
              "count": int(r.get("c") or 0)} for r in rows]
    return {"items": items}


@router.get("/scenarios/subjects")
def list_scenario_subjects(user: dict = Depends(get_current_user)):
    """本人可绑定的主体清单（选择框唯一数据源）：显示业务名，value 用 object_key。"""
    from backend.core import scenario_access

    allowed = _allowed_subjects(user)
    catalog = {c.get("key"): c for c in scenario_access.subject_catalog()}
    items = [{"key": k,
              "name": (catalog.get(k) or {}).get("display_name") or k,
              "model_name": (catalog.get(k) or {}).get("model_name") or "",
              "kind": (catalog.get(k) or {}).get("kind") or ""}
             for k in sorted(allowed) if k in catalog]
    return {"items": items, "can_use_subject_all": _can_manage_all(user)}


@router.get("/scenarios/report-templates")
def list_scenario_report_templates(user: dict = Depends(get_current_user)):
    """可绑定的报告模板候选：只回业务名与形状（不回字模 id）。"""
    from backend.core.task_runtime import call as runtime_call
    try:
        rows = runtime_call("report.list_templates") or []
    except Exception as e:  # noqa: BLE001 — 拉不到候选就不能让人手输名字
        logger.warning("[scenes] 报告模板候选读取失败: %s", e)
        raise HTTPException(status_code=502, detail="报告模板清单读取失败，请重试")
    return {"items": [{"name": str(r.get("name") or ""),
                       "format": str(r.get("format") or "markdown"),
                       "usable": bool(r.get("has_layout")),
                       "sections": len(r.get("headings") or [])} for r in rows
                      if int(r.get("is_active") or 0) == 1 and str(r.get("name") or "").strip()]}


# ── 写 ──────────────────────────────────────────────────────────────────────

def _load_owned(cur, item_id: int, user: dict) -> dict:
    cur.execute("SELECT * FROM adh_knowledge_items WHERE id = %s AND knowledge_type = %s",
                (item_id, _KTYPE))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="分析场景不存在")
    if not (_can_manage_all(user) or int(row.get("owner_id") or 0) == int(user.get("user_id") or 0)):
        raise HTTPException(status_code=403, detail="只能修改自己创建的分析场景")
    return row


@router.post("/scenarios")
def create_scenario(body: ScenarioCreate, user: dict = Depends(get_current_user)):
    """新建分析场景：属主服务端注入，可见范围默认 private。"""
    from backend.core import scenario_access

    title = (body.title or "").strip()
    if not title:
        raise HTTPException(status_code=422, detail="场景名称不能为空")
    if not (body.content or "").strip():
        raise HTTPException(status_code=422, detail="场景正文（查询方案说明）不能为空")
    _assert_subjects(user, body.metadata)
    _assert_template(body.metadata)
    visibility = scenario_access.normalize_visibility(body.visibility or "private")
    item_id = uuid.uuid4().int & ((1 << 63) - 1)

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO adh_knowledge_items
                   (id, workspace_id, datasource_id, knowledge_type, title, content,
                    metadata, related_tables, priority, is_active, i18n, owner_id, visibility)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (item_id, body.workspace_id, body.datasource_id, _KTYPE, title, body.content,
                 json.dumps(body.metadata or {}, ensure_ascii=False), body.related_tables,
                 body.priority, body.is_active, json.dumps(body.i18n or {}, ensure_ascii=False),
                 int(user.get("user_id") or 0), visibility),
            )
    _invalidate()
    return {"id": str(item_id), "visibility": visibility, "message": "created"}


@router.put("/scenarios/{item_id}")
def update_scenario(item_id: int, body: ScenarioUpdate, user: dict = Depends(get_current_user)):
    """更新分析场景（属主或持 knowledge:manage）。"""
    from backend.core import scenario_access

    updates: list[str] = []
    params: list = []
    for field in ("title", "content", "related_tables", "priority", "is_active"):
        val = getattr(body, field, None)
        if val is not None:
            updates.append(f"{field} = %s")
            params.append(val)
    if body.i18n is not None:
        updates.append("i18n = %s")
        params.append(json.dumps(body.i18n, ensure_ascii=False))
    if body.metadata is not None:
        updates.append("metadata = %s")
        params.append(json.dumps(body.metadata, ensure_ascii=False))
    if body.visibility is not None:
        updates.append("visibility = %s")
        params.append(scenario_access.normalize_visibility(body.visibility))
    if not updates:
        raise HTTPException(status_code=400, detail="没有需要更新的字段")

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            row = _load_owned(cur, item_id, user)
            if body.metadata is not None:
                existing, _all = scenario_access.scenario_subjects(row.get("metadata"))
                _assert_subjects(user, body.metadata, existing=existing)
                _assert_template(body.metadata)
            params.append(item_id)
            cur.execute(f"UPDATE adh_knowledge_items SET {', '.join(updates)} WHERE id = %s", params)
    _invalidate()
    return {"message": "updated"}


@router.patch("/scenarios/{item_id}/toggle")
def toggle_scenario(item_id: int, user: dict = Depends(get_current_user)):
    """启用/停用（停用即不再注入提示词）。"""
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            row = _load_owned(cur, item_id, user)
            new_val = 0 if row.get("is_active") else 1
            cur.execute("UPDATE adh_knowledge_items SET is_active = %s WHERE id = %s", (new_val, item_id))
    _invalidate()
    return {"is_active": new_val}


@router.delete("/scenarios/{item_id}")
def delete_scenario(item_id: int, user: dict = Depends(get_current_user)):
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            _load_owned(cur, item_id, user)
            cur.execute("DELETE FROM adh_knowledge_items WHERE id = %s", (item_id,))
    _invalidate()
    return {"message": "deleted"}
