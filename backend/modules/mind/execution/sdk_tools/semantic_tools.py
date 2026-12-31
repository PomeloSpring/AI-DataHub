"""semantic 工具组 — 业务语义增强(get_metrics / get_glossary / query_by_tags / knowledge_search).

handler 为 SDK 无关的纯函数,由 build_semantic_server(backend) 包装。
"""

import asyncio
import json
import logging
import re
import time
from typing import Annotated, Optional

from backend.modules.mind.execution.sdk_tools.catalog_tools import (
    MAX_TOOL_PAYLOAD_CHARS, _text, enforce_payload_budget, payload_chars,
)

logger = logging.getLogger(__name__)


# ── 字典口径 description 脱敏（护栏 §7：物理字段名不得暴露给 LLM/前端）────────
# 历史缺陷：adh_metrics/adh_dimensions 的 description 列含物理列引用
# （如 "排除已删除记录(del_flag=0)"、"物理列为 create_time"、"业务别名: total_cases"）
# 直接下发 → 会话侧栏「命中的字典口径」卡片渲染出物理列名。
# 正确口径：description 是「文字性口径说明」，物理列引用应剥离；
# 别名已由结构化 aliases 字段承载，description 里重复列出不需要。
_PHYSICAL_REF_PATTERNS: tuple[re.Pattern, ...] = (
    # "物理列为 xxx" / "物理列: xxx" / "对应物理列 xxx" — 整句删除（含前导逗号/句号）
    re.compile(r"[,，.。]?\s*(?:对应)?物理列[名]?(?:为|是|:|：)\s*\w+"),
    # 括号内含 SQL 赋值/比较的 snake_case 标识符: (del_flag=0), (is_deleted != 1)
    re.compile(r"[,，]?\s*\([a-z_]\w*\s*(?:[=<>!]+|IN|LIKE)\s*[^)]+\)", re.IGNORECASE),
    # "业务别名: xxx / yyy" — 已由 aliases 字段承载，删除该子句（含前导逗号/句号）
    re.compile(r"[,，.。]?\s*业务别名[:：]?\s*[^。，,]+"),
    # "snake_case 口径：..." — 物理列枚举解释（如 "source_type 口径：0=案例、1=订单"）
    re.compile(r"[,，.。;；]?\s*[a-z][a-z_]{2,}\s+口径[:：][^。；]+"),
    # "口径来源：..." — 技术溯源注释（如 "口径来源：集成-记录表 app_code 与…同义"）
    re.compile(r"[,，.。;；]?\s*口径来源[:：][^。]+"),
)


def _sanitize_dict_desc(text: str) -> str:
    """剥离字典 description 中的物理列引用（护栏 §7 + ontology-modeling §3）。"""
    if not text:
        return ""
    out = text
    for pat in _PHYSICAL_REF_PATTERNS:
        out = pat.sub("", out)
    # 清理残留的多余标点和空格（保留句末句号，只剥因删除产生的悬挂标点）
    out = re.sub(r"[,，]{2,}", "，", out)
    out = re.sub(r"[,，;；]\s*$", "", out)
    out = re.sub(r"^[,，.。;；\s]+", "", out)
    return out

#: 多问法并发上限：每路检索会 spawn 一个 qmind CLI(node) 子进程，不封顶会在
#: 共享宿主上把内存打满；4 路已足以把“N 问串行”压成“~N/4 轮”。
_MAX_CONCURRENT_RETRIEVE = 4


#: snake_case 纯小写标识符 = 物理表/列名（如 t_order_records、t_user_customer）
_PHYSICAL_ALIAS_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")


def _public_aliases(aliases, physical: str = "") -> list[str]:
    """对象别名的对 LLM 投影：剥除物理表/列名（护栏 §7）。

    建模时常把 primary_table 写进 aliases（如 t_order_records），它本身就是
    physical_table，不得随对象摘要下发给 LLM/前端。
    """
    out: list[str] = []
    items = aliases
    if isinstance(items, str):
        # 表里 aliases 可能是 JSON 字符串（"[\"a\",\"b\"]"）或逗号串；
        # 直接迭代字符串会逐字符拆成单个字母，必须归一为列表。
        raw = items.strip()
        try:
            loaded = json.loads(raw)
            items = loaded if isinstance(loaded, list) else [raw]
        except (ValueError, TypeError):
            items = [p for p in re.split(r"[,，;；]", raw) if p.strip()]
    elif items is None:
        items = []
    phys = str(physical or "").strip().lower()
    for a in items:
        s = str(a or "").strip()
        if not s:
            continue
        if phys and s.lower() == phys:
            continue
        if _PHYSICAL_ALIAS_RE.match(s):
            continue
        out.append(s)
    return out


def _prop_view(prop) -> dict | None:
    """本体对象属性的**业务投影**（护栏 §7：物理列名一律剥离）。

    canonical doc 的属性业务名键是 `name`（历史/导入数据可能用 `display_name`，
    两者都要认）。历史缺陷（会话 1783069459337）：投影只认 `display_name`，
    而实际 100% 是 `name` → 每个对象的 properties 都被过滤成空数组，
    模型据此反复断言“Order 属性登记为空、订单没有接单方字段”，
    本体建得再全也永远查不出来。属性缺失必须显式可见，不能伪装成“没有属性”。
    """
    if not isinstance(prop, dict):
        return None
    label = str(prop.get("name") or prop.get("display_name") or prop.get("business_desc") or "").strip()
    if not label:
        return None
    out: dict = {"name": label}
    if prop.get("type"):
        out["type"] = str(prop["type"])
    if prop.get("is_key"):
        out["is_key"] = True
    enum = prop.get("enum")
    if enum:
        out["enum"] = enum
    desc = _sanitize_dict_desc(str(prop.get("description") or ""))
    if len(desc) > 240:
        desc = desc[:240].rstrip() + "…（说明已截断）"
        out["description_truncated"] = True
    if desc:
        out["description"] = desc
    enum = prop.get("enum")
    if isinstance(enum, dict) and len(enum) > 50:
        out["enum"] = dict(list(enum.items())[:50])
        out["enum_truncated"] = True
    elif isinstance(enum, list) and len(enum) > 50:
        out["enum"] = enum[:50]
        out["enum_truncated"] = True
    return out


# ── 工具 handler(SDK 无关) ─────────────────────────────────────

async def get_metrics(args):
    """对象级语义目录：L1 按 keyword 做条目级检索（topK + 每对象计数），L2 按 object 下钻取全量。

    只暴露字典层信息(name/aliases/unit/枚举标签), 不回显 target_table 等物理细节。
    `keyword` 与 `object` 至少传其一：已知对象 `object` 一次拿全该对象字典指标/维度。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    try:
        from backend.semantics.mdl_compiler import (
            _get_dimensions, _get_metrics, active_binding_tables, binding_scope_for, dict_unavailable_reason,
        )

        ds_id = (ctx.datasource_id if ctx else 0) or 0
        # fail-loud: 业务会话未确定数据源时不得回空目录假成功(系统域 ds=0 是合法系统域, 不拦)。
        # 但聚合态（全球）会话 ds=0 是合法口径：指标/维度字典全局共享（adh_metrics/dimensions
        # 均 datasource_id=0），按 ds=0 加载正是全球语义层的正确目录，不得回"请先选会话源"
        # 死胡同（历史缺陷：聚合态站点下连合法指标名都查不出，逐站编排无从开始）。
        from backend.modules.mind.execution.sdk_tools.scoped_metadata import system_scope
        if not ds_id and ctx is not None and not system_scope(ctx):
            from backend.core.site_service import is_aggregate_site
            if not is_aggregate_site((getattr(ctx, "extra", None) or {}).get("site_code") or ""):
                return _text({"error": "当前会话未确定数据源，无法加载语义目录；请先在会话中选择一个已授权数据源后重试。"},
                             is_error=True)
        keywords = metric_keywords(args)
        object_arg = str(args.get("object") or args.get("object_key") or "").strip()
        if not keywords and not object_arg:
            # 空关键词=整层字典（见 KEYWORD_REQUIRED_HINT 的历史缺陷说明）：显式拒，不静默回全量
            return _text({"error": KEYWORD_REQUIRED_HINT}, is_error=True)
        metrics = await asyncio.to_thread(_get_metrics, ds_id)
        dims = await asyncio.to_thread(_get_dimensions, ds_id)
        # 目录层（bound_object_key）与编译层（target_table=物理表）必须同一口径：
        # 拿不到绑定表集合时只做空值裁决，不拿“查不到”当“不可用”
        try:
            all_tables, tables_by_object = await asyncio.to_thread(active_binding_tables)
        except Exception as bind_err:  # noqa: BLE001
            logger.warning("[get_metrics] 部署绑定表集合加载失败（仅做空值裁决）: %s", bind_err)
            all_tables, tables_by_object = set(), {}
        blocked: list[dict] = []

        # 两档语义（与生产路径 scoped_metadata.get_metrics 同口径）：
        #   L1 keyword → 条目级 BM25/子串排序取 topK，只回命中条目 + 每对象全量计数；
        #   L2 object  → 该对象全量（显式下钻）。
        # 两个历史缺陷：子集冒充全量（1783069459337）与泛词整对象补全被截断（1783069459352）。
        rows_all: list[dict] = []
        for m in metrics:
            rows_all.append({**m, "kind": "metric", "object": m.get("bound_object_key") or ""})
        for d in dims:
            rows_all.append({**d, "kind": "dimension", "object": d.get("bound_object_key") or ""})
        totals: dict[str, dict] = {}
        for r in rows_all:
            b = totals.setdefault(r["object"], {"metric_total": 0, "dimension_total": 0})
            b["metric_total" if r["kind"] == "metric" else "dimension_total"] += 1

        object_want = object_arg
        try:
            top_k = max(5, min(30, int(args.get("top_k") or 8)))
        except (TypeError, ValueError):
            top_k = 8
        if object_want:
            picked_rows = [r for r in rows_all if r["object"] == object_want]
            if not picked_rows:
                return _text({"error": f"对象 {object_want} 下没有已登记的指标/维度；"
                                       "先用 keyword 检索确认对象名。"}, is_error=True)
            search_meta = {"engine": "object", "top_k": top_k,
                           "matched_total": len(picked_rows), "truncated": False}
            mode = "object_full"
        else:
            from backend.modules.mind.rag import dict_index
            ranked = dict_index.rank(rows_all, keywords, top_k=top_k)
            picked_rows = [rows_all[h["idx"]] for h in ranked["hits"]]
            search_meta = {"engine": ranked["engine"], "top_k": top_k,
                           "matched_total": ranked["matched_total"],
                           "truncated": ranked["truncated"]}
            mode = "keyword_search"

        objects: dict[str, dict] = {}
        for r in picked_rows:
            reason = dict_unavailable_reason(
                r, binding_scope_for(r, all_tables, tables_by_object), kind=r["kind"])
            if reason:
                blocked.append({"name": r["name"], "kind": r["kind"], "reason": reason})
                continue
            key = r["object"]
            bucket_row = objects.setdefault(key or "(未绑定对象)", {
                "object": key or "", "metrics": [], "dimensions": [],
                **totals.get(key, {})})
            if r["kind"] == "metric":
                bucket_row["metrics"].append({
                    "name": r["name"], "aliases": r.get("aliases") or [],
                    "unit": r.get("unit") or "",
                    "description": _sanitize_dict_desc(r.get("description") or "")})
            else:
                bucket_row["dimensions"].append({
                    "name": r["name"], "aliases": r.get("aliases") or [],
                    "is_time": (r.get("category") or "") == "时间",
                    "enum": r.get("value_labels") or {},
                    "description": _sanitize_dict_desc(r.get("description") or "")})
        items = list(objects.values())
        # C2: 对象关系上下文（Oxigraph/SPARQL）——让 LLM 看到对象间真实关系；
        # 物理 join 表达式不外泄（护栏 §7）；图不可用显式降级标注，不静默。
        relations: list[dict] = []
        relations_note = ""
        obj_keys = [it["object"] for it in items if it.get("object")]
        if obj_keys:
            try:
                from backend.semantics.graph_rag.link_graph import object_links
                relations = [
                    {k: v for k, v in r.items() if k != "join"}
                    for r in await asyncio.to_thread(object_links, obj_keys)
                ]
            except Exception as rel_err:  # noqa: BLE001
                relations_note = f"关系上下文不可用(知识图谱): {rel_err}"
        # 部署清单(v0.6): 对象 × 站点部署事实(事实源=模型级 deploy_sites)——LLM 逐站编排知识;
        # 非独立调用(get_metrics 顺风车字段, 职责三分见 GLOBAL_SEMANTIC_LAYER_DESIGN.md §9)。
        deployments: list[dict] = []
        try:
            from backend.semantics.cross_site import list_deployments
            deployments = await asyncio.to_thread(list_deployments)
        except Exception as dep_err:  # noqa: BLE001
            relations_note = relations_note or f"部署清单不可用: {dep_err}"
        # 取数路径（carrier）已下线：同一概念的跨源取数统一由 LLM 按站点逐站编排
        # （见下方 deployments + usage）；跨源去重合计口径不在目录层提供，需由知识库文档定义。
        out = {"objects": items, "total": len(items), "relations": relations,
               "deployments": deployments, "mode": mode, "search": search_meta,
               "keyword_note": (
                   "只回命中条目（BM25+子串排序取前 {n} 条），不是对象全量；每对象带 "
                   "metric_total/dimension_total，truncated=true 表示还有命中未下发。"
                   "看某对象全量：get_metrics(object=\"<object>\")。"
                   "未出现的对象=名称/英文名/别名/枚举业务名不含这些词，不代表平台没有。").format(n=top_k),
               "usage": "dimensions/metrics 直接复制此处 name 或其 aliases; 按天/月趋势选 is_time=true 的维度并配 time_grain; "
                        "enum 字段列出码值→业务名, filter 可传业务名也可传码值, 结果自动显示业务名; "
                        "问题里给出具体机构/企业名（某技工所、某医院、某客户）时，用同名或近似名的**名称类维度**"
                        "（如「接单技工所」「医院名称」）做 like 过滤（value 写 %名称%），不要因为名称不在维度名里就断言“没有该维度/无法查询”; "
                        "relations 列出对象间关联(跨对象字段用 '对象名.业务名' 限定引用); "
                        "**全部站点/多站点问题：按 deployments 对每个可查站点分别调用 run_semantic_query（site 参数）逐站查询，"
                        "站点不是维度；会话默认站点与可查站点清单见上下文「数据源拓扑」段**; "
                        "跨站去重合计口径不在取数目录提供：默认分站呈现；用户明确要合计时对已回的各站数字相加"
                        "并标注“各站之和（非跨站去重值）”，不重跑取数；统一台账/跨站重复登记的主体（设备/用户/企业）不得相加，如实说明原因；"
                        "若报错'无法解析', 从返回的可用清单改名重试。"}
        if relations_note:
            out["relations_degraded"] = relations_note
        if blocked:
            # 显式告知：这些口径已登记但今天编不出数，不得向用户承诺可查（也不得转成
            # “换个指标试试”的瞎猜）；需要时告知用户该口径待建模修复
            out["unavailable"] = blocked
            out["unavailable_note"] = (
                "unavailable 内的指标/维度在字典中已登记但当前无法取数（原因见 reason）："
                "不得当作可查口径向用户承诺，也不得自行替换成别的指标作答；"
                "用户问到时应说明该口径尚未完成物理绑定/待修复。")
        # 单次下发预算：泛词命中十几个对象时显式降级（见 fit_metrics_payload）
        return _text(fit_metrics_payload(out), compact=True,
                     max_chars=_MAX_METRICS_PAYLOAD_CHARS)
    except Exception as e:
        logger.error("get_metrics error: %s", e)
        return _text({"error": str(e)}, is_error=True)


def _split_multi(value) -> list[str]:
    """把入参归一为多个关键词/问题: 支持 JSON 数组、逗号/换行分隔字符串。"""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    s = str(value).strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                return [str(v).strip() for v in arr if str(v).strip()]
        except json.JSONDecodeError:
            pass
    return [p.strip() for p in s.replace("\n", ",").split(",") if p.strip()]


def _dedupe(items: list[str]) -> list[str]:
    """保留先后次序的去重（LLM 常把同一个词/问法写两遍，不拦就是白烧一次远程查询）。"""
    seen: set = set()
    out: list[str] = []
    for it in items:
        if it in seen:
            continue
        seen.add(it)
        out.append(it)
    return out


# ── get_metrics 关键词必填（2026-11-19 拍板）────────────────────────
# 空关键词=把整层字典一次下发：会话 1783069459335 实测 29 对象 / 180 指标 / 230 维度
# = 63,226 字符（落盘 72,588 字节），被 agent 运行时判「输出过大」截断成文件指针 ——
# 模型拿到的是**半本目录**，于是又出现"目录挂着、模型说没这个口径"（no-silent-degradation
# 的反面：不是静默空结果，是静默残缺结果）。发现层因此改为必须先由知识检索 / 技能细则
# 定出业务词，再带词检索；拒绝文案是唯一口径，两条实现（字典层 / 业务投影）共用。
KEYWORD_REQUIRED_HINT = (
    "get_metrics 必须带 keyword 或 object（两者至少其一），不提供全量列举（整层字典会被运行时判「输出过大」截断，"
    "目录反而看不全）。已知对象用 object=\"<object_key>\" 一次拿全该对象字典指标/维度；按业务词检索用 keyword "
    "直接取自问题里的业务对象/指标/维度词——问题说清楚了就带上直接查，不必先绕知识库；"
    "只有不知道该用什么词时，才先用 `knowledge_search`（业务知识库）或技能细则定词。"
    "多个概念一次带齐（逗号分隔或 JSON 数组，如 \"页面浏览量,渠道\"），不要拆成多轮。"
    "结果里没有某对象=它的名称/别名/枚举业务名不含这些词，"
    "**不代表平台没有该口径**，可换更贴近业务的词再查一次，或 ask_user 让用户点名要看什么。")


# ── get_metrics 输出预算（2026-11-25 拍板）────────────────────────────
# 会话 1783069459352 实测：keyword="leads,lead,request demo,表单提交,官网,渠道,广告,案例"
# 命中 15 个对象，`命中即整对象补全` 后一次下发 70,598 字符 → agent 运行时判「输出过大」
# 整份落盘换成文件指针（该文件在会话沙箱外、读不回来），模型手里等于**零目录**，
# 随后把「没查到」说成「平台没有线索对象」——静默残缺结果又一次变成了错结论。
# keyword 必填只挡住了「空词=整层字典」，挡不住「一堆泛词=十几个对象的全量口径」。
# 预算按**下发口径**（紧凑 JSON）度量；超预算逐级降级并显式声明丢了什么、下一步怎么拿。
_MAX_METRICS_PAYLOAD_CHARS = MAX_TOOL_PAYLOAD_CHARS
# 降级档里每个对象最多带多少个名称（逐档收紧，直到收进预算）
_METRICS_INDEX_NAME_STEPS = (8, 4, 2, 0)


def _compact_chars(payload) -> int:
    """按下发口径（紧凑 JSON，见 compat.make_tool 的 json.dumps）度量体积。

    indent 后的字符数不代表真实下发量：同一份目录 indent=2 时 115,896 字符，
    紧凑下发是 70,598 —— 按 indent 定预算等于没设防（同 run_semantic_query 的口径）。
    """
    return payload_chars(payload)


def _entry_names(rows: list) -> list:
    """只留名称（+ 直命中标记）：剥 aliases/description/enum/unit 这些「解释性字段」。"""
    out: list = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        item = {"name": r.get("name")}
        if "matched_by_keyword" in r:
            item["matched_by_keyword"] = bool(r.get("matched_by_keyword"))
        out.append(item)
    return out


def _budget_view(out: dict, objects: list, level: str,
                 budget: int = _MAX_METRICS_PAYLOAD_CHARS) -> dict:
    """构造降级视图：**只动 objects 明细，其余字段（keywords/note/unavailable…）原样保留**。"""
    view = dict(out)
    view["objects"] = objects
    view["budget_level"] = level
    view["truncated"] = True
    view["budget_limited"] = True
    next_step = ("当前已是 object 全量模式，请缩小问题或改带更窄 keyword 分批查询。"
                 if out.get("mode") == "object_full" else
                 "要看完整口径：get_metrics(object=\"<object>\") 取该对象全量（不必再猜关键词）；"
                 "要换角度重排：调整 keyword 或 top_k。")
    view["_budget_note"] = (
        "目录超出单次返回预算（紧凑 JSON 上限 {budget} 字符），已按 level={level} 降级下发："
        "**命中的对象清单是全的，缺的只是明细**——某对象没有明细不代表它没有 口径。"
        + next_step).format(budget=budget, level=level)
    return view


def fit_metrics_payload(out: dict, budget: int = _MAX_METRICS_PAYLOAD_CHARS) -> dict:
    """把 get_metrics 目录收进单次下发预算，降级必须显式（no-silent-degradation §1）。

    为什么要有预算：`命中即整对象补全` 的语义是对的（子集不得冒充全量，见上面
    keyword_note），但泛词一次传 8 个就会命中十几个对象、每个对象回全量口径。
    运行时截断对模型是**静默**的（只剩一个读不回来的文件指针），所以必须在工具侧兜住。

    四档降级（每档都带 budget_level + _budget_note，说明丢了什么、下一步怎么拿）：
    - full  ：预算内，原样（缺省路径，口径零变化）
    - names ：只留 name（+matched_by_keyword），剥 aliases/description/enum/unit
    - index ：只留对象与口径数量 + 每对象前 N 个名称（N 逐档收紧到 0）
    - minimal：只保留全部对象 key/数量与检索元数据，去掉关系和部署等旁路明细
    前四档都**不得把对象从清单里删掉**：删对象 = 半本目录，模型会据此断言「平台没有」。
    若连最小对象索引都超预算，则显式报错并要求缩小 keyword，绝不返回超限残页。
    """
    if not isinstance(out, dict):
        return out
    if _compact_chars(out) <= budget:
        return out

    objects = out.get("objects") or []
    names = _budget_view(out, [
        {"object": o.get("object"),
         "metric_total": o.get("metric_total", len(o.get("metrics") or [])),
         "dimension_total": o.get("dimension_total", len(o.get("dimensions") or [])),
         "metrics": _entry_names(o.get("metrics")),
         "dimensions": _entry_names(o.get("dimensions"))}
        for o in objects], "names")
    if _compact_chars(names) <= budget:
        return names

    for step in _METRICS_INDEX_NAME_STEPS:
        rows: list = []
        for o in objects:
            ms = _entry_names(o.get("metrics"))
            ds = _entry_names(o.get("dimensions"))
            row = {
                "object": o.get("object"),
                "metrics": len(ms), "dimensions": len(ds),
                "metric_names": [m.get("name") for m in ms[:step]],
                "dimension_names": [d.get("name") for d in ds[:step]],
            }
            if len(ms) > step:
                row["metric_names_truncated"] = f"该对象共 {len(ms)} 个指标，此处只列前 {step} 个"
            if len(ds) > step:
                row["dimension_names_truncated"] = f"该对象共 {len(ds)} 个维度，此处只列前 {step} 个"
            rows.append(row)
        index = _budget_view(out, rows, "index")
        if len(rows) == 0 or _compact_chars(index) <= budget:
            return index

    # object_hits / relations / deployments / 长 note 也可能单独撑爆预算；
    # 这些是增强旁路，最小视图只保留对象索引与检索事实，并明确列出被省略字段。
    minimal = {k: out[k] for k in ("total", "mode", "search", "keywords", "incomplete_scope")
               if k in out}
    minimal["objects"] = [
        {"object": o.get("object"),
         "metric_total": o.get("metric_total", len(o.get("metrics") or [])),
         "dimension_total": o.get("dimension_total", len(o.get("dimensions") or []))}
        for o in objects
    ]
    minimal.update({
        "budget_level": "minimal",
        "truncated": True,
        "budget_limited": True,
        "omitted_fields": [k for k in ("object_hits", "relations", "deployments", "unavailable")
                           if k in out],
        "_budget_note": (
            f"目录已压缩到最小对象索引（预算 {budget} 字符）；对象清单未删，"
            "但口径明细与增强关系未下发。请用更窄的 keyword 分批查询；"
            "对象全量仍用 get_metrics(object=\"<object>\") 下钻。"),
    })
    return enforce_payload_budget(minimal, budget, "get_metrics")


def metric_keywords(args: dict) -> list[str]:
    """get_metrics 关键词归一（唯一取法）：多词一次传齐（逗号/换行/JSON 数组），小写供匹配。"""
    return [w.lower() for w in _dedupe(_split_multi(args.get("keyword")))][:10]


# ── 对象级命中 + 跨对象可执行写法（一次给足，省下钻轮次）──────────────────
# 为什么需要它（2026-11-26 联耀实测）：get_metrics 的关键词只检索**字典行**（指标/维度名与
# 别名），本体对象自身的业务名/别名/描述不参与。用户问「第三方集成的用户类型」时，
# `isv`（open_isv_info）根本不出现在候选里，模型只看到 user / user_company_membership
# 两套「用户类型」就反问口径；即使看到 isv，也不知道它经「商户绑定用户」2 跳可达
# 「用户企业关系」。这里把两件事一次给足：对象命中 + 该对象的跨对象可执行写法。
# 只**推荐写法**，不替调用方自动跨对象绑定（口径仍由用户/模型确认，宁缺勿错）。
_CROSS_MAX_HOPS = 2          # 与 planner._JOIN_MAX_HOPS 同口径
_CROSS_HINT_LIMIT = 8
# 对象描述下发：摘要截断 + 「【」口径段**整段保留**。
# 为什么不能硬截一个固定值（2026-11-26 实测）：口径/跨对象写法写在描述末尾，
# 硬截 160 后模型只看到半句「本对象经「商户绑定用户」(isv_」，随后判定
# “描述被截断，需要知识库查完整描述”白烧一轮检索，跨对象写法直接丢掉。
_DESC_HEAD_CHARS = 240
_DESC_NOTE_MAX = 800


def _object_desc(desc, head_chars: int = _DESC_HEAD_CHARS) -> str:
    """对象描述下发：业务摘要（可截断，必须标注）+ 「【…】」口径段整段保留。

    口径段从【开始切分，而不是先截 head 再补全段：两者重叠会把同一口径写两遍，
    既浪费预算又让模型误以为看到两套口径。
    """
    s = str(desc or "").strip()
    if len(s) <= head_chars:
        return s
    cut = s.find("\n【")
    if cut < 0 and s.startswith("【"):
        cut = 0
    body, notes = (s[:cut], s[cut:]) if cut >= 0 else (s, "")
    body = body.strip()
    if len(body) > head_chars:
        body = body[:head_chars].rstrip() + "…（摘要已截断）"
    notes = notes.strip()
    if len(notes) > _DESC_NOTE_MAX:
        notes = (notes[:_DESC_NOTE_MAX]
                 + "…（口径说明已截断，完整见 get_ontology_model(object=…)）")
    return "\n".join(p for p in (body, notes) if p)


def _usable_link_join(join) -> bool:
    """与 planner._join_is_usable 同口径：空 join 与跨跳占位符（含 →/—）都不可编译。"""
    j = str(join or "")
    return bool(j.strip()) and "→" not in j and "—" not in j


def _reachable_objects(edges: dict[str, list[str]], src: str,
                       hops: int = _CROSS_MAX_HOPS) -> list[str]:
    """src 出发 ≤hops 跳的可编译关联对象（不含自身，BFS 层序稳定）。"""
    out: list[str] = []
    seen = {src}
    frontier = [src]
    for _ in range(hops):
        nxt: list[str] = []
        for node in frontier:
            for tgt in edges.get(node) or []:
                if tgt in seen:
                    continue
                seen.add(tgt)
                out.append(tgt)
                nxt.append(tgt)
        frontier = nxt
    return out


def build_object_hits(keywords: list[str], objects: list[dict], dict_rows: list[dict],
                      *, limit: int = 5, max_cross: int = _CROSS_HINT_LIMIT) -> list[dict]:
    """关键词命中的本体对象 + 其 ≤2 跳关联对象上可跨对象引用的维度/指标。

    objects: [{key, display_name, aliases, description, links:[{target, join}]}]
    dict_rows: [{object, kind, name, aliases}]（已在调用方做过作用域过滤）

    命中分档：名称/别名完全相同 > 名称/别名包含 > 描述包含（档内按 key 定序，确定性）。
    cross_object 先给「名称/别名含关键词」的行，剩余名额补该关联对象已登记的指标——
    因为问「按 X 分类有多少」时，分类字段与计数指标往往不同名。
    """
    toks = [str(k).strip().lower() for k in (keywords or []) if str(k).strip()]
    if not toks:
        return []
    scored: list[tuple] = []
    for obj in objects or []:
        key = str(obj.get("key") or "").strip()
        if not key:
            continue
        names = [key, str(obj.get("display_name") or "")]
        names += [str(a) for a in (obj.get("aliases") or [])]
        names_l = [n.lower() for n in names if n]
        desc_l = str(obj.get("description") or "").lower()
        tier = None
        for t in toks:
            if any(n == t for n in names_l):
                tier = 0
                break
            if any(t in n for n in names_l):
                tier = 1
                break
        if tier is None and any(t in desc_l for t in toks):
            tier = 2
        if tier is not None:
            scored.append((tier, key, obj))
    scored.sort(key=lambda x: (x[0], x[1]))

    edges: dict[str, list[str]] = {}
    for obj in objects or []:
        src = str(obj.get("key") or "")
        if src:
            edges[src] = [str(l.get("target") or "") for l in (obj.get("links") or [])
                          if l.get("target") and _usable_link_join(l.get("join"))]
    rows_by_obj: dict[str, list] = {}
    for r in dict_rows or []:
        rows_by_obj.setdefault(str(r.get("object") or ""), []).append(r)

    out: list[dict] = []
    for _tier, key, obj in scored[:limit]:
        # 主对象自己已有同名字段时不再推荐别处的同名（否则「用户类型」会指向 user 主档的
        # 简化分类，而不是 user_company_membership 的权威 0–11 编码）。
        # 身份名取 name/name_en/aliases：同义（如「用户类型」是企业用户类型的别名）也算自有。
        own: set[str] = set()
        for r in rows_by_obj.get(key, []):
            for n in [r.get("name"), r.get("name_en")] + list(r.get("aliases") or []):
                if str(n or "").strip():
                    own.add(str(n).strip().lower())
        matched: list[str] = []
        backup_by_obj: dict[str, list[str]] = {}
        for tgt in _reachable_objects(edges, key):
            for r in rows_by_obj.get(tgt, []):
                name = str(r.get("name") or "")
                if not name or name.lower() in own:
                    continue
                ref = f"{tgt}.{name}"
                hay = " ".join([name, str(r.get("name_en") or "")]
                               + [str(a) for a in (r.get("aliases") or [])]).lower()
                if any(t in hay for t in toks):
                    if ref not in matched:
                        matched.append(ref)
                elif r.get("kind") in ("metric", "dimension"):
                    lst = backup_by_obj.setdefault(tgt, [])
                    if ref not in lst:
                        lst.append(ref)
        # 名额分配：关键词命中优先；余量按目标对象**轮转**各补 2 条，避免单个对象
        # （如 1 跳的 user）把 8 个名额全占满，导致真正需要的 2 跳对象不给提示。
        cross = matched[:max_cross]
        seen = set(cross)
        queues = {tgt: [r for r in refs if r not in seen][:2]
                  for tgt, refs in backup_by_obj.items()}
        progressed = True
        while len(cross) < max_cross and progressed:
            progressed = False
            for tgt in list(queues):
                if len(cross) >= max_cross:
                    break
                if queues[tgt]:
                    ref = queues[tgt].pop(0)
                    if ref in seen:
                        continue
                    seen.add(ref)
                    cross.append(ref)
                    progressed = True
        item = {"object": key,
                "display_name": obj.get("display_name") or "",
                "description": _object_desc(obj.get("description"))}
        if cross:
            item["cross_object"] = cross
        out.append(item)
    return out


GLOSSARY_PUBLIC_FIELDS = ("id", "term_cn", "term_en", "term_aliases", "term_type",
                          "description", "matched_keywords")


def _glossary_public(item: dict) -> dict:
    """术语输出白名单：剥离 target_table/target_column/calculation 等物理表达式（护栏 §7）。"""
    return {k: item.get(k) for k in GLOSSARY_PUBLIC_FIELDS if k in item}


async def get_glossary(args):
    """业务术语查询; 支持 keywords 一次传多个(逗号分隔/JSON数组), 合并去重返回。

    多关键词走 **单条合并查询**（TermService.search_terms：一次建连 + 一条 SQL，
    词间 OR）。之前的逐词 list_terms 已实测不占优（N 词 = N 次建连 + 2N 条 SQL，
    并发只把等待换成线程/连接开销），而单次往返直接把这部分从耗时里拿掉。
    未命中词显式列在 unmatched_keywords，不让模型拿“空结果”当“再试一次”的理由。
    """
    try:
        from backend.modules.catalog.services.term_service import TermService

        words = _dedupe(_split_multi(args.get("keywords")) or _split_multi(args.get("keyword")))
        if not words:
            raw = await asyncio.to_thread(TermService.list_terms, 1, 50, "")
            rows = [_glossary_public(r) for r in (raw.get("items") or [])]
            return _text({"items": rows, "total": raw.get("total", len(rows))})
        words = words[:10]
        result = await asyncio.to_thread(TermService.search_terms, words)
        items = result.get("items") or []
        seen: set = set()
        merged: list = []
        for item in items:
            key = item.get("id") or item.get("term_cn")
            if key in seen:
                continue
            seen.add(key)
            merged.append(_glossary_public(item))
        matched = sorted({w for it in merged for w in (it.get("matched_keywords") or [])})
        return _text({"items": merged, "total": len(merged),
                      "queried_keywords": words,
                      "matched_keywords": matched,
                      "unmatched_keywords": [w for w in words if w not in matched],
                      "usage": "多术语已在一次调用内全部查完, 无需逐个关键词重复调用；"
                               "unmatched_keywords 里的词术语表确实没登记, 换 knowledge_search 或直接告知用户。"})
    except Exception as e:
        logger.error("get_glossary error: %s", e)
        return _text({"error": str(e)}, is_error=True)


async def query_by_tags(args):
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    try:
        from backend.modules.catalog.services import tags_service
        params = json.loads(args.get("tag_conditions") or "{}")
        conditions = params.get("conditions", [])
        if not conditions:
            return _text({"error": "At least one tag condition required"}, is_error=True)
        # 本体资源域隔离: 授权数据源集由服务端守卫注入 ctx.extra, 不进 LLM 视野、不可篡改。
        # None(未过守卫/程序化直调) → 不裸查全库; 空集 → service 层 fail-closed 不返回。
        ds_ids = (getattr(ctx, "extra", None) or {}).get("tag_authorized_datasource_ids")
        if ds_ids is None:
            return _text({"error": "标签查询需在已授权数据源范围内执行；当前会话未确定可用数据源。"}, is_error=True)
        result = await asyncio.to_thread(
            tags_service.query_entities_by_tags,
            conditions,
            params.get("operator", "AND"),
            ctx.workspace_id,
            list(ds_ids),
        )
        return _text({"items": result, "total": len(result)})
    except json.JSONDecodeError:
        return _text({"error": "Invalid JSON in tag_conditions"}, is_error=True)
    except Exception as e:
        logger.error("query_by_tags error: %s", e)
        return _text({"error": str(e)}, is_error=True)


def _classify_retrieval_source(rag_source: str, count: int) -> str:
    """把检索结果的 rag_source 归一为 eval 可分桶的来源标签。

    词汇（与 `knowledge_retriever._rag_source_of` 同源，新增通道时两侧同改）：
      qmind_hit=仅云端 qmind 命中 / bailian_hit=仅百炼外部语料命中 /
      multi_source_hit=多通道同时命中（跨源名次归并）/
      local_hybrid_fallback=回退本地 graphrag+BM25 / none=无命中。

    `qmind_hit` 这个旧词汇保留：它是历史评测基线与用例的断言值，多源接入后仍准确
    描述“只有 qmind 命中”这一档；新通道另加标签而不是重命名旧标签（否则基线伪回退）。
    """
    rs = (rag_source or "").lower()
    if not count:
        return "none"
    if "fallback" in rs or "graphrag" in rs or "bm25" in rs:
        return "local_hybrid_fallback"
    if rs == "kb_multi":
        return "multi_source_hit"
    if rs == "qmind":
        return "qmind_hit"
    if rs in ("cloud_rag", "bailian"):
        return "bailian_hit"
    return f"{rs}_hit" if rs else "none"


def _attach_routes(result: dict) -> dict:
    """把命中对象 key 解析为业务本体路由并附到结果（canonical 确定性读取）。

    路由解析失败时 routes 置空并显式标注 route_resolution=failed ——
    routes=[]（真无路由）与 failed（解析降级）必须可区分（no-silent-degradation）。
    """
    try:
        from backend.modules.mind.rag.business_route import resolve_business_routes
        result["routes"] = resolve_business_routes(result.get("hit_object_keys") or [])
        result["route_resolution"] = "ok"
    except Exception as e:  # noqa: BLE001 — 路由是增强信息，不毁掉检索主结果
        logger.warning("[knowledge_search] 业务本体路由解析失败: %s", e)
        result["routes"] = []
        result["route_resolution"] = f"failed: {e}"
    return result


def _attach_paths(result: dict, keywords: list | None = None) -> dict:
    """把命中结果解析为行为路径口径（关键路径/漏斗/用户指定路径）并附到结果。

    路径不是 SQL 维度而是"有序步骤口径"：它告诉 LLM 该查哪个对象、能传哪些参数，
    避免把漏斗拆成 N 个独立步骤指标（无顺序/无窗口⇒转化率系统性偏高）。
    解析失败时 paths 置空并显式标注 path_resolution=failed（与 routes 同口径）。
    """
    try:
        from backend.modules.mind.rag.behavior_path import resolve_behavior_paths
        paths = resolve_behavior_paths(
            object_keys=result.get("hit_object_keys") or [], keywords=keywords or [])
        result["paths"] = paths
        result["path_resolution"] = "ok"
    except Exception as e:  # noqa: BLE001 — 路径是增强信息，不毁掉检索主结果，但必须可诊断
        logger.warning("[knowledge_search] 行为路径解析失败: %s", e)
        result["paths"] = []
        result["path_resolution"] = f"failed: {e}"
    return result


def _attach_state_machines(result: dict, keywords: list | None = None) -> dict:
    """把命中对象解析为状态流转口径并附到结果（与 routes/paths 同机制）。

    状态机回答「状态怎么变、哪一步卡住」：AI 只读它做分析，**不因此获得执行能力**
    （`by_action_nature=static` 的动作是业务过程描述，AI 不可执行）。
    解析失败时 state_machines 置空并显式标注 state_machine_resolution=failed（与 routes/paths 同口径）。

    另附 `state_machine_coverage`（实际扫过的模型/对象数）：`state_machines=[]` 既可能是
    「确实没建模」也可能是「没扫到/读取失败」，只有带上覆盖量，模型才能如实说
    「已扫描 N 个模型 M 个对象，均未声明状态流转」而不是笼统说"平台没有"（no-silent-degradation）。
    """
    try:
        from backend.modules.mind.rag.state_machine import resolve_state_machines
        sms, coverage = resolve_state_machines(
            object_keys=result.get("hit_object_keys") or [], keywords=keywords or [],
            with_coverage=True)
        result["state_machines"] = sms
        result["state_machine_coverage"] = coverage
        result["state_machine_resolution"] = "ok"
    except Exception as e:  # noqa: BLE001 — 状态机是增强信息，不毁掉检索主结果，但必须可诊断
        logger.warning("[knowledge_search] 状态流转解析失败: %s", e)
        result["state_machines"] = []
        # 失败时不得给 coverage：给一个数字会被读成"扫过了，确实没建"。
        result["state_machine_coverage"] = None
        result["state_machine_resolution"] = f"failed: {e}"
    return result


def _attach_edge_cases(result: dict, keywords: list | None = None) -> dict:
    """把命中对象解析为长尾边界口径（异常/例外情况业务怎么处置）并附到结果。

    与 routes/paths/state_machines 同机制：canonical 确定性读取，失败显式标注
    `edge_case_resolution=failed`（**不等于**未建模），不得让模型自行推测例外处置口径。
    """
    try:
        from backend.modules.mind.rag.edge_case import resolve_edge_cases
        result["edge_cases"] = resolve_edge_cases(
            object_keys=result.get("hit_object_keys") or [], keywords=keywords or [])
        result["edge_case_resolution"] = "ok"
    except Exception as e:  # noqa: BLE001 — 长尾边界是增强信息，不毁掉检索主结果，但必须可诊断
        logger.warning("[knowledge_search] 长尾边界解析失败: %s", e)
        result["edge_cases"] = []
        result["edge_case_resolution"] = f"failed: {e}"
    return result


def _attach_graph_relations(result: dict) -> dict:
    """C3: 检索命中对象的 Oxigraph 关系展开（1 跳邻接）；图不可用显式降级标注。"""
    keys = result.get("hit_object_keys") or []
    if not keys:
        return result
    try:
        from backend.semantics.graph_rag.link_graph import object_links
        rels = [{k: v for k, v in r.items() if k != "join"} for r in object_links(keys)]
        return {**result, "graph_relations": rels, "graph_source": "oxigraph"}
    except Exception as e:  # noqa: BLE001 — 不静默：降级必须可诊断
        return {**result, "graph_relations": [],
                "graph_degraded": f"关系展开不可用(知识图谱): {e}"}


def _attach_dict_candidates(result: dict, question: str, ds_id: int) -> dict:
    """把知识库命中的对象拿到字典里做**名称校验**（候选而非裁决）。

    为什么要这一步：知识库适合判断“这问题属于哪个域/对象”，但它本身不是名称权威
    （文档可能 doc_stale，且只能拿到 chunk 片段）。让模型凭 chunk 猜指标名，
    planner 解析失败后会退到 execute_sql 或直接断言“平台没有”。这里用问题词在
    **KB 命中对象内**做一次精确字面匹配，把可直接用的口径名列出来；命中不了就
    明确引导去 get_metrics，而不是让模型自己编。
    """
    keys = result.get("hit_object_keys") or []
    if not keys:
        return result
    try:
        from backend.modules.mind.rag import dict_index
        terms = dict_index.extract_terms(question)
        if not terms:
            return {**result, "dict_candidates": [], "dict_verify": "no_terms"}
        scoped = dict_index.search(terms, datasource_id=ds_id,
                                   allowed_keys=set(keys), top_k=8)
        cands = [{k: h.get(k) for k in
                  ("object", "kind", "name", "name_en", "aliases", "enum_labels", "matched_by")}
                 for h in scoped.get("hits") or []]
        out = {**result, "dict_candidates": cands,
               "dict_verify": "ok" if cands else "empty"}
        if not cands:
            out["dict_note"] = (
                "知识库命中的对象里，问题字面没有直接匹配到已登记口径名。"
                "可换业务同义词再检索一次，或先用 get_metrics(keyword=...) 确认名称；不要凭文档片段自造。")
        if result.get("doc_stale") is True:
            out["dict_warning"] = (
                "知识库文档落后于当前本体（doc_stale=true）：上面 dict_candidates 已与字典核对，"
                "可用；但文档里的口径解释可能过期，以 get_metrics 与字典为准。")
        return out
    except Exception as e:  # noqa: BLE001 — 校验是增强，失败必须可见（不得静默当“已验证”）
        logger.warning("[knowledge_search] 字典候选校验失败: %s", e)
        return {**result, "dict_candidates": [], "dict_verify": f"failed: {e}"}


#: 召回条数由知识库系统配置决定；这里只限制单段正文与整次批量总字符。
_MAX_KNOWLEDGE_CHUNK_CHARS = 2400
_MAX_KNOWLEDGE_ENRICH_ITEMS = 6


def _knowledge_excerpt(text: str, question: str, limit: int) -> tuple[str, bool]:
    """长 chunk 取「开头 + 查询词最密区间 + 结尾」的可解释摘要。

    业务口径常写在文档末尾，单纯前缀截断会把定义/约束切掉；这里同时保留首尾，
    中段按问题词密度选窗口，且任何裁剪都在 chunk 上显式标记。
    """
    text = str(text or "")
    if len(text) <= limit:
        return text, False
    head = max(80, limit // 3)
    tail = max(80, limit // 3)
    middle = max(80, limit - head - tail - 6)
    head_text = text[:head].rstrip()
    tail_text = text[-tail:].lstrip()
    region = text[head:max(head, len(text) - tail)]
    terms = set(re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", str(question or "").lower()))
    for phrase in re.findall(r"[\u4e00-\u9fff]{2,}", str(question or "")):
        terms.update(phrase[i:i + 2] for i in range(max(1, len(phrase) - 1)))
    best_start, best_score = 0, -1
    step = max(1, middle // 2)
    lowered = region.lower()
    for start in range(0, max(1, len(region)), step):
        window = lowered[start:start + middle]
        score = sum(window.count(term) for term in terms)
        if score > best_score:
            best_start, best_score = start, score
    middle_text = region[best_start:best_start + middle].strip()
    excerpt = f"{head_text}\n…\n{middle_text}\n…\n{tail_text}"
    return excerpt[:limit], True


def _knowledge_chunk_view(chunk: dict, question: str, content_limit: int) -> dict:
    view = dict(chunk or {})
    content, clipped = _knowledge_excerpt(view.get("content") or "", question, content_limit)
    view["content"] = content
    if clipped:
        view["content_truncated"] = True
    for key, cap in (("title", 120), ("knowledge_base", 80)):
        if len(str(view.get(key) or "")) > cap:
            view[key] = str(view[key])[:cap] + "…"
    return view


def _limit_knowledge_lists(result: dict) -> dict:
    """增强链按信息价值封顶；来源失败状态清单一律保留，不能因预算被吞。"""
    out = dict(result)
    for key, cap in (("citations", _MAX_KNOWLEDGE_ENRICH_ITEMS),
                     ("dict_candidates", _MAX_KNOWLEDGE_ENRICH_ITEMS),
                     ("routes", _MAX_KNOWLEDGE_ENRICH_ITEMS),
                     ("paths", _MAX_KNOWLEDGE_ENRICH_ITEMS),
                     ("state_machines", _MAX_KNOWLEDGE_ENRICH_ITEMS),
                     ("edge_cases", _MAX_KNOWLEDGE_ENRICH_ITEMS),
                     ("graph_relations", _MAX_KNOWLEDGE_ENRICH_ITEMS)):
        rows = out.get(key)
        if isinstance(rows, list) and len(rows) > cap:
            out[key] = rows[:cap]
            out[f"{key}_truncated"] = True
    return out


def fit_knowledge_result(result: dict, question: str,
                         budget: int = MAX_TOOL_PAYLOAD_CHARS) -> dict:
    """把单问题检索压进预算；先摘正文，再减 chunk，最后才丢增强旁路。"""
    if not isinstance(result, dict):
        return enforce_payload_budget(result, budget, "knowledge_search")
    out = _limit_knowledge_lists(result)
    chunks_all = list(out.get("chunks") or [])
    out["chunks_total"] = len(chunks_all)
    # 先按系统配置召回的完整条数下发；只有超字符预算时才逐档减少。
    shown = chunks_all
    out["chunks"] = [_knowledge_chunk_view(c, question, _MAX_KNOWLEDGE_CHUNK_CHARS)
                      for c in shown]
    out["chunks_shown"] = len(shown)
    limited = (len(shown) != len(chunks_all)
               or any(c.get("content_truncated") for c in out["chunks"])
               or any(str(k).endswith("_truncated") and v for k, v in out.items()))
    if limited:
        out["truncated"] = True
        out["budget_limited"] = True
        out["chunks_shown"] = len(shown)
        out["truncated_note"] = (
            f"知识检索结果已按 {MAX_TOOL_PAYLOAD_CHARS} 字符总预算裁剪："
            f"共 {len(chunks_all)} 段，当前 {len(shown)} 段；正文为查询词相关摘要。"
            "需要完整上下文时，用更窄的问题单独检索，不要把同一问法重复批量提交。")
    if payload_chars(out) <= budget:
        return out

    chunk_steps = sorted({n for n in (8, 5, 3, 2, 1) if n < len(chunks_all)}, reverse=True)
    for chunk_count in chunk_steps:
        for content_limit in (1600, 1000, 600, 300):
            candidate = _limit_knowledge_lists(result)
            candidate["chunks_total"] = len(chunks_all)
            candidate["chunks"] = [
                _knowledge_chunk_view(c, question, content_limit)
                for c in chunks_all[:chunk_count]
            ]
            candidate.update({
                "truncated": True, "budget_limited": True,
                "chunks_shown": len(candidate["chunks"]),
                "truncated_note": (
                    f"知识检索超出本次预算，仅保留前 {len(candidate['chunks'])} 段相关摘要；"
                    "其余片段未下发。需要完整内容请用单一窄问题重查。"),
            })
            if payload_chars(candidate) <= budget:
                return candidate

    # 最后只保留回答必需的出处、对象/字典候选与逐源状态；增强关系明确省略。
    keep = ("count", "retrieval_top_k", "rag_source", "retrieval_source", "retrieval_ms", "knowledge_bases",
            "sources", "citations", "hit_object_keys", "dict_candidates", "dict_verify",
            "doc_stale", "degraded", "degraded_reason", "question",
            "scope_applied", "filtered_external_count", "details_omitted", "scope_note", "details_note")
    minimal = {k: out[k] for k in keep if k in out}
    minimal["chunks"] = [_knowledge_chunk_view(chunks_all[0], question, 300)] if chunks_all else []
    minimal.update({
        "chunks_total": len(chunks_all), "chunks_shown": len(minimal["chunks"]),
        "truncated": True, "budget_limited": True,
        "omitted_fields": [k for k in ("routes", "paths", "state_machines", "edge_cases",
                                       "graph_relations")
                           if k in out],
        "truncated_note": "检索输出已压缩到最小证据集；增强路由/路径/状态流转/长尾边界/关系未下发。",
    })
    return enforce_payload_budget(minimal, budget, "knowledge_search")


def _filter_platform_synced_chunks(result: dict) -> tuple[dict, int]:
    """scope=semantic：只保留平台同步语义语料命中，返回 (新结果, 被过滤的外部语料片段数)。"""
    out = dict(result)
    chunks = list(out.get("chunks") or [])
    kept = [c for c in chunks if str(c.get("corpus_origin") or "") == "platform_synced"]
    removed = len(chunks) - len(kept)
    out["chunks"] = kept
    out["count"] = len(kept)
    kept_refs = {(str(c.get("title") or ""), str(c.get("knowledge_base") or "")) for c in kept}
    cits = out.get("citations")
    if isinstance(cits, list):
        out["citations"] = [
            c for c in cits
            if (str(c.get("title") or ""), str(c.get("knowledge_base") or "")) in kept_refs]
    from backend.modules.mind.rag.qmind_retriever import extract_object_keys
    out["hit_object_keys"] = extract_object_keys(kept)
    return out, removed


def _retrieve_and_enrich(question: str, ds_id: int, bound_kb_ids, system_scope_flag: bool,
                        scope: str = "all") -> dict:
    """单问题：多源知识检索 + 增强链（业务本体路由 / 图关系 / 行为路径）整体**同步**执行。

    必须是同步函数并由调用方丢进线程：增强链里有 DB/图查询，留在事件循环上会
    ① 把并发检索退化成串行（attach 期间占住循环），② 阻塞流式消息解析。

    `retrieval_ms` 只计检索段（不含 attach / CLI→MCP 分派 / 工具治理开销），
    使 trace 能区分“知识库真慢”与“工具包装层慢”。

    入口从 `qmind_retrieve` 改为 `knowledge_retrieve`：绑定多个知识库时由服务端
    并行扇出到各 provider 并按名次归并，**不得**回到“逐库单问 + first-hit-wins”——
    那会让绑定顺序决定答案来源，而那个顺序用户既看不到也调不了。
    """
    from backend.modules.mind.rag.knowledge_retriever import knowledge_retrieve

    t0 = time.perf_counter()
    result = knowledge_retrieve(question, ds_id, bound_kb_ids, system_scope=system_scope_flag)
    retrieval_ms = int((time.perf_counter() - t0) * 1000)
    source = _classify_retrieval_source(result.get("rag_source"), result.get("count") or 0)
    base = {**result, "retrieval_source": source, "retrieval_ms": retrieval_ms}
    filtered_external = 0
    if scope == "semantic":
        base, filtered_external = _filter_platform_synced_chunks(base)
    enrich_kw = _split_multi(question)
    if scope == "semantic" and not (base.get("chunks") or []):
        # 平台同步语义语料零命中：增强链也不按问题词从旁路抓口径充数（coverage 仍如实给扫描量）
        enrich_kw = []
    shaped = _attach_edge_cases(
        _attach_state_machines(
            _attach_paths(
                _attach_graph_relations(
                    _attach_dict_candidates(_attach_routes(base), question, ds_id)),
                keywords=enrich_kw),
            keywords=enrich_kw),
        keywords=enrich_kw)
    shaped["scope_applied"] = scope
    shaped["filtered_external_count"] = filtered_external
    if scope == "semantic":
        shaped["scope_note"] = (
            f"scope=semantic：仅保留平台同步语义语料（corpus_origin=platform_synced），"
            f"已过滤外部语料片段 {filtered_external} 条"
            + ("；平台同步语料本次零命中，未回退外部 FAQ 充数。" if not base.get("chunks") else "。"))
    return shaped


def _shape_knowledge_details(result: dict, include_details: bool = False) -> dict:
    """默认只给 state_machines/routes/edge_cases 摘要计数/键名，显式 include_details=True 才给全文。"""
    out = dict(result)
    if include_details:
        out["details_omitted"] = []
        return out
    omitted: list[str] = []
    sms = out.get("state_machines")
    if isinstance(sms, list) and sms:
        out["state_machines"] = [
            {k: v for k, v in {
                "object_key": s.get("object_key"), "property": s.get("property"),
                "dimension": s.get("dimension") or "",
                "state_count": len(s.get("states") or []),
                "transition_count": len(s.get("transitions") or []),
            }.items() if v not in (None, "")}
            for s in sms if isinstance(s, dict)
        ]
        omitted.append("state_machines")
    rts = out.get("routes")
    if isinstance(rts, list) and rts:
        out["routes"] = [
            {k: r[k] for k in ("object_key", "key", "name", "title", "route_key") if r.get(k) not in (None, "")}
            for r in rts if isinstance(r, dict)
        ]
        omitted.append("routes")
    ecs = out.get("edge_cases")
    if isinstance(ecs, list) and ecs:
        out["edge_cases"] = [
            {k: e[k] for k in ("object_key", "name") if e.get(k) not in (None, "")}
            for e in ecs if isinstance(e, dict)
        ]
        omitted.append("edge_cases")
    out["details_omitted"] = omitted
    if omitted:
        out["details_note"] = (
            "state_machines/routes/edge_cases 默认只给摘要计数/键名（details_omitted 列出已折叠项）；"
            "需要迁移条件/例外处置全文时传 include_details=true。")
    return out


def _truthy_arg(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "y")


async def knowledge_search(args):
    """知识库检索; 支持 questions 一次传多个问题, 批量**并发**检索减少调用轮次。

    附带检索来源归因(记录到 observability, 未开启即 no-op), 供 eval 按来源分桶统计。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.observability import record_span

    ctx = get_execution_context()
    try:
        # 仅消费服务端 AS-BOT 显式绑定；缺少上下文不能查询全库。
        bound_kb_ids = (ctx.extra or {}).get("bound_knowledge_base_ids")
        # 系统能力形态（能力叠加）：系统 KB 照常检索，无命中同样回退业务元数据并标注来源；
        # “系统运营问题不拿业务知识充数”由 prompt 引导 + 来源分桶承担，不再检索硬限定。
        from backend.modules.mind.execution.sdk_tools.scoped_metadata import system_scope
        system_scope_flag = system_scope(ctx)
        if not bound_kb_ids:
            return _text({"error": "当前 AS-BOT 未绑定知识库"}, is_error=True)
        from backend.modules.mind.execution.resource_guard import validate_knowledge_binding
        await asyncio.to_thread(validate_knowledge_binding, bound_kb_ids)
        # 会话已选源由服务端上下文提供；不把 datasource_id 暴露给 LLM——
        # 护栏 _check_source 本就拒绝非会话源，暴露可选参数只会诱导模型猜 id 而被反复拒。
        ds_id = (ctx.datasource_id if ctx else 0) or 0
        scope = str(args.get("scope") or "all").strip().lower()
        if scope not in ("all", "semantic"):
            return _text({"error": "scope 仅支持 'all'（默认，含外部背景资料）或 'semantic'（仅平台同步语义语料）"},
                         is_error=True)
        include_details = _truthy_arg(args.get("include_details"))
        questions = _split_multi(args.get("questions")) or _split_multi(args.get("question"))
        questions = _dedupe(questions)[:8]
        if not questions:
            return _text({"error": "请传 question 或 questions(多个用逗号/JSON数组)"}, is_error=True)
        if len(questions) == 1:
            result = await asyncio.to_thread(
                _retrieve_and_enrich, questions[0], ds_id, bound_kb_ids, system_scope_flag, scope)
            # 归因不写敏感 SQL/PII, 仅来源标签 + 耗时(护栏 §9)
            record_span(kind="retrieval", name="knowledge_search", status="success",
                        duration_ms=int(result.get("retrieval_ms") or 0),
                        input_text=questions[0][:200],
                        output_text=f"source={result.get('retrieval_source')} "
                                    f"count={result.get('count') or 0}")
            fitted = fit_knowledge_result(
                _shape_knowledge_details(result, include_details), questions[0])
            return _text(fitted, compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS)
        # 多问法**并发**检索（历史缺陷：for 循环串行，2 问=2 段检索时间直接叠加）。
        t0 = time.perf_counter()
        sem = asyncio.Semaphore(_MAX_CONCURRENT_RETRIEVE)

        async def _one(qtext: str) -> dict:
            async with sem:
                return await asyncio.to_thread(
                    _retrieve_and_enrich, qtext, ds_id, bound_kb_ids, system_scope_flag, scope)

        fetched = await asyncio.gather(*(_one(q) for q in questions))
        wall_ms = int((time.perf_counter() - t0) * 1000)
        raw_results = [{"question": qtext, **r} for qtext, r in zip(questions, fetched)]

        def _batch_view(per_result_budget: int) -> dict:
            fitted = [
                {"question": item["question"],
                 **fit_knowledge_result(
                     _shape_knowledge_details({k: v for k, v in item.items() if k != "question"}, include_details),
                     item["question"], per_result_budget)}
                for item in raw_results
            ]
            attribution: dict[str, int] = {}
            for item in fitted:
                label = str(item.get("retrieval_source") or "none")
                attribution[label] = attribution.get(label, 0) + 1
            attribution.setdefault("qmind_hit", 0)
            attribution.setdefault("local_hybrid_fallback", 0)
            all_chunks = [
                {**c, "question": item["question"]}
                for item in fitted for c in (item.get("chunks") or [])
            ]
            return {"chunks": all_chunks,
                    "by_question": [
                        {"question": x["question"], "count": x.get("count") or 0,
                         "chunks_total": x.get("chunks_total", 0),
                         "chunks_shown": x.get("chunks_shown", len(x.get("chunks") or [])),
                         "doc_stale": x.get("doc_stale")}
                        for x in fitted],
                    "results": fitted, "total": len(fitted),
                    "scope_applied": scope,
                    "attribution": attribution,
                    "usage": "多问题已在一次调用内并发检索；chunks 为各问命中汇总（带 question 归属），"
                             "by_question/results 为分问摘要与明细；结果按总字符预算裁剪，窄问题请单独查。"}

        per_result_budget = max(1000, (MAX_TOOL_PAYLOAD_CHARS - 1500) // len(raw_results))
        batch = _batch_view(per_result_budget)
        while payload_chars(batch) > MAX_TOOL_PAYLOAD_CHARS and per_result_budget > 800:
            per_result_budget = max(800, int(per_result_budget * 0.75))
            batch = _batch_view(per_result_budget)
        batch = enforce_payload_budget(batch, MAX_TOOL_PAYLOAD_CHARS, "knowledge_search")
        # 归因按标签动态计数（多源接入后不再只有 qmind_hit），但保留旧键恒存在：
        # 历史用例与管理页读 `attribution["qmind_hit"]`，缺键会被当成统计异常。
        attribution = batch.get("attribution") or {}
        record_span(kind="retrieval", name="knowledge_search", status="success",
                    duration_ms=wall_ms, input_text=f"{len(questions)} questions",
                    output_text=" ".join(f"{k}={v}" for k, v in sorted(attribution.items())))
        return _text(batch, compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS)
    except Exception:
        logger.exception("知识检索失败")
        return _text({"error": "知识检索未完成，请检查 AS-BOT 知识库绑定或联系管理员"}, is_error=True)


# ── 多跳业务网络（结构理解通道；与 knowledge_search / run_semantic_query 同组）──────
# 为什么需要独立工具：知识库文档按对象分段，只给 1 跳关系语义且刻意剥掉了物理 join
# （护栏 §7），回答不了「案例和订单怎么串成一条流程」这类跨对象问题。本工具给三样
# KB 给不了的东西：① 多跳路径视图与起点间最短路径；② 每条关系是否登记了可编译的
# 物理关联（join_registered 布尔，表达式本身留在服务端）；③ 按对象聚合的流程口径
# （状态流转 + 跨对象有序路径）。**只读结构，不返回数据行** —— 取数仍走 run_semantic_query。

#: 起点上限：一次给太多对象会让网络快照与流程旁路同时撑爆预算，模型也读不完。
_MAX_NETWORK_OBJECTS = 6
#: 流程旁路条数上限（与知识检索增强链 _MAX_KNOWLEDGE_ENRICH_ITEMS 同档）。
_MAX_NETWORK_FLOW_ITEMS = 6
#: 跳数上限与 planner._JOIN_MAX_HOPS 同档：超过 3 跳的链路语义层也编译不出来，
#: 给更深的网络只会诱导模型承诺一条取不到的链。
_MAX_NETWORK_HOPS = 3


def _business_graph_uris(system_scope_flag: bool = False, include_system: bool = False) -> list[str]:
    """业务网络的命名图域：默认只含业务图 ds:0，显式 include_system=True 才并入系统图 ds:-1。

    即使会话拥有 system 工具组（`system_scope_flag=True`），业务遍历也默认不混入
    `account` 等系统能力节点（FIX-O-07）；只有调用方显式传 `include_system=True` 才叠加。
    """
    from backend.common.rdf.namespaces import ADH_NS
    from backend.semantics.graph_rag.oxigraph_store import SYSTEM_DATASOURCE_ID

    uris = [f"{ADH_NS}ds:0"]
    if include_system:
        uris.append(f"{ADH_NS}ds:{SYSTEM_DATASOURCE_ID}")
    return uris


def _network_relation_how_to(ctx) -> dict:
    """按当前 policy.allowed ∩ 模式禁用生成三态关系取数建议（未授权通道绝不承诺）。"""
    extra = getattr(ctx, "extra", None) or {}
    runtime = extra.get("secure_runtime")
    policy = getattr(runtime, "policy", None)
    allowed = {str(x) for x in (getattr(policy, "allowed", None) or set())}
    standard = {str(x) for x in (getattr(policy, "standard", None) or set())}

    def _has(suffix: str) -> bool:
        return suffix in allowed or any(a.endswith("__" + suffix) for a in allowed)

    has_sem = _has("run_semantic_query")
    has_bash = ("bash" in standard) or _has("bash")
    has_export = _has("export_query_file")
    from backend.modules.mind.execution import slash_commands
    mode = str(extra.get("chat_mode") or "").strip().lower()
    sql_ok = _has("execute_sql") and not slash_commands.deny_reason_for_tool(mode, "execute_sql")

    opts: list[str] = []
    if has_bash and has_sem:
        opts.append("写沙箱脚本经 adh_semantic 循环语义查询按两侧业务键批量拉取并本地 DuckDB 关联"
                    "（单批 limit≤2000、in≤500 键，游标由 SDK 生成），未匹配键可用回退键对补查，stdout 只打聚合摘要")
    if has_export:
        opts.append("用已授权的 export_query_file(intent_json=...) 分别自动分页落盘后在本地关联")
    if has_sem:
        opts.append("分两次用 run_semantic_query 先拉上游业务键集再按 in 过滤下游（单批 in≤500 键）")
    non_join = "；或用".join(opts[:2]) if opts else (
        "当前会话未授权跨源脚本/语义取数通道，请如实说明需管理员授权 run_semantic_query 或沙箱通道")
    if sql_ok and has_bash:
        non_join += "；本轮为 SOLO 且有 SQL 授权时，同引擎关系也可先经 check_sql/execute_sql 取数后脚本本地加工"
    return {
        "key_map": "跨源/跨引擎业务键映射（key_map，不可单 SQL JOIN）：" + non_join,
        "semantic_only": "语义/路由型关系（无物理 JOIN，不进 SQL 跨表链）：" + non_join,
        "sql_join": ("已登记物理关联：同引擎未超 3 跳时优先用 run_semantic_query 跨对象引用" if has_sem else "已登记物理关联，但当前未授权 run_semantic_query")
                   + ("；跨源/超跳数或需大批量循环时：" + "；或用".join(opts[:2]) if opts else ""),
    }


def _path_view(path: dict) -> dict:
    """行为路径的业务视图：串联字段 + 取数落点（dataset_hint / query_object / window_sec）。"""
    details = [s for s in (path.get("step_details") or []) if isinstance(s, dict)]
    details.sort(key=lambda s: s.get("order") or 0)
    steps = [{
        "order": s.get("order"),
        "name": str(s.get("name") or ""),
        "object_key": str(s.get("object_key") or ""),
        "event": str(s.get("event") or ""),
    } for s in details]
    view = {
        "path_key": str(path.get("path_key") or ""),
        "title": str(path.get("title") or ""),
        "ontology": str(path.get("ontology") or ""),
        "entity": str(path.get("entity") or ""),
        "event_time": str(path.get("event_time") or ""),
        "steps": steps,
        "objects": sorted({s["object_key"] for s in steps if s["object_key"]}),
    }
    # 取数落点必须随路径下发（2026-12-15 缺陷）：提示词「工具返回字段怎么用」④ 恰恰教模型
    # 按 `dataset_hint.dataset` + `dataset_hint.params` 取整条路径（或用 `query_object` 走
    # run_semantic_query）；裁掉这三个字段，模型拿到的是一条**查不到数**的路径。
    # canonical 没声明就不编造空键 —— 空 dataset_hint 会被读成「有落点但没参数」。
    if path.get("window_sec") is not None:
        view["window_sec"] = path["window_sec"]
    if str(path.get("query_object") or "").strip():
        view["query_object"] = str(path["query_object"]).strip()
    hint = path.get("dataset_hint")
    if isinstance(hint, dict) and hint:
        view["dataset_hint"] = hint
    return view


def _resolve_network(objects: list[str], max_hops: int, system_scope_flag: bool,
                     include_system: bool = False) -> dict:
    """同步执行：图谱多跳遍历 + 按对象聚合的状态流转/行为路径口径。

    必须是同步函数并由调用方丢进线程：图查询与 canonical 读取都是阻塞 IO，
    留在事件循环上会把并发退化成串行（与 _retrieve_and_enrich 同理）。

    图不可达时**不再**叠加流程旁路：拿半份结果充数会让模型以为网络已经看过
    （no-silent-degradation）。旁路解析失败只标注 ``*_resolution=failed``，
    该值**不等于**「未建模」，调用方必须能区分。
    """
    from backend.semantics.graph_rag.link_graph import traverse_network

    out: dict = {"network_resolution": "ok"}
    try:
        out.update(traverse_network(objects, max_hops=max_hops,
                                    graph_uris=_business_graph_uris(system_scope_flag, include_system)))
    except Exception as e:  # noqa: BLE001 — 图不可达是本工具的主功能失败
        logger.exception("[traverse_business_network] 关系网络遍历失败（fail-loud）")
        out.update({
            "network_resolution": f"failed: {type(e).__name__}",
            "resolved": [], "unresolved": [], "nodes": [], "edges": [], "paths": [],
            "coverage": None,
        })
        return out

    # 建模时常把 primary_table 写进 aliases，它本身就是物理表名，不得随节点下发（护栏 §7）。
    for node in out.get("nodes") or []:
        if isinstance(node, dict):
            node["aliases"] = _public_aliases(node.get("aliases"))

    keys = [str(r.get("object_key") or "") for r in out.get("resolved") or []]
    degraded: list[str] = []

    try:
        from backend.modules.mind.rag.state_machine import resolve_state_machines
        sms, coverage = resolve_state_machines(object_keys=keys, keywords=objects,
                                               with_coverage=True)
        out["state_machines"] = sms
        out["state_machine_coverage"] = coverage
        out["state_machine_resolution"] = "ok"
    except Exception as e:  # noqa: BLE001 — 增强信息不毁主结果，但必须可诊断
        logger.warning("[traverse_business_network] 状态流转解析失败: %s", e)
        out["state_machines"] = []
        # 失败时不得给 coverage：给一个数字会被读成「扫过了，确实没建」。
        out["state_machine_coverage"] = None
        out["state_machine_resolution"] = f"failed: {type(e).__name__}"
        degraded.append("state_machines")

    try:
        from backend.modules.mind.rag.behavior_path import resolve_behavior_paths
        views = [_path_view(p) for p in resolve_behavior_paths(object_keys=keys, keywords=objects)]
        out["behavior_paths"] = views
        out["path_resolution"] = "ok"
        # 跨对象流程顺序的**唯一**事实源：步骤带 object_key 且涉及 ≥2 个对象。
        # 不同对象的状态机不得被拼成一条迁移（那是猜），这里只做筛选不做推断。
        out["cross_object_paths"] = [
            {"path_key": v["path_key"], "title": v["title"], "objects": v["objects"]}
            for v in views if len(v["objects"]) >= 2
        ]
    except Exception as e:  # noqa: BLE001
        logger.warning("[traverse_business_network] 行为路径解析失败: %s", e)
        out["behavior_paths"] = []
        out["cross_object_paths"] = []
        out["path_resolution"] = f"failed: {type(e).__name__}"
        degraded.append("behavior_paths")

    # 只回语义域标签，不回命名图 IRI（IRI 里带 ds 哨兵，属内部标识）。
    out["scope"] = {"graphs": ["business", "system"] if include_system else ["business"]}
    if degraded:
        out["degraded"] = True
        out["degraded_reason"] = degraded
    return out


def fit_network_result(result: dict, budget: int = MAX_TOOL_PAYLOAD_CHARS) -> dict:
    """把网络快照压进预算：先封顶流程旁路，再砍别名与远端节点，最后硬闸。

    每一刀都显式标注（``*_truncated`` / ``truncated_note``），不静默丢字段；
    砍掉的关系**不得**被读成「对象之间没关系」（note 里写明）。
    """
    if not isinstance(result, dict):
        return enforce_payload_budget(result, budget, "traverse_business_network")
    out = dict(result)
    edges_now = list(out.get("edges") or [])
    out["edges_total"] = int(out.get("edges_total") or len(edges_now))
    out["edges_returned"] = len(edges_now)
    out.setdefault("edges_truncated", out["edges_returned"] < out["edges_total"])
    for key in ("state_machines", "behavior_paths", "cross_object_paths"):
        rows = out.get(key)
        if isinstance(rows, list) and len(rows) > _MAX_NETWORK_FLOW_ITEMS:
            out[key] = rows[:_MAX_NETWORK_FLOW_ITEMS]
            out[f"{key}_truncated"] = True
    if payload_chars(out) <= budget:
        out.setdefault("truncated", False)
        return out

    # 第二刀：节点别名是冗余信息（业务名已在 name），先清空
    for node in out.get("nodes") or []:
        if isinstance(node, dict):
            node["aliases"] = []
    out["aliases_omitted"] = True
    if payload_chars(out) <= budget:
        out["truncated"] = True
        out["truncated_note"] = (
            f"业务网络已按 {budget} 字符预算裁剪：节点别名未下发（业务名见 name），关系与路径完整。"
            "需要别名时减少 objects 或降低 max_hops 重查。")
        return out

    # 第三刀：按 hop 由远及近砍节点（起点邻域优先保留），edges/paths 同步收敛
    for keep in (40, 24, 12, 6):
        nodes = list(out.get("nodes") or [])
        if len(nodes) <= keep:
            continue
        kept = nodes[:keep]
        kept_keys = {n.get("object_key") for n in kept}
        candidate = dict(out)
        candidate["nodes"] = kept
        candidate["edges"] = [e for e in (out.get("edges") or [])
                              if e.get("source") in kept_keys and e.get("target") in kept_keys]
        candidate["paths"] = [p for p in (out.get("paths") or [])
                              if p.get("from") in kept_keys and p.get("to") in kept_keys]
        candidate["nodes_shown"] = len(kept)
        candidate["nodes_total"] = len(nodes)
        candidate["edges_returned"] = len(candidate["edges"])
        candidate["edges_truncated"] = len(candidate["edges"]) < int(out["edges_total"])
        if payload_chars(candidate) <= budget:
            candidate["truncated"] = True
            candidate["truncated_note"] = (
                f"业务网络超出 {budget} 字符预算：仅保留离起点最近的 {len(kept)}/{len(nodes)} 个对象，"
                "其外的对象、关系与路径未下发（**不得**据此断言它们之间无关系）。"
                "需要更大范围时减少 objects 或分批查询。")
            return candidate

    # 边预算裁剪：edges 已按 hop 升序 + relation_kind 优先级排好，从尾部裁掉最不重要的边
    cur_edges = list(out.get("edges") or [])
    e_cands = sorted({int(len(cur_edges) * r) for r in (0.75, 0.5, 0.25)} | {30, 15, 5, 0}, reverse=True)
    for e_keep in e_cands:
        if e_keep >= len(cur_edges):
            continue
        candidate = dict(out)
        candidate["edges"] = cur_edges[:e_keep]
        candidate["edges_returned"] = e_keep
        candidate["edges_truncated"] = e_keep < int(out["edges_total"])
        candidate["truncated"] = True
        candidate["truncated_note"] = (
            f"业务网络超出 {budget} 字符预算：共 {out['edges_total']} 条关系仅下发优先级最高的前 {e_keep} 条"
            f"（edges_total={out['edges_total']}, edges_returned={e_keep}, truncated=true）。"
            "未下发关系**不得**据此断言为无关系；请减少 objects 或降低 max_hops 分批查询。")
        if payload_chars(candidate) <= budget:
            return candidate
    return enforce_payload_budget(out, budget, "traverse_business_network")


async def traverse_business_network(args):
    """多跳业务网络：从对象出发看关系网络、起点间路径与按对象聚合的流程口径（只读，不取数）。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.observability import record_span

    ctx = get_execution_context()
    t0 = time.perf_counter()
    try:
        objects = _dedupe(_split_multi(args.get("objects")) or _split_multi(args.get("object")))
        if not objects:
            return _text({"error": "请传 object 或 objects（业务对象名/别名，多个用逗号分隔或 JSON 数组）"},
                         is_error=True)
        inputs_truncated = len(objects) > _MAX_NETWORK_OBJECTS
        objects = objects[:_MAX_NETWORK_OBJECTS]
        try:
            max_hops = int(args.get("max_hops") or 2)
        except (TypeError, ValueError):
            max_hops = 2
        max_hops = max(1, min(_MAX_NETWORK_HOPS, max_hops))

        from backend.modules.mind.execution.sdk_tools.scoped_metadata import system_scope
        system_scope_flag = system_scope(ctx)
        include_system = _truthy_arg(args.get("include_system"))

        result = await asyncio.to_thread(
            _resolve_network, objects, max_hops, system_scope_flag, include_system)
        if result.get("network_resolution") != "ok":
            # 图不可达 = 主功能失败：显式报错，不得把空网络说成「对象之间没关系」。
            return _text({
                "error": ("业务关系网络未解析完成（知识图谱不可用），本次未获得任何关系结论；"
                          "**不得**据此断言对象之间无关系。可改用 knowledge_search 查已同步的本体文档。"),
                "network_resolution": result.get("network_resolution"),
            }, is_error=True)

        if not result.get("resolved"):
            return _text({
                "error": ("传入的对象名在业务本体中一个都对不上；不得改写或自造名称，"
                          "请从 candidates 里选真实存在的对象重查，或用 get_metrics 确认名称。"),
                "unresolved": result.get("unresolved") or [],
                "objects_scanned": (result.get("coverage") or {}).get("objects_scanned"),
            }, is_error=True)

        if inputs_truncated:
            result["inputs_truncated"] = True
            result["inputs_shown"] = objects
        result["max_hops"] = max_hops
        result["include_system"] = include_system
        result["scope"] = "business+system" if include_system else "business"
        how_to_map = _network_relation_how_to(ctx)
        node_hops = {str(n.get("object_key") or ""): int(n.get("hop") or 0)
                     for n in (result.get("nodes") or []) if isinstance(n, dict)}
        rel_rank = {"sql_join": 0, "key_map": 1, "semantic_only": 2}
        sorted_edges = []
        for e in (result.get("edges") or []):
            if not isinstance(e, dict):
                continue
            e = dict(e)
            rk = str(e.get("relation_kind") or (
                "sql_join" if e.get("join_registered") else "semantic_only"))
            e["relation_kind"] = rk
            e["how_to"] = how_to_map.get(rk, how_to_map["semantic_only"])
            hop = min(node_hops.get(str(e.get("source") or ""), 99),
                      node_hops.get(str(e.get("target") or ""), 99))
            sorted_edges.append((hop, rel_rank.get(rk, 3), str(e.get("source") or ""),
                                 str(e.get("target") or ""), e))
        sorted_edges.sort(key=lambda t: t[:4])
        result["edges"] = [t[4] for t in sorted_edges]
        result["edges_total"] = len(result["edges"])
        fitted = fit_network_result(result)
        # 归因不写敏感 SQL/PII，仅规模 + 耗时（护栏 §9）
        record_span(kind="retrieval", name="traverse_business_network", status="success",
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    input_text=",".join(objects)[:200],
                    output_text=f"nodes={len(fitted.get('nodes') or [])} "
                                f"edges={len(fitted.get('edges') or [])} "
                                f"paths={len(fitted.get('paths') or [])}")
        return _text(fitted, compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS)
    except Exception:
        logger.exception("业务关系网络遍历失败")
        return _text({"error": "业务关系网络未完成，请稍后重试或联系管理员"}, is_error=True)


#: list_datasets 工具整体字符预算硬门（远低于宿主 harness 单次工具结果大小上限）
LIST_DATASETS_MAX_CHARS = 24_000
_LIST_DATASETS_DESC_MAX = 120


async def list_datasets(args):
    """列出当前用户可见的 BI 数据集(治理建模层)：默认隔离会话直建产物，分页+字符预算硬门。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    args = args or {}
    try:
        from backend.modules.viz.services import dataset_service
        identity = {
            "user_id": (ctx.user_id if ctx else 0) or 0,
            "username": (ctx.username if ctx else "") or "",
            "role": (ctx.user_role if ctx else "") or "",
            "workspace_id": (ctx.workspace_id if ctx else 0) or 0,
        }
        keyword = str(args.get("keyword") or "").strip()
        object_key = str(args.get("object_key") or "").strip()
        include_adhoc = bool(args.get("include_adhoc", False))
        try:
            limit = int(args.get("limit") if args.get("limit") is not None else 50)
            offset = int(args.get("offset") or 0)
        except (TypeError, ValueError):
            return _text({"error": "limit/offset 必须为整数（limit 1..200，offset >= 0）"}, is_error=True)
        limit = max(1, min(limit, 200))
        offset = max(0, offset)

        def _fetch():
            rows = dataset_service.list_datasets(
                identity, keyword=keyword, exclude_adhoc=not include_adhoc,
                object_key=object_key, limit=limit, offset=offset, keep_unexecutable=True)
            total = dataset_service.count_datasets(
                identity, keyword=keyword, exclude_adhoc=not include_adhoc, object_key=object_key)
            excluded = 0
            if not include_adhoc:
                raw_total = dataset_service.count_datasets(
                    identity, keyword=keyword, exclude_adhoc=False, object_key=object_key)
                excluded = max(0, int(raw_total) - int(total))
            return rows or [], int(total), excluded

        items, total, excluded_adhoc_count = await asyncio.to_thread(_fetch)

        def _compact(d: dict) -> dict:
            raw_desc = str(d.get("description") or "")
            desc_cut = raw_desc[:_LIST_DATASETS_DESC_MAX]
            return {
                "id": d["id"], "name": d["name"], "source_type": d["source_type"],
                "object_key": d.get("object_key") or "",
                "description": desc_cut,
                "description_truncated": len(raw_desc) > _LIST_DATASETS_DESC_MAX,
                "field_count": d.get("field_count"),
                # 可用数据源范围只回业务名（护栏 §7）：多源数据集靠 site/datasource 逐查询定源
                "datasource": d.get("datasource_name") or "",
                "available_datasources": d.get("available_source_names") or [],
            }

        compact_items = [_compact(d) for d in items]

        def _envelope(kept: list[dict], budget_cut: bool) -> dict:
            returned = len(kept)
            has_next = bool(kept) and (offset + returned < total)
            env = {
                "datasets": kept,
                "total": total,
                "returned": returned,
                "offset": offset,
                "next_offset": (offset + returned) if has_next else None,
                "truncated": bool(budget_cut or has_next),
                "excluded_adhoc_count": excluded_adhoc_count,
                "usage": ("分页/关键词清单工具：用 query_dataset(name=...) 取数（内置 RLS/脱敏，与看板同口径）；"
                          "禁止不带 keyword/object_key 连续全量翻页搬运，请用 keyword/object_key 精准查。"
                          "available_datasources 多于 1 个源时用 site 或 datasource（业务名）指定目标源。"),
            }
            if excluded_adhoc_count > 0:
                env["adhoc_hint"] = (
                    f"另有 {excluded_adhoc_count} 个会话直建数据集已隐藏，传 include_adhoc=true 可查看。")
            if budget_cut:
                env["hint"] = (
                    "本页超出单次结果字符预算，已缩减返回条数（未回的行可用 next_offset 续取，"
                    "但更推荐用 keyword 或 object_key 缩小范围）。")
            return env

        # 整体字符预算硬门：超预算缩减当前页返回条数（保留前缀顺序），绝不整包爆 harness 上限
        kept = compact_items
        budget_cut = False
        while True:
            env = _envelope(kept, budget_cut)
            size = len(json.dumps(env, ensure_ascii=False, default=str))
            if size <= LIST_DATASETS_MAX_CHARS or not kept:
                break
            budget_cut = True
            keep_n = max(1, int(len(kept) * 0.7)) if len(kept) > 1 else 0
            kept = kept[:keep_n]
        return _text(_envelope(kept, budget_cut), compact=True,
                     max_chars=LIST_DATASETS_MAX_CHARS, tool_name="list_datasets")
    except Exception as e:
        logger.error("list_datasets error: %s", e)
        return _text({"error": str(e)}, is_error=True)


async def query_dataset(args):
    """按数据集取数(治理建模层): 权限/RLS/scopes/审计服务端施加."""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    try:
        from backend.modules.viz.services import dataset_service
        identity = {
            "user_id": (ctx.user_id if ctx else 0) or 0,
            "username": (ctx.username if ctx else "") or "",
            "role": (ctx.user_role if ctx else "") or "",
            "workspace_id": (ctx.workspace_id if ctx else 0) or 0,
        }
        ds = None
        ds_id = int(args.get("dataset_id") or 0)
        if ds_id:
            ds = await asyncio.to_thread(dataset_service.get_dataset, ds_id)
        elif args.get("name"):
            ds = await asyncio.to_thread(
                dataset_service.get_dataset_by_name, str(args["name"]).strip())
        if not ds:
            return _text({"error": "数据集不存在, 先用 list_datasets 查看可用数据集"},
                         is_error=True)
        params = {
            "dimensions": args.get("dimensions") or [],
            "measures": args.get("measures") or [],
            "filters": args.get("filters") or [],
            "order": args.get("order") or [],
            "limit": args.get("limit") or 200,
            "args": args.get("args") or args.get("variables") or {},
            # 选源只接业务名（站点名/源名），服务端在“可用范围 ∩ 角色授权集”内定源
            "site": args.get("site") or "",
            "datasource": args.get("datasource") or "",
            "preferred_datasource_id": int((ctx.datasource_id if ctx else 0) or 0),
        }
        result = await asyncio.to_thread(
            dataset_service.query_dataset, int(ds["id"]), params, identity)
        # 数据源黑盒（护栏 §7）：剥离生成 SQL / 内部标识 / **物理表名清单**。
        # `resolved_tables` 是数据集编译触及的物理表名清单（dataset_service._query_sql 随结果返回），
        # 2026-12-15 缺陷：黑名单式 pop 漏了它 —— 工具一授权给 AS-BOT，物理表随每次取数下发。
        # 出站守卫已把它列为禁发键（fail-loud），此处剥离是工具层的第一道。
        physical_tables = [str(t) for t in (result.get("resolved_tables") or [])]
        for k in ("sql", "base_sql", "secured_sql", "datasource_id", "catalog_ref",
                  "resolved_tables", "physical_table", "provenance", "security_context"):
            result.pop(k, None)
        # 治理串与 run_semantic_query 同源（safe_governance_notes）：物理列名→业务名，
        # 不自造第二套口径；label_map 取本数据集 field_config 的「字段→业务名」。
        from backend.semantics.contract import safe_governance_notes as _safe_governance_notes
        from backend.semantics.sql_params import parse_json_obj
        fields = parse_json_obj(ds.get("field_config"), []) or []
        label_map = {str(f.get("field")): str(f.get("label") or f.get("field"))
                     for f in fields if isinstance(f, dict) and f.get("field")}
        gov = {k: result.pop(k, None) for k in ("applied_rls", "masked_columns")}
        if any(gov.values()):
            result.update(_safe_governance_notes(
                list(gov.get("applied_rls") or []),
                list(gov.get("masked_columns") or []),
                label_map=label_map, redact=physical_tables))
        return _text(result)
    except Exception as e:
        logger.error("query_dataset error: %s", e)
        return _text({"error": str(e)}, is_error=True)


#: 单份场景正文下发上限（字）：现网场景正文 0.5~2KB，超出多数是正文里贴了探数结果/示例数据；
#: 截断必须显式标 content_truncated（不得把"截了一半"当成"完整方案"交给模型）。
_SCENARIO_CONTENT_MAX_CHARS = 4000


async def search_analysis_scenarios(args):
    """分析场景检索（只读、不返数据行）：拿回某分析域的业务分析方式作**参考**。

    它不是取数入口，也不是 `match_quick_paths` 的第二套注入：后者靠触发词每轮自动注入，
    本工具是模型自判"不知道该抽哪些维度"时主动发的一次按域 BM25 检索（技能正文里给了判据）。
    可见性门控与自动注入同源（主体授权 + 归属可见性），绕开就是越权信息面。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    question = str(args.get("question") or "").strip()
    if not question:
        return _text({"error": "question 必填：把你本轮要分析的业务问题原样传进来（它同时是检索词）",
                      "code": "QUESTION_REQUIRED"}, is_error=True)
    domain = str(args.get("domain") or "").strip()
    try:
        top_k = max(1, min(5, int(args.get("top_k") or 3)))
    except (TypeError, ValueError):
        top_k = 3

    try:
        from backend.core import scenario_access
        from backend.modules.mind.execution import quick_paths
        from backend.modules.mind.execution.sdk_tools.scoped_metadata import system_scope

        uid = int((ctx.user_id if ctx else 0) or 0)
        ws = int((ctx.workspace_id if ctx else 0) or 0)
        ds = int((ctx.datasource_id if ctx else 0) or 0)
        # 两道门都靠服务端从可信身份派生，不接受 LLM 传入任何 id：
        # 主体门（角色数据源授权 → 可见对象）+ 归属门（private/role/public）。
        allowed = scenario_access.visible_subject_keys(
            uid, ws, role=(ctx.user_role if ctx else "") or "", system_scope=system_scope(ctx))
        viewer = scenario_access.viewer_from_user(uid, (ctx.user_role if ctx else "") or "")
        result = quick_paths.search_scenarios(
            question, workspace_id=ws, datasource_id=ds,
            allowed_subjects=allowed, viewer=viewer, domain=domain, limit=top_k)
    except Exception as e:  # noqa: BLE001 — 检索不通必须显式报错，不能回空当"没配场景"
        logger.error("search_analysis_scenarios error: %s", e)
        return _text({"error": f"分析场景检索不可用: {e}",
                      "code": "SCENARIO_SEARCH_UNAVAILABLE"}, is_error=True)

    if result.get("empty_reason") == "domain_unresolved":
        cands = result.get("domain_candidates") or []
        return _text({
            "error": (f"分析域「{domain}」没能唯一对上已登记的域"
                      + (f"；可选：{'、'.join(cands[:12])}" if cands else "；当前身份下没有可用场景的域")),
            "code": "DOMAIN_UNRESOLVED", "candidates": cands,
            "hint": "要么不传 domain 做全域检索，要么用上面清单里的原名重试；不得自己编一个域名。",
        }, is_error=True)

    scenarios = []
    for h in result.get("hits") or []:
        content = str(h.get("content") or "")
        row = {"title": h.get("title") or "", "domains": h.get("domains") or [],
               "scenario": h.get("scenario") or "",
               "objects": [str(s) for s in (h.get("subjects") or [])][:8],
               "matched_triggers": h.get("matched_triggers") or [],
               "matched_terms": h.get("matched_terms") or [],
               "score": h.get("score"), "match": h.get("match") or "",
               "content": content[:_SCENARIO_CONTENT_MAX_CHARS]}
        if len(content) > _SCENARIO_CONTENT_MAX_CHARS:
            row["content_truncated"] = True
        # 场景绑了报告模板时只回"有"：模板版式由服务端命中时注入，工具侧不重复一份契约
        if h.get("report_template"):
            row["has_report_template"] = True
        scenarios.append(row)

    out = {"scenarios": scenarios, "total": len(scenarios),
           "engine": result.get("engine") or "none",
           "search": {"keywords": result.get("keywords") or [],
                      "scanned": result.get("scanned") or 0,
                      "hidden": result.get("hidden") or 0,
                      "rejected": result.get("hidden_reasons") or []},
           "available_domains": result.get("domains") or [],
           "domain_matched": result.get("domain_matched") or []}
    if not scenarios:
        scanned = out["search"]["scanned"]
        hidden = out["search"]["hidden"]
        out["note"] = (
            "没检索到相关分析场景。" if not scanned and not hidden else
            f"已扫描 {scanned} 个可见场景，无相关项" + (f"；另有 {hidden} 个因当前身份无权而隐去" if hidden else "")
        ) + "——**这不等于平台没有该域的口径**，也不等于不能取数：按通用方法继续，或换措辞/换域重试。"
    else:
        out["note"] = ("以下是**业务分析参考**（该域通常怎么拆维度、防哪些错），不是强制流程也不是口径权威："
                       "与 get_metrics 实时目录、本体口径冲突时以那两者为准；对象/指标/维度名仍须现查现用，"
                       "不得从场景正文里的旧名字直接复制。")
    return _text(enforce_payload_budget(out, MAX_TOOL_PAYLOAD_CHARS, "search_analysis_scenarios"))


# 工具元信息(name / description / schema / annotations)
TOOL_SPECS = [
    {
        "name": "get_metrics",
        "description": (
            "指标定义检索：对象级语义目录（字典层）已登记的可用名称，是 object/metric/dimension 命名的**最终裁决者**（不止于工具）。"
            "但**它不是每次取数的必经步骤**：知识库的平台语义层文档（knowledge_search 返回的 dict_candidates）"
            "同样含对象/指标/维度/别名/枚举，那里已给出可用名称且未标 doc_stale 时可直接取数，不必再调本工具。"
            "需要它兜底的情形：检索无命中/dict_verify=empty、doc_stale=true（文档落后于本体）、或要某对象的完整口径清单。"
            "指标/维度名只能从本目录或平台语义层文档原文复制（name 或任一 alias 都合法，系统自动解析别名），"
            "不要凭术语表、SQL 结果或常识推断、改写或另造；目录与平台语义层文档都没有的名称一律不得使用。"
            "趋势用 is_time=true 的维度并配 time_grain；enum 给出枚举码值→业务名，filter 两种写法都可；"
            "relations 列出对象间关联；dimensions/metrics 的 name/aliases/unit/口径以本目录返回为准。"
            "keyword 与 object 至少其一：已知对象用 object=\"<object_key>\" 一次拿全该对象全量字典指标/维度（mode=object_full）；"
            "按词检索时用 keyword（多个概念逗号分隔或 JSON 数组一次带齐），**只回命中条目**（BM25+子串排序取 topK），"
            "每个对象附 metric_total/dimension_total（该对象一共多少条），避免整层字典超预算被截断。"
        ),
        "schema": {"keyword": Annotated[Optional[str],
                     "指标/维度/对象的业务关键词（与 object 二选一）。多个概念一次带齐："
                     "逗号分隔或 JSON 数组，如「订单,成交额」；两者都空会被拒，不做全量列举"],
                   "object": Annotated[Optional[str],
                     "对象 key（下钻）：取该对象**全量**指标/维度，替代过去靠命中隐式获得的整对象补全"],
                   "top_k": Annotated[Optional[int],
                     "命中条目上限（5~30，默认 8）；泛词命中太多时上调，要精确时下调"]},
        "handler": get_metrics,
    },
    {
        "name": "get_glossary",
        "description": (
            "Search the business glossary for term definitions and field mappings "
            "(e.g. what '华东' or '活跃用户' means in this business). "
            "Pass ALL terms you need in ONE call via `keywords` (comma-separated or JSON array) "
            "instead of calling repeatedly — 多关键词已在服务端合成一次查询。 "
            "Use this to translate business terms before writing SQL filters. "
            "仅限业务黑话/枚举口径的翻译；入口地址、联系方式、组织分工这类事实问题不在术语表里，"
            "不要用本工具去补 knowledge_search 的未命中。"
        ),
        "schema": {
            "keyword": Annotated[Optional[str], "Single term keyword in Chinese or English; empty means list all"],
            "keywords": Annotated[Optional[str], "Multiple terms in ONE call, comma-separated or JSON array, e.g. '华东,活跃用户' — merged & deduped"],
        },
        "handler": get_glossary,
    },
    {
        "name": "query_by_tags",
        "description": (
            "Find data entities (tables etc.) by tag conditions, e.g. entities tagged '财务' AND '核心'. "
            "tag_conditions is a JSON string: {\"conditions\": [{\"tag_id\": 1}], \"operator\": \"AND\"}."
        ),
        "schema": {"tag_conditions": Annotated[str, 'JSON string, e.g. {"conditions": [{"tag_id": 1}], "operator": "AND"}']},
        "handler": query_by_tags,
    },
    {
        "name": "knowledge_search",
        "description": (
            "Retrieve authoritative business context for natural-language questions. "
            "服务端会并行检索**全部已绑定的知识库**（平台同步的 QMind 本体文档、以及企业维护的"
            "外部语料）并按名次归并，你不需要也不应该选通道。平台同步库里含**最新**本体模型文档"
            "(objects/metrics/dimensions/SQL-template variables) — 先查一次再作答。 "
            "优先传 1~3 个最相关问题；确需多个问法时用 `questions` 一次并发提交（最多 8 个）。"
            "不要把大量同义措辞堆进一次调用：服务端会按总字符预算保留相关片段并在 truncated 中显式标注；"
            "需要完整上下文时，用更窄的问题单独检索。 "
            "每条结果带 `knowledge_base`/`corpus_origin`：`platform_synced` 可作口径解释与建模上下文，"
            "`external` 只作背景与资料事实，**不得**拿它当指标/维度名称权威（名称以平台语义层文档与 get_metrics 为准）；"
            "引用结论时照 `citations` 里的标题说出处。 "
            "When hit_object_keys is returned, prefer copying those keys verbatim as the "
            "`object` of run_semantic_query (they are the KB-recognized ontology objects; verify "
            "names still exist in get_metrics if doc_stale=true). "
            "`dict_candidates` 是 KB 命中对象下**已与字典核对**的指标/维度名（含 kind/别名/枚举业务名），"
            "可直接用作 run_semantic_query 的 object/metrics/dimensions；`dict_verify=empty` 表示问题"
            "字面没接上已登记口径，发查询前先用 get_metrics(keyword=...) 确认名称，不得自造；"
            "`dict_warning` 出现时表示文档落后于本体，名称以 dict_candidates/get_metrics 为准。 "
            "无命中时回退本地元数据检索（BM25 + graph），并在 `sources`/`degraded` 里如实标注；"
            "部分库未能检索时会带原因返回，不得把“没问到”当成“库里没有”。 "
            "`state_machines[]` 是命中对象的**状态流转口径**：`property` 是流转的属性业务名，`states` 是该属性"
            "全部状态业务名，`transitions[]` 的 `from`/`to`/`trigger`/`condition`/`reversible` 说明状态怎么变；"
            "回答“状态流转/卡在哪一步”用它，分析卡点时把 `property` 当维度分组。"
            "同一对象有多个相互独立的状态维度时逐条下发并带 `dimension`（如「可用状态」与「认证状态」），"
            "**不得**把不同维度的状态名当成同一个状态列。"
            "`state_details[]` 给出每个状态的业务含义与 `is_initial`（初始态可能没有任何迁移边）。"
            "`states_unverified=true` 表示该属性没声明枚举，状态名未经值域校验，不得当权威枚举用。"
            "`by_action_nature=static` 的动作是**业务过程描述，AI 不可执行**，不得声称能做或已做；"
            "`state_machine_resolution=failed` 表示解析不可用（**不等于**未建模），无命中才说「状态流转尚未建模」，"
            "两种情况都不得自行推测迁移规则。"
            "输入契约：`question`（单问）或 `questions`（多问 JSON 数组/逗号分隔，≤8）；可选 `scope`（`'all'` 默认 / `'semantic'` 只留平台同步语义语料，"
            "回 `scope_applied`/`filtered_external_count`，零命中不回退外部 FAQ 充数）与 `include_details`（默认 false，状态机/路由/长尾边界只回摘要计数/键名"
            "并在 `details_omitted` 标明，true 才展开全文）。"
            "返回契约：主数组恒为 `chunks`（单问即命中片段；多问为带 `question` 归属的汇总片段，另附 `by_question` 摘要与 `results` 分问明细）。"
            "查完整对象指标/维度清单直接 `get_metrics(object=...)` 一次拿全，不必连发多次 RAG。"
            "`state_machine_coverage` 给出本次实际扫描的模型/对象数（active 口径）：`state_machines=[]` 时先看它——"
            "有覆盖量才能说「已扫描 N 个模型 M 个对象，均未声明状态流转」，否则只能说本次未命中。"
            "`edge_cases[]` 是命中对象的**长尾边界口径**：异常/例外情况下业务怎么处置（`situation`/`handling`），"
            "`related_states`/`related_rules`（含规则人话 `statement`）指向约束它的状态与规则；"
            "回答“这种情况怎么办/例外怎么处理”用它，**不得**自行推测未登记的例外处置口径；"
            "`edge_case_resolution=failed` 表示解析不可用（**不等于**未建模）。 "
            "仅用于业务本体/口径建模上下文；系统运营/用量/活跃类问题（如“近N天有多少人用 chat”）"
            "请用 system_usage / system_overview，不要用本工具。"
        ),
        "schema": {
            "question": Annotated[Optional[str], "Single natural-language question, e.g. '上个月的销售额'"],
            "questions": Annotated[Optional[str], "Prefer 1~3 focused questions; max 8 in one concurrent call — results aligned by order and capped by total char budget"],
            "scope": Annotated[Optional[str], "'all' (default, includes external background corpus) or 'semantic' (only platform_synced ontology docs; zero-hit never falls back to external FAQ)"],
            "include_details": Annotated[Optional[bool], "Default false: state_machines/routes/edge_cases return compact summaries with details_omitted; set true for full transition/edge-case text"],
        },
        "handler": knowledge_search,
    },
    {
        "name": "traverse_business_network",
        "description": (
            "业务关系网络（**只读结构，不返回数据行**）：从对象出发看多跳关系网络、起点之间的最短路径，"
            "以及按对象聚合的流程口径（状态流转 + 跨对象有序路径）。回答「这两个对象怎么串起来」"
            "「案例和订单组合起来的业务流程是什么」「A 到 B 经过哪些对象」这类**跨对象/多跳**问题时用它；"
            "取数仍然只用 run_semantic_query。 "
            "与 knowledge_search 的分工：知识库文档按对象分段，只给 1 跳关系语义且不含物理关联信息；"
            "本工具补三样它给不了的——① 多跳路径视图（`paths[]`，按跳数从少到多）；"
            "② 每条关系是否登记了可编译的物理关联（`join_registered`）；③ 按对象聚合的流程口径。"
            "知识库已能回答的就不必调本工具。 "
            "`object`/`objects` 只能传业务名、别名或 object key，**不得改写、不得自造**；"
            "对不上的名称会进 `unresolved` 并回抛 `candidates` 真实候选，全部对不上时整体报错（宁缺勿错）。 "
            "`nodes[].hop` 是离最近起点的跳数（0=起点）；`edges[]` 只给声明方向，"
            "`join_registered=false` 表示该关系是语义/路由型或业务键映射关系、**没有可编译的物理关联**，"
            "不得把它当成 run_semantic_query 的跨对象 SQL 取数链（那会取不到数）。 "
            "`edges[].relation_kind` 三态：`sql_join`（可编译单 SQL JOIN）/ `key_map`（跨源业务键映射，附 `key_map` 有序业务键对，"
            "不可单 SQL JOIN，按 `how_to` 在沙箱脚本内循环语义查询本地关联）/ `semantic_only`（纯语义关系）；"
            "`how_to` 已按本轮实际授权与模式生成，未授权通道不会承诺。"
            "默认只遍历业务图（即使会话有 system 工具组也不混 `account` 等系统节点）；确需系统能力关系时显式传 `include_system=true`"
            "（返回 `scope.graphs` 如实反映）。边按 hop 与关系类型排序，返回 `edges_total`/`edges_returned`/`truncated`，"
            "被预算裁掉的边数显式可见。 "
            "`state_machines[]` 是**各对象自己的**状态流转口径：不同对象的状态机不得拼成一条迁移；"
            "跨对象的先后顺序只认 `behavior_paths[].steps`（每步带 `order` 与 `object_key`），"
            "`cross_object_paths[]` 列出其中真正跨 ≥2 个对象的路径（其 steps 见 behavior_paths）。"
            "`cross_object_paths=[]` 且 `path_resolution=ok` 才是「尚未建模跨对象流程」；"
            "`path_resolution` / `state_machine_resolution` 为 `failed: ...` 表示解析不可用（**不等于**未建模），"
            "此时 `degraded=true` 且 `degraded_reason` 列出失败项，不得自行推测流程顺序。 "
            "图不可达时本工具整体报错（`network_resolution=failed: ...`），"
            "**不得**把报错当成「对象之间没关系」。"
            "`truncated`/`truncated_note` 出现时，未下发的对象与关系**不得**断言为无关系。 "
            "多个对象一次带齐（最多 6 个），不要拆成多轮；`max_hops` 1~3（默认 2）。"
            "`behavior_paths[]` 自带取数落点：`dataset_hint.dataset` + `dataset_hint.params` 用 `query_dataset` 取**整条路径**（`dataset_hint.dimensions/metrics` 可再下钻一层），`query_object` 用 `run_semantic_query`；`window_sec` 是判序窗口。步骤与窗口已按口径声明好，**不得**把各步数据并列起来自己拼转化率（分子分母与样本量都会错）；canonical 未声明落点时不编造空键，此时该路径只能当结构参考。"
        ),
        "schema": {
            "object": Annotated[Optional[str], "单个业务对象名/别名/object key，如「案例」"],
            "objects": Annotated[Optional[str], "多个对象一次带齐（最多 6 个）：逗号分隔或 JSON 数组，如「案例,订单」"],
            "max_hops": Annotated[Optional[int], "展开跳数 1~3，默认 2；超过 3 跳语义层也编译不出取数链"],
            "include_system": Annotated[Optional[bool], "Default false: traverse business graph ds:0 only (never mixes system account/role nodes). Set true to also include system capability graph."],
        },
        "handler": traverse_business_network,
    },
    {
        "name": "list_datasets",
        "description": (
            "List published BI datasets visible to the current user (governed modeling layer on "
            "top of the ontology) as compact summaries with server-side pagination. By default "
            "AI chat ad-hoc session-created datasets ('ai_session') are excluded and reported via "
            "excluded_adhoc_count (pass include_adhoc=true to include them). Returns total, returned, "
            "offset, next_offset, truncated; descriptions are capped at 120 chars. Use keyword or "
            "object_key to narrow down; do NOT loop paging the entire catalog without filters. "
            "Each dataset has a stable name, fields (dimensions/measures) and row-scope policy. "
            "Prefer querying a published dataset over ad-hoc run_semantic_query when one matches "
            "the user's question — same numbers as dashboards."
        ),
        "schema": {
            "keyword": Annotated[Optional[str], "Optional name/description keyword"],
            "object_key": Annotated[Optional[str], "Optional owning business object key filter (exact match)"],
            "include_adhoc": Annotated[Optional[bool], "Include AI session ad-hoc datasets (default false; excluded count is always reported in excluded_adhoc_count)"],
            "limit": Annotated[Optional[int], "Page size 1..200 (default 50)"],
            "offset": Annotated[Optional[int], "Pagination offset >= 0 (default 0); use next_offset from the previous response"],
        },
        "handler": list_datasets,
    },
    {
        "name": "query_dataset",
        "description": (
            "Fetch rows from a published BI dataset by name (or dataset_id). Server applies "
            "permissions/RLS/sensitive masking/row-scope/audit — identical governance as "
            "dashboards. dimensions/measures must be copied from the dataset field list "
            "(see list_datasets or dataset detail). filters: [{field, op(eq|ne|gt|gte|lt|lte|in|like), value}]. "
            "A dataset may declare multiple usable datasources (available_datasources): pick one per "
            "query with site (site business name) or datasource (datasource business name) — never an id; "
            "if it stays ambiguous the server returns the candidate business names instead of guessing."
        ),
        "schema": {
            "name": Annotated[Optional[str], "Exact dataset name from list_datasets"],
            "dataset_id": Annotated[Optional[int], "Alternative: numeric dataset id"],
            "site": Annotated[Optional[str], "Business site name to run against, e.g. '中国' / '国际' (multi-site datasets)"],
            "datasource": Annotated[Optional[str], "Business datasource name to run against, e.g. 'prd-cn' (takes precedence over site when both)"],
            "dimensions": Annotated[Optional[list], "Dimension field names to group by"],
            "measures": Annotated[Optional[list], "Measure field names to aggregate"],
            "filters": Annotated[Optional[list], "[{field, op, value}] conditions"],
            "order": Annotated[Optional[list], "[{by, desc}] ordering"],
            "limit": Annotated[Optional[int], "Max rows (default 200)"],
            "args": Annotated[Optional[dict], "Declared dataset variables {name: value} (from dataset variables)"],
        },
        "handler": query_dataset,
    },
    {
        "name": "search_analysis_scenarios",
        "description": (
            "检索**分析场景**（管理员维护的业务分析玩法）：拿回某个分析域“一般按哪些维度拆、"
            "哪两个量不能混算、哪些码值不能自编、下钻顺序”的**参考性指导**。不取数、不返数据行。\n"
            "**什么时候调**（命中任一条）：① 需要多维拆解而 get_metrics 目录里没有现成指标组合；"
            "② 有指标但不知道该按哪些维度切（用户行为/路径/分层/漏斗类典型）；③ 语义层回抛歧义或"
            "未命中，且 knowledge_search 也没给可执行维度的答案；④ 跳对象/跳数据源的行为链路分析。\n"
            "**什么时候不调**：指标、时间窗、维度都已明确（简单“多少/趋势/排名”）→ 直接取数，"
            "调它只会白烧一次往返；也不要在取数失败后拿它当“重试借口”（失败原因在返回体里）。\n"
            "question 传本轮业务问题原句（它同时是检索词）；domain 可选，传分析域的**业务名**"
            "（如「设备与扫描」「平台请求日志」），可用值在返回体的 available_domains，不要猜、不传 id。\n"
            "结果是**参考不是强制**，也不是名称权威：与 get_metrics / 本体口径冲突时以那两者为准；"
            "没命中不等于平台没有该口径（返回体会告实际扫了多少个、多少个因无权而隐去）。\n"
            "用户在本轮用 `/` 显式选了场景时服务端已自动注入，**不必**再调本工具重复取。"
        ),
        "schema": {
            "question": Annotated[str, "本轮要分析的业务问题原句（必填，同时作为检索词）"],
            "domain": Annotated[Optional[str],
                        "可选：分析域业务名，先收窄到一个域再检（取自 available_domains）"],
            "top_k": Annotated[Optional[int], "返回条数 1~5，默认 3；领域相近想多比对时上调"],
        },
        "handler": search_analysis_scenarios,
    },
]

READONLY_ANNOTATIONS = {"readOnlyHint": True}


def build_semantic_server(backend: str = "qoder", tool_names=None):
    """构建 semantic 进程内 MCP server(qoder / claude).

    Phase 3 将 run_semantic_query 归入本组（与 retrieval 类工具同层），
    保证 agent 只需开启 “semantic” 即可拿到完整“发现对象 + 下意”工具集。
    tool_names 给定时只注册被选中的工具(AS-BOT 粒度逐个控制)。
    """
    from backend.modules.mind.execution.sdk_tools.compat import make_server, make_tool
    from backend.modules.mind.execution.sdk_tools.semantic_query import (
        TOOL_SPECS as SEMANTIC_QUERY_SPECS,
    )

    specs = list(TOOL_SPECS) + list(SEMANTIC_QUERY_SPECS)
    if tool_names is not None:
        selected = set(tool_names)
        specs = [s for s in specs if s["name"] in selected]
    tools = [
        make_tool(backend, s["name"], s["description"], s["schema"],
                  s["handler"], annotations=READONLY_ANNOTATIONS)
        for s in specs
    ]
    return make_server(backend, "datahub_semantic", tools)
