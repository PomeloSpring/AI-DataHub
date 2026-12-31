"""AS-BOT 元数据工具的业务投影：严格按源分域，不返回物理结构。"""
import json

from backend.common.db import execute_query
from backend.modules.mind.execution.sdk_tools import ontology_view as ov
from backend.modules.mind.execution.sdk_tools.catalog_tools import MAX_TOOL_PAYLOAD_CHARS
from backend.modules.mind.execution.sdk_tools.semantic_tools import (
    KEYWORD_REQUIRED_HINT, _prop_view, _public_aliases, _sanitize_dict_desc, build_object_hits,
    fit_metrics_payload, metric_keywords,
)

NAMES = {"search_metadata", "get_table_schema", "list_datasources", "search_ontology", "get_ontology_model",
         "list_ontology_models", "get_metadata_summary", "get_glossary", "get_metrics"}

_MAX_ONTOLOGY_OBJECTS = 20


def _clip_ontology_desc(text, limit: int = 300) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + "…（说明已截断）"


def fit_ontology_payload(out: dict, tool_name: str, layers=None) -> dict:
    """本体发现/下钻的硬预算：先 count 再决定——装得下全给，装不下回预算账单。

    预算阶梯只有一份（ontology_view.fit_ontology_view），这里不另写第二套。
    历史缺陷：旧阶梯「试装 → 撞线 → 静默降档」把用户明确要的状态机砍成
    transitions_count=10，模型既拿不到明细也没有出口再取（会话 1783069459408）。
    """
    return ov.fit_ontology_view(out, MAX_TOOL_PAYLOAD_CHARS, tool_name,
                                rows_key="objects", layers=layers)


def system_scope(ctx) -> bool:
    """系统能力判定（工具授权口径，**能力叠加**而非域互斥）：
    AS-BOT 的生效策略授权了 system 工具组即拥有系统能力面（系统本体/系统工具/系统源），
    业务能力照常叠加（可见域=系统 ∪ 业务，域规则更新：系统域只是权限的一部分）。
    无执行运行时（如设计服务显式传 resource_scope 的调用）一律无系统能力。
    """
    extra = getattr(ctx, "extra", None) or {}
    runtime = extra.get("secure_runtime")
    policy = getattr(runtime, "policy", None)
    if policy is None:
        return False
    from backend.modules.mind.execution.tool_policy import is_system_scope
    return is_system_scope(policy)


def execute(name, args, ctx, resource_scope=None):
    # resource_scope 只由设计服务校验后传入，不从工具 args 接受。
    try:
        result_limit = max(1, min(_MAX_ONTOLOGY_OBJECTS, int(args.get("limit") or 10)))
    except (TypeError, ValueError):
        result_limit = 10
    datasource_id = resource_scope["datasource_id"] if resource_scope else ctx.datasource_id
    system = resource_scope is None and system_scope(ctx)  # 能力叠加：附加系统本体可见
    # 聚合态（全球）会话：datasource_id 合法为 0（=逐站编排），不得硬拒（同 resource_guard 闸门
    # 修复）。此时源本体按「角色授权集内的具体站点」纳入，让发现层(get_metrics 等)能看到各站
    # 源本体对象（如各站 RUM 事件对象），支撑逐站编排；仍只回业务投影、不回物理结构。
    from backend.core.site_service import is_aggregate_site
    aggregate = resource_scope is None and is_aggregate_site(
        (getattr(ctx, "extra", None) or {}).get("site_code") or "")
    # 可见域唯一裁决 = 角色数据源授权集（waker-datasource-domain §1：一个数据源能否被使用，
    # 唯一由用户角色授权决定）。
    #   - 会话站点是**偏好**（不点名时的默认取数范围），不是权限边界。用站点拦目录等于把
    #     「授权集的派生视图」当第二套裁决 —— 旧实现未选源时 src_ids=[0]，角色已授权的业务
    #     本体被整体排除，单站授权用户连「对比两个本体」这类纯读模型的需求都做不了。
    #   - 授权集为空仍 fail-closed；未授权源的本体依旧排除（下面 ∩ 判定），不放大任何权限。
    #   - 设计服务显式传 resource_scope 时尊重其范围（那是它自己校验过的单一范围）。
    if resource_scope:
        src_ids = [int(resource_scope["datasource_id"] or 0)]
    else:
        src_ids = sorted({int(i) for i in (ctx.extra.get("available_datasource_ids") or [])
                          if int(i or 0) > 0})
        # 未过 bind_resources 的调用点（授权集未回填）退回会话绑定源：会话源必然已通过
        # bind_resources 的授权校验，不构成放大；宁可窄不可宽。
        if not src_ids and datasource_id:
            src_ids = [int(datasource_id)]
    src_set = set(src_ids)
    if not system and not datasource_id and not src_ids:
        raise PermissionError("当前角色没有已授权数据源，请先在角色权限中授权数据源")
    # 判别口径用 kind：源本体已退役（合并为 business），只剩 system / business。
    #   - system 本体：仅系统能力(system)时叠加；
    #   - business 本体：模型触达数据源(主源∪deploy_sites) ∩ **角色授权集** 非空才纳入。
    from backend.core.site_service import datasource_name_id_map
    from backend.modules.catalog.services.ontology_service import _model_scope_ids_from_row
    name_id_map = datasource_name_id_map()

    def _model_visible(row) -> bool:
        kind = str(row.get("kind") or "")
        if kind == "system":
            return system
        return bool(_model_scope_ids_from_row(row, name_id_map) & src_set)

    def _scope_note(out):
        """目录口径与默认取数范围口径**分离**：目录按角色授权集（上面 src_ids），
        站点只决定「不点名时默认查哪个站」，不决定「能查什么」。

        历史缺陷（会话 1783069459277）：旧实现把「未选源」当「目录不完整」，给已经能返回
        业务对象的会话刷上“仅系统本体可见，业务本体需…切聚合态才纳入”，模型据此判定业务
        本体不可用、跳过语义层去手写 SQL。目录既然不再受站点影响，incomplete_scope 就不能
        再出现 —— 留着它等于继续教模型「目录不全」，而目录其实是全的。
        """
        out = dict(out or {})
        if aggregate:
            note = ("会话站点为聚合态（全部站点）：目录已按角色授权集纳入业务本体；"
                    "取数请对各站分别带 site/datasource 调用 run_semantic_query 后分站呈现；"
                    "某站在本目录无对象=该站未建模（≠无数据），需先生成/部署业务本体")
        elif datasource_id:
            note = ("会话已选定默认取数范围；目录已按角色授权集纳入业务本体，"
                    "跨站取数请显式带 site/datasource 参数")
        else:
            note = ("会话未选定默认取数范围：目录已按角色授权集纳入业务本体；"
                    "取数请显式带 site/datasource 参数（站点只是默认范围偏好，不限制可查范围）")
        out["note"] = f"{out['note']}；{note}" if out.get("note") else note
        return out

    def _fetch_visible_models(include_draft: bool = False):
        """可见本体模型行：先按授权收口（`_model_visible`），再按**状态档位**分两面。

        - `include_draft=False` = **取数依赖面**（search_ontology / search_metadata / get_metrics
          的对象与字典命中）：只纳入 `status='active'`。草案没过激活校验、未级联到
          `adh_ontology_objects` / bindings / 图谱 / KB，拿它的对象去 `run_semantic_query`
          必然解析失败或算错数，不得进候选（用户口径：草案不能直接做查数检索的依赖）。
        - `include_draft=True` = **盘点/建设面**（list_ontology_models、按 model_id 点读的
          get_ontology_model）：纳入 `status<>'archived'`，并回 `status` / `has_draft`。

        历史缺陷（2026-12-15 用户实测）：清单只回 active，而 `get_metadata_summary` 的计数
        含草案，模型看到「12 vs 9」的差额却没有任何字段解释，只能自己编原因（把 status
        过滤猜成「会话没绑数据源」）；并且 AS-BOT 自己 `save_ontology_draft` 落的草案在清单里
        凭空消失，既不能继续迭代也无法提醒用户发布 —— 这是空承诺，不是隔离。
        """
        status_sql = (" WHERE status <> 'archived'" if include_draft
                      else " WHERE status = 'active'")
        all_rows = execute_query(
            "SELECT id,name,status,kind,datasource_id,deploy_sites,json_content,object_count,"
            "(draft_json_content IS NOT NULL AND draft_json_content <> '') AS has_draft "
            f"FROM adh_ontology_models{status_sql} ORDER BY id")
        return [r for r in (all_rows or []) if _model_visible(r)]

    def _draft_inventory() -> dict:
        """草案盘点（只查小字段，不拉 json_content）：给取数依赖面一句可诊断说明。

        没有它，「检索 0 命中」和「有草案未发布所以检索不到」在模型眼里是同一件事——
        前者该补建模，后者该发布，指错方向就是白跑一轮（no-silent-degradation §2：
        透明回退要可诊断）。可见域与 `_fetch_visible_models` 同口径（授权收口）。
        """
        rows = execute_query(
            "SELECT id,name,status,kind,datasource_id,deploy_sites,"
            "(draft_json_content IS NOT NULL AND draft_json_content <> '') AS has_draft "
            "FROM adh_ontology_models WHERE status <> 'archived' ORDER BY id") or []
        drafts, pending = [], []
        for r in rows:
            if not _model_visible(r):
                continue
            item = {"id": r["id"], "name": r.get("name")}
            if str(r.get("status") or "") == "active":
                if ov.truthy(r.get("has_draft")):
                    pending.append(item)
            else:
                drafts.append(item)
        return {"draft_models": drafts, "pending_draft_models": pending}

    def _draft_brief(items, cap: int = 5) -> str:
        """草案清单压成一句人话（只回业务名+model_id，不带物理标识）。"""
        shown = items[:cap]
        names = "、".join(f"{m.get('name')}(model_id={m['id']})" for m in shown)
        if len(items) > cap:
            names += f" 等 {len(items)} 个"
        return names

    if name == "get_glossary":
        from backend.modules.mind.rag import terminology_manager
        rows = terminology_manager.get_all_terms(datasource_id)  # 已按 is_active=1 加载
        keyword = str(args.get("keywords") or args.get("keyword") or "").strip()

        def _term_hit(r):
            if int(r.get("datasource_id") or 0) not in (0, datasource_id):
                return False
            if not keyword:
                return True
            hay = f"{r.get('term_cn') or ''} {r.get('term_en') or ''} {r.get('term_aliases') or ''}"
            return keyword in hay

        terms = [{"id": r.get("id"), "name": r.get("term_cn"), "term_cn": r.get("term_cn"),
                  "aliases": r.get("term_aliases"), "description": r.get("description")}
                 for r in rows if _term_hit(r)]
        return {"items": terms[:50], "total": min(len(terms), 50)}
    if name == "list_datasources":
        out = []
        if system:
            out.append({"name": "系统元数据"})  # 系统能力附加面
        # 返回授权集(用户角色授权)内全部候选源的业务名+方言（不含 id，守 §7），供 LLM 按名选源。
        ids = [int(i) for i in (ctx.extra.get("available_datasource_ids") or [])]
        if ids:
            marks = ",".join(["%s"] * len(ids))
            rows = execute_query(f"SELECT name, db_type FROM adh_datasources WHERE id IN ({marks}) ORDER BY name", tuple(ids))
            out.extend({"name": r.get("name"), "db_type": r.get("db_type")} for r in rows)
        return {"datasources": out}
    if name == "get_metadata_summary":
        # 口径分裂是本次缺陷的正身：一个数含草案、一个清单不含，模型只能猜。
        # 这里把三档拆开回，并写明「只有 active 才是取数目录口径」。
        rows_all = _fetch_visible_models(include_draft=True)
        active_rows = [r for r in rows_all if str(r.get("status") or "") == "active"]
        draft_rows = [r for r in rows_all if str(r.get("status") or "") != "active"]
        pending_rows = [r for r in active_rows if ov.truthy(r.get("has_draft"))]
        return _scope_note({
            "ontology_models": len(rows_all),
            "active_ontology_models": len(active_rows),
            "draft_ontology_models": len(draft_rows),
            "models_with_pending_draft": len(pending_rows),
            "ontology_status_note": (
                "active=已发布生效，只有这一档可作取数/检索依赖；draft=未发布草案，"
                "可用 list_ontology_models/get_ontology_model 读但不参与取数；"
                "models_with_pending_draft=生效模型上还有未发布改动（读接口回的是发布版）。"
                "ontology_models 是总数，别当已建模规模；要发布用 publish_ontology_model。"),
        })
    if name == "get_metrics":
        # keyword 必填（2026-11-19 拍板）：空关键词=整层字典一次下发（会话 1783069459335 实测
        # 29 对象 / 180 指标 / 230 维度 = 63,226 字符），被运行时判「输出过大」截断成文件指针，
        # 模型拿到的是半本目录。拦在取本体清单与字典之前：空关键词不发任何 SQL，文案与字典层同源。
        keywords = metric_keywords(args)
        object_arg = str(args.get("object") or args.get("object_key") or "").strip()
        if not keywords and not object_arg:
            raise PermissionError(KEYWORD_REQUIRED_HINT)
    if name == "get_table_schema":
        # 工具语义是「查某张物理表的结构」，业务本体投影里**没有物理表结构可给**。
        # 历史缺陷（会话 1783069459411）：旧实现把 table_name 当关键词去找本体对象，返回
        # {"objects":[], "view":"business_ontology"} —— 工具名与返回完全不匹配，模型据此
        # 认定「元数据工具不可用」。这里显式说明通道口径并指路，不静默回空
        # （no-silent-degradation §1：做不到要让人看见，不是伪装成「查不到」）。
        return {
            "table_name": str(args.get("table_name") or ""),
            "physical_schema_available": False,
            "view": "business_ontology_projection",
            "error": ("当前 AS-BOT 未获物理元数据通道（既未授权 execute_sql 也未授权 system 工具组），"
                      "本工具按业务本体投影返回，**没有物理表/列结构可给**——这不是「表不存在」。"),
            "how_to": ("要看业务对象的属性/关系：用 search_ontology(keyword=业务词) 定位对象，"
                       "再 get_ontology_model(model_id=..., object_key=...) 下钻；"
                       "要读真实表/列结构，需由具备系统能力面（system 工具组）或 execute_sql "
                       "授权的 AS-BOT 调用本工具。"),
            "objects": [],
        }
    requested = int(args.get("model_id") or 0)
    # 状态档位：清单面 + 按 id 点读可读草案（建设者必须知道哪些已生效、哪些还是草案）；
    # 其余面（对象发现、字典命中）一律只认 active —— 草案不做查数检索的依赖。
    can_read_draft = (name == "list_ontology_models"
                      or (name == "get_ontology_model" and bool(requested)))
    rows = _fetch_visible_models(include_draft=can_read_draft)
    if requested:
        rows = [r for r in rows if r["id"] == requested]
        if not rows:
            raise PermissionError("模型不存在或不在当前 AS-BOT 资源域")
    if name == "get_metrics":
        # 字典(adh_metrics/adh_dimensions)可能存为全局 datasource_id=0; 与语义层编译/取数
        # (planner/mdl_compiler 的 `datasource_id=%s OR datasource_id=0`)保持同一作用域口径,
        # 否则发现层(get_metrics)会误报空目录而取数层其实能解析。业务归属仍由 allowed_keys
        # (授权集内生效本体模型的对象键) 收口, 不放宽到跨模型对象。
        # 系统对象的字典行同在 ds=0 全局口径内，叠加可见后统一条件即可覆盖。
        # 作用域必须跟 src_ids（角色授权集）走而不是会话源：目录已按授权集纳入，字典若仍按
        # 会话源查，会出现「模型可见但指标/维度为空」的半截目录（历史缺陷同源）。
        if src_ids:
            dict_condition = f"(datasource_id IN ({','.join(['%s'] * len(src_ids))}) OR datasource_id = 0)"
            dict_params = tuple(src_ids)
        else:
            dict_condition = "datasource_id = 0"
            dict_params = ()
        allowed_keys = set()
        for row in rows:
            doc = json.loads(row["json_content"]) if isinstance(row["json_content"], str) else row["json_content"]
            allowed_keys.update(o.get("key") for o in (doc or {}).get("objects", []))
        # ── 两档语义（发现层不再整对象全量下发）────────────────────────
        # L1 keyword → 条目级检索（BM25 + 子串加权），只回命中条目 + 每对象全量计数；
        # L2 object  → 该对象全量口径（显式下钻出口）。
        # 两个历史缺陷被这一改动同时堵住：① 子集冒充全量（会话 1783069459337：只回名称含
        # “订单”的 3 个维度，模型断言对象没有「接单技工所」）；② 泛词整对象补全
        # （会话 1783069459352：15 对象 = 70,598 字符被运行时截断成读不回来的文件指针）。
        # *_total 让模型看见“还有哪些没下发”，object 下钻让它能自己取全。
        object_want = object_arg
        loaded: list[dict] = []
        for table, fields, kind in (("adh_metrics", "name,name_en,aliases,description,unit", "metric"),
                                    ("adh_dimensions", "name,name_en,aliases,description,value_labels,category", "dimension")):
            for entry in execute_query(
                    f"SELECT bound_object_key,{fields} FROM {table} WHERE {dict_condition} AND is_active=1",
                    dict_params):
                key = entry.pop("bound_object_key", None)
                if key not in allowed_keys:
                    continue
                for field in ("aliases", "value_labels"):
                    if isinstance(entry.get(field), str):
                        entry[field] = json.loads(entry[field])
                # 字典口径脱敏：description 可能含物理列引用（护栏 §7）
                if entry.get("description"):
                    entry["description"] = _sanitize_dict_desc(entry["description"])
                if kind == "dimension":
                    entry["enum"] = entry.pop("value_labels", None) or {}
                    entry["is_time"] = entry.pop("category", "") == "时间"
                loaded.append({"object": key, "kind": kind, **entry})

        totals: dict[str, dict] = {}
        for r in loaded:
            bucket = totals.setdefault(r["object"], {"metric_total": 0, "dimension_total": 0})
            bucket["metric_total" if r["kind"] == "metric" else "dimension_total"] += 1

        def _obj_row(key: str, picked: list) -> dict:
            return {"object": key,
                    "metrics": [x for x in picked if x["kind"] == "metric"],
                    "dimensions": [x for x in picked if x["kind"] == "dimension"],
                    **totals.get(key, {})}

        if object_want:
            if object_want not in allowed_keys:
                raise PermissionError(
                    f"对象 {object_want} 不在当前 AS-BOT 资源域（可用 keyword 检索确认对象名）")
            picked = [r for r in loaded if r["object"] == object_want]
            if not picked:
                raise PermissionError(
                    f"对象 {object_want} 下没有已登记且有业务名的指标/维度（先确认字段已建模）")
            out = {"objects": [_obj_row(object_want, picked)], "total": 1,
                   "keywords": keywords, "mode": "object_full"}
            out["keyword_note"] = "object 模式：返回该对象的**全量**指标/维度（不是子集）。"
            return fit_metrics_payload(_scope_note(out))

        from backend.modules.mind.rag import dict_index
        try:
            top_k = max(5, min(30, int(args.get("top_k") or 8)))
        except (TypeError, ValueError):
            top_k = 8
        ranked = dict_index.rank(loaded, keywords, top_k=top_k)
        objects: dict[str, dict] = {}
        for hit in ranked["hits"]:
            row = loaded[hit["idx"]]
            entry = {k: v for k, v in row.items() if k not in ("object", "kind")}
            entry["matched_by_keyword"] = True
            entry["match"] = hit["match"]
            entry["score"] = hit["score"]
            target = objects.setdefault(row["object"], {
                "object": row["object"], "metrics": [], "dimensions": [],
                **totals.get(row["object"], {})})
            target["metrics" if row["kind"] == "metric" else "dimensions"].append(entry)
        out = {
            "objects": list(objects.values()),
            "total": len(objects),
            "keywords": keywords,
            "search": {"engine": ranked["engine"], "top_k": top_k,
                       "matched_total": ranked["matched_total"],
                       "truncated": ranked["truncated"],
                       "entries_total": ranked["entries_total"]},
        }
        out["keyword_note"] = (
            "只回命中条目（BM25+子串排序取前 {n} 条），不是对象全量；每个对象带 "
            "metric_total/dimension_total（该对象一共多少条），truncated=true 表示还有命中未下发。"
            "要看某对象全量：get_metrics(object=\"<object>\")；要换角度再排：调整 keyword 或 top_k。"
            "未出现的对象=名称/英文名/别名/枚举业务名不含这些词，不代表平台没有该口径。").format(n=top_k)
        # 对象级命中（对象名/别名/描述）+ 跨对象可执行写法。字典行检索看不到本体对象自身
        # 的业务名（如「第三方集成」→ isv），也没有跨对象链路的提示——这两件缺失会让模型
        # 只看到部分对象的同名字段就反问口径（2026-11-26 联耀「第三方集成用户类型」实测）。
        doc_objects: list[dict] = []
        for row in rows:
            doc = row["json_content"]
            if isinstance(doc, str):
                doc = json.loads(doc)
            for obj in (doc or {}).get("objects", []):
                if not obj.get("key"):
                    continue
                doc_objects.append({
                    "key": obj.get("key"),
                    "display_name": obj.get("display_name") or "",
                    "aliases": obj.get("aliases") or [],
                    "description": obj.get("description") or "",
                    "links": obj.get("links") or [],
                })
        obj_hits = build_object_hits(keywords, doc_objects, loaded)
        if obj_hits:
            out["object_hits"] = obj_hits
            out["object_hits_note"] = (
                "object_hits = 对象名/别名/描述命中的本体对象（不一定命中字典条目）："
                "cross_object 给出该对象 ≤2 跳关联对象上与本问题相关的维度/指标，按「对象key.名称」"
                "跨对象引用，语义层按本体 links 自动 JOIN（最多 2 跳）——主对象上没有该字段时用这些写法，"
                "不得改用裸 SQL，也不得静默丢掉该维度。")
            # 前移到 objects 之前：**展示链路**按前缀截断（stream_utils 的展示上限，
            # get_metrics 走默认 2000 字符），提示落在末尾的话时间线/历史回放里根本看不见
            # ——「存了但不可诊断」。模型侧的超大输出不是前缀截断，而是运行时整份落盘换
            # 文件指针，那一条靠 fit_metrics_payload 的预算兜住，顺序救不了。
            ordered: dict = {}
            for k, v in out.items():
                if k == "objects":
                    ordered["object_hits"] = out["object_hits"]
                    ordered["object_hits_note"] = out["object_hits_note"]
                if k not in ("object_hits", "object_hits_note"):
                    ordered[k] = v
            out = ordered
        return fit_metrics_payload(_scope_note(out))
    models, candidates = [], []
    keyword = str(args.get("query") or args.get("keyword") or args.get("table_name") or "").strip().lower()
    object_key_want = str(args.get("object_key") or args.get("key") or "").strip()
    # 动态行为层只对本体读接口下发：search_metadata 的语义是「找物理表对应的业务对象」，
    # 给它挂行为层既没用又白吃预算。
    want_dynamic = name in ("search_ontology", "get_ontology_model")
    # 模型级 / 场景下钻只在 get_ontology_model 上提供（语义清晰：已指定 model_id）；
    # search_ontology 是发现面，给模型级全量会撞预算，模型应先定位模型再下钻。
    is_model_tool = name == "get_ontology_model"
    include_model_level = is_model_tool and ov.truthy(args.get("include_model_level"))
    scenario_key_want = str(args.get("scenario_key") or "").strip() if is_model_tool else ""
    # layers 只作用于对象级层；未知层名直接拒（静默忽略会把「少个 s」变成假事实）
    if "layers" in args and args.get("layers") not in (None, "", []):
        if name not in ("search_ontology", "get_ontology_model"):
            raise PermissionError(f"{name} 不接受 layers（该面没有对象级层可筛选）")
        try:
            layers = ov.normalize_layers(args.get("layers"))
        except ValueError as e:
            raise PermissionError(str(e))
    else:
        layers = []
    # 摘要面没有对象级层：传了 layers 却没 object_key = 静默无效果，必须拒
    if layers and not object_key_want:
        raise PermissionError("layers 只在下钻面生效：请同时传 object_key=<对象 key>")

    def _doc_of(row) -> dict:
        doc = row["json_content"]
        if isinstance(doc, str):
            doc = json.loads(doc)
        return doc or {}

    if scenario_key_want:
        # 场景不归属任何对象（uses_objects 只是引用），模型级压缩档拿不到 flow 全文，
        # 没有这个下钻出口模型就会回到「只看得到标题、自己编步骤顺序」的老路。
        if layers:
            raise PermissionError("layers 只筛选对象级层，与 scenario_key 互斥："
                                  "要单个场景的步骤顺序请去掉 layers")
        found = []
        for row in rows:
            doc = _doc_of(row)
            sv = ov.scenario_by_key(doc, scenario_key_want, ov.label_maps(doc))
            if sv:
                found.append({"model_id": row["id"], "model_name": row.get("name"), **sv})
        if not found:
            raise PermissionError(
                f"场景 {scenario_key_want} 不在当前 AS-BOT 资源域的本体中"
                "（先传 include_model_level=true 看 scenarios[].key 清单）")
        return fit_ontology_payload(_scope_note({
            "scenarios": found,
            "scenario_key": scenario_key_want,
            "view": "business_ontology_scenario",
            "note": ("场景任务流：flow[].order 是执行顺序；flow[].channel 标明该步谁能做——"
                     "ai=AS-BOT 可直调，human=必须人去界面完成，"
                     "business_process=业务过程描述（AI 不可执行）。"
                     "**不得自行编造步骤顺序，也不得声称已完成 human 步骤**；"
                     "gated_by 是约束该步的规则 key，规则正文按 object_key 下钻取回。"),
        }), name)

    ml_counts: dict = {}
    for row in rows:
        doc = _doc_of(row)
        # maps/index 是 O(doc) 的反查表：只有要下发动态层才值得算
        maps = ov.label_maps(doc) if want_dynamic else {}
        index = ov.rule_index(doc) if want_dynamic else {}
        if want_dynamic:
            for k, v in ov.model_level_counts(doc).items():
                ml_counts[k] = int(ml_counts.get(k, 0)) + int(v)
        models.append({"id": row["id"], "name": row["name"], "status": row["status"],
                       "object_count": int(row.get("object_count") or 0),
                       "has_draft": ov.truthy(row.get("has_draft"))})
        for obj in doc.get("objects", []):
            display = obj.get("display_name") or obj.get("label")
            if not display:
                continue
            raw_props = obj.get("properties") or []
            raw_desc = str(obj.get("description") or "").strip()
            view = {"object_key": obj.get("key"), "name": display,
                    "aliases": _public_aliases(obj.get("aliases"), obj.get("primary_table")),
                    "description": _clip_ontology_desc(raw_desc),
                    "property_count": len(raw_props)}
            if len(raw_desc) > 300:
                view["description_truncated"] = True
            if object_key_want:
                hit = str(view.get("object_key") or "") == object_key_want
            else:
                # 命中面只放业务名/别名/描述/属性业务名（物理列名不得进匹配面，护栏 §7）
                hay = json.dumps({"name": display, "aliases": _public_aliases(obj.get("aliases")),
                                  "description": obj.get("description") or "",
                                  "properties": [p.get("name") or p.get("display_name")
                                                 for p in raw_props]}, ensure_ascii=False).lower()
                hit = (not keyword) or keyword in hay
            if hit:
                candidates.append((view, raw_props, obj, doc, maps, index))
    # 发现面只回对象摘要；属性是明细，必须显式传 object_key 下钻。
    # 旧实现把 50 个对象 × 全部属性一次展开，直接撞穿运行时输出上限。
    expand = bool(object_key_want)
    objects = []
    candidate_limit = result_limit if name in ("search_metadata", "search_ontology") else 50
    dict_names_by_obj: dict = {}
    if want_dynamic and name in ("search_ontology", "get_ontology_model"):
        okeys = sorted({str(obj.get("key") or "") for _, _, obj, _, _, _ in candidates[:candidate_limit]
                        if obj.get("key")})
        if okeys:
            try:
                marks = ",".join(["%s"] * len(okeys))
                for r in execute_query(
                        f"SELECT bound_object_key, name, name_en FROM adh_metrics "
                        f"WHERE is_active=1 AND bound_object_key IN ({marks})",
                        tuple(okeys)) or []:
                    bucket = dict_names_by_obj.setdefault(str(r.get("bound_object_key") or ""), set())
                    for k in ("name", "name_en"):
                        v = str(r.get(k) or "").strip()
                        if v:
                            bucket.add(v)
            except Exception:  # noqa: BLE001 — 增强查询失败不毁读接口主结果
                dict_names_by_obj = {}
    for view, raw_props, obj, doc, maps, index in candidates[:candidate_limit]:
        dm_names = dict_names_by_obj.get(str(obj.get("key") or ""), set())
        if want_dynamic:
            # 关系与动态层计数：摘要面必须给（**0 也给**），否则模型把「本次没下发」当「本体没登记」
            view["link_count"] = len([l for l in (obj.get("links") or []) if isinstance(l, dict)])
            view.update(ov.object_dynamic_counts(obj, doc, index))
            view.update(ov.object_extra_view(obj, dict_metric_names=dm_names))
        if expand:
            props = [v for v in (_prop_view(p) for p in raw_props) if v]
            view["properties"] = props
            if raw_props and not props:
                # 登记了属性却投影不出业务名 = 建模数据缺业务名，必须显式暴露，不得伪装成“无字段”
                view["properties_note"] = "该对象已登记属性但缺失业务名，无法投影；不得据此认为对象没有字段"
            if want_dynamic:
                links = ov.object_links(obj, maps)
                if links:
                    view["links"] = links
                dyn = ov.object_dynamic_view(obj, doc, maps, index, dict_metric_names=dm_names)
                if dyn:
                    view.update(dyn)
                view["dynamic_note"] = ov.dynamic_note(True, ml_counts, include_model_level,
                                                       can_model_level=is_model_tool)
        else:
            view["properties_note"] = (f"属性未展开（已登记 {len(raw_props)} 个）；"
                                       "需要字段清单时传 object_key=该对象 key 重新调用")
        objects.append(view)
    if name == "list_ontology_models":
        # 盘点面：哪些已生效、哪些还是草案、哪些生效模型有未发布改动 —— 一次看全，
        # 否则“开发完但不知道发布状态”只能去建模页人肉对。
        draft_items = [m for m in models if str(m.get("status") or "") != "active"]
        pending_items = [m for m in models if str(m.get("status") or "") == "active" and m.get("has_draft")]
        out = {
            "models": models,
            "summary": {"active": len(models) - len(draft_items), "draft": len(draft_items),
                        "with_pending_draft": len(pending_items)},
            "status_note": ("status=active 已发布生效，可作取数/检索依赖；status=draft 是未发布草案，"
                            "**不参与** run_semantic_query/图谱/知识库，不能当已建模成果；"
                            "has_draft=true 表示该生效模型还有未发布改动（本清单与对象详情读到的都是发布版）。"),
        }
        if draft_items:
            out["draft_next_step"] = ("继续迭代草案：get_ontology_model(model_id=...) 读正文，"
                                      "add_ontology_objects / update_ontology_object 局部改（仍只落草案），"
                                      "发布用 publish_ontology_model（需 ontology:publish 码）。")
        return fit_ontology_payload(_scope_note(out), name, layers)
    out = {
        "objects": objects, "models": models if requested else [],
        "view": "business_ontology",
        "physical_metadata_available": False,
        "notice": ("仅提供已授权的业务本体摘要；属性需传 object_key 下钻，不提供物理表结构"
                   "（本 AS-BOT 走业务投影通道——物理表/列名按护栏 §7 不进匹配面）"),
    }
    # 取数依赖面只覆盖 active，但必须把“没覆盖的那部分”告知（否则 0 命中被当成没建模）
    if name in ("search_ontology", "search_metadata"):
        inv = _draft_inventory()
        if inv["draft_models"] or inv["pending_draft_models"]:
            parts = []
            if inv["draft_models"]:
                parts.append(f"未发布草案 {_draft_brief(inv['draft_models'])}")
            if inv["pending_draft_models"]:
                parts.append(f"有未发布改动的生效模型 {_draft_brief(inv['pending_draft_models'])}")
            out["draft_note"] = ("本检索只覆盖已发布(active)本体对象，以下未发布内容**不参与**检索与取数："
                                 + "；".join(parts)
                                 + "。所以命中 0 不等于平台没建模：要读草案用 get_ontology_model，"
                                   "要让它生效用 publish_ontology_model（发布后才进对象表/绑定/图谱/KB）。")
    if is_model_tool and len(rows) == 1:
        r0 = rows[0]
        if str(r0.get("status") or "") != "active":
            out["draft_note"] = ("该模型是未发布草案（status=draft）：可读、可继续改，但**不可**作为取数/检索依赖"
                                 "（未级联到对象表/绑定/图谱/知识库）；发布用 publish_ontology_model。")
        elif ov.truthy(r0.get("has_draft")):
            out["pending_draft_note"] = ("该生效模型存在未发布草案：本详情返回的是**发布版**内容，"
                                         "草案里的改动需 publish 后才可见/可取数。")
    if want_dynamic:
        out["dynamic_note"] = ov.dynamic_note(expand, ml_counts, include_model_level,
                                              can_model_level=is_model_tool)
    if include_model_level:
        levels = []
        for row in rows:
            # object_key 一起传下去：全量场景的 flow 骨架实测 15,423 字符（预算 15,000），
            # 不收窄就只剩标题——收窄到该对象相关的场景才装得下真 flow 骨架。
            ml = ov.model_level_view(_doc_of(row), object_key_want)
            if ml:
                levels.append({"model_id": row["id"], "model_name": row.get("name"), **ml})
        if levels:
            out["model_level"] = levels[0] if len(levels) == 1 else levels
        else:
            out["model_level_note"] = "该模型没有顶层规则/场景任务流/权限原则（不是未下发）。"
    elif ml_counts and want_dynamic:
        out["model_level_counts"] = ml_counts
    return fit_ontology_payload(_scope_note(out), name, layers)
