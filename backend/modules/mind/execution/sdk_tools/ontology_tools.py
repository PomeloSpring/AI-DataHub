"""ontology 工具组 — 本体模型与元数据管理工具.

handler 为 SDK 无关的纯函数, 由 build_ontology_server(backend) 包装.

只读工具(无需权限码把关):
- search_ontology      — 搜索已有本体对象
- get_ontology_model   — 获取本体模型详情
- list_ontology_models — 列出所有本体模型
- get_metadata_summary — 获取元数据摘要(表数/列数/术语数)

写操作工具(菜单与功能权限码把关后直执行, 不再走审批回路):
- generate_ontology_draft — 取本体归纳素材(分批, 不调 LLM) (ontology:generate)
- save_ontology_draft     — 提交归纳对象落成草案 (ontology:generate)
- save_ontology_model     — 保存本体模型编辑 (ontology:save)
- activate_ontology_model — 激活本体模型 (ontology:activate)
- import_ontology_yaml    — 导入 Palantir YAML (ontology:import)

本体生成唯一回路：generate_ontology_draft 取素材 → 会话内 agent(qoder) 归纳 →
save_ontology_draft 提交；工具本身**不调用任何 LLM**（归纳属 AS-BOT 会话任务，
不得在工具内另起第二条 LLM 生成通道）。

安全约束: 本工具组**不包含** execute_sql 或任何直连数据源的工具.
"""

import asyncio
import json
import logging
from typing import Annotated, List, Optional

logger = logging.getLogger(__name__)


def _text(data, is_error: bool = False) -> dict:
    """统一 CallToolResult 构造."""
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2, default=str)
    return {"content": [{"type": "text", "text": text}], **({"isError": True} if is_error else {})}


def _link_view(link, maps=None) -> dict | None:
    """关系对 LLM 的**业务投影**：`join`（含物理表/列的表达式）一律剥离。

    实现收口到 ontology_view.link_view（单一真值源）：业务投影路径（scoped_metadata）
    与本原生路径必须给同一份关系视图，两套各写一份必然漂移。
    历史缺陷（2026-11-25）：读接口完全不回关系，模型以为对象没有关系，
    改对象时凭印象重建 → 把 13/6 条关系与全部物理列一起抹掉。
    关系必须可见（目标对象 key/类型/基数），但物理 join 不下发。
    """
    from backend.modules.mind.execution.sdk_tools import ontology_view as ov

    return ov.link_view(link, maps) or None


def _object_exists(model_id: int, object_key: str) -> bool:
    """对象是否已存在（**草案优先**：草案里新建但未发布的对象再改算“修改”）。"""
    from backend.modules.catalog.services import ontology_service

    model = ontology_service.get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    base = ontology_service.get_draft(model_id).get("draft") or model.get("json_content") or "{}"
    try:
        doc = json.loads(base)
    except (json.JSONDecodeError, TypeError):
        doc = {}
    key = str(object_key or "").strip().lower()
    return any(str(o.get("key") or "").strip().lower() == key
               for o in (doc.get("objects") or []) if isinstance(o, dict))


# ═══════════════════════════════════════════════════════════════════
# 只读工具 handler
# ═══════════════════════════════════════════════════════════════════

def _dict_metric_names_map(object_keys) -> dict:
    """查询对象在指标字典中已登记的 name/name_en 集合（供 derived_metrics 去重）。"""
    keys = sorted({str(k or "").strip() for k in (object_keys or []) if str(k or "").strip()})
    if not keys:
        return {}
    try:
        from backend.common.db import execute_query
        marks = ",".join(["%s"] * len(keys))
        rows = execute_query(
            f"SELECT bound_object_key, name, name_en FROM adh_metrics "
            f"WHERE is_active=1 AND bound_object_key IN ({marks})",
            tuple(keys)) or []
    except Exception as e:  # noqa: BLE001 — 增强查询失败不毁本体读主链路，记日志可诊断
        logger.warning("[ontology_tools] 字典指标名查询失败: %s", e)
        return {}
    out: dict = {}
    for r in rows:
        bucket = out.setdefault(str(r.get("bound_object_key") or ""), set())
        for k in ("name", "name_en"):
            v = str(r.get(k) or "").strip()
            if v:
                bucket.add(v)
    return out


async def search_ontology(args):
    """搜索本体对象（keyword 与 object_key 至少传其一；仅传 object_key 时下钻该对象）."""
    try:
        from backend.modules.catalog.services import ontology_service

        keyword = str(args.get("keyword") or "").strip()
        datasource_id = args.get("datasource_id") or 0
        try:
            limit = min(int(args.get("limit") or 10), 20)
        except (TypeError, ValueError):
            limit = 10
        object_key_want = str(args.get("object_key") or "").strip()

        if not keyword and not object_key_want:
            return _text({"error": "keyword 与 object_key 至少传其一"}, is_error=True)

        hits = await asyncio.to_thread(
            ontology_service.search_objects, keyword or object_key_want,
            datasource_id=datasource_id, limit=max(limit, 20 if object_key_want else limit)
        )
        from backend.modules.mind.execution.sdk_tools.semantic_tools import _prop_view, _public_aliases
        from backend.modules.mind.execution.sdk_tools import ontology_view as ov
        from backend.modules.mind.execution.sdk_tools.catalog_tools import MAX_TOOL_PAYLOAD_CHARS
        try:
            layers = ov.normalize_layers(args.get("layers"))
        except ValueError as e:
            return _text({"error": str(e)}, is_error=True)

        # 顶层规则在 doc 的 rules[] 里，而 hits 只带单个对象 → 按 model_id 取回所属模型 doc。
        # 不取 doc 就只能回 rule_count=0，那是**假事实**（把「没读到」说成「本体没登记」）。
        docs: dict = {}
        for mid in sorted({int(h.get("model_id") or 0) for h in hits if h.get("model_id")}):
            model = await asyncio.to_thread(ontology_service.get_model, mid)
            if not model:
                continue
            try:
                docs[mid] = json.loads(model.get("json_content") or "{}") or {}
            except (json.JSONDecodeError, TypeError):
                docs[mid] = {}

        dm_map = _dict_metric_names_map([str(h.get("object_key") or "") for h in hits])
        results = []
        for h in hits:
            obj = h.get("object") or {}
            doc = docs.get(int(h.get("model_id") or 0)) or {}
            maps = ov.label_maps(doc)
            index = ov.rule_index(doc)
            raw_props = obj.get("properties") or []
            item = {
                "object_key": h.get("object_key"),
                "display_name": h.get("display_name"),
                "aliases": _public_aliases(h.get("aliases"), obj.get("primary_table") or h.get("primary_table")),
                "description": h.get("description"),
                "property_count": len(raw_props),
                "link_count": len([l for l in (obj.get("links") or []) if isinstance(l, dict)]),
                **ov.object_dynamic_counts(obj, doc, index),
            }
            if object_key_want and str(h.get("object_key") or "") == object_key_want:
                item["properties"] = [v for v in (_prop_view(p) for p in raw_props) if v]
                if raw_props and not item["properties"]:
                    item["properties_note"] = "该对象已登记属性但缺失业务名，无法投影；不得据此认为对象没有字段"
                item["links"] = ov.object_links(obj, maps)
                item.update(ov.object_dynamic_view(
                    obj, doc, maps, index,
                    dict_metric_names=dm_map.get(str(h.get("object_key") or ""), set())))
            results.append(item)
        if object_key_want:
            results = [r for r in results if str(r.get("object_key") or "") == object_key_want]
            if not results:
                return _text({"error": f"对象 {object_key_want} 不在检索结果中"}, is_error=True)
        # 原生路径生产不可达（compat 恒走业务投影），但直接调用/测试可达：同样过预算，
        # 不留一条无上限的返回通道
        return _text(ov.fit_ontology_view({
            "results": results,
            "total": len(results),
            "properties_note": "" if object_key_want else (
                "属性未展开：传 object_key=<对象 key> 获取业务属性清单（业务名/类型/枚举，不含物理列）；"
                "属性为空≠对象没有字段。"),
            "dynamic_note": ov.dynamic_note(bool(object_key_want), None, False,
                                            can_model_level=False),
        }, MAX_TOOL_PAYLOAD_CHARS, "search_ontology", rows_key="results", layers=layers))
    except Exception as e:
        logger.error("search_ontology error: %s", e)
        return _text({"error": str(e)}, is_error=True)


async def get_ontology_model(args):
    """获取本体模型详情（对象摘要 + 按需展开对象业务属性/关系/动态行为层）."""
    try:
        from backend.modules.catalog.services import ontology_service
        from backend.modules.mind.execution.sdk_tools import ontology_view as ov
        from backend.modules.mind.execution.sdk_tools.catalog_tools import MAX_TOOL_PAYLOAD_CHARS

        model_id = int(args.get("model_id", 0))
        if not model_id:
            return _text({"error": "model_id 必填"}, is_error=True)

        model = await asyncio.to_thread(ontology_service.get_model, model_id)
        if not model:
            return _text({"error": f"模型 {model_id} 不存在"}, is_error=True)

        # 返回摘要而非完整 JSON, 避免过大
        doc = {}
        try:
            doc = json.loads(model.get("json_content") or "{}") or {}
        except (json.JSONDecodeError, TypeError):
            pass

        # 护栏 §7：datasource_id / primary_table 属内部标识，读接口不得下发；
        # 属性的 physical column 同样不下发（只回业务名/类型/枚举）。
        from backend.modules.mind.execution.sdk_tools.semantic_tools import _prop_view

        object_key_want = str(args.get("object_key") or "").strip()
        include_model_level = ov.truthy(args.get("include_model_level"))
        scenario_key_want = str(args.get("scenario_key") or "").strip()
        try:
            layers = ov.normalize_layers(args.get("layers"))
        except ValueError as e:
            return _text({"error": str(e)}, is_error=True)
        if layers and scenario_key_want:
            return _text({"error": "layers 只筛选对象级层，与 scenario_key 互斥："
                                   "要单个场景的步骤顺序请去掉 layers"}, is_error=True)
        maps = ov.label_maps(doc)
        index = ov.rule_index(doc)
        ml_counts = ov.model_level_counts(doc)
        dm_map = _dict_metric_names_map([str(o.get("key") or "") for o in (doc.get("objects") or [])])
        summary: list[dict] = []
        for obj in doc.get("objects", []):
            key = obj.get("key") or obj.get("class")
            props = obj.get("properties") or []
            links = obj.get("links") or []
            item = {
                "key": key,
                "display_name": obj.get("display_name") or obj.get("label"),
                "description": (obj.get("description") or "")[:200],
                "property_count": len(props),
                "link_count": len(links),
                **ov.object_dynamic_counts(obj, doc, index),
                **ov.object_extra_view(obj, dict_metric_names=dm_map.get(str(key or ""), set())),
            }
            if object_key_want and str(key or "") == object_key_want:
                item["properties"] = [v for v in (_prop_view(p) for p in props) if v]
                item["links"] = [v for v in (_link_view(l, maps) for l in links) if v]
                if props and not item["properties"]:
                    item["properties_note"] = "该对象已登记属性但缺失业务名，无法投影；不得据此认为对象没有字段"
                item["physical_note"] = (
                    "属性物理列与关系 join 表达式属内部标识，读接口不下发；修改时也**不必**提交它们——"
                    "update_ontology_object 局部合并会保留未提交的属性/关系/列绑定；"
                    "新增关系由服务端按两表同名业务列推导单跳 join，多列同名时用 links[].join_on=<业务属性名> 指名")
                item.update(ov.object_dynamic_view(
                    obj, doc, maps, index, dict_metric_names=dm_map.get(str(key or ""), set())))
            summary.append(item)
        if object_key_want:
            summary = [s for s in summary if str(s.get("key") or "") == object_key_want]
            if not summary:
                return _text({"error": f"对象 {object_key_want} 不在模型 {model_id} 中"}, is_error=True)

        out = {
            "id": model["id"],
            "name": model.get("name"),
            "status": model.get("status"),
            "object_count": model.get("object_count"),
            "objects_summary": summary,
            "properties_note": "" if object_key_want else (
                "对象属性/关系未展开：传 object_key=<对象 key> 获取该对象的业务属性与关系清单"
                "（业务名/类型/枚举/关系目标，不含物理列与 join 表达式）。属性为空≠对象没有字段。"),
            "dynamic_note": ov.dynamic_note(bool(object_key_want), ml_counts, include_model_level),
            "edit_note": ("修改已有对象用 update_ontology_object（只提交要改的字段，服务端按业务名局部合并，"
                          "未提交的属性/关系/列绑定保留）；新增用 add_ontology_objects。"
                          "**不得**拿本摘要重建整份 JSON 调 save_ontology_model（会被护栏阻断）。"),
            "created_at": model.get("created_at"),
            "updated_at": model.get("updated_at"),
        }
        if include_model_level:
            # object_key 一起传下去：全量场景的 flow 骨架实测 15,423 字符（预算 15,000），
            # 不收窄就只剩标题——收窄到该对象相关的场景才装得下真 flow 骨架。
            ml = ov.model_level_view(doc, object_key_want)
            if ml:
                out["model_level"] = ml
            else:
                out["model_level_note"] = "该模型没有顶层规则/场景任务流/权限原则（不是未下发）。"
        elif ml_counts:
            out["model_level_counts"] = ml_counts
        if scenario_key_want:
            # 场景不归属任何对象（uses_objects 只是引用），模型级压缩档拿不到 flow 全文
            sv = ov.scenario_by_key(doc, scenario_key_want, maps)
            if not sv:
                return _text({"error": f"场景 {scenario_key_want} 不在模型 {model_id} 中"
                                       f"（先传 include_model_level=true 看 scenarios[].key 清单）"},
                             is_error=True)
            out["scenario"] = sv
        # 原生路径生产不可达（compat 恒走业务投影），但直接调用/测试可达：同样过预算，
        # 不留一条无上限的返回通道
        out = ov.fit_ontology_view(out, MAX_TOOL_PAYLOAD_CHARS, "get_ontology_model",
                                   rows_key="objects_summary", layers=layers)
        return _text(out)
    except Exception as e:
        logger.error("get_ontology_model error: %s", e)
        return _text({"error": str(e)}, is_error=True)


async def list_ontology_models(args):
    """列出所有本体模型."""
    try:
        from backend.modules.catalog.services import ontology_service

        datasource_id = args.get("datasource_id") or 0
        include_archived = bool(args.get("include_archived", False))

        models = await asyncio.to_thread(
            ontology_service.list_models, datasource_id, include_archived=include_archived
        )
        # 与业务投影通道（scoped_metadata）同口径：盘点面必须区分 active / draft / 待发布改动，
        # 否则两条通道对“有哪些本体”给出不同答案（生产走投影，但不得留一套旧口径在这）。
        drafts = [m for m in models if str(m.get("status") or "") != "active"]
        return _text({
            "models": [
                {
                    "id": m["id"],
                    "name": m.get("name"),
                    "datasource_id": m.get("datasource_id"),
                    "status": m.get("status"),
                    "object_count": m.get("object_count"),
                    "has_draft": bool(m.get("has_draft")),
                    "created_at": m.get("created_at"),
                    "updated_at": m.get("updated_at"),
                }
                for m in models
            ],
            "total": len(models),
            "summary": {"active": len(models) - len(drafts), "draft": len(drafts)},
            "status_note": ("status=active 已发布生效，可作取数/检索依赖；status=draft 是未发布草案"
                            "（不参与 run_semantic_query/图谱/知识库）；has_draft=true 表示生效模型"
                            "还有未发布改动，详情读的是发布版；发布用 publish_ontology_model。"),
        })
    except Exception as e:
        logger.error("list_ontology_models error: %s", e)
        return _text({"error": str(e)}, is_error=True)


async def get_metadata_summary(args):
    """获取元数据摘要: 表数/列数/术语数/指标数."""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    try:
        from backend.common.db.metadata_db import get_metadata_conn

        datasource_id = args.get("datasource_id") or 0

        def _query_summary():
            with get_metadata_conn() as conn:
                with conn.cursor() as cur:
                    ds_filter = "AND datasource_id = %s" if datasource_id else ""
                    params = (datasource_id,) if datasource_id else ()

                    cur.execute(
                        f"SELECT COUNT(*) as cnt FROM adh_table_info WHERE is_active = 1 {ds_filter}",
                        params,
                    )
                    tables = cur.fetchone().get("cnt", 0)

                    cur.execute(
                        f"SELECT COUNT(*) as cnt FROM adh_column_metadata WHERE is_active = 1 {ds_filter}",
                        params,
                    )
                    columns = cur.fetchone().get("cnt", 0)

                    cur.execute(
                        f"SELECT COUNT(*) as cnt FROM adh_business_terms WHERE is_active = 1 "
                        f"{'AND (datasource_id = %s OR datasource_id = 0)' if datasource_id else ''}",
                        params,
                    )
                    terms = cur.fetchone().get("cnt", 0)

                    cur.execute(
                        f"SELECT COUNT(*) as cnt FROM adh_metrics WHERE is_active = 1 "
                        f"{'AND (datasource_id = %s OR datasource_id = 0)' if datasource_id else ''}",
                        params,
                    )
                    metrics = cur.fetchone().get("cnt", 0)

                    # 源本体已退役（WS2 合并为 business）：选源时计非系统本体（业务），未选时计系统本体。
                    # 真正的按数据源收口由取数/绑定层（binding_resolver/resource_guard/scoped_metadata）保证。
                    model_filter = "AND kind <> 'system'" if datasource_id else "AND kind = 'system'"
                    cur.execute(
                        f"SELECT COUNT(*) as cnt FROM adh_ontology_models WHERE status = 'active' {model_filter}",
                        (),
                    )
                    active_models = cur.fetchone().get("cnt", 0)
                    cur.execute(
                        f"SELECT COUNT(*) as cnt FROM adh_ontology_models WHERE status = 'draft' {model_filter}",
                        (),
                    )
                    draft_models = cur.fetchone().get("cnt", 0)
                    cur.execute(
                        f"SELECT COUNT(*) as cnt FROM adh_ontology_models "
                        f"WHERE status = 'active' AND draft_json_content IS NOT NULL "
                        f"AND draft_json_content <> '' {model_filter}",
                        (),
                    )
                    pending_draft_models = cur.fetchone().get("cnt", 0)

            return {
                "datasource_id": datasource_id,
                "tables": tables,
                "columns": columns,
                "business_terms": terms,
                "metrics": metrics,
                "active_ontology_models": active_models,
                "draft_ontology_models": draft_models,
                "models_with_pending_draft": pending_draft_models,
                "ontology_status_note": ("只有 active 可作取数/检索依赖；draft=未发布草案，"
                                          "读得到但不参与取数；models_with_pending_draft=生效模型上有"
                                          "未发布改动；发布用 publish_ontology_model。"),
            }

        result = await asyncio.to_thread(_query_summary)
        return _text(result)
    except Exception as e:
        logger.error("get_metadata_summary error: %s", e)
        return _text({"error": str(e)}, is_error=True)


# ═══════════════════════════════════════════════════════════════════
# 写操作工具 handler (菜单与功能权限码把关, 直执行)
# ═══════════════════════════════════════════════════════════════════

def _require_write_perm(perm_code: str, label: str) -> None:
    """写动作直执行前的权限码把关（fail-closed，拒绝原因可解释）。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.core.perm_link import require_write_perm

    ctx = get_execution_context()
    require_write_perm(getattr(ctx, "user_id", 0) or 0, getattr(ctx, "workspace_id", 0) or 0,
                       perm_code, label)


async def generate_ontology_draft(args):
    """取本体归纳素材（分批）— 素材提供工具，**不调用 LLM**。

    归纳由 AS-BOT 会话内的 agent 完成（唯一回路：取素材 → 归纳 → save_ontology_draft）。
    本体生成的域约束（as-bot-system-waker §2）：目标源固定为执行上下文会话绑定源
    ctx.datasource_id（0=系统本体域），**不接受** LLM 传数据源标识（_reject_datasource_arg）；
    业务源仅限『生成本体模型』任务绑定会话取素材（assert_ontology_draft_scope，fail-closed）。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.modules.mind.execution.resource_guard import assert_ontology_draft_scope

    ctx = get_execution_context()
    try:
        _reject_datasource_arg(args)
        target = assert_ontology_draft_scope(ctx)
        _require_write_perm("ontology:generate", "生成本体草案")
    except (ValueError, PermissionError) as e:
        return _text({"error": str(e)}, is_error=True)

    # 辅助生成的知识库与业务物料摘要：服务端建任务时已校验并写入 task_binding，
    # 这里只负责透传（kb_ids 检索范围 + 物料文本附第 1 批素材）。
    # 二者不进 LLM 视野（护栏 §7），也不接受工具入参覆盖。
    binding = (getattr(ctx, "extra", None) or {}).get("task_binding") or {}
    kb_ids = [int(x) for x in (binding.get("kb_ids") or []) if str(x).strip().isdigit()]
    materials_text = str(binding.get("materials_text") or "")
    # 目标数据源可选：任务建会话时若未选数据源，task_binding 标记 no_datasource=True，
    # 素材改为纯业务描述（物料摘要 / 补充说明 / 参考知识库），不采集任何物理表元数据。
    no_datasource = bool(binding.get("no_datasource"))
    instructions = str(binding.get("instructions") or "")

    def _run():
        from backend.modules.catalog.services import ontology_service
        if no_datasource:
            return ontology_service.build_generation_batches(
                0, kb_ids, materials_text, instructions=instructions, no_datasource=True)
        if materials_text:
            return ontology_service.build_generation_batches(target, kb_ids, materials_text)
        return ontology_service.build_generation_batches(target, kb_ids)

    try:
        batches = await asyncio.to_thread(_run)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)

    batch = int(args.get("batch") or 0)
    if batch < 0 or batch >= len(batches):
        return _text({"error": f"batch 越界：有效范围 0..{len(batches) - 1}"}, is_error=True)

    from backend.modules.catalog.services.ontology_service import (
        ONTOLOGY_NO_DATASOURCE_SPEC, ONTOLOGY_SCHEMA_SPEC)
    if no_datasource:
        return _text({
            "batch": batch,
            "total_batches": len(batches),
            "material": batches[batch],
            "spec": ONTOLOGY_SCHEMA_SPEC + "\n\n" + ONTOLOGY_NO_DATASOURCE_SPEC,
            "note": ("本次是无数据源模式（纯业务描述本体，单批素材）：按 spec 的无数据源约定归纳后，"
                     "调用一次 save_ontology_draft 提交（append=false）；`domain`（业务领域名称）必填；"
                     "对象不写 primary_table/execution_dataset，属性不写 column，"
                     "links 不写 join/join_on/join_type。"),
        })
    return _text({
        "batch": batch,
        "total_batches": len(batches),
        "material": batches[batch],
        "spec": ONTOLOGY_SCHEMA_SPEC,
        "note": ("请归纳本批材料的业务对象（结构见 spec），逐批调用 save_ontology_draft 提交："
                 f"第 1 批用 append=false，第 2 批起 append=true；共 {len(batches)} 批"),
    })


async def save_ontology_draft(args):
    """提交归纳出的业务对象，落成该业务本体草案 — 菜单与功能权限码把关后直执行。

    分批归纳时第一批 append=false（替换旧草案），后续批次 append=true（并入合并）；
    同身份对象由服务端确定性合并（合并事实随 warnings 显式带回），同名不同主表
    冲突直接中止（宁缺勿错，需人工裁决）。域约束同 generate_ontology_draft：
    目标源=会话绑定源，业务源仅限『生成本体模型』任务绑定会话。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.modules.mind.execution.resource_guard import assert_ontology_draft_scope

    ctx = get_execution_context()
    objects = args.get("objects")
    if isinstance(objects, str):
        try:
            objects = json.loads(objects)
        except ValueError as e:
            return _text({"error": f"objects 不是合法 JSON: {e}"}, is_error=True)
    if not isinstance(objects, list) or not objects:
        return _text({"error": "objects 必填（归纳出的对象数组）"}, is_error=True)

    try:
        _reject_datasource_arg(args)
        target = assert_ontology_draft_scope(ctx)
        _require_write_perm("ontology:generate", "生成本体草案")
    except (ValueError, PermissionError) as e:
        return _text({"error": str(e)}, is_error=True)

    binding = (getattr(ctx, "extra", None) or {}).get("task_binding") or {}
    no_datasource = bool(binding.get("no_datasource"))

    def _run():
        from backend.modules.catalog.services import ontology_service
        common = dict(
            domain=str(args.get("domain") or ""),
            description=str(args.get("description") or ""),
            append=bool(args.get("append")),
            created_by=ctx.username if ctx else "",
        )
        if no_datasource:
            return ontology_service.save_generated_draft(
                target, objects, no_datasource=True, **common)
        return ontology_service.save_generated_draft(target, objects, **common)

    try:
        model = await asyncio.to_thread(_run)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)

    warnings = model.get("generation_warnings") or []
    join_missing = model.get("links_without_join") or []
    join_derived = model.get("links_join_derived") or []
    nameless = model.get("properties_without_business_name") or []
    issues: list = list(warnings)
    issues += [f"关系「{ident}」未推出单跳 join（{why}）：该关系不进 SQL，跨对象取数用不到；"
               "可补 join_on=<业务属性名> 重提交，或在建模页手工补 join"
               for ident, why in join_missing]
    if nameless:
        issues.append(
            f"有 {len(nameless)} 个属性缺业务中文名（{', '.join(nameless[:5])}"
            f"{' 等' if len(nameless) > 5 else ''}）：缺业务名的属性不上云、不进用户提示，"
            "等于把物理列名泄露出去；请补 name 后重提交")
    note = (("纯业务描述本体草案已落库（无数据源模式，status='draft' 未生效）。"
             "转正请调用 activate_ontology_model；本模式对象不绑定物理表/数据集，无需登记数据产品。")
            if no_datasource else
            ("草案已落库（独立草案模型，未生效）。转正请调用 activate_ontology_model——"
             "本工具落的是 status='draft' 的独立模型行，publish_ontology_model 只作用于"
             "已有生效模型上的草案列，对它无效。注意：激活前对象绑定的物理表必须已登记为"
             "数据产品，否则激活会被门禁硬阻断（先在数据产品页登记）。"
             "系统本体不由本链路生成，不得对系统本体调用激活。"))
    return _text({
        "success": True,
        "model_id": model["id"],
        "object_count": model.get("object_count", 0),
        "merged": len(warnings),
        "links_join_derived": join_derived,
        "warnings": issues,
        "note": note,
    })


async def save_ontology_model(args):
    """保存本体模型编辑 — 菜单与功能权限码把关后直执行。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    model_id = int(args.get("model_id") or 0)
    json_content = args.get("json_content")

    if not model_id:
        return _text({"error": "model_id 必填"}, is_error=True)
    if not json_content:
        return _text({"error": "json_content 必填"}, is_error=True)
    try:
        # 2026-10-27 拍板：系统本体不可编辑（kind='system' 拒），业务本体放行；
        # 写权限由权限码裁决（ontology:save，fail-closed），不碰生效内容、不级联（只存草案）。
        _assert_model_editable(model_id)
        _require_write_perm("ontology:save", "保存本体模型")
    except PermissionError as e:
        return _text({"error": str(e)}, is_error=True)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)

    def _run():
        from backend.modules.catalog.services import ontology_service
        # 走**只存草案**：不碰生效内容、不级联，等 publish 才生效（两段式第一段）。
        # strict=True：与生效版对比会造成已有定义丢失时**拒写**（而不是存了却发布不了）。
        return ontology_service.save_draft_only(
            model_id,
            json_content if isinstance(json_content, str) else json.dumps(json_content, ensure_ascii=False),
            name=args.get("name"),
            created_by=str(getattr(ctx, "username", "") or ""),
            strict=True,
        )

    try:
        model = await asyncio.to_thread(_run)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)
    out = {"success": True, "model_id": model["id"], "draft_pending": True,
           "note": "改动已存为草案（未生效），需 publish_ontology_model 发布才级联"}
    if model.get("validation_warnings"):
        out["warnings"] = model["validation_warnings"]
    return _text(out)


def _dict_publish_decision(args, ctx, row_kind: str, *, existing: dict | None = None):
    """字典写的启停判定：新建默认未生效；更新未显式传 publish/is_active 时保留原 is_active。

    为什么：新建的指标/维度会立即进入 get_metrics / planner / binding_resolver
    （它们都按 is_active=1 过滤），口径错了会直接污染线上取数；而更新时省略 publish
    绝不能把已有生效行静默停用。显式启用或停用（含 is_active=true/false）必须持 ontology:publish。
    """
    is_update = existing is not None
    prev_active = int(existing.get("is_active") or 0) if is_update else 0
    has_is_active = "is_active" in args and args.get("is_active") is not None
    has_publish = "publish" in args and args.get("publish") is not None
    if is_update and not has_is_active and not has_publish:
        return prev_active, f"{row_kind}行保持原启用状态（is_active={prev_active}）不变"
    if has_is_active:
        want_active = 1 if args.get("is_active") else 0
    else:
        want_active = 1 if args.get("publish") else 0
    need_publish_perm = bool(
        want_active == 1 or (is_update and (want_active != prev_active or has_is_active)))
    if need_publish_perm:
        try:
            _require_write_perm("ontology:publish", f"启停/发布{row_kind}字典行")
        except PermissionError as e:
            raise ValueError(str(e)) from None
    if want_active == 1:
        return 1, f"{row_kind}行已发布生效（is_active=1），对语义检索与查询可见"
    if is_update and prev_active == 1:
        return 0, f"{row_kind}行已停用（is_active=0），不再参与语义检索与查询（保留历史引用，可重新启用）"
    return 0, (f"{row_kind}行已落库为**未发布**状态（is_active=0）："
               f"不参与语义检索与语义查询，不影响现有取数；"
               f"确认口径无误后传 publish=true 或 is_active=true 才会生效")


async def add_ontology_objects(args):
    """在本体模型中**新增对象**（只增不删，落草案）— 权限码把关后直执行。

    新增对象必须能取数：无主表/无执行数据集、或属性解析不到物理列的对象一律拒（宁缺勿错）。
    属性未给 column 时，服务端按主表列元数据的业务描述自动解析（不刺探物理列，不猜）。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    model_id = int(args.get("model_id") or 0)
    objects = args.get("objects")
    if not model_id:
        return _text({"error": "model_id 必填"}, is_error=True)
    if isinstance(objects, str):
        try:
            objects = json.loads(objects)
        except ValueError as e:
            return _text({"error": f"objects 不是合法 JSON: {e}"}, is_error=True)
    if not isinstance(objects, list) or not objects:
        return _text({"error": "objects 必填（要新增的对象数组）"}, is_error=True)
    bad = [o for o in objects if not isinstance(o, dict) or not str(o.get("key") or "").strip()]
    if bad:
        return _text({"error": "每个对象必须含非空 key"}, is_error=True)
    try:
        _reject_datasource_arg(args)
        _assert_model_editable(model_id)   # 系统本体不可编辑（业务本体放行）
        _require_write_perm("ontology:create", "新增本体对象")
    except (ValueError, PermissionError) as e:
        return _text({"error": str(e)}, is_error=True)

    def _run():
        from backend.modules.catalog.services import ontology_service
        import copy
        model = ontology_service.get_model(model_id)
        if not model:
            raise ValueError("模型不存在")
        # 与 update_ontology_object 同口径：**已有草案则基于草案合并**。
        # 早先这里直读生效版，连续两次 add 会把前一次草案里的对象顶掉（只增不删的语义不成立）。
        base_json = (ontology_service.get_draft(model_id).get("draft")
                     or model.get("json_content") or "{}")
        doc = json.loads(base_json)
        if not isinstance(doc, dict):
            doc = {}
        merged = copy.deepcopy(doc)
        existing = {str(o.get("key") or "").strip().lower(): o for o in (merged.get("objects") or [])}
        added, skipped, resolved_cols, errs = [], [], [], []
        for obj in objects:
            key = str(obj.get("key") or "").strip()
            if key.lower() in existing:
                # 已存在的对象**不覆盖**（只增不删；修改请走 update_ontology_object 局部合并）
                skipped.append(key)
                continue
            this = copy.deepcopy(obj)
            this, filled, _left = ontology_service.fill_missing_property_columns(model, this)
            bad = ontology_service.validate_new_object(this)
            if bad:
                errs.extend(bad)
                continue
            merged.setdefault("objects", []).append(this)
            existing[key.lower()] = this
            added.append(key)
            if filled:
                resolved_cols.append({"key": key, "properties": filled})
        if errs:
            # 宁缺勿错：任何对象不合格就整体拒写，不落半截草案
            raise ValueError("新增对象形状不合格（本次未写入草案）：\n- " + "\n- ".join(errs))
        if not added:
            return {"added": [], "skipped": skipped,
                    "note": "所有对象均已存在；修改已有对象请用 update_ontology_object（局部合并）"}
        saved = ontology_service.save_draft_only(
            model_id, json.dumps(merged, ensure_ascii=False),
            created_by=str(getattr(ctx, "username", "") or ""), strict=True)
        out = {"added": added, "skipped": skipped, "model_id": saved["id"],
               "properties_column_resolved": resolved_cols,
               "draft_pending": True,
               "note": "对象已加入草案，未生效；需发布后才级联到对象表/图谱/知识库"}
        if saved.get("validation_warnings"):
            out["warnings"] = saved["validation_warnings"]
            out["destructive"] = bool(saved.get("destructive"))
        return out

    try:
        result = await asyncio.to_thread(_run)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)
    return _text(result)


async def update_ontology_object(args):
    """按 key **局部合并**单个对象（服务端合并，落草案）。

    为什么必须服务端合并（2026-11-25 用户报“chat 建了草案但发布不了”）：读接口出于脱敏
    只回对象摘要（属性无物理列、旧版本连关系都不回），而旧实现是**整对象替换** ——
    模型据此重建 User/Company，把 13/6 条关系、51/50 个属性的物理列全部清零；
    草案“保存成功”，直到发布才被护栏打回。写入方本来就只能看到摘要，
    所以“不丢东西”只能靠服务端：

    * 只提交要改的字段；未提交的字段/属性/关系由服务端保留；
    * 属性按业务名合并，关系按 `type→target` 合并（默认追加，不删）；
    * 新增属性未给 column 时按主表列元数据的业务描述自动解析（不猜）；
    * 删除必须显式传 remove_properties / remove_links。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    model_id = int(args.get("model_id") or 0)
    obj = args.get("object")
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except ValueError as e:
            return _text({"error": f"object 不是合法 JSON: {e}"}, is_error=True)
    if not model_id:
        return _text({"error": "model_id 必填"}, is_error=True)
    if not isinstance(obj, dict) or not str(obj.get("key") or "").strip():
        return _text({"error": "object 必填且需含非空 key"}, is_error=True)
    object_key = str(obj.get("key") or "").strip()
    try:
        _reject_datasource_arg(args)
        _assert_model_editable(model_id)   # 系统本体不可编辑（业务本体放行）
        # 新建与修改是两个稳定动作：update 只允许已有对象，新建统一走 add_ontology_objects。
        _require_write_perm("ontology:save", "修改本体对象")
        if not await asyncio.to_thread(_object_exists, model_id, object_key):
            raise ValueError(f"对象 {object_key} 不存在；新增对象请使用 add_ontology_objects")

    except (ValueError, PermissionError) as e:
        return _text({"error": str(e)}, is_error=True)

    def _run():
        from backend.modules.catalog.services import ontology_service
        return ontology_service.patch_object(
            model_id, object_key, obj,
            remove_properties=args.get("remove_properties"),
            remove_links=args.get("remove_links"),
            created_by=str(getattr(ctx, "username", "") or ""))

    try:
        result = await asyncio.to_thread(_run)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)
    return _text(result)


async def publish_ontology_model(args):
    """发布本体草案（生效 + 级联）— 权限码把关后直执行。

    **发布前必须先用 ask_user 向用户确认**（用户拍板：发布在 chat 中确认）。
    未带 confirmed=true 时本工具不会发布，只回提示，供你先去问用户。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    model_id = int(args.get("model_id") or 0)
    if not model_id:
        return _text({"error": "model_id 必填"}, is_error=True)
    if not args.get("confirmed"):
        return _text({
            "needs_user_confirmation": True,
            "model_id": model_id,
            "note": "发布会把草案提升为生效版并级联（重展开对象/重建图谱/同步知识库）。"
                    "请先用 ask_user 向用户确认，拿到同意后再带 confirmed=true 调用本工具",
        })
    try:
        _reject_datasource_arg(args)
        _assert_model_editable(model_id)   # 系统本体不可编辑（业务本体放行）
        _require_write_perm("ontology:publish", "发布本体草案")
    except (ValueError, PermissionError) as e:
        return _text({"error": str(e)}, is_error=True)

    def _run():
        from backend.modules.catalog.services import ontology_service
        return ontology_service.publish_draft(
            model_id, published_by=str(getattr(ctx, "username", "") or ""))

    try:
        result = await asyncio.to_thread(_run)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)
    except Exception as e:  # noqa: BLE001
        # 发布前快照留底失败（SnapshotError）等非校验类失败：不得当成功，也不得把栈泄给模型；
        # 细节进服务端日志，只回可操作文案。
        from backend.modules.catalog.services.ontology_snapshots import SnapshotError
        if not isinstance(e, SnapshotError):
            raise
        logger.error("[ontology_tools] publish model=%s 快照留底失败: %s", model_id, e)
        return _text({
            "error": f"发布已阻断：{e}",
            "model_id": model_id,
            "note": "发布前留底失败，本次**未发布**（生效版未改动）；请先修复后重试",
        }, is_error=True)
    snap = result.get("snapshot") or {}
    return _text({"success": True, "model_id": result.get("id"),
                  "object_count": result.get("object_count"),
                  "snapshot_id": snap.get("snapshot_id"),
                  "note": "已发布生效，并完成级联（对象表/图谱/知识库）；"
                          "发布前已自动留快照，可在版本管理里回滚（回滚只落草案）"})


async def activate_ontology_model(args):
    """激活本体模型 — 菜单与功能权限码把关后直执行。"""
    model_id = int(args.get("model_id") or 0)
    if not model_id:
        return _text({"error": "model_id 必填"}, is_error=True)
    try:
        _assert_model_editable(model_id)   # 域约束：系统本体不可编辑（执行前拒）
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)
    try:
        _require_write_perm("ontology:activate", "激活本体模型")
    except PermissionError as e:
        return _text({"error": str(e)}, is_error=True)

    def _run():
        from backend.modules.catalog.services import ontology_service
        return ontology_service.activate(model_id)

    model = await asyncio.to_thread(_run)
    return _text({"success": True, "model_id": model["id"],
                  "status": model.get("status"),
                  "note": "旧 active 模型已归档，对象已写入元数据库并重建图谱"})


async def import_ontology_yaml(args):
    """导入 Palantir YAML — **只落草案**（不激活、不级联），权限码把关后直执行。

    与 generate/save_ontology_draft 同源：目标由服务端按会话绑定注入，**不接受 LLM 传
    数据源标识**；系统本体域固定 datasource_id=0。
    **不接受 dir**：AI 不得读服务器目录（service 层白名单只挡越权，AI 根本不该有这个
    能力）；要导入就把 YAML 文本放进 content。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    _reject_datasource_arg(args)
    try:
        _require_write_perm("ontology:import", "导入本体 YAML")
    except PermissionError as e:
        return _text({"error": str(e)}, is_error=True)
    if args.get("dir"):
        return _text({"error": "该工具不接受 dir（不能读服务器目录）；"
                              "请把 YAML 文本放进 content"}, is_error=True)
    content = str(args.get("content") or "")
    if not content.strip():
        return _text({"error": "content 必填：Palantir Ontology YAML 文本"}, is_error=True)

    def _run():
        from backend.modules.catalog.services import ontology_yaml_import
        return ontology_yaml_import.import_palantir_content(
            content=content, datasource_id=0, mode="draft",
            model_id=int(args.get("model_id") or 0),
            created_by=ctx.username if ctx else "")

    try:
        result = await asyncio.to_thread(_run)
    except ValueError as e:  # 含 OntologyImportError（解析失败/护栏超限/冲突）
        return _text({"error": str(e), "report": getattr(e, "report", {})},
                     is_error=True)
    return _text({
        "success": True,
        "model_id": result.get("model_id"),
        "draft_pending": result.get("draft_pending"),
        "object_count": result.get("object_count"),
        "link_count": result.get("link_count"),
        "report": result.get("report"),
        "warnings": result.get("warnings"),
        "destructive": result.get("destructive"),
        "note": "已存为草案，未生效；需在建模页审阅后发布（publish）才级联到对象表/图谱/知识库",
    })


def _reject_datasource_arg(args):
    """拒收 LLM 传入的 datasource_id（守 §2 黑盒：LLM 拿不到真实 id，只会猜）。

    出现即报错而非静默丢弃 —— 让 LLM 知道这个参数不该传，
    同时服务端日志可定位是哪个工具描述误导了它。
    """
    if isinstance(args, dict) and args.get("datasource_id") not in (None, "", 0, "0"):
        raise ValueError("该工具不接受数据源标识参数；数据源由服务端按系统本体域注入")


def _assert_model_editable(model_id: int) -> None:
    """AS-BOT 本体写操作域约束：目标模型**不得是系统本体**（kind='system'）。

    2026-10-27 拍板（反转旧「仅系统本体可写」硬禁令）：系统本体随项目版本发布、
    不由数据驱动，AS-BOT 不得编辑；**业务本体可编辑**（写权限由菜单与
    功能权限码在 handler 内把关，生效由草案/发布两段式控制）。
    源本体已退役（kind='source' 合并为 'business'），域判别只剩 system 与非 system；
    用 **kind** 判，不用 datasource_id（业务本体的 datasource_id 也可能为 0）。
    """
    from backend.common.db.metadata_db import get_metadata_conn

    if not model_id:
        raise ValueError("model_id 必填")
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name, kind FROM adh_ontology_models WHERE id = %s", (int(model_id),))
            row = cur.fetchone()
    if not row:
        raise ValueError(f"本体模型不存在: {model_id}")
    kind = str(row.get("kind") or "")
    if kind == "system":
        raise ValueError(
            f"系统本体「{row.get('name')}」随项目版本发布、不由数据驱动，不支持通过 AS-BOT 编辑；"
            f"AS-BOT 可编辑业务本体")


# 指标/维度字典写工具（权限码 ontology:save 把关，直执行）
#
# 字典是指标口径的唯一权威（建模规范 §3），与本体 doc 是两个写入对象：
#   * 本体写工具受“系统本体不可编辑”域约束（_assert_model_editable：kind='system' 拒，
#     业务本体放行，2026-10-27 拍板；源本体退役后非 system 即业务）；
#   * 字典写工具不受该约束，但 bound_object_key 必须指向当前生效对象（服层
#     _require_object_keys fail-closed），悬空即拒；
#   * 落库 + 审计后由服务层自动触发异步 KB 同步（窗口合并去重），无需建模页手工点同步。

_DICT_KB_SYNC_NOTE = (
    "字典已写入；已触发异步 KB 同步（窗口合并去重），实际完成状态看 adh_ontology_kb_sync_state/doc_stale"
)


def _parse_str_list(raw) -> list:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = [s.strip() for s in raw.split(",") if s.strip()]
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("列表字段必须是数组（或 JSON 数组字符串）")
    return [str(x).strip() for x in raw if str(x).strip()]


def _dict_payload(args: dict, ctx, *, partial: bool = False) -> dict:
    """字典行公共字段；归属与审计字段一律服务端注入，不接受 LLM 传值。

    partial=True（按 id 更新）时只放 args 显式给出且非 None 的键：省略绝不覆盖成空串/空数组，
    显式传 []/""/{} 才表达清空（根治局部改描述清空别名/枚举的毁数据地雷）。
    """
    out = {
        # 字典行是跨数据源/跨工作空间口径：datasource_id 与 workspace_id 恒为 0，
        # 物理/业务归属由 bound_object_key 决定（不得从会话空间继承，否则同一字典会被空间碎片化）
        "datasource_id": 0,
        "workspace_id": 0,
        "owner": str(getattr(ctx, "username", "") or ""),   # 审计：谁写的，服务端注入
    }
    if partial:
        for k in ("display_name", "bound_object_key", "description"):
            if k in args and args[k] is not None:
                out[k] = str(args[k]).strip()
        if "aliases" in args and args["aliases"] is not None:
            out["aliases"] = _parse_str_list(args["aliases"])
        return out
    return {
        **out,
        "display_name": str(args.get("display_name") or "").strip(),
        "bound_object_key": str(args.get("bound_object_key") or "").strip(),
        "description": str(args.get("description") or "").strip(),
        "aliases": _parse_str_list(args.get("aliases")),
    }


def _dict_full_row(table: str, row_id: int) -> dict:
    """更新前读取原完整行（含 is_active/formula/aliases/value_labels 等），用于安全合并与保持状态。"""
    from backend.common.db.metadata_db import get_metadata_conn

    if table not in ("adh_metrics", "adh_dimensions"):
        raise ValueError("非法字典表名")
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {table} WHERE id = %s", (int(row_id),))
            return dict(cur.fetchone() or {})
    finally:
        conn.close()


def _dict_row(table: str, row_id: int) -> dict:
    """回读落库结果（只取业务字段），用于把“是否已绑到单一主表”显式告知调用方。"""
    from backend.common.db.metadata_db import get_metadata_conn

    cols = ("name, name_en, target_table, target_column, agg_type, bound_object_key"
            if table == "adh_metrics" else
            "name, name_en, target_table, target_column, category, bound_object_key")
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {cols} FROM {table} WHERE id = %s", (int(row_id),))
            return dict(cur.fetchone() or {})
    finally:
        conn.close()


async def save_metric(args):
    """创建/更新指标字典行（adh_metrics）—— 有 id 则更新，无 id 则创建。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    try:
        _reject_datasource_arg(args)
        _require_write_perm("ontology:save", "保存指标字典")
    except (ValueError, PermissionError) as e:
        return _text({"error": str(e)}, is_error=True)

    metric_id = int(args.get("id") or 0)
    existing: dict = {}
    if metric_id:
        try:
            existing = await asyncio.to_thread(_dict_full_row, "adh_metrics", metric_id)
        except Exception as e:  # noqa: BLE001
            return _text({"error": f"读取原指标行失败（{type(e).__name__}），未执行写入"}, is_error=True)
        if not existing:
            return _text({"error": f"待更新指标不存在（id={metric_id}），未执行写入"}, is_error=True)

    try:
        payload = _dict_payload(args, ctx, partial=bool(metric_id))
        if not metric_id:
            payload["name"] = str(args.get("name") or "").strip()      # 英文标识 → name_en
            payload["formula"] = str(args.get("formula") or "").strip()
            payload["agg_type"] = str(args.get("agg_type") or "").strip().lower()
            payload["unit"] = str(args.get("unit") or "").strip()
            payload["category"] = str(args.get("category") or "").strip() or "业务"
            payload["tags"] = _parse_str_list(args.get("tags"))
        else:
            # 更新只在显式传 name 时写 name_en（未传绝不把 payload["name"] 置 "" 覆盖 name_en）
            if args.get("name") is not None and "name" in args:
                payload["name"] = str(args["name"]).strip()
            if "formula" in args and args["formula"] is not None:
                payload["formula"] = str(args["formula"]).strip()
            if "agg_type" in args and args["agg_type"] is not None:
                payload["agg_type"] = str(args["agg_type"]).strip().lower()
            if "unit" in args and args["unit"] is not None:
                payload["unit"] = str(args["unit"]).strip()
            if "category" in args and args["category"] is not None:
                payload["category"] = str(args["category"]).strip()
            if "tags" in args and args["tags"] is not None:
                payload["tags"] = _parse_str_list(args["tags"])
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)

    # 口径标签（基础/衍生/复合等）与业务域分类是两个维度：category 只存业务域，标签落 tags 列。
    # 必填校验对「更新补齐原行值后」的完整口径判断，但 payload 只保留显式要改的字段。
    eff_display = payload["display_name"] if "display_name" in payload else (existing.get("name") or "")
    eff_bound = payload.get("bound_object_key", existing.get("bound_object_key") or "")
    eff_formula = payload.get("formula", existing.get("formula") or "")
    eff_agg = payload.get("agg_type", existing.get("agg_type") or "")
    missing = [k for k, v in (("display_name", eff_display), ("bound_object_key", eff_bound),
                              ("formula", eff_formula), ("agg_type", eff_agg)) if not str(v or "").strip()]
    if missing:
        return _text({"error": "指标必填项缺失: " + ", ".join(missing)
                      + "（新建必填 display_name/bound_object_key/formula/agg_type；口径唯一登记在字典）"},
                     is_error=True)

    try:
        payload["is_active"], publish_note = _dict_publish_decision(
            args, ctx, "指标", existing=existing if metric_id else None)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)

    def _run():
        from backend.modules.catalog.services import metrics_service
        if metric_id:
            metrics_service.update_metric(metric_id, payload)
            return metric_id
        return int(metrics_service.create_metric(payload)["id"])

    try:
        row_id = await asyncio.to_thread(_run)
        row = await asyncio.to_thread(_dict_row, "adh_metrics", row_id)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)

    out = {"success": True, "id": row_id, "metric": row.get("name"),
           "is_active": bool(payload["is_active"]),
           "target_table_bound": bool(row.get("target_table"))}
    if not out["target_table_bound"]:
        out["warning"] = ("该指标未能自动绑定到归属对象的单一主表（formula 不是合法单表聚合或"
                          "对象主表不唯一），语义层可能无法直接编译；请在建模页核对口径。")
    out["note"] = publish_note + "；" + _DICT_KB_SYNC_NOTE
    return _text(out)


async def save_dimension(args):
    """创建/更新维度字典行（adh_dimensions）—— 物理列由服务端按属性**业务名**解析。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    try:
        _reject_datasource_arg(args)
        _require_write_perm("ontology:save", "保存维度字典")
    except (ValueError, PermissionError) as e:
        return _text({"error": str(e)}, is_error=True)

    dim_id = int(args.get("id") or 0)
    existing: dict = {}
    if dim_id:
        try:
            existing = await asyncio.to_thread(_dict_full_row, "adh_dimensions", dim_id)
        except Exception as e:  # noqa: BLE001
            return _text({"error": f"读取原维度行失败（{type(e).__name__}），未执行写入"}, is_error=True)
        if not existing:
            return _text({"error": f"待更新维度不存在（id={dim_id}），未执行写入"}, is_error=True)

    try:
        payload = _dict_payload(args, ctx, partial=bool(dim_id))
        if not dim_id:
            payload["name_en"] = str(args.get("name_en") or "").strip()
            payload["category"] = str(args.get("category") or "").strip() or "属性"
        else:
            if "name_en" in args and args["name_en"] is not None:
                payload["name_en"] = str(args["name_en"]).strip()
            if "category" in args and args["category"] is not None:
                payload["category"] = str(args["category"]).strip()
        # value_labels 省略（或 None）绝不入 payload，否则 update_dimension 会写 NULL 清掉枚举
        if "value_labels" in args and args["value_labels"] is not None:
            value_labels = args["value_labels"]
            if isinstance(value_labels, str):
                try:
                    value_labels = json.loads(value_labels)
                except ValueError:
                    return _text({"error": "value_labels 不是合法 JSON 对象"}, is_error=True)
            if not isinstance(value_labels, dict):
                return _text({"error": "value_labels 必须是 JSON 对象（枚举码→业务标签）"}, is_error=True)
            payload["value_labels"] = value_labels
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)

    prop_name = str(args.get("property_name") or "").strip()
    eff_display = payload["display_name"] if "display_name" in payload else (existing.get("name") or "")
    eff_bound = payload.get("bound_object_key", existing.get("bound_object_key") or "")
    missing = [k for k, v in (("display_name", eff_display), ("bound_object_key", eff_bound))
               if not str(v or "").strip()]
    if missing:
        return _text({"error": "维度必填项缺失: " + ", ".join(missing)}, is_error=True)
    # 更新未传 property_name 且原行已有 target_column 时沿用原物理绑定，不强制重传；
    # 新建缺 property_name 会落成无物理列的空维度（取数永远解析不出列），直接拒。
    keep_physical = bool(dim_id and not prop_name and existing.get("target_column"))
    if not prop_name and not keep_physical:
        return _text({"error": "必须传 property_name（对象属性的业务中文名，如 创建时间）："
                                "维度靠它解析物理列，不传会落成取数不可用的空维度"}, is_error=True)
    try:
        payload["is_active"], publish_note = _dict_publish_decision(
            args, ctx, "维度", existing=existing if dim_id else None)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)

    resolve_note: dict = {}

    def _resolve_and_run():
        from backend.modules.catalog.services import metrics_service
        if prop_name:
            obj_key = payload.get("bound_object_key") or existing.get("bound_object_key") or ""
            got = metrics_service.resolve_object_property(obj_key, prop_name)
            if not got.get("matched"):
                if got.get("reason") == "property_column_not_found":
                    # 属性名命中但本体登记的物理列在对象绑定表上不存在（建模字段错配）：
                    # 必须提醒用户回炉，不能退而猜一个列（宁缺勿错）
                    raise ValueError(
                        f"属性「{prop_name}」在对象「{obj_key}」的本体定义里"
                        "登记的物理列，与其当前绑定表的实存列不一致（建模字段错配），"
                        "因此不会写入维度。请先在本体建模页修正该属性的物理列映射后再建维度。")
                # 宁缺勿错：名字对不上就回抛该对象的可用属性业务名，绝不模糊绑一个列
                raise ValueError(
                    f"在对象「{obj_key}」上找不到属性「{prop_name}」；"
                    f"可用属性业务名: {(got.get('available') or [])[:30] or '（该对象无已登记属性）'}"
                    + "；若属性确实缺失，请先在本体模型中补该属性再建维度")
            payload["target_table"] = got["table"]
            payload["target_column"] = got["column"]
            if not got.get("verified"):
                # 列元数据拿不到（如跳站部署目标源未同步）时不假装"已对着元数据校验"
                resolve_note["unverified"] = (
                    "提示：目标源列元数据未同步，物理列未经验证（仅按对象绑定表推导），"
                    "建议同步该数据源元数据后核对维度列。")
        if dim_id:
            metrics_service.update_dimension(dim_id, payload)
            return dim_id
        return int(metrics_service.create_dimension(payload)["id"])

    try:
        row_id = await asyncio.to_thread(_resolve_and_run)
        row = await asyncio.to_thread(_dict_row, "adh_dimensions", row_id)
    except ValueError as e:
        return _text({"error": str(e)}, is_error=True)

    return _text({"success": True, "id": row_id, "dimension": row.get("name"),
                  "is_active": bool(payload["is_active"]),
                  "bound_column": bool(row.get("target_column")),
                  "note": publish_note + "；" + _DICT_KB_SYNC_NOTE
                          + (("；" + resolve_note["unverified"])
                             if resolve_note.get("unverified") else "")})


# ═══════════════════════════════════════════════════════════════════
# 工具规格
# ═══════════════════════════════════════════════════════════════════

TOOL_SPECS = [
    # 只读工具
    {
        "name": "search_ontology",
        "action_key": "ontology.search",
        # label 是动作的中文业务名：注册表是唯一真值源，capability_contracts 派生契约、
        # 系统能力本体 actions[].label、图谱 Action/FlowStep 节点与上云文档都读它。
        # 缺了它会被兜底成 action_key（英文），AS-BOT 与用户看到的是 `ontology.search` 而不是「搜索本体对象」。
        "label": "搜索本体对象",
        "perm_code": "ontology:read",
        "object_key": "ontology_model",
        "description": (
            "Search ontology objects by keyword. Returns matching object classes, their "
            "display names, aliases and descriptions, plus link_count and "
            "action/state_machine/rule/edge_case counts (0 means the object really has none). "
            "Pass object_key to expand that object's business properties (name/type/enum), its "
            "relations (target/type/cardinality) AND its behaviour layer (actions with "
            "nature/channel/perm_code, state machines, rules governing it, edge cases). "
            "Physical columns and join expressions are never returned. A non-empty "
            "property_count with no properties means the projection failed, not that the "
            "object has no fields. For model-level rules / scenarios use get_ontology_model. "
            "When the drill-down exceeds the payload budget you get a budget bill instead of "
            "partial data — re-call with the `layers` it suggests (never answer from half the "
            "ontology, and never fall back to knowledge_search)."
        ),
        "schema": {
            "keyword": Annotated[Optional[str], "Search keyword, e.g. '订单' or 'Shipment' (at least one of keyword / object_key required)"],
            "object_key": Annotated[Optional[str], "Exact object key to drill down directly (can be passed alone without keyword)"],
            "layers": Annotated[Optional[List[str]], "Optional subset of object-level layers to return when object_key is given: properties/links/actions/state_machines/rules/edge_cases/notes/derived_metrics/dimensions/route. Omit for all."],
            "datasource_id": Annotated[Optional[int], "Filter by datasource (0 or omit = all)"],
            "limit": Annotated[Optional[int], "Max results (default 10, max 20)"],
        },
        "handler": search_ontology,
        "readonly": True,
    },
    {
        "name": "get_ontology_model",
        "action_key": "ontology.get_model",
        "label": "查看本体模型",
        "perm_code": "ontology:read",
        "object_key": "ontology_model",
        "description": (
            "Get details of a specific ontology model by ID. Returns model metadata and a "
            "summary of its objects (key, display_name, property_count, link_count, plus "
            "action/state_machine/rule/edge_case counts — 0 means really none). Pass "
            "object_key to get that object's business properties (name/type/enum), its "
            "relations (target/type/cardinality) AND its behaviour layer (actions with "
            "nature/channel/perm_code, state machines, rules governing it, edge cases). "
            "Pass include_model_level=true for model-level rules / scenarios (task flows) / "
            "permission principles; pass scenario_key for one scenario's full step order "
            "(flow[].channel tells you whether AI may run that step). Physical columns and "
            "join expressions are internal and never returned. To EDIT an object use "
            "update_ontology_object with only the fields to change — do NOT rebuild the "
            "whole JSON from this summary. When the drill-down exceeds the payload budget "
            "you get a budget bill instead of partial data — re-call with the `layers` it "
            "suggests (never answer from half the ontology, and never fall back to "
            "knowledge_search)."
        ),
        "schema": {
            "model_id": Annotated[int, "The ontology model ID"],
            "object_key": Annotated[Optional[str], "Optional object key to expand its properties, relations and behaviour layer"],
            "layers": Annotated[Optional[List[str]], "Optional subset of object-level layers to return: properties/links/actions/state_machines/rules/edge_cases/notes/derived_metrics/dimensions/route. Omit for all. Mutually exclusive with scenario_key."],
            "include_model_level": Annotated[Optional[bool], "Also return model-level rules / scenarios (task flows) / permission principles (large; use when you need rule text or scenario step order)"],
            "scenario_key": Annotated[Optional[str], "Return one scenario's full task flow by key (get keys via include_model_level=true)"],
        },
        "handler": get_ontology_model,
        "readonly": True,
    },
    {
        "name": "list_ontology_models",
        "action_key": "ontology.list_models",
        "label": "列出本体模型",
        "perm_code": "ontology:read",
        "object_key": "ontology_model",
        "description": (
            "List all ontology models with their **publication state**. Returns id, name, status "
            "(active | draft), object_count, has_draft per model plus an active/draft summary. "
            "Use this to inventory what is modelled vs still draft (development / 本体盘点). "
            "Note: only status=active models may back queries — drafts are readable but are NOT "
            "cascaded to object tables / bindings / graph / KB, so run_semantic_query cannot use "
            "them until published via publish_ontology_model."
        ),
        "schema": {
            "datasource_id": Annotated[Optional[int], "Filter by datasource (0 or omit = all)"],
            "include_archived": Annotated[Optional[bool], "Include archived models (default false)"],
        },
        "handler": list_ontology_models,
        "readonly": True,
    },
    {
        "name": "get_metadata_summary",
        "action_key": "ontology.metadata_summary",
        "label": "查看元数据摘要",
        "perm_code": "ontology:read",
        "object_key": "ontology_model",
        "description": (
            "Get a summary of metadata statistics: table count, column count, "
            "business terms count, metrics count, and ontology models split by publication "
            "state (active / draft / active-with-pending-draft). Only active models are "
            "queryable; drafts need publish_ontology_model."
        ),
        "schema": {
            "datasource_id": Annotated[Optional[int], "Filter by datasource (0 or omit = all)"],
        },
        "handler": get_metadata_summary,
        "readonly": True,
    },
    # 写操作工具 (菜单与功能权限码把关, 直执行)
    {
        "name": "generate_ontology_draft",
        "action_key": "ontology.generate_material",
        "label": "获取本体归纳素材",
        "perm_code": "ontology:generate",
        "object_key": "ontology_model",
        "description": (
            "Fetch one batch of modeling material (tables, columns, known relations, "
            "business terms/metrics) for ontology draft induction, plus the required "
            "output structure (spec). This tool does NOT use LLM — YOU induce the "
            "business objects from the material and submit them via save_ontology_draft "
            "(first batch append=false, later batches append=true)."
        ),
        "schema": {
            # 目标源由服务端按会话绑定源注入；刻意不暴露数据源标识（waker-datasource-domain §2）。
            "batch": Annotated[Optional[int], "0-based batch index; omit for the first batch"],
        },
        "handler": generate_ontology_draft,
        "readonly": True,
    },
    {
        "name": "save_ontology_draft",
        "action_key": "ontology.save_draft",
        "label": "保存归纳草案",
        "perm_code": "ontology:generate",
        "object_key": "ontology_model",
        "description": (
            "Submit induced ontology objects to create/replace the ontology draft of the "
            "session's bound source. Server-side deterministic validation merges duplicate "
            "objects by identity and aborts on same-key/different-primary-table conflicts. "
            "Returns model_id, object_count and merge warnings."
        ),
        "schema": {
            "objects": Annotated[list, "Induced ontology objects (structure per spec from generate_ontology_draft)"],
            "domain": Annotated[Optional[str], "Business domain name of the source"],
            "description": Annotated[Optional[str], "2-3 sentence business overview"],
            "append": Annotated[Optional[bool], "true = merge into current draft (batch 2+); false/omit = replace draft"],
        },
        "handler": save_ontology_draft,
        "readonly": False,
    },
    {
        "name": "save_ontology_model",
        "action_key": "ontology.save_model",
        "label": "保存本体模型",
        "perm_code": "ontology:save",
        "object_key": "ontology_model",
        "description": (
            "Save a **complete** ontology model JSON into the draft (does NOT take effect, no cascade). "
            "Use ONLY for whole-model regeneration where you legitimately hold the full doc. To change an "
            "existing object use update_ontology_object (server-side merge) — rebuilding the model from "
            "get_ontology_model summaries DROPS properties/relations/physical columns and will be REJECTED "
            "(destructive overwrite guard). Write-time warnings (e.g. publish would be blocked) are returned "
            "in the response; nothing is silently saved-and-unpublishable."
        ),
        "schema": {
            "model_id": Annotated[int, "The ontology model ID to save"],
            "json_content": Annotated[str, "The full JSON content of the ontology model"],
            "name": Annotated[Optional[str], "Optional new name for the model"],
        },
        "handler": save_ontology_model,
        "readonly": False,
    },
    {
        "name": "activate_ontology_model",
        "action_key": "ontology.activate",
        "label": "激活本体模型",
        "perm_code": "ontology:activate",
        "object_key": "ontology_model",
        "description": (
            "Activate an ontology model. The previous active model will be archived. "
            "Objects will be written to the metadata DB and the knowledge graph rebuilt."
        ),
        "schema": {
            "model_id": Annotated[int, "The ontology model ID to activate"],
        },
        "handler": activate_ontology_model,
        "readonly": False,
    },
    {
        "name": "import_ontology_yaml",
        "action_key": "ontology.import_yaml",
        "label": "导入 Palantir YAML",
        "perm_code": "ontology:import",
        "object_key": "ontology_model",
        "description": (
            "把 Palantir Ontology YAML **文本**导入为**草案**（不激活、不级联），发布是独立一步。"
            "传 content（多文档用 --- 分隔）；带 model_id 则覆盖该模型的草案，不带则新建一个草案模型。"
            "**不接受 dir**（AI 不得读服务器目录）。需要 ontology:import 权限。"
            "想先看会改成什么再导入，用建模页的导入预览（只读，AI 无此工具）。"
        ),
        "schema": {
            "content": Annotated[str, "Palantir Ontology YAML text (multi-doc via ---)"],
            "model_id": Annotated[Optional[int],
                                  "Overwrite the draft of this model; omit to create a new draft model"],
        },
        "handler": import_ontology_yaml,
        "readonly": False,
    },
    {
        "name": "add_ontology_objects",
        "action_key": "ontology.create_object",
        "label": "新增本体对象",
        "perm_code": "ontology:create",
        "object_key": "ontology_model",
        "description": (
            "在本体模型中**新增对象**（只增不删，落草案）。传 model_id 与 objects 数组"
            "（每项含 key/display_name/aliases/description/primary_table/properties）。"
            "新增对象必须绑定物理形状：primary_table 或 execution_dataset 至少一个，否则拒写；"
            "属性的 column 可不填 —— 服务端按该表列元数据的业务描述自动解析（不猜）；"
            "解析不到列或未声明主表时整体拒写并回错误原因。"
            "已存在的同 key 对象不会被覆盖（修改请用 update_ontology_object）。"
            "改动只存**草案**，需 publish_ontology_model 发布后才生效并级联。"
            "不接受数据源参数。"
        ),
        "schema": {
            "model_id": Annotated[int, "目标本体模型 ID"],
            "objects": Annotated[list, "要新增的对象数组（每项含 key/display_name/primary_table/properties 等）"],
        },
        "handler": add_ontology_objects,
        "readonly": False,
    },
    {
        "name": "update_ontology_object",
        "action_key": "ontology.update_object",
        "label": "修改本体对象",
        "perm_code": "ontology:save",
        "object_key": "ontology_model",
        "description": (
            "按 key **局部合并**单个本体对象（只动这一个对象，落草案）。"
            "传 model_id 与 object，**只写要改的字段**：标量（display_name/description/primary_table）、"
            "properties（按业务名合并，未提交的属性/字段保留）、links（按 type→target 合并追加）、aliases/metrics（并集）。"
            "新增属性可不给 column（服务端按列元数据解析业务名）；已有属性的物理列、关系和未提交内容由服务端保留，"
            "**不需要也不要**拿 get_ontology_model 摘要重建整个对象。"
            "新增关系不必（也无法）写 join：服务端按两表同名业务列**确定性**推导单跳 join；"
            "两表有多个同名列时可用 links[].join_on=<目标对象业务属性名> 指名关联键。"
            "推导不出时会回 warnings（该关系不构成跨对象取数链路），不要声称“已关联”而忽略它。"
            "注意：跨跳关系（经中间对象）不是一条关系的 join 能表达的，必须建模中间对象后逐跳建关系。"
            "删除必须显式：remove_properties=[业务名…]、remove_links=[目标对象 key 或 type→target…]。"
            "**这是修改已有对象的唯一正确工具**；改动只存**草案**，需 publish_ontology_model 发布后才生效。"
            "不接受数据源参数。"
        ),
        "schema": {
            "model_id": Annotated[int, "目标本体模型 ID"],
            "object": Annotated[dict, "要改的字段（必含 key）：display_name/description/primary_table/properties/links/aliases/metrics；links[] 可带 join_on=目标对象业务属性名"],
            "remove_properties": Annotated[Optional[list], "要显式删除的属性业务名清单（不传=不删属性）"],
            "remove_links": Annotated[Optional[list], "要显式删除的关系清单（目标对象 key 或 type→target；不传=不删关系）"],
        },
        "handler": update_ontology_object,
        "readonly": False,
    },
    {
        "name": "publish_ontology_model",
        "action_key": "ontology.publish",
        "label": "发布本体草案",
        "perm_code": "ontology:publish",
        "object_key": "ontology_model",
        "description": (
            "发布本体草案（生效 + 级联：重展开对象/重建图谱/同步知识库）。"
            "**发布前必须先用 ask_user 向用户确认**：不带 confirmed=true 调用只会返回"
            "确认提示，拿到用户同意后再带 confirmed=true 重新调用。"
            "需要 ontology:publish 权限。生效版在草案写入后被他人改动时会拒发布（不覆盖他人工作）。"
            "发布前自动留一份快照（回执带 snapshot_id）；留底失败会**阻断本次发布**——"
            "生效版未被改动，修复后重试即可，不要把这种失败说成已发布。"
            "回滚到某份快照需在建模页版本管理里由人完成（AI 无回滚工具）。"
        ),
        "schema": {
            "model_id": Annotated[int, "目标本体模型 ID"],
            "confirmed": Annotated[Optional[bool], "是否已通过 ask_user 得到用户确认；未确认时传 false/省略，不会发布"],
        },
        "handler": publish_ontology_model,
        "readonly": False,
    },
    {
        "name": "save_metric",
        "action_key": "dict.save_metric",
        "label": "保存指标",
        "perm_code": "ontology:save",
        "object_key": "metric",
        "description": (
            "创建/更新**指标字典行**（adh_metrics，指标口径的唯一权威）。传 id 则更新，不传则创建。"
            "新建必填：display_name(业务名)、bound_object_key(归属对象，必须是已激活对象)、"
            "formula(聚合口径，列名只能来自已查到的表结构/对象属性，不得臆造)、"
            "agg_type(sum/count/avg/min/max/custom)。可选：name(英文标识)、unit、description、"
            "aliases、category(业务域分类，如 可观测/客户/案例，默认 业务)、tags(口径标签，如 基础/衍生/复合)。"
            "**局部更新安全合并**：传 id 更新时只传要改的字段即可，省略的字段（含 is_active/aliases/"
            "description/formula/tags/name）一律保留原值，只有显式传 []/\"\" 才清空对应字段。"
            "不接受数据源参数（字典是跨源口径，归属由对象决定）。"
            "category 与 tags 是两个维度：业务域写进 category，基础/衍生/复合这类标签写进 tags，互不混用。"
            "写入后由服务层自动触发异步 KB 同步（窗口合并去重）。"
        ),
        "schema": {
            "display_name": Annotated[Optional[str], "指标业务名（新建必填，如 案例数量；更新省略保持原值）"],
            "bound_object_key": Annotated[Optional[str], "归属对象 key（必须已激活，如 case；新建必填，更新省略保持原值）"],
            "formula": Annotated[Optional[str], "聚合口径（如 COUNT(pc_case.id)），列名需来自工具已返回的结构；新建必填"],
            "agg_type": Annotated[Optional[str], "sum/count/count_distinct/avg/min/max/custom；新建必填"],
            "id": Annotated[Optional[int], "更新已有指标时传其 id；新增不传"],
            "name": Annotated[Optional[str], "英文标识（如 case_count）"],
            "unit": Annotated[Optional[str], "单位（例/人/元）"],
            "description": Annotated[Optional[str], "口径文字说明（更新省略保留原说明）"],
            "aliases": Annotated[Optional[list], "别名清单（同义词；省略保留原别名，显式 [] 才清空）"],
            "category": Annotated[Optional[str], "业务域分类（如 可观测/客户/案例；新建默认 业务）"],
            "tags": Annotated[Optional[list], "口径标签（如 基础/衍生/复合；与业务域分类正交）"],
            "is_active": Annotated[Optional[bool], "true=启用 / false=停用（停用垃圾指标优先用 false，保留历史引用；显式启停需 ontology:publish）。更新省略时保持原 is_active 不变"],
            "publish": Annotated[Optional[bool], "true=启用生效（需 ontology:publish）。新建省略默认未发布(is_active=0)；更新省略保持原 is_active 不变（不会停用生效行）"],
        },
        "handler": save_metric,
        "readonly": False,
    },
    {
        "name": "save_dimension",
        "action_key": "dict.save_dimension",
        "label": "保存维度",
        "perm_code": "ontology:save",
        "object_key": "dimension",
        "description": (
            "创建/更新**维度字典行**（adh_dimensions）。传 id 则更新，不传则创建。"
            "新建必填：display_name(业务名)、bound_object_key(归属对象) 与 property_name（对象属性的**业务中文名**，"
            "如 创建时间，服务端据此解析物理列，物理列不得手敲；更新未传 property_name 时沿用原物理绑定）。"
            "可选：category(时间/属性/状态等)、name_en、aliases、value_labels(枚举码→业务标签)、description。"
            "**局部更新安全合并**：传 id 更新时只传要改的字段，省略的 is_active/aliases/value_labels/description "
            "等一律保留原值，显式传 []/{} 才清空；更新未传 publish/is_active 不会把生效维度停用。"
            "不接受数据源参数；写入后由服务层自动触发异步 KB 同步（窗口合并去重）。"
        ),
        "schema": {
            "display_name": Annotated[Optional[str], "维度业务名（新建必填，如 注册日期；更新省略保持原值）"],
            "bound_object_key": Annotated[Optional[str], "归属对象 key（必须已激活，如 user；新建必填）"],
            "property_name": Annotated[Optional[str], "对象属性的业务中文名（如 创建时间）——服务端据此解析物理列；新建必填，更新省略沿用原绑定"],
            "id": Annotated[Optional[int], "更新已有维度时传其 id；新增不传"],
            "category": Annotated[Optional[str], "分类：时间/属性/状态等（新建默认 属性）"],
            "name_en": Annotated[Optional[str], "英文标识"],
            "aliases": Annotated[Optional[list], "别名清单（同义词；省略保留原别名）"],
            "value_labels": Annotated[Optional[dict], "枚举码→业务标签（省略保留原枚举，绝不写 NULL；显式 {} 才清空）"],
            "description": Annotated[Optional[str], "维度说明（更新省略保留原说明）"],
            "is_active": Annotated[Optional[bool], "true=启用 / false=停用（显式启停需 ontology:publish）。更新省略时保持原 is_active 不变"],
            "publish": Annotated[Optional[bool], "true=启用生效（需 ontology:publish）。新建省略默认未发布(is_active=0)；更新省略保持原 is_active 不变"],
        },
        "handler": save_dimension,
        "readonly": False,
    },
]

READONLY_ANNOTATIONS = {"readOnlyHint": True}


def build_ontology_server(backend: str = "qoder", tool_names=None):
    """构建 ontology 进程内 MCP server.

    tool_names 给定时只注册被选中的工具(AS-BOT 粒度的逐个工具权限控制);
    为空则注册本组全部工具.
    """
    from backend.modules.mind.execution.sdk_tools.compat import make_server, make_tool

    specs = TOOL_SPECS
    if tool_names is not None:
        selected = set(tool_names)
        specs = [s for s in TOOL_SPECS if s["name"] in selected]

    tools = []
    for s in specs:
        annotations = READONLY_ANNOTATIONS if s.get("readonly") else None
        tools.append(
            make_tool(backend, s["name"], s["description"], s["schema"],
                      s["handler"], annotations=annotations)
        )
    return make_server(backend, "datahub_ontology", tools)
