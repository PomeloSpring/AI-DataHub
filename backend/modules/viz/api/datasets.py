"""Dataset API — BI 治理建模层(语义对象 / SQL 双来源)的 HTTP 入口。

数据护城河(强制): 身份只信服务端 JWT(护栏 §2), 取数一律经 dataset_service 的
统一治理入口(semantic→七闸门 execute_semantic / sql→governed_execute);
无可信身份 fail-closed(NoIdentityError→403), 对外不回显 SQL/数据源/原始报错(护栏 §7)。
"""
from __future__ import annotations
from backend.common.role_names import is_admin_role

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query as QueryParam

from backend.common.auth import get_current_user, get_workspace_id
from backend.modules.viz.services import dataset_service
from backend.core.governed_query import NoIdentityError, governed_execute

logger = logging.getLogger(__name__)
router = APIRouter()


# ── Helpers ────────────────────────────────────────────────────────────

def _identity(user: dict, workspace_id: int) -> dict:
    """服务端解析的可信身份(user_id/username/role 来自 JWT, 绝不取 body 字段)。"""
    return {
        "user_id": int(user.get("user_id") or 0),
        "username": user.get("username") or "",
        "role": user.get("role") or "",
        "workspace_id": int(workspace_id or 0),
    }


def _infer_fields(columns: list, first_row: dict) -> list:
    """由结果列/首行推断字段角色: 数值→度量, 其余→维度(详情页可调整)。"""
    fields = []
    for c in columns or []:
        v = (first_row or {}).get(c)
        role = "measure" if isinstance(v, (int, float)) and not isinstance(v, bool) else "dimension"
        fields.append({"field": str(c), "role": role, "label": str(c)})
    return fields


def _raise(e: Exception):
    """服务层异常 → HTTP 状态映射(对外仅回声明式原因, 原始栈仅入日志)。"""
    if isinstance(e, NoIdentityError):
        raise HTTPException(status_code=403, detail=str(e) or "缺少可信用户身份, 拒绝取数")
    if isinstance(e, PermissionError):
        raise HTTPException(status_code=403, detail=str(e) or "查询被安全闸门拦截")
    if isinstance(e, ValueError):
        raise HTTPException(status_code=400, detail=str(e))
    logger.error("[datasets] unexpected error: %s", e, exc_info=True)
    raise HTTPException(status_code=500, detail="数据集操作失败")


# ── SQL 校验 + 字段推断(必须在 /{dataset_id} 之前注册) ──────────────────

@router.post("/validate-sql")
def validate_sql_endpoint(
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """校验 SQL 源(仅 SELECT/WITH)并经治理入口探测字段(不回传数据行)。"""
    sql = (req.get("sql") or "").strip()
    if not sql:
        raise HTTPException(status_code=400, detail="SQL 不能为空")
    ident = _identity(user, workspace_id)
    if not ident["user_id"]:
        raise HTTPException(status_code=403, detail="缺少可信用户身份, 拒绝取数")
    try:
        dataset_service._validate_select(sql)  # 非法 SQL → ValueError
        inner = sql.rstrip(";")
        if "limit" not in inner.lower():
            inner += " LIMIT 1"
        probe = f"SELECT * FROM ({inner}) AS _ds_valid LIMIT 1"
        ds_id = int(req.get("datasource_id") or 0) or None  # 0 → 默认引擎
        result = governed_execute(
            probe, ds_id, ident["user_id"], ident["workspace_id"], ident["username"])
        first_row = (result.get("rows") or [{}])[0]
        return {"fields": _infer_fields(result.get("columns"), first_row),
                "row_count": result.get("row_count", 0)}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        _raise(e)


# ── 语义对象 × SQL 互转(双定义; 编译 SQL 仅回显给 dataset:manage 编辑者) ────

@router.get("/semantic-fields")
def semantic_fields(
    datasource_id: int = QueryParam(0, description="对象所属数据源"),
    object_key: str = QueryParam("", description="本体对象 key"),
    user: dict = Depends(get_current_user),
):
    """按本体对象返回语义字段(指标/维度, 业务名级), 供图表预设与互转映射选择。

    必须在 GET /{dataset_id} 之前注册。"""
    if not (object_key or "").strip():
        raise HTTPException(status_code=400, detail="object_key 必填")
    return {"fields": dataset_service._semantic_fields(int(datasource_id or 0), object_key.strip())}


@router.post("/compile-from-semantic")
def compile_from_semantic(
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """语义对象 → 执行 SQL: 编译声明式意图, 供固化为数据集执行定义。

    护栏 §7 例外: 编译 SQL 仅回显给持有 dataset:manage 的数据集编辑者
    (人工编辑面板), 不进 LLM/聊天/图表响应。
    """
    ident = _identity(user, workspace_id)
    if not ident["user_id"]:
        raise HTTPException(status_code=403, detail="缺少可信用户身份, 拒绝编译")
    try:
        return dataset_service.compile_from_semantic(req, ident)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.post("/extract-from-sql")
def extract_from_sql(
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """执行 SQL → 语义字段映射建议(未命中列回抛待映射, 不静默绑定)。"""
    ident = _identity(user, workspace_id)
    if not ident["user_id"]:
        raise HTTPException(status_code=403, detail="缺少可信用户身份, 拒绝探测取数")
    try:
        return dataset_service.extract_from_sql(req, ident)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        _raise(e)


# ── CRUD ──────────────────────────────────────────────────────────────────

@router.get("/")
def list_datasets(
    keyword: str = QueryParam("", description="名称/描述/对象 关键字"),
    datasource_id: int = QueryParam(0, description="按数据源筛选(0=全部)"),
    channel: str = QueryParam("", description="按执行通道筛选：''=全部，es=执行通道为 ES 型数据源"),
    visibility: str = QueryParam("", description="按可见范围筛选：''=全部，private/workspace/public"),
    owner_id: int = QueryParam(0, description="按创建者筛选(0=全部)"),
    tags: str = QueryParam("", description="按标签筛选(多个用逗号分隔=同时命中，全部下推 SQL)"),
    origin: str = QueryParam("", description="按来源筛选：''=全部，manual/chart_backfill/ai_session"),
    source_type: str = QueryParam("", description="按取数方式筛选：''=全部，sql/semantic/both"),
    page: int = QueryParam(1, ge=1, description="页号(从 1 起，仅在传 page_size 时生效)"),
    page_size: Optional[int] = QueryParam(
        None, ge=1, le=200, description="每页条数；不传=全量数组(选择面板档)"),
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """列出当前身份可见的数据集。

    两档契约（list-pagination §5）：**不传 `page_size`** → 全量 `{items}`（下拉/选择面板用）；
    **传 `page_size`** → 服务端真分页 `{items,total,page,page_size}`（管理页用，筛选/搜索全部
    下推 SQL，`total` 为同条件下的 COUNT）。

    可见性唯一裁决 = `dataset_visible_to`：admin 全可见；其余 = 属主（含 private
    个人产物）∪ workspace 行命中角色数据集授权（fail-closed）。
    """
    try:
        ident = _identity(user, workspace_id)
        if page_size is None:
            items = dataset_service.list_datasets(
                ident, keyword=keyword, datasource_id=int(datasource_id or 0),
                channel=channel or "", tags=tags or "", origin=origin or "",
                source_type=source_type or "")
            return {"items": items}
        return dataset_service.list_datasets_page(
            ident, page=int(page or 1), page_size=int(page_size),
            keyword=keyword, datasource_id=int(datasource_id or 0),
            channel=channel or "", visibility=visibility or "",
            owner_id=int(owner_id or 0), tags=tags or "", origin=origin or "",
            source_type=source_type or "")
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.get("/tags")
def list_dataset_tags(
    keyword: str = QueryParam("", description="名称/描述/对象 关键字"),
    datasource_id: int = QueryParam(0, description="按数据源筛选(0=全部)"),
    visibility: str = QueryParam("", description="按可见范围筛选：''=全部，private/workspace/public"),
    owner_id: int = QueryParam(0, description="按创建者筛选(0=全部)"),
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """标签筛选项（`[{name,count}]`，必须注册在 GET /{dataset_id} 之前）。

    可见性/筛选谓词与清单**同源**（`_list_sql`）：看不到的数据集的标签不会出现在选项里。
    标签量小且不挂分页条，故一次性返回全量选项（list-pagination §5 的选择面板档）。
    """
    try:
        return {"items": dataset_service.list_dataset_tags(
            _identity(user, workspace_id), keyword=keyword,
            datasource_id=int(datasource_id or 0), visibility=visibility or "",
            owner_id=int(owner_id or 0))}
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.get("/origins")
def list_dataset_origins(
    keyword: str = QueryParam("", description="名称/描述/对象 关键字"),
    datasource_id: int = QueryParam(0, description="按数据源筛选(0=全部)"),
    visibility: str = QueryParam("", description="按可见范围筛选：''=全部，private/workspace/public"),
    owner_id: int = QueryParam(0, description="按创建者筛选(0=全部)"),
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """来源筛选项（`[{value,label,count}]`，必须注册在 GET /{dataset_id} 之前）。

    来源是固定枚举（服务端 `DATASET_ORIGINS` 唯一真值），选项由服务端下发，前端不硬编码；
    计数谓词与清单**同源**（`_list_sql`），看不到的数据集不计入。
    """
    try:
        return {"items": dataset_service.list_dataset_origins(
            _identity(user, workspace_id), keyword=keyword,
            datasource_id=int(datasource_id or 0), visibility=visibility or "",
            owner_id=int(owner_id or 0))}
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.get("/source-types")
def list_dataset_source_types(
    keyword: str = QueryParam("", description="名称/描述/对象 关键字"),
    datasource_id: int = QueryParam(0, description="按数据源筛选(0=全部)"),
    visibility: str = QueryParam("", description="按可见范围筛选：''=全部，private/workspace/public"),
    owner_id: int = QueryParam(0, description="按创建者筛选(0=全部)"),
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """取数方式筛选项（`[{value,label,count}]`，必须注册在 GET /{dataset_id} 之前）。

    `sql` / `semantic` / `both` 是固定枚举，选项由服务端下发（前端不硬编码值域）；
    计数谓词与清单**同源**（`_list_sql`），看不到的数据集不计入。
    """
    try:
        return {"items": dataset_service.list_dataset_source_types(
            _identity(user, workspace_id), keyword=keyword,
            datasource_id=int(datasource_id or 0), visibility=visibility or "",
            owner_id=int(owner_id or 0))}
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.post("/")
def create_dataset(
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """新建数据集(语义对象 × SQL 双定义, 可预设图表类型/字段映射)。"""
    try:
        ds = dataset_service.create_dataset(req, _identity(user, workspace_id))
        return ds
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.get("/{dataset_id}")
def get_dataset(dataset_id: int,
                user: dict = Depends(get_current_user),
                workspace_id: int = Depends(get_workspace_id)):
    """数据集详情: 附字段定义(语义字典×field_config 合并)与看板引用。

    可用范围相关字段一律显业务名（ui-resource-display）：可用数据源范围、当前身份
    可执行清单与失效源告警（配置了但解不到源时提醒，不静默当“没有可用源”）。
    """
    ds = dataset_service.get_dataset(dataset_id)
    if not ds:
        raise HTTPException(status_code=404, detail="数据集不存在")
    ident = _identity(user, workspace_id)
    # 归属/可见性同口径校验（他人 private 数据集不得凭 id 详情化）
    try:
        dataset_service._assert_dataset_visible(ds, ident, action="查看")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    ds["visibility"] = dataset_service.normalize_visibility(ds.get("visibility"))
    ds["visibility_label"] = dataset_service.VISIBILITY_LABELS[ds["visibility"]]
    ds["owner_name"] = dataset_service.owner_name_of(int(ds.get("owner_id") or 0))
    ds["editable"] = bool(is_admin_role(ident["role"])
                          or int(ds.get("owner_id") or 0) == ident["user_id"])
    ds["chart_preset"] = dataset_service._parse_json(ds.get("chart_preset"), {})
    # ES 执行通道：把方言规则随详情下发（文案源只有 `_ES_SQL_HINT` 一处）。
    # 内置通道退役后它原先的出口 `/es-patterns` 已不存在，不补这一位的话，
    # 写 ES 正文的人只能靠试错（前端另写一份会与实际执行的解析规则漂移）。
    if ds.get("is_es"):
        ds["es_sql_hint"] = dataset_service._ES_SQL_HINT
    # 入参 → 逻辑参数计划（与看板取数翻译同源）：数据集页据此显示"每个入参在看板上是什么"
    from backend.semantics import param_plan
    ds["param_plan"] = param_plan.logical_plan(
        ds.get("variables"), param_plan._bodies_of(ds))
    catalog = dataset_service._load_datasource_catalog()
    usable, missing = dataset_service.usable_sources(ds, catalog)
    scope, _ = (dataset_service.usable_scope(ds, ident, catalog=catalog)
                if ident["user_id"] else (usable, missing))
    ds["datasource_name"] = dataset_service._datasource_name_by_id(
        int(ds.get("datasource_id") or 0), catalog) or "默认引擎"
    ds["available_datasources"] = dataset_service._parse_json(ds.get("available_datasources"), [])
    ds["available_source_names"] = [s["name"] or "默认引擎" for s in usable]
    ds["usable_now"] = [s["name"] or "默认引擎" for s in scope]
    if missing:
        # 失效源显式告知（no-silent-degradation），否则管理员永远看不出为何取数被拒
        ds["warnings"] = [f"可用数据源已不存在：{'、'.join(missing)}"
                          f"（请在数据集页重新选择可用数据源）"]
    # 字段目录按生效源取（跨源数据集字典行可能只登记在目标源或 ds=0 全局），
    # 定不了源（歧义）时按执行源取，不影响详情展示（取数时再显式要求选源）。
    try:
        eff = (dataset_service.resolve_effective_source(ds, ident, catalog=catalog)
               if ident["user_id"] else int(ds.get("datasource_id") or 0))
    except Exception:  # noqa: BLE001 — 歧义/无权在取数时才必须暴露，详情页不阻断
        eff = int(ds.get("datasource_id") or 0)
    ds["fields"] = dataset_service.resolve_fields(ds, datasource_id=eff)
    ds["references"] = dataset_service._references(dataset_id)
    return ds


@router.put("/{dataset_id}")
def update_dataset(
    dataset_id: int,
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """更新数据集(仅创建者/管理员; SQL 变更重新校验)。"""
    try:
        return dataset_service.update_dataset(dataset_id, req, _identity(user, workspace_id))
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.post("/{dataset_id}/explain-sql")
def explain_dataset_sql(
    dataset_id: int,
    req: dict | None = None,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """查看数据集本次取数对应的 SQL（只编译不执行，含语义取数编译产物）。

    护栏 §7 例外：仅数据集编辑者（属主/admin）且持有 dataset:manage 时可回显；
    服务端不取数据行、不落查询审计，也不回物理表列/数据源内部 id。
    """
    ident = _identity(user, workspace_id)
    if not ident["user_id"]:
        raise HTTPException(status_code=403, detail="缺少可信用户身份, 拒绝查看执行 SQL")
    try:
        return dataset_service.explain_dataset_sql(dataset_id, req or {}, ident)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.delete("/{dataset_id}")
def delete_dataset(
    dataset_id: int,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """删除数据集(被看板引用时拒绝)。"""
    try:
        return dataset_service.delete_dataset(dataset_id, _identity(user, workspace_id))
    except Exception as e:  # noqa: BLE001
        _raise(e)


# ── 批量操作（循环复用单条实现 + 逐条回报，不新增权限码/第二套语义） ──────────
#
# 权限与门禁完全交给单条函数（`delete_dataset` / `update_dataset` 内部的
# `_require_editor` + 引用拒绝 + 可用范围校验）：批量不另判“能不能改”，避免双口径。
# 部分成功 + 逐条点名比整批事务回滚更贴合真实语义（回滚已成功项会让人误判“什么都没发生”）。
# 失败项保持可见、可重试；被看板引用/无编辑权/ES 不适用等“本次不处理”都显式回报原因。

MAX_BATCH_ACTION = 50


def _batch_apply(ids, ident, action) -> dict:
    """逐条执行 `action(dataset_id)`，回报 succeeded/failed（失败带业务名与原因，护栏 §7：只出业务名）。

    `action` 返回单条结果 dict（可含 `warnings`）；失败以 ValueError/PermissionError/NoIdentityError 为界。
    """
    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=400, detail="请至少选择一个数据集")
    if len(ids) > MAX_BATCH_ACTION:
        raise HTTPException(status_code=400,
                            detail=f"单次批量操作最多 {MAX_BATCH_ACTION} 个数据集")
    succeeded: list = []
    failed: list = []
    for raw in ids:
        try:
            did = int(raw)
        except (TypeError, ValueError):
            failed.append({"id": raw, "name": "", "reason": "数据集标识无效"})
            continue
        try:
            result = action(did) or {}
            item = {"id": did}
            if result.get("warnings"):
                item["warnings"] = result["warnings"]
            succeeded.append(item)
        except (ValueError, PermissionError, NoIdentityError) as exc:
            name = (dataset_service.get_dataset(did) or {}).get("name") or ""
            failed.append({"id": did, "name": name, "reason": str(exc)})
    ok = sum(1 for s in succeeded if not s.get("warnings"))
    warn = len(succeeded) - ok
    message = f"成功 {len(succeeded)} 个"
    if warn:
        message += f"（其中 {warn} 个有方言覆盖告警）"
    if failed:
        message += f"，失败 {len(failed)} 个"
    return {"succeeded": succeeded, "failed": failed,
            "succeeded_count": len(succeeded), "failed_count": len(failed), "message": message}


@router.post("/batch-delete")
def batch_delete_datasets(
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """批量删除数据集：逐条走 `delete_dataset`（属主/管理员 + 被引用拒绝同一门禁）。"""
    ident = _identity(user, workspace_id)
    try:
        return _batch_apply(req.get("ids"), ident,
                            lambda did: dataset_service.delete_dataset(did, ident))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.post("/batch-update-datasource")
def batch_update_datasource(
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """批量改默认数据源(执行源)与可用数据源范围：逐条走 `update_dataset`。

    只带需要改的字段（未带的不动）；两个都没带直接拒（不开“点了但什么都没改”的空承诺）。
    执行源传内部 id（前端从数据源清单选），可用范围传业务名数组（服务端按已注册源名校验）。
    ES 型数据集不挂在数据源上，逐条回报“本次不处理”（不静默剔掉）。
    """
    ident = _identity(user, workspace_id)
    patch: dict = {}
    if req.get("datasource_id") is not None:
        patch["datasource_id"] = req["datasource_id"]
    if req.get("available_datasources") is not None:
        patch["available_datasources"] = req["available_datasources"]
    if not patch:
        raise HTTPException(status_code=400, detail="未指定要修改的字段（默认数据源 / 可用数据源）")

    def _apply(did: int) -> dict:
        return dataset_service.update_dataset(did, dict(patch), ident)

    try:
        return _batch_apply(req.get("ids"), ident, _apply)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        _raise(e)



# ── 归属共享（private ⇄ workspace，显式动作）───────────────────────────
#
# 新建默认可见性由服务端裁决（管理员=workspace，其余=private）；要多人使用必须
# 在这里显式发布给角色（属主/管理员 + dataset:manage）。不得在创建路径暗自补授。

@router.get("/{dataset_id}/sharing")
def get_dataset_sharing(
    dataset_id: int,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """读取归属与共享配置（仅属主/管理员；角色以业务名下发）。"""
    try:
        return dataset_service.dataset_sharing(dataset_id, _identity(user, workspace_id))
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.put("/{dataset_id}/sharing")
def set_dataset_sharing(
    dataset_id: int,
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """发布/收回数据集共享：`{visibility, role_ids}`。

    workspace 必须显式给角色（至少一个）；private = 收回给属主。
    收回时若有看板仍引用，响应里 `warnings` 显式提醒（不静默让别人的看板坏掉）。
    """
    try:
        return dataset_service.set_dataset_sharing(
            dataset_id, req, _identity(user, workspace_id))
    except Exception as e:  # noqa: BLE001
        _raise(e)


# ── 行级范围(分享时生效; 只收紧不放宽) ──────────────────────────────────

@router.get("/{dataset_id}/scopes")
def list_scopes(dataset_id: int):
    """列出数据集行级范围配置(全量替换语义)。"""
    try:
        return {"scopes": dataset_service.list_scopes(dataset_id)}
    except Exception as e:  # noqa: BLE001
        _raise(e)


@router.put("/{dataset_id}/scopes")
def set_scopes(
    dataset_id: int,
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """全量替换数据集行范围: {scopes:[{subject_type, subject_id, filters:[{field,op,value}]}]}。"""
    try:
        return dataset_service.set_scopes(dataset_id, req.get("scopes") or [],
                                          _identity(user, workspace_id))
    except Exception as e:  # noqa: BLE001
        _raise(e)


# ── 统一治理取数(看板/预览/Chat 共用) ──────────────────────────────────

@router.post("/{dataset_id}/preview")
def preview_dataset(
    dataset_id: int,
    req: dict,
    user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_workspace_id),
):
    """按当前身份预览取数: 权限/RLS/敏感屏蔽/审计/行级范围全部服务端施加。

    选源只接受业务名：`site`（站点业务名/代码）或 `datasource`（数据源业务名）；
    不传则由服务端在“可用范围 ∩ 角色授权集”内自动定源（多义则回抛候选）。
    内部 `datasource_id` 属黑盒（护栏 §7），不得由请求体供给。
    """
    try:
        if req.get("datasource_id"):
            raise HTTPException(status_code=400,
                                detail="不接受数据源内部 id：请用 site（站点业务名）或 "
                                       "datasource（数据源业务名）指定，或不传由服务端在可用范围内定源")
        params = {
            "dimensions": req.get("dimensions") or [],
            "measures": req.get("measures") or req.get("metrics") or [],
            "filters": req.get("filters") or [],
            "order": req.get("order") or [],
            "limit": req.get("limit") or 100,
            "args": req.get("args") or req.get("variables") or {},
            "site": req.get("site") or "",
            "datasource": req.get("datasource") or "",
        }
        return dataset_service.query_dataset(dataset_id, params, _identity(user, workspace_id))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        _raise(e)
