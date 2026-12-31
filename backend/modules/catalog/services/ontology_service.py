"""Ontology Modeling Service — FDE 对象中心本体（本地轻量实现）。

工作流：页面发起『生成本体模型』任务（自动创建 AS-BOT 会话，归纳由 qoder agent 完成）→
服务端确定性校验/合并后落库生成草案(JSON 事实源) → 用户检查/编辑 → 确认激活 →
逐对象 MD 段写入 adh_ontology_objects（元数据库，供对象关键词检索与前端预览）。

本模块不调用任何 LLM：归纳属 AS-BOT 会话任务，这里只提供素材（build_generation_batches）
与确定性落库（save_generated_draft），避免出现第二条 LLM 生成通道。

三格式：JSON（接口流转，唯一事实源）/ YAML（结构可读）/ MD（AI 识别与检索）。
保存 JSON 时服务端重新派生 YAML/MD，保证三格式一致。
"""

import json
import logging
import re
import time
from datetime import datetime
from typing import Optional

import yaml

from backend.common.db.metadata_db import get_metadata_conn
from backend.modules.catalog.services import metric_formula as _metric_formula
from backend.modules.catalog.services import physical_ref as _physical_ref
from backend.semantics.dialect import function_call_name as _function_call_name

logger = logging.getLogger(__name__)

# 每批归纳素材的最大表数（超出按 domain_tag 分批，由 AS-BOT 分批归纳后合并）
BATCH_MAX_TABLES = 20


def _gen_id() -> int:
    return int(time.time() * 1000000)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_EMBEDDING_DIM = 768


def _placeholder_embedding() -> str:
    """Zero-vector placeholder for the logically-disabled embedding column.

    The column is retained (Doris ARRAY<FLOAT> NOT NULL / MySQL JSON) but is no
    longer produced by an embedding model nor read by any retrieval path.
    """
    return "[" + ", ".join(["0.0"] * _EMBEDDING_DIM) + "]"


# ═══════════════════════════════════════════════════════════════════
# 元数据采集（生成输入）
# ═══════════════════════════════════════════════════════════════════

def _collect_metadata(datasource_id: int) -> dict:
    """采集数据源的表/列/术语/指标/关系，作为本体生成输入。

    字典类清单**不设 LIMIT**：素材是 agent 归纳的唯一依据，DB 侧静默截断会让它
    以为素材完整而漏掉后面的术语/指标/维度（no-silent-degradation）。展示侧的上限
    由 `_schema_text` 的 `_capped` 统一处理，且截断事实会写进素材。
    """
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name, table_comment, table_business_desc, keywords, "
                "domain_tag, region_tag FROM adh_table_info "
                "WHERE datasource_id = %s AND is_active = 1 ORDER BY table_name",
                (datasource_id,),
            )
            tables = cur.fetchall()

            cur.execute(
                "SELECT table_name, column_name, data_type, column_comment, "
                "business_desc, is_key FROM adh_column_metadata "
                "WHERE datasource_id = %s AND is_active = 1",
                (datasource_id,),
            )
            columns = cur.fetchall()

            cur.execute(
                "SELECT term_cn, term_en, term_aliases, term_type, target_table, "
                "target_column, calculation, description FROM adh_business_terms "
                "WHERE (datasource_id = %s OR datasource_id = 0) AND is_active = 1",
                (datasource_id,),
            )
            terms = cur.fetchall()

            cur.execute(
                "SELECT source_table, source_column, target_table, target_column, "
                "relation_type, join_type, description FROM adh_table_relations "
                "WHERE datasource_id = %s AND is_active = 1",
                (datasource_id,),
            )
            relations = cur.fetchall()

            metrics = []
            try:
                cur.execute(
                    "SELECT name, name_en, agg_type, formula, target_table, "
                    "description FROM adh_metrics "
                    "WHERE (datasource_id = %s OR datasource_id = 0) AND is_active = 1",
                    (datasource_id,),
                )
                metrics = cur.fetchall()
            except Exception as e:
                logger.warning("metrics collect skipped: %s", e)

            dimensions = []
            try:
                cur.execute(
                    "SELECT name, name_en, target_table, target_column, category, "
                    "aliases, value_labels, description FROM adh_dimensions "
                    "WHERE (datasource_id = %s OR datasource_id = 0) AND is_active = 1",
                    (datasource_id,),
                )
                dimensions = cur.fetchall()
            except Exception as e:
                logger.warning("dimensions collect skipped: %s", e)

    col_map: dict[str, list] = {}
    for c in columns:
        col_map.setdefault(c["table_name"], []).append(c)
    for t in tables:
        t["columns"] = col_map.get(t["table_name"], [])

    return {
        "tables": tables,
        "terms": terms,
        "metrics": metrics,
        "relations": relations,
        "dimensions": dimensions,
    }


def _capped(items: list, cap: int, label: str) -> tuple[list, str]:
    """按展示上限截取，并**显式回报被截断的事实**（no-silent-degradation）。

    素材是 agent 归纳的唯一依据：静默截断会让它以为素材完整，从而漏掉后面的
    术语/指标/维度，且产物里看不出任何痕迹。超限时把总数与上限一起写进素材。
    """
    items = list(items or [])
    if len(items) <= cap:
        return items, ""
    return items[:cap], f"（本批相关{label}共 {len(items)} 条，仅列前 {cap} 条，其余未展示）"


def _schema_text(batch_tables: list, meta: dict, kb_text: str = "") -> str:
    """把一批表及其列、相关术语/指标/关系拼成 LLM 输入文本。

    kb_text 非空时（会话选定了辅助知识库）在末尾追加「Business knowledge」段，
    引导 agent 依据业务知识推断 links/dimensions（仅作输入上下文，不改事实源）。
    """
    table_names = {t["table_name"] for t in batch_tables}
    lines = []
    for t in batch_tables:
        header = f"Table: {t['table_name']}"
        comment = t.get("table_business_desc") or t.get("table_comment") or ""
        if comment:
            header += f" -- {comment}"
        lines.append(header)
        lines.append("Columns:")
        for c in t.get("columns", []):
            line = f"  - {c['column_name']} ({c['data_type']})"
            desc = c.get("business_desc") or c.get("column_comment") or ""
            if desc:
                line += f" -- {desc}"
            if c.get("is_key") == "true":
                line += " [KEY]"
            lines.append(line)
        lines.append("")

    rels = [r for r in meta["relations"]
            if r["source_table"] in table_names or r["target_table"] in table_names]
    if rels:
        lines.append("Known relations:")
        for r in rels:
            lines.append(
                f"  - {r['source_table']}.{r['source_column']} -> "
                f"{r['target_table']}.{r['target_column']} "
                f"({r.get('relation_type', '1:N')}, {r.get('join_type', 'INNER')})"
            )
        lines.append("")

    terms = [tm for tm in meta["terms"]
             if not tm.get("target_table") or tm["target_table"] in table_names]
    if terms:
        shown_terms, terms_note = _capped(terms, 60, "业务术语")
        lines.append("Business terms:")
        hidden_calc = 0
        for tm in shown_terms:
            line = f"  - {tm['term_cn']}"
            if tm.get("term_aliases"):
                line += f"(别名: {tm['term_aliases']})"
            if tm.get("description"):
                line += f": {tm['description']}"
            if tm.get("calculation"):
                # 口径原文不下发：含物理列/SQL 片段（见模块上方口径纪律），只给文字说明
                hidden_calc += 1
            lines.append(line)
        if hidden_calc:
            lines.append(f"（本批 {hidden_calc} 条术语的计算口径未随素材下发：口径含物理列/SQL 片段，"
                         "仅服务端使用；业务含义以上面的 description 为准）")
        if terms_note:
            lines.append(terms_note)
        lines.append("")

    metrics = [m for m in meta["metrics"]
               if not m.get("target_table") or m["target_table"] in table_names]
    if metrics:
        shown_metrics, metrics_note = _capped(metrics, 40, "指标")
        lines.append("Metrics:")
        hidden_formula = 0
        for m in shown_metrics:
            line = f"  - {m['name']}"
            if m.get("name_en"):
                line += f" ({m['name_en']})"
            if m.get("formula"):
                # 口径公式不下发：实测线上素材里 `formula` 带 `(SELECT MAX(...) FROM t_xxx ...)`
                # 子查询，命中出站守卫 generated_sql → 整条素材被拒发，任务跑空（2026-12-15）。
                # 归纳只需要指标名（spec 第 8 条：口径统一登记在指标字典，对象不内嵌口径）。
                hidden_formula += 1
            if m.get("description"):
                line += f" ({m['description']})"
            lines.append(line)
        if hidden_formula:
            lines.append(f"（本批 {hidden_formula} 条指标的口径公式未随素材下发：公式含物理列与 SQL 片段，"
                         "仅服务端使用；归纳只需引用指标名，口径以指标字典为准）")
        if metrics_note:
            lines.append(metrics_note)
        lines.append("")

    # 语义维度字典(含枚举业务标签): 让 NL2SQL 老管道也能把码值翻成业务含义
    dims = [d for d in (meta.get("dimensions") or [])
            if d.get("target_table") in table_names]
    if dims:
        def _json_field(v):
            if isinstance(v, (str, bytes)):
                try:
                    return json.loads(v)
                except (ValueError, TypeError):
                    return None
            return v
        lines.append("Semantic dimensions (name | aliases | enum labels):")
        shown_dims, dims_note = _capped(dims, 80, "语义维度")
        for d in shown_dims:
            line = f"  - {d['name']} @ {d['target_table']}.{d.get('target_column') or ''}"
            al = _json_field(d.get("aliases")) or []
            if al:
                line += f" | aliases: {', '.join(str(a) for a in al)}"
            vl = _json_field(d.get("value_labels")) or {}
            if vl:
                line += " | 枚举: " + ", ".join(f"{k}={v}" for k, v in sorted(vl.items()))
            lines.append(line)
        if dims_note:
            lines.append(dims_note)

    if kb_text:
        lines.append("")
        lines.append("Business knowledge (from selected KB):")
        lines.append(kb_text.strip())

    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════
# 归纳 schema 规范（本体 JSON 结构约定，供 AS-BOT 任务消息引用）
# ═══════════════════════════════════════════════════════════════════

ONTOLOGY_SCHEMA_SPEC = """你是数据架构师，负责从物理表结构中归纳业务本体（Ontology）。
本体以"业务对象"为中心（而非物理表）：对象可对应一张主表，也可聚合多张表。

归纳产物按以下结构组织（domain / description / objects 三个字段）：
{
  "domain": "业务领域名称",
  "description": "该数据源业务概述，2-3句",
  "objects": [
    {
      "key": "英文小写标识，如 order",
      "display_name": "中文名，如 订单",
      "aliases": ["确有业务叫法的别名"],
      "description": "业务对象说明，包含使用场景",
      "primary_table": "主物理表名（与 execution_dataset 二者必有其一）",
      "properties": [
        {
          "column": "table.column 全限定名",
          "name": "中文属性名（必填，不得留空）",
          "type": "物理类型",
          "is_key": false,
          "description": "业务含义",
          "enum": {"0": "待支付", "1": "已支付"}
        }
      ],
      "links": [
        {
          "target": "目标对象 key",
          "type": "belongs_to / has_many / references",
          "join_on": "关联键的业务属性名（仅两表有多个同名业务列时才需要）",
          "join_type": "left | inner（可选，缺省 left）",
          "cardinality": "N:1",
          "description": ""
        }
      ],
      "metrics": ["指标名1", "指标名2"]
    }
  ]
}

要求：
1. 对象命名面向业务（订单、客户、商品），不要直接照搬表名堆砌
2. 每张重要业务表至少被一个对象覆盖；日志/配置/临时表可忽略
3. properties 只列业务相关列（主键、业务字段、状态枚举），忽略纯技术字段
4. **每个属性必须给业务中文名 `name`**：缺业务名的属性在上云文档与用户提示里不渲染，
   等于把物理列名泄露出去；纯技术列没有业务含义就别列进 properties
5. enum 仅对低基数状态/类型字段填写，**必须是 {code: 业务标签} 对象**（如 {"0": "待支付", "1": "已支付"}）；
   字符串数组是已废弃的旧格式，保存/激活会被写闸拒收。不确定就留空对象
6. **links 不要写 join 表达式**：服务端按两端主表的同名业务列确定性推导单跳 join。
   两表有多个同名业务列时用 `join_on`=<目标或源对象的业务属性名> 指名关联键；
   推导不出时回执会显式告警——该关系不进 SQL，跨对象取数用不到它
7. links 优先依据素材里的 Known relations，其次按列名语义推断；join_type 可选
   （inner 仅保留匹配行，其余/缺省一律 left，保守不丢主表行）
8. metrics 只引用指标名字符串（口径/formula/单位统一登记在指标字典，对象不内嵌口径）；
   指标优先采用给定 Metrics/Terms 中的名字
9. aliases 只写**确有业务叫法**的别名，没有就留空数组：别名应由解析失败数据驱动，
   为凑数堆砌同义词会污染字典与图谱投影
10. 描述按 5W2H 槽位组织（与检索侧槽位规划同骨架）：what=业务含义/口径、when=时间口径、
   who/where=归属主体/维度范围、howMuch=单位量纲；指标的 what/how/howMuch（口径文字、聚合、单位）
   写进指标字典 description，不在对象里重复
11. **本提示词只产结构层，不要产出行为/规则/场景（M2/M3/M4）**：对象级 `actions[]` /
   `state_machines[]` / `edge_cases[]` 与模型级 `rules[]` / `scenarios[]` 表达的是业务行为与约束，
   无法从表结构推导——凭表名编出来的规则/场景是假口径。它们一律在结构层落地后，经**段级变更点通道**
   增量维护（字段契约真值 = `SECTION_SPECS`；入口 REST `PATCH /models/{model_id}/sections/{section}`
   或 AS-BOT 功能动作 `ontology.update_section`，只落草案、发布独立把关）"""


# 无数据源模式（目标数据源可选）：本体并非都对应数据源——如桌面端软件业务本体只需描述
# 模块/操作接口/日志来源/错误类型，让 LLM 在用户反馈报错时能定位接口与日志检索线索。
# 本段覆盖 ONTOLOGY_SCHEMA_SPEC 里面向物理表的条款（优先于前文冲突约定）。
ONTOLOGY_NO_DATASOURCE_SPEC = """【无数据源模式】本次任务没有目标数据源：产物是**纯业务描述本体**（面向业务流程/软件操作/
调用接口/日志来源/错误类型等业务概念），不绑定任何物理表与数据集。以下约定优先于前文的冲突条款：

1. **不要写物理归属**：每个对象一律不写 `primary_table` 与 `execution_dataset`（无物理表可绑，
   写了会被服务端剔除并显式告警）；属性 `properties[].column` 同样省略或留空。
2. 属性按业务概念建模：`name`（业务中文名，必填）+ `type` + `description` + 低基数状态/类型的
   `enum`（如 {"0": "成功", "1": "失败"}）；`is_key` 只标业务主键概念。
3. **links 是概念关系**：只写 `target` / `type` / `cardinality` / `description`，
   **不要写 `join` / `join_on` / `join_type`**（无物理表可推导，写了会被剔除并显式告警）。
4. 对象可描述**软件模块、功能操作、调用接口、日志来源、错误类型/错误码、配置项**等业务概念，
   让读者能据此判断"用户反馈的某个操作问题会经过哪些接口、应去哪类日志按什么关键字检索排查"；
   描述/属性写清业务语义与定位线索（接口名、日志关键字、错误码含义等），但**不得编造**素材里
   没有的接口路径、表名、字段名或数字；素材未提及的细节留空或写"未知/待确认"。
5. `metrics` 可为空数组（无指标字典可引用时不写指标名）；`aliases` 仍只写确有业务叫法的别名。
6. **`domain` 必填**：它是草案归属与同名覆盖范围的区分键（多个无数据源本体按 domain 区分），
   请取简洁的业务域名称（如「ASCONNECT 本地端软件」），不得留空。
7. **仍只产结构层**：对象级 `actions[]`/`state_machines[]`/`edge_cases[]` 与模型级 `rules[]`/
   `scenarios[]` 一律不写（结构层落地后再经段级变更点通道维护）"""


# ═══════════════════════════════════════════════════════════════════
# 对象 key 规范与重复检测
# ═══════════════════════════════════════════════════════════════════
# 历史缺陷根因：本体生成链路与 palantir_to_canonical 的去重都只按精确字符串
# 判 key，`case_file` 与 `casefile` 被当成两个对象，于是产生一批 0 属性空壳重复。
# 判重一律走 object_identity_key(忽略大小写与分隔符)，命名走 normalize_object_key。

_KEY_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_ACRONYM_BOUNDARY = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")


def object_identity_key(key: str) -> str:
    """对象身份键：忽略大小写与分隔符，用于判定"是否同一个对象"。

    `case_file` / `casefile` / `CaseFile` 归到同一身份。只用于判重，
    对外 key 仍用 normalize_object_key 规范后的 snake_case。
    """
    return _KEY_NON_ALNUM.sub("", str(key or "").lower())


def normalize_object_key(key: str) -> str:
    """对象 key 规范为 snake_case 小写：CaseFile→case_file，AIConversation→ai_conversation。

    顺序不能乱：驼峰/缩写边界必须在**小写化之前**切分（否则看不出大小写边界），
    非字母数字替换必须在小写化**之后**（否则大写字母会被当成非字母数字吞掉）。
    """
    s = str(key or "").strip()
    if not s:
        return ""
    s = "".join(chr(ord(c) - 0xFEE0) if "\uFF01" <= c <= "\uFF5E" else c for c in s)
    s = _ACRONYM_BOUNDARY.sub("_", s)
    s = _CAMEL_BOUNDARY.sub("_", s)
    s = s.lower()
    s = _KEY_NON_ALNUM.sub("_", s).strip("_")
    return re.sub(r"_{2,}", "_", s)


# ── 指标/枚举条目格式（单一登记后的规范形态） ──────────────────────
# metrics 仅存指标名字符串（口径唯一登记在 adh_metrics 字典）；
# enum 仅存 {code: label} 对象（与 adh_dimensions.value_labels 同构）。
# 读路径对旧格式容错+告警（可诊断），写路径 fail-loud 拒收（见 validate_doc_formats）。

def _metric_name(m) -> str:
    """指标条目取名：新格式 str（唯一合法）；旧格式 dict 容错读并告警。"""
    if isinstance(m, str):
        return m.strip()
    if isinstance(m, dict):
        logger.warning("[ontology] 读到旧格式指标条目(dict) %r，按名字引用处理", m.get("name"))
        return str(m.get("name") or "").strip()
    return str(m or "").strip()


def enum_pairs(enum) -> list[tuple[str, str]]:
    """枚举取 (code, label) 对：新格式 dict（唯一合法）；旧格式 [\"0=否\"] 容错解析并告警。"""
    if isinstance(enum, dict):
        return [(str(k), str(v)) for k, v in enum.items()]
    if isinstance(enum, (list, tuple)):
        pairs = [p for p in (_enum_item_to_label(it) for it in enum) if p]
        if pairs:
            logger.warning("[ontology] 读到旧格式 enum(字符串列表)，已容错解析，请迁移为 {code: label}")
        return pairs
    return []


def _object_biz_prop_names(o: dict) -> set[str]:
    """对象可用于 key_map 的业务属性名集合（properties 业务名 ∪ column_map 业务键）。"""
    names: set[str] = set()
    for p in (o or {}).get("properties") or []:
        if isinstance(p, dict):
            nm = str(p.get("name") or "").strip()
            if nm:
                names.add(nm)
    cm = (o or {}).get("column_map")
    if isinstance(cm, dict):
        for k in cm:
            ks = str(k or "").strip()
            if ks:
                names.add(ks)
    return names


def validate_doc_formats(doc: dict) -> list[str]:
    """写闸（迁移后 fail-loud）：metrics 仅接受名字字符串、enum 仅接受 {code: label} 对象、key_map 业务键对合法。"""
    errors: list[str] = []
    objs = [o for o in (doc.get("objects") or []) if isinstance(o, dict)]
    obj_by_key = {str(o.get("key") or ""): o for o in objs if str(o.get("key") or "").strip()}
    for o in objs:
        key = o.get("key") or ""
        tm = o.get("time_mode")
        if tm is not None and str(tm).strip() not in ("event", "snapshot"):
            errors.append(
                f"对象 {key} 的 time_mode={tm!r} 非法：仅支持 \"event\"（默认事件时间轴）或 "
                "\"snapshot\"（主档快照，未显式传 time_column 不自动套时间轴）")
        for m in o.get("metrics") or []:
            if not isinstance(m, str):
                errors.append(
                    f"对象 {key} 的指标条目 {m!r} 为旧格式(dict)；口径唯一登记在指标字典，"
                    "对象 metrics 只接受指标名字符串")
        for p in o.get("properties") or []:
            en = p.get("enum")
            if en and not isinstance(en, dict):
                errors.append(
                    f"对象 {key} 属性 {p.get('column') or p.get('name')!r} 的 enum 为旧格式；"
                    "仅接受 {code: label} 对象（与 value_labels 同构）")
        src_names = _object_biz_prop_names(o)
        for lk in o.get("links") or []:
            if not isinstance(lk, dict) or "key_map" not in lk or lk.get("key_map") is None:
                continue
            km = lk.get("key_map")
            if not isinstance(km, list) or not km:
                errors.append(f"对象 {key} → {lk.get('target', '')} 的 key_map 必须为非空业务键对数组")
                continue
            for idx, pair in enumerate(km):
                if not isinstance(pair, dict):
                    errors.append(f"对象 {key} key_map[{idx}] 必须是 {{from_prop, to_prop}} 对象")
                    continue
                fp = str(pair.get("from_prop") or "").strip()
                tp = str(pair.get("to_prop") or "").strip()
                if not fp or not tp:
                    errors.append(f"对象 {key} key_map[{idx}] 的 from_prop/to_prop 不能为空")
                    continue
                if fp not in src_names:
                    errors.append(
                        f"对象 {key} key_map 的 from_prop「{fp}」不是本对象已声明的业务属性名")
                tgt = obj_by_key.get(str(lk.get("target") or "").strip())
                if tgt is not None and tp not in _object_biz_prop_names(tgt):
                    errors.append(
                        f"对象 {key} key_map 的 to_prop「{tp}」不是目标对象 {lk.get('target')} 的业务属性名")
            if str(lk.get("join") or "").strip():
                errors.append(
                    f"对象 {key} → {lk.get('target', '')} 的 key_map 与非空物理 join 互斥"
                    "（跨源业务键映射不可编译单条 SQL JOIN，join 必须留空）")
    return errors


# 对象命名在 canonical 里是 {key, display_name, aliases[]}（建模规范 §2），但历史 doc、
# LLM 直存与旧导入链常写成 object_key / name。下游只认 canonical 名，不认就会静默失真
# （实测：源本体 4 个对象在图谱上只剩 1 个 `Unknown` 类）。
_OBJECT_FIELD_ALIASES = (("key", ("object_key", "id", "class")),
                        ("display_name", ("name", "label")))


def normalize_object_field_aliases(doc: dict) -> list:
    """把对象上的旧字段名归一到 canonical（key / display_name），返回改动清单。

    仅在 canonical 字段缺失或为空时才从别名取值（不覆盖已有值），所以幂等：
    对已经规范的 doc 是 no-op。归一发生在写闸之前，让写闸校验的是归一后的形状。
    """
    touched = []
    for o in doc.get("objects") or []:
        if not isinstance(o, dict):
            continue
        for canonical, aliases in _OBJECT_FIELD_ALIASES:
            if str(o.get(canonical) or "").strip():
                continue
            for alias in aliases:
                val = o.get(alias)
                if isinstance(val, str) and val.strip():
                    o[canonical] = val.strip()
                    touched.append(f"{canonical}<-{alias}")
                    break
    return touched


def _infer_agg(formula: str) -> str:
    """从公式头部聚合函数推 agg_type（字典写入的单一推导点）。

    COUNT(DISTINCT x) 必须归 count_distinct：旧写法只匹配 COUNT 会把去重口径
    记成普通计数，目录/择路会误判为“各站可相加”而给出错数（全球去重用户数典型）。
    """
    s = (formula or "").strip()
    if re.match(r"(?is)^\s*COUNT\s*\(\s*DISTINCT\b", s):
        return "COUNT_DISTINCT"
    m = re.match(r"(?is)^\s*(SUM|AVG|COUNT|MIN|MAX)\s*\(", s)
    return m.group(1).upper() if m else "CUSTOM"


# 指标公式"合法单表聚合"判定：口径唯一实现见 services/metric_formula.py（三处写入口同源，
# 不再各抄一份正则）。仅当公式以聚合函数开头、不含内联 WHERE/子查询/跨表限定时，
# 才可安全绑定 target_table。
_METRIC_AGG_HEAD = _metric_formula.AGG_HEAD
_METRIC_SELECT = _metric_formula.SELECT_TOKEN
_METRIC_WHERE = _metric_formula.WHERE_TOKEN
_METRIC_QUALIFIED = _metric_formula.QUALIFIED
_METRIC_LITERAL = _metric_formula.LITERAL


def _columns_of_table(datasource_id: int, table: str,
                     cache: Optional[dict] = None) -> set:
    """读表实存列名（带点列元数据裁决用）；拿不到返回空集（调用方按保守口径处理）。"""
    return _metric_formula.columns_of_table(datasource_id, table, cache)


def _metric_safe_target(formula: str, primary_table: str,
                        known_columns: Optional[set] = None) -> str:
    """公式为"合法单表聚合"时返回其 target_table(=对象主表), 否则空串。

    实现收口在 metric_formula.metric_safe_target：带点 token 既可能是跨表限定
    (`orders.amount`)，也可能是嵌套 schema 的列名本体(`session.id`，SLS/ARMS 的形状)，
    以列元数据实存(known_columns)为唯一裁决，不靠正则猜。
    """
    return _metric_formula.metric_safe_target(formula, primary_table, known_columns)


def absorb_object_metric_specs(doc: dict, datasource_id: int = 0,
                               persist: bool = True) -> dict:
    """把对象内旧格式指标条目({name,formula,description})归并进指标字典并降为名字引用。

    口径唯一登记 = adh_metrics（规则 §3）；幂等；已登记口径非空且不一致→告警不覆盖
    （人工口径优先）。persist=False 只归一 doc（dry-run）。
    """
    specs: list[tuple[str, str, str, str, str]] = []
    for o in doc.get("objects") or []:
        names: list[str] = []
        for m in o.get("metrics") or []:
            if isinstance(m, str):
                if m.strip():
                    names.append(m.strip())
                continue
            if not isinstance(m, dict):
                continue
            name = str(m.get("name") or "").strip()
            if not name:
                continue
            specs.append((str(o.get("key") or ""), name,
                          str(m.get("formula") or "").strip(),
                          str(m.get("description") or "").strip(),
                          str(o.get("primary_table") or "").strip()))
            names.append(name)
        o["metrics"] = names
    if not specs or not persist:
        return doc

    from backend.common.db.metadata_db import get_metadata_conn
    # adh_metrics.datasource_id 是 INT：雪花 id 超出范围时新行落 0（全局口径），显式告警不硬塞
    ds_val = int(datasource_id or 0)
    if not (0 <= ds_val <= 2**31 - 1):
        logger.warning("[ontology] 数据源 id %s 超出字典 INT 列范围，新增指标行按全局(0)登记", ds_val)
        ds_val = 0
    col_cache: dict = {}
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            for obj_key, name, formula, desc, primary_table in specs:
                known = _columns_of_table(ds_val, primary_table, col_cache)
                safe_tt = _metric_safe_target(formula, primary_table, known)
                cur.execute(
                    "SELECT id, formula, description, bound_object_key, target_table FROM adh_metrics "
                    "WHERE name = %s AND is_active = 1 "
                    "AND (datasource_id = 0 OR datasource_id = %s) "
                    "ORDER BY datasource_id DESC LIMIT 1",
                    (name, ds_val))
                row = cur.fetchone()
                if row:
                    if formula and (row.get("formula") or "") and row["formula"] != formula:
                        logger.warning("[ontology] 指标 %s 口径冲突(字典优先,未覆盖): %r vs %r",
                                       name, row["formula"], formula)
                    if formula and not (row.get("formula") or ""):
                        cur.execute("UPDATE adh_metrics SET formula = %s WHERE id = %s",
                                    (formula, row["id"]))
                    if desc and not (row.get("description") or ""):
                        cur.execute("UPDATE adh_metrics SET description = %s WHERE id = %s",
                                    (desc, row["id"]))
                    if obj_key and not (row.get("bound_object_key") or ""):
                        cur.execute("UPDATE adh_metrics SET bound_object_key = %s WHERE id = %s",
                                    (obj_key, row["id"]))
                    # 存量行 target_table 为空且公式为合法单表聚合 → 回填(否则留空维持 fail-loud)
                    if safe_tt and not (row.get("target_table") or ""):
                        cur.execute("UPDATE adh_metrics SET target_table = %s WHERE id = %s",
                                    (safe_tt, row["id"]))
                else:
                    now = _now()
                    cur.execute("SELECT COALESCE(MAX(id), 0) + 1 AS nid FROM adh_metrics")
                    row_id = cur.fetchone()["nid"]
                    agg = _infer_agg(formula)
                    cur.execute(
                        "INSERT INTO adh_metrics "
                        "(id, workspace_id, name, formula, agg_type, description, "
                        "target_table, target_column, datasource_id, is_active, "
                        "created_at, updated_at, default_agg, bound_object_key) "
                        "VALUES (%s, 0, %s, %s, %s, %s, %s, '', %s, 1, %s, %s, %s, %s)",
                        (row_id, name, formula or "", agg, desc or "", safe_tt,
                         ds_val, now, now, agg, obj_key or None))
        conn.commit()
    return doc


def _dict_asset_row(table: str, biz_name: str, name_en: str) -> dict:
    """按业务名/英文标识取字典行（与 create_metric/create_dimension 的全局查重**同口径**）。

    字典名全局唯一是既有设计（语义层按 name 解析指标/维度，同名跨对象=口径歧义），
    所以收编前必须用它自己的查重口径判存在，不能另写一套“按对象名看”的判断。
    """
    from backend.common.db.metadata_db import get_metadata_conn
    if table == "adh_metrics":
        cols = ("id, name, name_en, bound_object_key, formula, description, unit, "
                "target_table, agg_type")
        cond = "name = %s OR name_en = %s"
    else:
        cols = ("id, name, name_en, bound_object_key, target_table, target_column, "
                "description, category")
        cond = "name = %s OR (name_en <> '' AND name_en = %s)"
    try:
        with get_metadata_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {cols} FROM {table} WHERE {cond} LIMIT 1",
                            (biz_name, name_en or biz_name))
                return cur.fetchone() or {}
    except Exception as e:  # noqa: BLE001 — 查不到存在性就交给写入口去卡（写入口自己会查重）
        logger.warning("[ontology] 字典存在性查询失败(%s %s): %s", table, biz_name, e)
        return {}


def absorb_doc_semantic_assets(doc: dict) -> dict:
    """把 doc 顶层遗留的 metrics[]/dimensions[] 清单收编进指标/维度字典（幂等，字典优先）。

    为什么必须有这一步（“建模页看得见口径、问数却一条都查不到”的根因）：字典
    （adh_metrics/adh_dimensions）才是口径的唯一权威 —— planner 按 target_table /
    bound_object_key 加载指标，图谱 hasMetric/hasDimension 也由字典驱动；而 doc 顶层
    那两个清单**后端没有任何消费方**。一次性生成的模型把指标与维度写在顶层，
    页面看着已建模，语义层却回「本对象可用指标: []」——比不建模更坏（no-silent-degradation）。

    字典行一律落 `datasource_id=0`（全局口径，与存量一致；雪花源 id 也超 INT 列），
    物理表/列不从这里推，由字典写入口按部署绑定层与列元数据裁决。

    口径（不另造第二套治理，写入全部复用字典写入口的校验）：
    - 指标走 `metrics_service.create_metric`：公式列必须落在归属对象已登记的物理列上
      （`_require_formula_matches_object` 不过就是 failed），绝不落“取数恒为 0”的口径；
    - 维度走 `create_dimension`：target_table/target_column 由部署绑定层派生并按列元数据
      实存裁决（`_normalize_dim_physical_binding` 错列拒绝）；未声明物理列的维度不收编
      （收了也是 planner 加载不到空表行）；
    - 字典优先：同名行已挂本对象 → 只**补空字段**，不覆盖已登记口径；同名行挂在别的
      对象/历史未挂靠 → 记 conflict 上报，不替人改名也不抢别人口径（命名是业务决策）；
    - 收编成功的条目从 doc 顶层退役，并给对象补 `metrics[]` 名字引用（canonical 形态）；
      未收编的保留在 doc 里（丢了连口径线索都没有），同时进 issues 出声。
    幂等：第二次执行 created 归零，已登记行走 merged（无空字段可补则不写）。
    """
    from backend.modules.catalog.services import metrics_service as _ms

    objects = doc.get("objects") or []
    by_key: dict = {}
    for o in objects:
        if not isinstance(o, dict):
            continue
        k = str(o.get("key") or o.get("object_key") or "").strip()
        if k:
            by_key[object_identity_key(k)] = o

    out: dict = {"metrics_created": [], "metrics_merged": [],
                 "dimensions_created": [], "dimensions_merged": [],
                 "conflicts": [], "failed": [], "issues": [], "retired": 0}

    def _report(bucket: str, kind_label: str, name: str, reason: str, obj_key: str) -> None:
        out[bucket].append({"kind": kind_label, "name": name,
                            "object_key": obj_key, "reason": reason})
        out["issues"].append(
            f"[{kind_label}字典] 「{name}」未收编（归属对象「{obj_key}」）：{reason}")

    for list_key, table, kind_label in (("metrics", "adh_metrics", "指标"),
                                        ("dimensions", "adh_dimensions", "维度")):
        remain: list = []
        for item in doc.get(list_key) or []:
            if not isinstance(item, dict):
                remain.append(item)
                continue
            raw_name = str(item.get("name") or "").strip()
            biz = str(item.get("display_name") or raw_name).strip()
            en = raw_name if raw_name and raw_name != biz else str(item.get("name_en") or "").strip()
            obj_key = str(item.get("bound_object_key") or "").strip()
            owner = by_key.get(object_identity_key(obj_key))
            if not biz:
                _report("failed", kind_label, raw_name or "(无名)", "条目没有业务名，无法登记", obj_key)
                remain.append(item)
                continue
            if owner is None:
                _report("conflicts", kind_label, biz,
                        f"归属对象「{obj_key or '(未声明)'}」不在本模型对象清单里", obj_key)
                remain.append(item)
                continue
            real_key = str(owner.get("key") or owner.get("object_key") or obj_key).strip()
            if list_key == "metrics":
                formula = str(item.get("formula") or item.get("expression") or "").strip()
                payload = {"name": en or biz, "display_name": biz, "formula": formula,
                           "agg_type": str(item.get("agg_type") or "").strip(),
                           "unit": str(item.get("unit") or ""),
                           "description": str(item.get("description") or ""),
                           "category": str(item.get("category") or ""),
                           "aliases": item.get("aliases") or [],
                           "bound_object_key": real_key, "datasource_id": 0}
            else:
                tcol = str(item.get("target_column") or "").strip()
                if not tcol:
                    _report("failed", kind_label, biz,
                            "未声明物理列（target_column 为空），登记后 planner 也编译不了；"
                            "请先在对象属性里把列登记好", real_key)
                    remain.append(item)
                    continue
                payload = {"display_name": biz, "name_en": en, "target_column": tcol,
                           "description": str(item.get("description") or ""),
                           "category": str(item.get("category") or ""),
                           "aliases": item.get("aliases") or [],
                           "value_labels": item.get("value_labels") or None,
                           "bound_object_key": real_key, "datasource_id": 0}

            row = _dict_asset_row(table, biz, en)
            try:
                if row:
                    if object_identity_key(row.get("bound_object_key") or "") != \
                            object_identity_key(real_key):
                        held = str(row.get("bound_object_key") or "").strip()
                        _report("conflicts", kind_label, biz,
                                f"字典里同名口径已挂在对象「{held or '(未挂靠)'}」（字典名全局唯一）；"
                                "请改业务名（如加对象限定）或复用既有口径", real_key)
                        remain.append(item)
                        continue
                    # 字典优先：只补空字段，已登记的非空值不覆盖。
                    # 字段名必须按 update_metric/update_dimension 的入参约定传：
                    # update_metric 只认 `calculation_type`（→agg_type）与用
                    # `name` 写 name_en（它自己的前端键映射表没这两列，直接传会被静默丢弃）。
                    patch: dict = {}
                    if list_key == "metrics":
                        for col in ("formula", "unit", "description", "target_table"):
                            if not str(row.get(col) or "").strip() and payload.get(col):
                                patch[col] = payload[col]
                        if not str(row.get("agg_type") or "").strip() and payload.get("agg_type"):
                            patch["calculation_type"] = payload["agg_type"]
                        if not str(row.get("name_en") or "").strip() and en:
                            patch["name"] = en
                    else:
                        for col in ("target_column", "description", "category", "name_en"):
                            if not str(row.get(col) or "").strip() and payload.get(col):
                                patch[col] = payload[col]
                    if patch:
                        if list_key == "metrics":
                            _ms.update_metric(int(row["id"]), patch)
                        else:
                            _ms.update_dimension(int(row["id"]), patch)
                    out[("metrics" if list_key == "metrics" else "dimensions") + "_merged"].append(biz)
                else:
                    (_ms.create_metric(payload) if list_key == "metrics"
                     else _ms.create_dimension(payload))
                    out[f"{list_key}_created"].append(biz)
            except ValueError as e:
                _report("failed", kind_label, biz, str(e)[:260], real_key)
                remain.append(item)
                continue
            except Exception as e:  # noqa: BLE001 — 字典写入口以外的异常同样出声，不当没发生
                _report("failed", kind_label, biz, f"登记失败：{str(e)[:200]}", real_key)
                remain.append(item)
                continue
            # 收编成功：指标降级为对象级名字引用（canonical 形态），顶层条目退役
            if list_key == "metrics":
                refs = [x if isinstance(x, str) else _metric_name(x)
                        for x in (owner.get("metrics") or [])]
                refs = [r for r in refs if r]
                if biz not in refs:
                    refs.append(biz)
                owner["metrics"] = refs
            out["retired"] += 1
        doc[list_key] = remain
        if not remain:
            doc.pop(list_key, None)
    if out["issues"] or out["retired"]:
        logger.info(
            "[ontology] 语义资产收编：指标 新建%d/补齐%d，维度 新建%d/补齐%d，冲突%d 失败%d，退役%d 条",
            len(out["metrics_created"]), len(out["metrics_merged"]),
            len(out["dimensions_created"]), len(out["dimensions_merged"]),
            len(out["conflicts"]), len(out["failed"]), out["retired"])
    return out


def _persist_retired_doc(model_id: int, doc: dict) -> bool:
    """收编退役后把正文再写一次（顶层清单已降级为对象级名字引用，不留双口径）。

    只改内容三列：不动 status / 草案列 / draft_base_stamp（并发保护属于存草案窗口），
    否则一次发布会摸掉别人的在编草案。写回失败返回 False，由调用方出声（字典已登记的
    口径不会因此失效，顶层清单仍在 → 下次发布重跑即幂等补齐）。
    """
    try:
        with get_metadata_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE adh_ontology_models SET json_content = %s, yaml_content = %s, "
                    "md_content = %s, updated_at = %s WHERE id = %s",
                    (json.dumps(doc, ensure_ascii=False, indent=2), to_yaml(doc), to_md(doc),
                     _now(), model_id))
            conn.commit()
        return True
    except Exception as e:  # noqa: BLE001 — 收尾写回不毁掉已登记口径，但不得静默
        logger.error("[ontology] 模型 %s 收编退役正文写回失败: %s", model_id, e, exc_info=True)
        return False


def find_duplicate_object_keys(doc: dict) -> list:
    """按身份键找出重复对象组（空 = 干净）。供 save_draft 告警 / activate 阻断。"""
    groups: dict = {}
    for obj in doc.get("objects") or []:
        ik = object_identity_key(obj.get("key"))
        if ik:
            groups.setdefault(ik, []).append(obj)
    return [
        {"identity": ik,
         "keys": [str(m.get("key")) for m in members],
         "primary_tables": sorted({str(m.get("primary_table") or "") for m in members})}
        for ik, members in groups.items() if len(members) > 1
    ]


def _object_richness(obj: dict) -> tuple:
    """丰富度排序键：属性多 > 关系多 > 指标多 > snake_case 命名。"""
    return (len(obj.get("properties") or []), len(obj.get("links") or []),
            len(obj.get("metrics") or []), 1 if "_" in str(obj.get("key") or "") else 0)


def _union_items(sig, *lists) -> list:
    """按 sig 去重合并；同键时保留 description 非空的那条。"""
    out: dict = {}
    for lst in lists:
        for it in lst or []:
            k = sig(it)
            if not k:
                continue
            cur = out.get(k)
            if cur is None:
                out[k] = dict(it)
            elif not (cur.get("description") or "").strip() \
                    and (it.get("description") or "").strip():
                merged = dict(cur)
                merged["description"] = it.get("description")
                out[k] = merged
    return list(out.values())


def _union_aliases(*lists) -> list:
    out, seen = [], set()
    for lst in lists:
        for a in lst or []:
            s = str(a or "").strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
    return out


def merge_object_pair(a: dict, b: dict) -> tuple:
    """合并两个同身份对象：以更丰富者为基，别名/关系/指标取并集。

    返回 (合并结果, 合并明细)。明细必须由调用方对外可见，不得静默吞掉
    (no-silent-degradation)。
    """
    base, other = (a, b) if _object_richness(a) >= _object_richness(b) else (b, a)
    merged = dict(base)
    merged["aliases"] = _union_aliases(base.get("aliases"), other.get("aliases"))
    merged["links"] = _union_items(
        lambda x: (str(x.get("target") or ""), str(x.get("join") or "")),
        base.get("links"), other.get("links"))
    merged["metrics"] = [_metric_name(x) for x in _union_items(
        _metric_name, base.get("metrics"), other.get("metrics")) if _metric_name(x)]
    if not (merged.get("description") or "").strip():
        merged["description"] = other.get("description") or ""
    gained = (set(merged["metrics"])
              - {_metric_name(m) for m in base.get("metrics") or []})
    return merged, {"key": merged.get("key"), "dropped": other.get("key"),
                    "gained_metrics": sorted(gained)}


def build_generation_batches(datasource_id: int, kb_ids: list | None = None,
                             materials_text: str = "", instructions: str = "",
                             no_datasource: bool = False) -> list[str]:
    """采集数据源元数据并按批产出归纳素材文本（确定性，无 LLM 调用）。

    每批不超过 BATCH_MAX_TABLES 张表（按 domain_tag 分组后切批），批序确定，
    供 AS-BOT 会话任务分批归纳后经 save_generated_draft 提交合并。

    kb_ids 非空时（会话选定了辅助知识库），按批以表名为线索检索业务知识，
    拼成「Business knowledge」段附于素材末尾，引导 agent 推断 links/dimensions。
    检索沿用现有 qmind/rag 通道；无命中时显式标注（不静默伪装成已补充）。
    materials_text 非空时（用户在生成任务里上传了业务物料），作为「User-uploaded
    materials」段附在第 1 批素材末尾（仅作业务背景/关系线索参考，与表结构冲突时
    以表结构为准）。

    no_datasource=True：无数据源模式——不采集任何元数据，产物是**纯业务描述本体**
    （桌面端软件本体：模块/操作接口/日志来源/错误类型等）。业务依据来自
    materials_text / instructions / kb_ids 三者至少其一（全空时 fail-loud，不静默
    产出空素材），合并成单批素材返回。

    Returns:
        素材文本列表（每批一条；数据源模式同 _schema_text 输出，无数据源模式为单批）
    """
    if no_datasource:
        if int(datasource_id or 0) > 0:
            raise ValueError("无数据源模式不得同时指定业务数据源")
        material = (materials_text or "").strip()
        note = (instructions or "").strip()
        ids = [int(x) for x in (kb_ids or []) if str(x).strip()]
        if not material and not note and not ids:
            raise ValueError(
                "无数据源模式下至少需要一项业务依据：上传业务资料、填写补充说明或选择参考知识库")
        parts = [
            "【无数据源模式】本任务未绑定业务数据源，没有物理表元数据可采集："
            "请归纳「纯业务描述本体」（业务概念/操作流程/接口/日志来源/错误类型等），"
            "对象不写 primary_table/execution_dataset，属性不写 column，"
            "links 不写 join/join_on/join_type。",
        ]
        if note:
            parts.append(
                "\nUser instructions (用户补充说明；业务背景与归纳依据，"
                "不得臆造其中没有的接口/字段/数字):\n" + note)
        if ids:
            # 无表名可作线索：以补充说明开头（无则物料摘要开头）作为检索问题
            probe = (note or material or "纯业务描述本体")[:200]
            kb_text = _kb_retrieve_one(
                f"业务对象与关系、操作流程、接口与日志排查线索：{probe}", 0, ids)
            parts.append("\nBusiness knowledge (from selected KB):\n" + kb_text.strip())
        if material:
            parts.append(
                "\nUser-uploaded materials (用户上传的业务资料；无数据源模式下的主要归纳依据，"
                "不得臆造资料中不存在的接口/字段/数字):\n" + material)
        return ["\n".join(parts)]

    meta = _collect_metadata(datasource_id)
    tables = meta["tables"]
    if not tables:
        if datasource_id <= 0:
            # 系统域不是业务源，同步元数据也变不出表 —— 给准确指引，别把人往死胡同里带
            raise ValueError(
                "本会话未绑定业务数据源，无法从业务表归纳本体草案。"
                "请在「本体建模页」发起『生成本体模型』任务后重试")
        raise ValueError(f"数据源 {datasource_id} 无有效表元数据，请先执行元数据同步")

    # 按 domain_tag 分批，单批不超过 BATCH_MAX_TABLES
    groups: dict[str, list] = {}
    for t in tables:
        groups.setdefault(t.get("domain_tag") or "_default", []).append(t)
    batches: list[list] = []
    for group_tables in groups.values():
        for i in range(0, len(group_tables), BATCH_MAX_TABLES):
            batches.append(group_tables[i:i + BATCH_MAX_TABLES])

    kb_texts = _retrieve_kb_texts(batches, datasource_id, kb_ids) if kb_ids else [""] * len(batches)
    texts = [_schema_text(batch, meta, kb_text=txt) for batch, txt in zip(batches, kb_texts)]
    material = (materials_text or "").strip()
    if material and texts:
        texts[0] += (
            "\n\nUser-uploaded materials (用户上传的业务资料；仅作业务命名/描述/关系线索参考，"
            "不得臆造表中不存在的表/列/口径，与表结构冲突时以表结构为准):\n"
            + material)
    return texts


def _kb_retrieve_one(question: str, datasource_id: int, ids: list) -> str:
    """单次知识库检索 → 文本段；无命中/不可用时返回带说明的标注（显式暴露，不静默空段）。"""
    from backend.modules.mind.rag.qmind_retriever import qmind_retrieve

    try:
        res = qmind_retrieve(question, datasource_id=datasource_id, kb_ids=ids, top_k=5)
    except Exception as e:  # noqa: BLE001 — 检索失败不得影响主链，但要显式标注
        logger.warning("[ontology] KB retrieve failed (ds=%s): %s", datasource_id, e)
        return f"（知识库检索不可用: {e}）"
    chunks = (res or {}).get("chunks") or []
    if not chunks:
        rag_src = (res or {}).get("rag_source") or ""
        note = "（所选知识库未命中相关片段"
        if (res or {}).get("degraded"):
            note += f"，当前降级: {rag_src}"
        return note + "）"
    segs = []
    for c in chunks:
        title = str((c or {}).get("title") or "").strip()
        body = str((c or {}).get("content") or "").strip()
        if not body:
            continue
        segs.append(f"### {title}\n{body}" if title else body)
    return "\n\n".join(segs)


def _retrieve_kb_texts(batches: list[list], datasource_id: int, kb_ids: list) -> list[str]:
    """逐批以表名作为线索从选定知识库检索业务知识（同步 qmind_retrieve）。

    返回与 batches 对齐的文本列表；无命中/检索不可用时返回带说明的标注（显式暴露，
    不回退成静默空段）。本函数在 to_thread 内同步执行，qmind CLI 子进程自带超时/熔断。
    """
    ids = [int(x) for x in (kb_ids or []) if str(x).strip()]
    texts: list[str] = []
    for batch in batches:
        names = [t["table_name"] for t in batch][:8]
        question = "业务对象与关系、统计维度、指标口径：" + "、".join(names)
        texts.append(_kb_retrieve_one(question, datasource_id, ids))
    return texts


def _load_draft_objects(datasource_id: int, kind: Optional[str] = None,
                        *, domain_key: str = "") -> tuple[list, str, str]:
    """读取该源当前草案的 (objects, domain, description)；无草案返回空。

    按 (datasource_id, kind) 定位，避免误读同 datasource_id 下其他域的草案。
    无数据源业务本体（datasource_id=0, kind='business'）另按 domain_key 限定，
    避免多个无数据源业务域草案与系统本体草案互相覆盖。
    现有草案内容损坏时 fail-loud（不得静默丢弃旧对象再覆盖，会丢用户数据）。
    """
    kind = str(kind or ("business" if datasource_id > 0 else "system"))
    sql = ("SELECT json_content FROM adh_ontology_models "
           "WHERE datasource_id = %s AND kind = %s AND status = 'draft' ")
    params: list = [datasource_id, kind]
    if domain_key:
        sql += "AND domain = %s "
        params.append(domain_key)
    sql += "ORDER BY updated_at DESC LIMIT 1"
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            row = cur.fetchone()
    if not row:
        return [], "", ""
    try:
        doc = json.loads(row.get("json_content") or "{}")
    except (json.JSONDecodeError, TypeError) as e:
        raise ValueError(
            "现有草案内容损坏，无法并入新归纳结果；请删除该草案后重新生成") from e
    return (doc.get("objects") or [], doc.get("domain", "") or "",
            doc.get("description", "") or "")


def save_generated_draft(datasource_id: int, objects: list, domain: str = "",
                         description: str = "", append: bool = False,
                         created_by: str = "", *, no_datasource: bool = False) -> dict:
    """把归纳出的业务对象落成草案（确定性校验/合并 + 三格式派生，无 LLM 调用）。

    Args:
        datasource_id: 目标源（0=系统本体域）；模型 kind 由其派生（>0 → business，0 → system）
            —— 源本体已退役，为某源生成的物理投影本体统一是业务本体（带主源 + 单站 deploy_sites）
        objects: 归纳出的对象列表（canonical JSON 的 objects[]）
        domain/description: 业务领域与概述（留空时并入模式下沿用现有草案的值）
        append: False=替换该源已有草案（全新归纳）；True=并入现有草案（分批归纳的后续批次）
        created_by: 创建人（服务端注入，不来自 LLM/请求体）
        no_datasource: 无数据源模式（纯业务描述本体）。此时 kind 固定 business、
            datasource_id 必须为 0、domain 必填（多个无数据源本体按 domain 区分归属）；
            对象携带的物理归属字段（primary_table/execution_dataset/properties[].column/
            links 的 join/join_on/join_type）会被剔除并显式告警，不做 join 推导。

    同身份对象合并/并入指标等合并事实随 generation_warnings 显式带回，不静默；
    同身份不同主表是真冲突，直接中止（宁缺勿错，需人工裁决）。

    Returns:
        保存后的模型记录 dict（含 generation_warnings 合并告警）
    """
    if not isinstance(objects, list) or not objects:
        raise ValueError("objects 必须是非空对象列表")
    if no_datasource and int(datasource_id or 0) > 0:
        raise ValueError("无数据源模式不得同时指定业务数据源")
    domain = (domain or "").strip()
    if no_datasource and not domain:
        raise ValueError(
            "无数据源模式必须提供 domain（业务领域名称），否则多个无数据源本体无法区分归属")

    merged_objects: dict = {}          # 对象身份键 -> obj（按 object_identity_key 判重）
    merge_warnings: list = []          # 合并事实必须对外可见，不得静默
    base_domain, base_description = "", ""
    if append:
        if no_datasource:
            existing_objects, base_domain, base_description = _load_draft_objects(
                0, "business", domain_key=domain)
        else:
            existing_objects, base_domain, base_description = _load_draft_objects(datasource_id)
        if existing_objects:
            for obj in existing_objects:
                ik = object_identity_key(obj.get("key"))
                if ik:
                    merged_objects[ik] = obj
        else:
            merge_warnings.append("未找到可并入的已有草案，本批按全新草案落库")

    removed_physical: list = []
    for obj in objects:
        if not isinstance(obj, dict):
            raise ValueError("objects 元素必须是对象")
        if no_datasource:
            # 无数据源模式没有物理表可绑：物理归属字段一律剔除并显式告警（不静默保留脏字段）
            for f in ("primary_table", "execution_dataset"):
                if str(obj.get(f) or "").strip():
                    removed_physical.append(
                        f"{obj.get('key') or obj.get('display_name') or '?'}.{f}")
                    obj.pop(f, None)
            for p in (obj.get("properties") or []):
                if isinstance(p, dict) and str(p.get("column") or "").strip():
                    removed_physical.append(
                        f"{obj.get('key') or '?'}.properties.{p.get('column')}")
                    p.pop("column", None)
            for lk in (obj.get("links") or []):
                if not isinstance(lk, dict):
                    continue
                for f in ("join", "join_on", "join_type"):
                    if str(lk.get(f) or "").strip():
                        removed_physical.append(
                            f"{obj.get('key') or '?'}→{lk.get('target')}.links.{f}")
                    lk.pop(f, None)
        key = normalize_object_key(obj.get("key")) or str(obj.get("primary_table") or "")
        if not key:
            merge_warnings.append(
                f"对象缺少 key，已跳过：{obj.get('display_name') or '?'}")
            continue
        obj["key"] = key
        ik = object_identity_key(key)
        prev = merged_objects.get(ik)
        if prev is None:
            merged_objects[ik] = obj
            continue
        # 同身份重复：主表一致才可合并；主表不同是真冲突，必须人工裁决（宁缺勿错）
        if str(prev.get("primary_table") or "") != str(obj.get("primary_table") or ""):
            raise ValueError(
                "本体生成出现同名不同主表的对象冲突, 已中止(需人工裁决): "
                f"key={prev.get('key')}({prev.get('primary_table')}) vs "
                f"{obj.get('key')}({obj.get('primary_table')})")
        merged_objects[ik], _detail = merge_object_pair(prev, obj)
        merge_warnings.append(
            f"对象 '{key}' 重复出现, 已合并为一份（丢弃 {_detail['dropped']}"
            + (f"，并入指标 {_detail['gained_metrics']}" if _detail["gained_metrics"] else "")
            + "）")

    if not merged_objects:
        raise ValueError("未归纳出任何业务对象")
    if removed_physical:
        sample = "、".join(removed_physical[:50])
        more = f" 等共 {len(removed_physical)} 处" if len(removed_physical) > 50 else ""
        merge_warnings.append(f"无数据源本体不接受物理归属字段，已剔除：{sample}{more}")

    domain = domain or base_domain
    description = (description or "").strip() or base_description
    doc = {
        "datasource_id": datasource_id,
        "domain": domain,
        "description": description,
        "objects": list(merged_objects.values()),
    }

    # 落库：替换该源已有 draft（按 kind 限定，不动同 datasource_id 下其他域的草案）
    model_id = _gen_id()

    # ── 关系 join 确定性推导（与 patch_object 同口径）──
    # 生成链路直接落库、不经 patch_object，原本**没有任何推导兜底**：agent 不写 join
    # 或写错，关系就不进 SQL（planner 只把两表单跳 join 编进 SQL），跨对象取数永远走不通。
    # 这里按 update_ontology_object 的同一口径补推导；推导不出必须显式告警，
    # 不静默留半截关系（no-silent-degradation）。
    # 无数据源模式无物理表，links 都是概念关系，不做 join 推导（已剔除 join 字段）。
    model_stub = {"id": model_id, "datasource_id": datasource_id}
    join_derived: list = []
    join_missing: list = []
    if not no_datasource:
        for obj in doc["objects"]:
            for link in (obj.get("links") or []):
                if not isinstance(link, dict):
                    continue
                # join_on 是**输入提示**（业务属性名），不落库——与 patch_object 一致
                hint = link.pop("join_on", None)
                if str(link.get("join") or "").strip():
                    continue
                join_sql, why = derive_link_join(
                    doc, model_stub, obj, {**link, "join_on": hint} if hint else link)
                ident = f"{obj.get('key')}→{link.get('target')}"
                if join_sql:
                    link["join"] = join_sql
                    join_derived.append(ident)
                else:
                    join_missing.append((ident, why or "无从推导关联键"))

    # ── 属性缺业务中文名（建模规范 §2）──
    # 缺 name 的属性在上云文档与用户提示里不渲染，等于把物理列名直接泄露出去。
    # 生成链路一批落整份草案，阻断代价过大；这里只显式告警（回执带回），
    # 由 agent 下一批修正或用户在建模页补齐。
    nameless_props: list = []
    for obj in doc["objects"]:
        for idx, p in enumerate(obj.get("properties") or []):
            if isinstance(p, dict) and not str(p.get("name") or "").strip():
                nameless_props.append(
                    f"{obj.get('key')}.{p.get('column') or p.get('name') or f'properties[{idx}]'}")

    json_content = json.dumps(doc, ensure_ascii=False, indent=2)
    yaml_content = to_yaml(doc)
    md_content = to_md(doc)
    kind = "business" if (datasource_id > 0 or no_datasource) else "system"
    now = _now()

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            if no_datasource:
                # 按 domain 限定替换范围：不碰其他无数据源业务域草案与系统本体草案
                cur.execute(
                    "DELETE FROM adh_ontology_models WHERE datasource_id = 0 AND kind = 'business' "
                    "AND domain = %s AND status = 'draft'",
                    (domain,),
                )
            else:
                cur.execute(
                    "DELETE FROM adh_ontology_models WHERE datasource_id = %s AND kind = %s "
                    "AND status = 'draft'",
                    (datasource_id, kind),
                )
            cur.execute(
                "INSERT INTO adh_ontology_models "
                "(id, datasource_id, kind, domain, name, status, json_content, yaml_content, md_content, "
                "object_count, created_by, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, 'draft', %s, %s, %s, %s, %s, %s, %s)",
                (model_id, datasource_id, kind, domain, f"{domain or '本体模型'}-draft",
                 json_content, yaml_content, md_content,
                 len(doc["objects"]), created_by, now, now),
            )
        conn.commit()

    # 为某源生成的业务本体默认单站部署（其主源所在站点 → 该源业务名），
    # 与手工建的跨站业务本体同口径（deploy_sites 为多站点唯一事实源）。
    if datasource_id > 0:
        try:
            with get_metadata_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT name, site_code FROM adh_datasources WHERE id = %s", (datasource_id,))
                    ds_row = cur.fetchone()
            if ds_row and (ds_row.get("site_code") or "").strip():
                from backend.core.site_service import set_model_deploy_sites
                set_model_deploy_sites(model_id, [{
                    "site_code": str(ds_row["site_code"]).strip(),
                    "datasource": str(ds_row.get("name") or "").strip()}])
        except Exception as exc:  # noqa: BLE001  部署回填失败不得影响草案落库，但要显式告警
            logger.warning("[Ontology] save_generated_draft 回填 deploy_sites 失败 model=%s: %s",
                           model_id, exc)

    result = get_model(model_id)
    if merge_warnings:
        logger.warning("[Ontology] save_generated_draft 合并重复对象 %d 处: %s",
                       len(merge_warnings), merge_warnings)
        # 合并事实显式带回给调用方，避免被当成"生成结果本来就干净"
        result["generation_warnings"] = merge_warnings
    if join_derived:
        result["links_join_derived"] = join_derived
    if join_missing:
        logger.warning("[Ontology] save_generated_draft 模型 %s 有 %d 条关系未推出单跳 join: %s",
                       model_id, len(join_missing), join_missing)
        result["links_without_join"] = join_missing
    if nameless_props:
        logger.warning("[Ontology] save_generated_draft 模型 %s 有 %d 个属性缺业务中文名: %s",
                       model_id, len(nameless_props), nameless_props[:20])
        result["properties_without_business_name"] = nameless_props[:50]
    return result


# ═══════════════════════════════════════════════════════════════════
# 三格式序列化（JSON 为事实源）
# ═══════════════════════════════════════════════════════════════════

def to_yaml(doc: dict) -> str:
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=120)


def _route_summary(route: dict) -> str:
    """路由指针的可读摘要（内部 md/对象展开行用，name 级信息）。"""
    if not isinstance(route, dict) or not route:
        return ""
    src = str(route.get("source_ontology") or "")
    ds_name = str(route.get("datasource_name") or "")
    if src:
        seg = f"路由至: 源本体「{src}」"
    else:
        seg = f"路由至: 数据源「{ds_name}」"
    if route.get("object_key"):
        seg += f"·对象「{route['object_key']}」"
    if src and ds_name:
        seg += f"（数据源: {ds_name}）"
    if route.get("mode"):
        seg += f"，模式: {route['mode']}"
    hints = route.get("filter_hints") or []
    hint_txt = "；".join(
        f"{h.get('dimension')}({'/'.join(str(x) for x in (h.get('examples') or [])[:5])})"
        for h in hints if (h or {}).get("dimension"))
    if hint_txt:
        seg += f"，过滤提示: {hint_txt}"
    return seg


def _object_md(obj: dict) -> str:
    """单个对象的 MD 段 —— 即向量化文本。"""
    lines = [f"## 业务对象: {obj.get('display_name', obj.get('key', ''))} ({obj.get('key', '')})"]
    aliases = obj.get("aliases") or []
    if aliases:
        lines.append(f"别名: {', '.join(aliases)}")
    if obj.get("description"):
        lines.append(f"描述: {obj['description']}")
    if obj.get("primary_table"):
        lines.append(f"主表: {obj['primary_table']}")
    route_seg = _route_summary(obj.get("route"))
    if route_seg:
        lines.append(route_seg)

    props = obj.get("properties") or []
    if props:
        lines.append("")
        lines.append("### 属性")
        for p in props:
            col = str(p.get("column") or "").strip()
            pname = str(p.get("name") or "").strip()
            pdesc = str(p.get("description") or "").strip()
            # 无数据源业务本体的属性没有物理列名（column 为空），以业务名兜底渲染
            seg = f"- {col or pname or pdesc or '未命名属性'}"
            if p.get("type"):
                seg += f" ({p['type']}"
                seg += ", 主键" if p.get("is_key") else ""
                seg += ")"
            if col:
                if pname or pdesc:
                    seg += f": {pname}"
                    if pdesc and pdesc != pname:
                        seg += f"，{pdesc}"
            elif pname and pdesc and pdesc != pname:
                seg += f"：{pdesc}"
            enum = p.get("enum") or {}
            if enum:
                seg += f"；枚举: {'; '.join(f'{c}={l}' for c, l in enum_pairs(enum))}"
            lines.append(seg)

    links = obj.get("links") or []
    if links:
        lines.append("")
        lines.append("### 关系")
        for lk in links:
            seg = f"- {lk.get('type', 'references')} {lk.get('target', '')}"
            if lk.get("join"):
                seg += f"，join: {lk['join']}"
            if lk.get("join_type"):
                seg += f"，{lk['join_type']}"
            if lk.get("cardinality"):
                seg += f" ({lk['cardinality']})"
            if lk.get("description"):
                seg += f"：{lk['description']}"
            lines.append(seg)

    metrics = obj.get("metrics") or []
    if metrics:
        lines.append("")
        lines.append("### 指标")
        for m in metrics:
            if isinstance(m, str):
                lines.append(f"- {m}")
                continue
            seg = f"- {_metric_name(m)}"
            if m.get("formula"):
                seg += f" = {m['formula']}"
            if m.get("agg_type"):
                seg += f"（聚合: {m['agg_type']}"
                seg += f"，单位: {m['unit']}）" if m.get("unit") else "）"
            elif m.get("unit"):
                seg += f"（单位: {m['unit']}）"
            if m.get("description"):
                seg += f"（{m['description']}）"
            lines.append(seg)

    # hydrate 视图补充：对象维度清单（存储 canonical 无 dimensions 时此段不渲染）
    dims = obj.get("dimensions") or []
    if dims:
        lines.append("")
        lines.append("### 维度")
        for d in dims:
            if isinstance(d, str):
                lines.append(f"- {d}")
                continue
            seg = f"- {d.get('display_name') or d.get('name', '')}"
            if d.get("target_column"):
                seg += f" ({d['target_column']})"
            if d.get("is_time"):
                seg += " [时间维度]"
            vl = d.get("value_labels") or {}
            if isinstance(vl, dict) and vl:
                seg += "；枚举: " + "; ".join(
                    f"{k}={v}" for k, v in sorted(vl.items(), key=lambda kv: str(kv[0])))
            if d.get("description"):
                seg += f"：{d['description']}"
            lines.append(seg)

    return "\n".join(lines)


def to_md(doc: dict) -> str:
    parts = [f"# 本体模型: {doc.get('domain', '')}"]
    if doc.get("description"):
        parts.append("")
        parts.append(doc["description"])
    parts.append("")
    for obj in doc.get("objects", []):
        parts.append(_object_md(obj))
        parts.append("")
    return "\n".join(parts)


# ── 云端脱敏渲染(知识库专用) ──────────────────────────────────────────
# 数据源黑盒原则(安全护栏 §7)延伸到"元数据出境": 上云文档只保留业务语义,
# 剔除物理表/列名、JOIN 表达式、指标 formula 原文、catalog_ref/数据源标识等。
# 与 to_md 分离: 内部检索/向量化仍用 to_md(含物理信息), 仅对外的知识库文档走本函数。

_CLOUD_STRIP_NOTICE = (
    "> 说明: 本文档仅供业务语义参考, 已剔除物理表/列名、JOIN 表达式与指标计算式等实现细节。"
)
_CLOUD_LEGEND = (
    "> 图例: [已生效·已认证] 与 [已生效·未认证] 均为 is_active=1 已生效口径、可直接用于取数；"
    "「未认证」仅表示口径认证等级而非草稿，is_active=0 未生效条目不出现在本文档。"
)


def _cert_label(entry: dict = None) -> str:
    """口径认证等级标注：已生效·已认证 / 已生效·未认证（均 is_active=1 已生效可用）。

    字典 SQL 已过滤 is_active=1，只有未认证而非未生效，不能再用「草稿」误导模型不敢用。
    """
    return "[已生效·已认证]" if (entry or {}).get("certified") else "[已生效·未认证]"


def _aka_text(entry: dict) -> str:
    """渲染英文名与别名（「（又称: a、b）」）。

    为什么必须上云：知识库是用户口语词的第一检索面，规范名之外的别名/英文名
    才是命中入口。此前云端文档只有规范名，用户问「PV / GMV / 活跃设备」时
    检索不到对应口径（2026-11-25：改用知识库替代向量检索，别名缺失即检索断链）。
    """
    alias = entry.get("aliases") or []
    if isinstance(alias, str):
        alias = [a.strip() for a in alias.split(",") if a.strip()]
    names = [str(a).strip() for a in alias if str(a).strip()]
    en = str(entry.get("name_en") or "").strip()
    if en and en not in names:
        names.append(en)
    return f"（又称: {'、'.join(names)}）" if names else ""


def _cloud_action_semantics_md(a: dict, object_labels: dict = None,
                               rule_statements: dict = None) -> list[str]:
    """动作的业务过程语义（谁做 / 前置条件 / 涉及对象 / 受哪些规则约束）。

    只出人话：对象反查 display_name、规则反查 statement——模型拿 key 对不上业务名，
    拿不到语义就只剩一个动作名（这正是「无法理解数据变换过程」的根因）。
    """
    out: list[str] = []
    actors = [str(x).strip() for x in (a.get("actors") or []) if str(x).strip()]
    if actors:
        out.append(f"  · 谁来做：{'、'.join(actors)}")
    pre = [str(x).strip() for x in (a.get("preconditions") or []) if str(x).strip()]
    if pre:
        out.append("  · 前置条件：" + "；".join(pre))
    rel = [str((object_labels or {}).get(str(x).strip()) or str(x).strip())
           for x in (a.get("related_objects") or []) if str(x).strip()]
    if rel:
        out.append(f"  · 涉及对象：{'、'.join(rel)}")
    rks = [str(x).strip() for x in (a.get("rules") or []) if str(x).strip()]
    if rks:
        stmts = [str((rule_statements or {}).get(k) or k).rstrip("。") for k in rks]
        out.append("  · 受规则约束：" + "；".join(stmts))
    return out


def _object_cloud_lines(obj: dict, dataset_vars_fn=None, dict_metrics: dict = None,
                        dict_dimensions: dict = None,
                        action_natures: dict = None, action_labels: dict = None,
                        object_labels: dict = None, rule_statements: dict = None) -> list[str]:
    """单个对象的对外 MD 段(白名单渲染, 不含物理标识)。"""
    lines = [f"## 业务对象: {obj.get('display_name', obj.get('key', ''))} ({obj.get('key', '')})"]
    aliases = obj.get("aliases") or []
    if aliases:
        lines.append(f"别名: {', '.join(str(a) for a in aliases)}")
    if obj.get("description"):
        lines.append(f"描述: {obj['description']}")

    # ── 路由指引（业务本体=路由索引层）：告诉 LLM 该去哪个源本体检索/执行 ──
    # 只出 name 级信息（源本体名/数据源名/对象 key/维度名），不涉物理表列（护栏 §7）。
    route = obj.get("route")
    if isinstance(route, dict) and route:
        lines.append("")
        lines.append("### 路由指引（数据在哪）")
        seg = (f"- 数据在源本体「{route.get('source_ontology', '')}」"
               if route.get("source_ontology")
               else f"- 数据在数据源「{route.get('datasource_name', '')}」")
        if route.get("object_key"):
            seg += f" 的「{route['object_key']}」对象"
        if route.get("source_ontology") and route.get("datasource_name"):
            seg += f"（数据源: {route['datasource_name']}）"
        lines.append(seg)
        for h in (route.get("filter_hints") or []):
            if (h or {}).get("dimension"):
                ex = "、".join(str(x) for x in (h.get("examples") or []))
                seg = f"- 若问题涉及「{h['dimension']}」"
                if ex:
                    seg += f"（如 {ex}）"
                seg += "，请转为对应维度的过滤条件"
                lines.append(seg)
        lines.append("- 本对象不直接提供数据；请以目标源本体的实时目录（get_metrics）为准解析名称")

    # 逻辑执行视图: 只暴露 bind_kind / query_mode / 数据集名与其参数声明, 不暴露物理表
    binding = obj.get("execution_binding") or {}
    logical: list[str] = []
    if binding.get("bind_kind"):
        logical.append(f"执行方式={binding['bind_kind']}")
    if binding.get("query_mode"):
        logical.append(f"路由={binding['query_mode']}")
    ds_ref = binding.get("dataset_ref") or ""
    if logical:
        lines.append("执行(逻辑): " + " | ".join(logical))
    if ds_ref:
        seg = f"查询数据集: {ds_ref}"
        decl = dataset_vars_fn(ds_ref) if dataset_vars_fn else None
        if decl:
            params = ", ".join(
                f"{name}({(spec or {}).get('type', 'any')})" for name, spec in decl.items()
            )
            seg += f" — 需用 params 传入: {params}"
        lines.append(seg)

    props = obj.get("properties") or []
    rendered_props: list[str] = []
    for p in props:
        biz = (p.get("name") or "").strip()
        col = str(p.get("column") or "").strip().rsplit(".", 1)[-1]   # 带表前缀的取裸列名
        if not biz or biz == col:
            # 无业务名、或业务名照搬物理列名（如 name=del_flag）都跳过：
            # 照搬列名 = 未起业务名，渲染出去就是物理列名泄露（护栏 §7）
            continue
        seg = f"- {biz}"
        if p.get("type"):
            seg += f" ({p['type']}"
            seg += ", 主键" if p.get("is_key") else ""
            seg += ")"
        if p.get("description") and p["description"] != biz:
            seg += f": {p['description']}"
        enum = p.get("enum") or {}
        if isinstance(enum, dict) and enum:
            seg += "；枚举: " + "; ".join(
                f"{k}:{v}" for k, v in sorted(enum.items(), key=lambda kv: str(kv[0])))
        elif isinstance(enum, list) and enum:
            seg += f"；枚举: {'; '.join(str(e) for e in enum)}"
        rendered_props.append(seg)
    if rendered_props:
        lines.append("")
        lines.append("### 属性(业务名)")
        lines.extend(rendered_props)

    # ── 状态流转（objects[].state_machines[] / state_machine）：static 与 dynamic 的公共语义层 ──
    # 只出业务标签与触发/条件人话；by_action 反查动作性质，区分「AI 可触发」与
    # 「业务上由人或外部系统触发」——不区分，模型就会把做不到的说成做完了。
    # 多维度（dimension）逐段渲染：同一对象常有相互独立的状态维度（如「可用状态」与
    # 「资质认证状态」），挤成一段会让模型把两套值域混为一谈。
    for sm in _iter_state_machines(obj):
        if not isinstance(sm, dict):
            continue
        sm_props = _sm_props(sm)
        sm_dim = str(sm.get("dimension") or "").strip()
        sm_trans = [t for t in (sm.get("transitions") or []) if isinstance(t, dict)]
        sm_states = [s for s in (sm.get("states") or []) if isinstance(s, dict)]
        if not sm_props or not (sm_trans or sm_states):
            continue
        sm_prop = " + ".join(sm_props)
        lines.append("")
        head = f"### 状态流转（属性「{sm_prop}」）"
        if sm_dim:
            head = f"### 状态流转·{sm_dim}（属性「{sm_prop}」）"
        if len(sm_props) > 1:
            head += "（组合派生）"
        lines.append(head)
        deriv = _sm_derivation(sm)
        if deriv:
            lines.append(f"派生规则：{deriv}")
        # 显式状态字典：初始态/终态可能没有任何迁移边，只看 transitions 会把它们整条丢掉
        if sm_states:
            lines.append("状态清单：")
            for st in sm_states:
                nm = str(st.get("name") or "").strip()
                if not nm:
                    continue
                seg = f"- {nm}"
                if st.get("is_initial") is True:
                    seg += "（初始态）"
                if st.get("meaning"):
                    seg += f"：{st['meaning']}"
                lines.append(seg)
        for t in sm_trans:
            frm = str(t.get("from") or "").strip()
            to = str(t.get("to") or "").strip()
            if not frm or not to:
                continue
            seg = f"- {frm} → {to}"
            if t.get("reversible") is False:
                seg += "（不可逆）"
            sm_extras: list[str] = []
            if t.get("trigger"):
                sm_extras.append(f"触发：{t['trigger']}")
            if t.get("condition"):
                sm_extras.append(f"条件：{t['condition']}")
            by = str(t.get("by_action") or "").strip()
            if by:
                by_label = str((action_labels or {}).get(by) or by)
                if str((action_natures or {}).get(by) or "").strip().lower() == "dynamic":
                    sm_extras.append(f"由动作「{by_label}」触发（AI 可执行）")
                else:
                    sm_extras.append(f"由业务动作「{by_label}」触发（AI 不可执行）")
            if sm_extras:
                seg += "（" + "；".join(sm_extras) + "）"
            lines.append(seg)

    links = obj.get("links") or []
    if links:
        lines.append("")
        lines.append("### 关系")
        for lk in links:
            # 保留关系语义(type/target/基数/描述), 剔除 join 物理表达式
            seg = f"- {lk.get('type', 'references')} {lk.get('target', '')}"
            if lk.get("cardinality"):
                seg += f" ({lk['cardinality']})"
            if lk.get("description"):
                seg += f"：{lk['description']}"
            lines.append(seg)
            km = lk.get("key_map") or []
            pairs = []
            if isinstance(km, list):
                for pair in km:
                    if isinstance(pair, dict):
                        fp = str(pair.get("from_prop") or "").strip()
                        tp = str(pair.get("to_prop") or "").strip()
                        if fp and tp:
                            pairs.append(f"{fp} ↔ {tp}")
            if pairs:
                lines.append(f"  业务键映射（首选在前、可回退）：{'；'.join(pairs)}")
                lines.append("  关联方式：跨源/跨引擎业务键映射，不可单 SQL JOIN；"
                             "请在沙箱脚本内循环语义查询分批拉取后本地关联并核对未匹配键。")

    # ── 口径指标（字典层，带认证状态）────────────────────────────
    # 语义分层：字典指标 = 权威业务口径（有 certified/owner）；
    # 对象级 metrics = 对象上的计算字段引用，须剔除已入字典的项避免重复与误导。
    # 多行短条目给 QMind 分块器天然换行切点，避免单条超长行在句中断句。
    dict_ms = (dict_metrics or {}).get(str(obj.get("key") or "")) or []
    if dict_ms:
        lines.append("")
        lines.append("### 指标（业务口径）")
        for e in dict_ms:
            lines.append(f"- {e.get('name', '')} {_cert_label(e)}{_aka_text(e)}")
            agg = str(e.get("agg_type") or "").strip()
            if agg.upper() == "NONE":
                agg = ""
            unit = str(e.get("unit") or "").strip()
            bits = [x for x in (unit, agg) if x]
            if bits or e.get("owner"):
                extra = []
                if bits:
                    extra.append(f"单位/聚合：{'/'.join(bits)}")
                if e.get("owner"):
                    extra.append(f"责任人：{e['owner']}")
                lines.append("  " + "；".join(extra))
            if e.get("description"):
                lines.append(f"  口径：{e['description']}")

    # ── 维度（字典层）──────────────────────────────────────────────
    # 与指标同源：adh_dimensions 按 bound_object_key 分组，由调用方查库传入。
    # 枚举只出「码值→业务名」的业务名（filter 可直接用业务名），不出物理列/公式。
    dict_ds = (dict_dimensions or {}).get(str(obj.get("key") or "")) or []
    if dict_ds:
        lines.append("")
        lines.append("### 维度（业务口径）")
        for e in dict_ds:
            head = f"- {e.get('name', '')}{_aka_text(e)}"
            tags = []
            if e.get("hierarchy") or e.get("level"):
                bits = [str(x) for x in (e.get("hierarchy"), e.get("level")) if x]
                tags.append(f"层级：{'/'.join(bits)}")
            if e.get("is_time"):
                tags.append("时间维度，趋势需配时间粒度")
            if tags:
                head += f"（{'；'.join(tags)}）"
            lines.append(head)
            labels = e.get("value_labels") or {}
            if isinstance(labels, dict) and labels:
                lines.append("  枚举：" + "; ".join(
                    f"{k}:{v}" for k, v in sorted(labels.items(), key=lambda kv: str(kv[0]))))
            if e.get("description"):
                lines.append(f"  口径：{e['description']}")

    # ── 行为（M2）：按 nature 分档渲染，static 绝不能看起来可执行 ──
    # dynamic = 可执行动作（出执行通道与权限码，模型知道能不能自己做）；
    # static  = 业务过程描述（AI 不可执行，只用于理解口径）——渲染成可执行就是空承诺。
    # params_schema / input_schema 一律不上云（含参数细节）。
    acts = [a for a in (obj.get("actions") or []) if isinstance(a, dict)]
    dyn_acts = [a for a in acts if str(a.get("nature") or "").strip().lower() == "dynamic"]
    sta_acts = [a for a in acts if str(a.get("nature") or "").strip().lower() != "dynamic"]
    if dyn_acts:
        lines.append("")
        lines.append("### 可执行动作")
        for a in dyn_acts:
            seg = f"- {a.get('label') or a.get('key', '')}"
            if a.get("effect"):
                seg += f"：{a['effect']}"
            act_tags: list[str] = []
            channel = str(a.get("channel") or "")
            if channel == "ai":
                act_tags.append("AI 可直接执行")
            elif channel == "human":
                act_tags.append("需人工到界面完成")
            if a.get("perm_code"):
                act_tags.append(f"权限码 {a['perm_code']}")
            if a.get("read_only", False):
                act_tags.append("只读")
            if act_tags:
                seg += "（" + "｜".join(act_tags) + "）"
            lines.append(seg)
            lines.extend(_cloud_action_semantics_md(a, object_labels, rule_statements))
    if sta_acts:
        lines.append("")
        lines.append("### 业务动作（业务过程，AI 不可执行，仅用于理解口径）")
        for a in sta_acts:
            seg = f"- {a.get('label') or a.get('key', '')}"
            if a.get("effect"):
                seg += f"：{a['effect']}"
            act_extras: list[str] = []
            if a.get("trigger"):
                act_extras.append(f"何时发生：{a['trigger']}")
            if a.get("affects"):
                act_extras.append("影响属性："
                                  + "、".join(str(x) for x in a["affects"] if str(x).strip()))
            if act_extras:
                seg += "（" + "；".join(act_extras) + "）"
            lines.append(seg)
            lines.extend(_cloud_action_semantics_md(a, object_labels, rule_statements))

    # ── 对象级计算字段（剔除已入指标字典项，不与「指标（业务口径）」重复）──
    dict_metric_names = {
        str(x).strip() for row in dict_ms for x in (row.get("name"), row.get("display_name"))
        if str(x or "").strip()
    }
    derived = []
    for m in obj.get("metrics") or []:
        nm = _metric_name(m)
        if nm and nm not in dict_metric_names:
            derived.append(m)
    if derived:
        lines.append("")
        lines.append("### 对象级计算字段（未登记为指标字典口径）")
        for m in derived:
            # 保留名称与文字说明, 剔除 formula 原文（可能含物理列名）
            name = _metric_name(m)
            if isinstance(m, str):
                lines.append(f"- {name}")
                continue
            seg = f"- {name}"
            if m.get("description"):
                seg += f"：{m['description']}"
            lines.append(seg)

    # ── 维度（业务）：只出业务名/时间标注/枚举标签，剔 target_column 物理列（护栏 §7）──
    dims = obj.get("dimensions") or []
    if dims:
        lines.append("")
        lines.append("### 维度（业务）")
        for d in dims:
            if isinstance(d, str):
                lines.append(f"- {d}")
                continue
            biz = (d.get("display_name") or d.get("name") or "").strip()
            if not biz:
                continue
            seg = f"- {biz}"
            if d.get("is_time"):
                seg += "（时间维度）"
            vl = d.get("value_labels") or {}
            if isinstance(vl, dict) and vl:
                seg += "；枚举: " + "; ".join(
                    f"{k}:{v}" for k, v in sorted(vl.items(), key=lambda kv: str(kv[0])))
            if d.get("description"):
                seg += f"：{d['description']}"
            lines.append(seg)

    # ── 口径说明与长尾边界（对象级）────────────────────────────────
    # 长尾边界回答「异常/罕见情况下业务怎么处理」——没有它，模型遇到例外只能自行推测处置口径。
    notes = [str(x).strip() for x in (obj.get("notes") or []) if str(x).strip()]
    if notes:
        lines.append("")
        lines.append("### 口径说明")
        lines.extend(f"- {n}" for n in notes)
    ecs = [e for e in (obj.get("edge_cases") or []) if isinstance(e, dict)]
    if ecs:
        lines.append("")
        lines.append("### 长尾边界（异常与例外情况的业务处置）")
        for ec in ecs:
            nm = str(ec.get("name") or "").strip()
            if not nm:
                continue
            seg = f"- {nm}"
            if ec.get("situation"):
                seg += f"：{ec['situation']}"
            if ec.get("handling"):
                seg += f" → 处理：{ec['handling']}"
            ec_extras: list[str] = []
            rs = [str(x).strip() for x in (ec.get("related_states") or []) if str(x).strip()]
            if rs:
                ec_extras.append(f"相关状态：{'、'.join(rs)}")
            rr = [str(x).strip() for x in (ec.get("related_rules") or []) if str(x).strip()]
            if rr:
                stmts = [str((rule_statements or {}).get(k) or k).rstrip("。") for k in rr]
                ec_extras.append("相关规则：" + "；".join(stmts))
            if ec_extras:
                seg += "（" + "；".join(ec_extras) + "）"
            lines.append(seg)

    return lines


def _cloud_object_md(obj: dict, dataset_vars_fn=None, dict_metrics: dict = None,
                     dict_dimensions: dict = None,
                     action_natures: dict = None, action_labels: dict = None,
                     object_labels: dict = None, rule_statements: dict = None) -> str:
    """单个对象的对外 MD 段（兼容旧调用的拼接包装，逻辑唯一真源为 _object_cloud_lines）。"""
    return "\n".join(_object_cloud_lines(
        obj, dataset_vars_fn, dict_metrics, dict_dimensions,
        action_natures, action_labels, object_labels, rule_statements))


def _cloud_path_md(path) -> str:
    """行为路径的对外渲染：只出业务名步骤序列。

    白名单字段：title / 步骤业务名 / 窗口 / 实体与时间维度的**业务名**。
    dataset_ref、事件谓词、物理列一律不渲染（护栏 §7：上云文档只能出人话）。
    """
    if not isinstance(path, dict):
        return ""
    steps = [str(s.get("name") or s.get("key") or "").strip()
             for s in (path.get("steps") or []) if isinstance(s, dict)]
    steps = [s for s in steps if s]
    if not steps:
        return ""
    seg = "  · 关键路径: " + " → ".join(steps)
    extras = []
    win = str(path.get("window_sec") or "").strip()
    if win.isdigit() and int(win) > 0:
        _w, _u = (int(win) // 60, "分钟") if int(win) >= 60 else (int(win), "秒")
        extras.append(f"窗口 {_w} {_u}")
    if str(path.get("entity") or "").strip():
        extras.append(f"按「{str(path['entity']).strip()}」判定")
    if extras:
        seg += f"（{'，'.join(extras)}）"
    return seg


def _cloud_flow_md(flow, action_labels: dict, rule_statements: dict,
                   action_natures: dict = None) -> list[str]:
    """任务流的上云投影（白名单）：只出业务名、步骤用途、执行通道与权限码。

    不上云的内容：params_schema、enforcement、物理列——与对象段同一白名单口径。
    channel 必须显式写明：AI 能直接做的步骤与必须人去界面做的步骤不区分，
    模型会把“做不了”说成“做完了”（no-silent-degradation）。
    业务本体的步骤没有执行通道（static 动作不可执行），此时**必须**出「业务过程（AI 不可执行）」
    而不是留空——标题写着「AI 与人工分工显式」却没有标签，模型会自行推测能不能做。
    """
    if not isinstance(flow, list) or not flow:
        return []
    steps = [x for x in flow if isinstance(x, dict)]
    if not steps:
        return []

    def _order(st) -> int:
        try:
            return int(st.get("order"))
        except (TypeError, ValueError):
            return 99

    out = ["  · 执行步骤（按序，AI 与人工分工显式）："]
    for i, st in enumerate(sorted(steps, key=_order), start=1):
        action = str(st.get("action") or "")
        label = action_labels.get(action) or action
        head = f"    {st.get('order') or i}. {label}"
        tags: list[str] = []
        channel = str(st.get("channel") or "")
        if channel == "ai":
            tags.append("AI 可直接执行")
        elif channel == "human":
            tags.append("需人工到界面完成")
        elif str((action_natures or {}).get(action) or "").strip().lower() == "static":
            tags.append("业务过程（AI 不可执行）")
        else:
            tags.append("执行通道未声明（不得声称该步骤可由 AI 完成）")
        if st.get("perm_code"):
            tags.append(f"权限码 {st['perm_code']}")
        if tags:
            head += "｜" + "｜".join(tags)
        if st.get("purpose"):
            head += f"：{st['purpose']}"
        extras: list[str] = []
        if st.get("consumes"):
            extras.append(f"依赖上一步产出「{st['consumes']}」")
        if st.get("produces"):
            extras.append(f"产出「{st['produces']}」")
        for rk in (st.get("gated_by") or []):
            stmt = rule_statements.get(str(rk)) or str(rk)
            extras.append(f"受规则约束：{str(stmt).rstrip('。')}")
        if extras:
            head += "（" + "；".join(extras) + "）"
        out.append(head)
    return out


def _cloud_maps(doc: dict) -> tuple[dict, dict, dict, dict]:
    action_labels = {
        str(a.get("key") or ""): str(a.get("label") or "")
        for o in (doc.get("objects") or []) for a in (o.get("actions") or [])
        if isinstance(a, dict)
    }
    action_natures = {
        str(a.get("key") or ""): str(a.get("nature") or "").strip().lower()
        for o in (doc.get("objects") or []) for a in (o.get("actions") or [])
        if isinstance(a, dict)
    }
    object_labels = {
        str(o.get("key") or ""): str(o.get("display_name") or o.get("key") or "")
        for o in (doc.get("objects") or [])
    }
    rule_statements = {
        str(r.get("key") or ""): str(r.get("statement") or "")
        for r in (doc.get("rules") or [])
    }
    return action_labels, action_natures, object_labels, rule_statements


def _cloud_terms_lines(business_terms: list) -> list[str]:
    # calculation 可能含物理列表达式，不上云（护栏 §7）。
    terms = [t for t in (business_terms or []) if str((t or {}).get("term_cn") or "").strip()]
    if not terms:
        return []
    out = ["### 业务术语（口语与别名）"]
    for t in terms:
        seg = f"- {str(t.get('term_cn')).strip()}"
        aka: list[str] = []
        alias = t.get("term_aliases") or []
        if isinstance(alias, str):
            alias = [a.strip() for a in alias.split(",") if a.strip()]
        aka.extend(str(a).strip() for a in alias if str(a).strip())
        en = str(t.get("term_en") or "").strip()
        if en and en not in aka:
            aka.append(en)
        if aka:
            seg += f"（又称: {'、'.join(aka)}）"
        if t.get("description"):
            seg += f"：{t['description']}"
        out.append(seg)
    out.append("")
    return out


def _cloud_rules_lines(doc: dict, action_labels: dict, object_labels: dict) -> list[str]:
    # 只出 statement（人话），enforcement 不上云（可能含过滤表达式/物理列）
    rules = doc.get("rules") or []
    if not rules:
        return []
    out = ["### 业务规则与约束"]
    for r in rules:
        seg = f"- [{r.get('key', '')}] {r.get('statement') or ''}".rstrip()
        if r.get("source"):
            seg += f"（依据: {r['source']}）"
        out.append(seg)
        r_extras: list[str] = []
        if str(r.get("category") or "").strip():
            r_extras.append(f"分类: {str(r['category']).strip()}")
        gs = [str(x).strip() for x in (r.get("governs_states") or []) if str(x).strip()]
        if gs:
            r_extras.append(f"约束状态: {'、'.join(gs)}")
        ga = [str(action_labels.get(str(x).strip()) or str(x).strip())
              for x in (r.get("governs_actions") or []) if str(x).strip()]
        if ga:
            r_extras.append(f"约束动作: {'、'.join(ga)}")
        ro = [str(object_labels.get(str(x).strip()) or str(x).strip())
              for x in (r.get("related_objects") or []) if str(x).strip()]
        if ro:
            r_extras.append(f"涉及对象: {'、'.join(ro)}")
        if r_extras:
            out.append("  · " + "；".join(r_extras))
    out.append("")
    return out


def _cloud_scenarios_lines(doc: dict, action_labels: dict, action_natures: dict,
                           rule_statements: dict) -> list[str]:
    scenarios = doc.get("scenarios") or []
    if not scenarios:
        return []
    out = ["### 典型使用场景"]
    for s in scenarios:
        seg = f"- {s.get('title') or s.get('key', '')}"
        alias_names = [str(a).strip() for a in (s.get("aliases") or []) if str(a).strip()]
        if alias_names:
            seg += f"（又称：{'、'.join(alias_names)}）"
        if s.get("goal"):
            seg += f"：{s['goal']}"
        out.append(seg)
        s_actors = [str(x).strip() for x in (s.get("actors") or []) if str(x).strip()]
        if s_actors:
            out.append(f"  · 参与方：{'、'.join(s_actors)}")
        if str(s.get("trigger") or "").strip():
            out.append(f"  · 何时发生：{str(s['trigger']).strip()}")
        if str(s.get("result") or "").strip():
            out.append(f"  · 最终结果：{str(s['result']).strip()}")
        seg = _cloud_path_md(s.get("path"))
        if seg:
            out.append(seg)
        out.extend(_cloud_flow_md(s.get("flow"), action_labels, rule_statements,
                                  action_natures))
        sroute = s.get("route") or {}
        for e in (sroute.get("sources") or []):
            e = e or {}
            seg2 = (f"  · 数据源「{e.get('datasource_name') or e.get('source_ontology') or ''}」"
                    f"（源本体「{e.get('source_ontology') or ''}」）")
            if e.get("object_keys"):
                seg2 += f" 对象: {'、'.join(str(k) for k in e['object_keys'])}"
            out.append(seg2)
        if sroute.get("join_hint"):
            out.append(f"  · 跨源关联说明: {sroute['join_hint']}")
    out.append("")
    return out


def to_cloud_md(doc: dict, dataset_vars_fn=None, dict_metrics: dict = None,
                dict_dimensions: dict = None, business_terms: list = None,
                model_name: str = "") -> str:
    """把 canonical 本体 doc 渲染为可安全上云的业务语义文档(白名单)。

    dict_metrics: {object_key: [{name, name_en, aliases, unit, agg_type, description,
    certified, owner}]}，字典层口径指标（adh_metrics 按 bound_object_key 分组），由调用方查库后传入。
    dict_dimensions: {object_key: [{name, name_en, aliases, category, hierarchy, level,
    is_time, value_labels, description}]}，字典层维度（adh_dimensions 同上）——不传时「维度（业务口径）」段为空。
    business_terms: [{term_cn, term_en, term_aliases, description}]，业务黑话术语（adh_business_terms）——
    只出术语与别名/描述，calculation（可能是含物理列的表达式）与 target_column 一律不上云。
    不传时对应段为空，只渲染对象级计算字段——宁可少说，也不把计算字段冒充成权威口径。
    """
    parts = [f"# 本体模型: {model_name or doc.get('domain', '')}"]
    if doc.get("description"):
        parts.append("")
        parts.append(doc["description"])
    parts.extend(["", _CLOUD_STRIP_NOTICE, _CLOUD_LEGEND, ""])
    parts.extend(_cloud_terms_lines(business_terms))
    action_labels, action_natures, object_labels, rule_statements = _cloud_maps(doc)
    for obj in doc.get("objects", []):
        parts.append(_cloud_object_md(obj, dataset_vars_fn, dict_metrics, dict_dimensions,
                                      action_natures, action_labels,
                                      object_labels, rule_statements))
        parts.append("")
    parts.extend(_cloud_rules_lines(doc, action_labels, object_labels))
    parts.extend(_cloud_scenarios_lines(doc, action_labels, action_natures, rule_statements))
    return "\n".join(parts)


def to_cloud_sections(doc: dict, dataset_vars_fn=None, dict_metrics: dict = None,
                      dict_dimensions: dict = None, business_terms: list = None,
                      model: dict = None) -> list[dict]:
    """按「模型概览 1 篇 + 每对象 1 篇」渲染上云分源文档（每篇只有一个对象标题）。

    每篇同时带 HTML 版本戳头与可见纯文本版本行 `本体版本 model_id=... model_version=...`
    （QMind 分块剥掉 HTML 注释或非首 chunk 仍可读戳），title/一级标题只含当前模型名与
    当前对象，避免 QMind 面包屑跨对象拼接。
    """
    from backend.modules.catalog.services.ontology_kb_sync import _model_version, _version_header

    model = model or {}
    model_name = str(model.get("name") or doc.get("domain") or "本体模型").strip()
    ver = _model_version(model)
    mid = model.get("id") or ""
    vis_stamp = f"本体版本 model_id={mid} model_version={ver}"
    header_md = _version_header(model)
    action_labels, action_natures, object_labels, rule_statements = _cloud_maps(doc)
    objs = [o for o in (doc.get("objects") or []) if isinstance(o, dict) and str(o.get("key") or "").strip()]

    overview_lines = [
        f"# {model_name}｜模型概览",
        vis_stamp,
        "",
        _CLOUD_LEGEND,
        _CLOUD_STRIP_NOTICE,
    ]
    if doc.get("description"):
        overview_lines.extend(["", str(doc["description"])])
    overview_lines.append("")
    overview_lines.extend(_cloud_terms_lines(business_terms))
    overview_lines.extend(_cloud_rules_lines(doc, action_labels, object_labels))
    overview_lines.extend(_cloud_scenarios_lines(doc, action_labels, action_natures, rule_statements))
    if objs:
        overview_lines.append("### 对象业务索引")
        for o in objs:
            okey = str(o.get("key") or "").strip()
            disp = str(o.get("display_name") or okey).strip()
            line = f"- {disp}（object_key={okey}）"
            if str(o.get("time_mode") or "").strip() == "snapshot":
                line += "（主档快照：存量统计不套默认时间窗）"
            desc = str(o.get("description") or "").strip()
            if desc:
                line += f"：{desc[:160]}"
            overview_lines.append(line)
        overview_lines.append("")

    sections = [{
        "section_key": "overview",
        "object_key": "",
        "title": f"{model_name}｜模型概览",
        "markdown": header_md + "\n".join(overview_lines).strip() + "\n",
    }]
    for o in objs:
        okey = str(o.get("key") or "").strip()
        disp = str(o.get("display_name") or okey).strip()
        doc_title = f"{model_name}｜{disp}({okey})"
        body_lines = [f"# {doc_title}", vis_stamp, "", _CLOUD_LEGEND, ""]
        body_lines.append("\n".join(_object_cloud_lines(
            o, dataset_vars_fn, dict_metrics, dict_dimensions,
            action_natures, action_labels, object_labels, rule_statements)))
        sections.append({
            "section_key": okey,
            "object_key": okey,
            "title": doc_title,
            "markdown": header_md + "\n".join(body_lines).strip() + "\n",
        })
    return sections


# ═══════════════════════════════════════════════════════════════
# 读时 hydrate + Palantir 只读投影（结构化查看器专用，零写入）
# ═══════════════════════════════════════════════════════════════

def _hydrate_json(v):
    """字典 JSON 列（aliases/value_labels）可能是字符串，归一为对象；解析失败返回 None。"""
    if isinstance(v, (str, bytes)):
        try:
            return json.loads(v)
        except (ValueError, TypeError):
            return None
    return v


def _load_dict_by_object(keys: list, table: str, cols: str) -> dict:
    """按 bound_object_key 批量查字典（adh_metrics/adh_dimensions）生效行，分组返回。

    复用图谱侧同口径（bound_object_key 关联，字典为唯一权威 ontology-modeling §3）；
    只读、不落库。
    """
    keys = [str(k) for k in (keys or []) if k]
    if not keys:
        return {}
    marks = ",".join(["%s"] * len(keys))
    out: dict = {}
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {cols}, bound_object_key FROM {table} "
                f"WHERE is_active = 1 AND bound_object_key IN ({marks})",
                keys)
            for row in cur.fetchall() or []:
                out.setdefault(str(row.get("bound_object_key") or ""), []).append(row)
    return out


def hydrate_doc(doc: dict, datasource_id: int = 0) -> dict:
    """查看器读时投影：把对象 metrics 名字引用升为带口径对象、补 dimensions 清单。

    来源 = adh_metrics / adh_dimensions 按 bound_object_key（字典为唯一权威）；
    存储的 json_content 不变，本函数只读、不落库。datasource_id 仅为接口对齐保留
    （字典行 bound_object_key 全局唯一，无需额外数据源过滤）。
    """
    if not isinstance(doc, dict):
        return doc
    objects = doc.get("objects") or []
    keys = [str(o.get("key") or "") for o in objects if o.get("key")]
    metric_rows = _load_dict_by_object(
        keys, "adh_metrics",
        "name, name_en, formula, agg_type, unit, description, "
        "COALESCE(certified, 0) AS certified")
    dim_rows = _load_dict_by_object(
        keys, "adh_dimensions",
        "name, name_en, target_column, category, aliases, value_labels, description")
    out = json.loads(json.dumps(doc, ensure_ascii=False, default=str))  # 深拷贝，不改原 doc
    for obj in out.get("objects") or []:
        key = str(obj.get("key") or "")
        refs = [_metric_name(m) for m in (obj.get("metrics") or [])]
        hydrated: list = []
        seen: set = set()
        for row in metric_rows.get(key, []):
            nm = str(row.get("name") or "").strip()
            if not nm or nm in seen:
                continue
            seen.add(nm)
            hydrated.append({
                "name": nm,
                "display_name": nm,
                "name_en": str(row.get("name_en") or "").strip(),
                "formula": str(row.get("formula") or "").strip(),
                "agg_type": str(row.get("agg_type") or "").strip(),
                "unit": str(row.get("unit") or "").strip(),
                "description": str(row.get("description") or "").strip(),
                "certified": bool(row.get("certified")),
            })
        # 保留字典未登记的既有引用（不丢对象级派生字段），标 unbound 供视图区分
        dict_names = ({h["name"] for h in hydrated} | {h["name_en"] for h in hydrated})
        for r in refs:
            if r and r not in dict_names and r not in seen:
                seen.add(r)
                hydrated.append({"name": r, "unbound": True})
        if refs or hydrated:
            obj["metrics"] = hydrated
        dims: list = []
        for row in dim_rows.get(key, []):
            nm = str(row.get("name") or "").strip()
            if not nm:
                continue
            dims.append({
                "name": nm,
                "display_name": nm,
                "name_en": str(row.get("name_en") or "").strip(),
                "target_column": str(row.get("target_column") or "").strip(),
                "category": str(row.get("category") or "").strip(),
                "is_time": (str(row.get("category") or "") == "时间"),
                "value_labels": _hydrate_json(row.get("value_labels")) or {},
                "aliases": _hydrate_json(row.get("aliases")) or [],
                "description": str(row.get("description") or "").strip(),
            })
        obj["dimensions"] = dims
    return out


# Palantir cardinality 反向映射（镜像 ontology_yaml_import._CARD_MAP）
_CARD_REVERSE = {"1:N": "one_to_many", "N:1": "many_to_one",
                 "M:N": "many_to_many", "1:1": "one_to_one"}


def to_palantir(doc_hydrated: dict) -> dict:
    """canonical(已 hydrate) → Palantir 结构（只读投影，镜像 palantir_to_canonical 反向）。

    映射：object→object_type；property.enum→values；link→link_types（cardinality 反向）；
    hydrated metric.formula→computed_properties/expression；维度归入 properties
    （Palantir 无独立维度概念）。只读，不落库。
    """
    objs = (doc_hydrated or {}).get("objects") or []
    key_to_name = {str(o.get("key") or ""): str(o.get("display_name") or o.get("key") or "")
                   for o in objs}
    object_types: list = []
    all_metrics: list = []
    for o in objs:
        name = str(o.get("display_name") or o.get("key") or "")
        props: list = []
        for p in o.get("properties") or []:
            col = str(p.get("column") or "")
            # 属性列同样可能是 JSON 提取表达式（维度/属性同门禁放行）：rsplit 会把
            # 表达式切成 `cpu')` 碎片 → 表达式用业务名，带点平铺列仍取末段
            if _function_call_name(col):
                pname = str(p.get("name") or "")
            else:
                pname = col.rsplit(".", 1)[-1] if col else str(p.get("name") or "")
            entry = {
                "name": pname or str(p.get("name") or ""),
                "type": str(p.get("type") or "string"),
                "is_primary_key": bool(p.get("is_key")),
                "description": str(p.get("description") or "").strip(),
            }
            enum = p.get("enum") or {}
            if isinstance(enum, dict) and enum:
                entry["values"] = {str(k): str(v) for k, v in enum.items()}
            props.append(entry)
        for d in o.get("dimensions") or []:
            tc = str(d.get("target_column") or "")
            # 维度可登记 JSON 提取表达式（如 json_extract_scalar(osInfo,'$.cpu')）：
            # rsplit(".") 会把表达式切成 `cpu')` 碎片 → 表达式用业务名，带点平铺列仍取末段
            if _function_call_name(tc):
                dname = str(d.get("display_name") or d.get("name") or "")
            else:
                dname = tc.rsplit(".", 1)[-1] if tc else str(d.get("name") or "")
            entry = {
                "name": dname,
                "type": "string",
                "is_primary_key": False,
                "description": str(d.get("description") or d.get("display_name") or "").strip(),
            }
            vl = d.get("value_labels") or {}
            if isinstance(vl, dict) and vl:
                entry["values"] = {str(k): str(v) for k, v in vl.items()}
            props.append(entry)
        link_types: list = []
        for lk in o.get("links") or []:
            tgt_key = str(lk.get("target") or "")
            card = str(lk.get("cardinality") or "")
            link_types.append({
                "name": lk.get("type") or "references",
                "target": key_to_name.get(tgt_key, tgt_key),
                "cardinality": _CARD_REVERSE.get(card, card),
                "join": str(lk.get("join") or ""),
                "description": str(lk.get("description") or "").strip(),
            })
        computed: list = []
        for m in o.get("metrics") or []:
            if isinstance(m, str):
                m = {"name": m}
            mn = str(m.get("name") or m.get("display_name") or "").strip()
            if not mn:
                continue
            expr = str(m.get("formula") or "").strip()
            desc = str(m.get("description") or "").strip()
            computed.append({"name": mn, "expression": expr, "description": desc})
            all_metrics.append({
                "name": mn, "object_type": name, "expression": expr,
                "filters": [], "description": desc,
            })
        object_types.append({
            "name": name,
            "api_name": str(o.get("key") or ""),
            "aliases": list(o.get("aliases") or []),
            "description": str(o.get("description") or "").strip(),
            "source": str(o.get("source_ref") or o.get("primary_table") or ""),
            "properties": props,
            "link_types": link_types,
            "computed_properties": computed,
        })
    domain = (doc_hydrated or {}).get("domain") or ""
    return {
        "platform": domain,
        "domain": domain,
        "description": (doc_hydrated or {}).get("description") or "",
        "object_types": object_types,
        "metrics": all_metrics,
        "cross_domain_links": [],
    }


def to_palantir_yaml(doc_hydrated: dict) -> str:
    return yaml.safe_dump(to_palantir(doc_hydrated), allow_unicode=True, sort_keys=False, width=120)


# ═══════════════════════════════════════════════════════════════════
# 模型 CRUD
# ═══════════════════════════════════════════════════════════════════

def _parse_kb_ids(raw) -> list[int]:
    """模型级同步目标 kb_ids 归一（JSON 字符串/list/None → 正整数列表，去重保序）。

    容错读用：坏值按空处理（= 未配置，走默认路由，不是静默降级）；写入口另行严格校验。
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except (ValueError, TypeError):
            raw = []
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for x in raw:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v > 0 and v not in out:
            out.append(v)
    return out


def _row_to_model(row: dict, include_content: bool = True) -> dict:
    model = {
        "id": row["id"],
        "datasource_id": row["datasource_id"],
        "name": row["name"],
        # kind/domain：前端按业务域归属分组（x5），不再按 datasource_id 猜分组
        "kind": row.get("kind") or "",
        "domain": row.get("domain") or "",
        "status": row["status"],
        "object_count": row.get("object_count", 0),
        # 草案待发布标记（只回布尔，不回正文）：左侧模型列表据此提醒“此模型有未发布改动”，
        # 避免 AS-BOT 写了草案而建模页毫无感知。
        # 列表 SQL 显式派生 has_draft；get_model 走 SELECT *，从 draft_json_content 推导。
        "has_draft": bool(row["has_draft"]) if "has_draft" in row
                     else bool(str(row.get("draft_json_content") or "").strip()),
        "kb_id": row.get("kb_id"),
        # P5 模型级多选同步目标清单（NULL/空数组 = 沿用全局 sync_ontology 默认路由）
        "kb_ids": _parse_kb_ids(row.get("kb_ids")),
        "created_by": row.get("created_by", ""),
        "created_at": row["created_at"].isoformat() if hasattr(row["created_at"], "isoformat") else row["created_at"],
        "updated_at": row["updated_at"].isoformat() if hasattr(row["updated_at"], "isoformat") else row["updated_at"],
    }
    if include_content:
        model["json_content"] = row.get("json_content") or ""
        model["yaml_content"] = row.get("yaml_content") or ""
        model["md_content"] = row.get("md_content") or ""
    return model


def list_models(datasource_id: int = None, include_archived: bool = False,
                allowed_datasource_ids: Optional[set] = None,
                viewer_idents: Optional[set] = None) -> list:
    """模型列表（不含大字段）。

    默认排除 archived —— 归档的历史版本属于对应模型的「版本管理」，
    由 list_versions 按 (datasource_id, name) 分组呈现，不再混在主列表。

    可见性（waker-datasource-domain §1 派生，不建第二套权限，与 can_view_model 同口径）：
    源本体已退役，合并后 business 不再「全员可见」，一律按模型触达数据源
    （主源 datasource_id ∪ deploy_sites 路由源）与授权集求交收口（按 id 粒度，
    杜绝同站跨源泄漏）；system（平台元数据层）全员可见。
    allowed_datasource_ids 三态：None=内部调用不限制；set=按授权过滤（**空集=无任何
    非 system 本体可见，fail-closed**，不得当全量）。
    viewer_idents：调用者身份标识集（user_id / 用户名），仅用于「无物理归属」模型的
    fail-closed 归属裁决（仅创建者可见，见 can_view_model）。

    datasource_id 筛选：本源触达的本体（业务/源）+ 系统本体（跨源语义层常驻）。
    """
    sql = (
        "SELECT id, datasource_id, name, kind, domain, status, object_count, kb_id, kb_ids, created_by, "
        "created_at, updated_at, deploy_sites, "
        "(draft_json_content IS NOT NULL AND draft_json_content <> '') AS has_draft "
        "FROM adh_ontology_models"
    )
    conditions: list[str] = []
    params: list = []
    if not include_archived:
        conditions.append("status <> 'archived'")
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY updated_at DESC"
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    from backend.core.site_service import datasource_name_id_map
    name_id_map = datasource_name_id_map()
    allowed = (None if allowed_datasource_ids is None
               else {int(x) for x in (allowed_datasource_ids or set())})
    out: list = []
    for r in rows:
        model = _row_to_model(r, include_content=False)
        kind = str(model.get("kind") or "")
        ds_id = int(model.get("datasource_id") or 0)
        scope = _model_scope_ids_from_row(r, name_id_map)   # 主源 ∪ deploy_sites 路由源
        # 授权收口（与 can_view_model 同口径）：system 全员；具体触达源的业务本体按 scope∩授权；
        # 无具体源归属的抽象业务本体（scope 空）**不再全员可见**（fail-closed）：
        # 仅创建者可见（见 can_view_model）。
        if allowed is not None and kind != "system":
            if scope:
                if not (scope & allowed):
                    continue
            elif not _creator_matches(model, viewer_idents):
                continue
        # 数据源筛选：选了某源时，本源触达的本体 + 系统/抽象跨源本体常驻（不因选源被滤掉）
        if datasource_id:
            sel = int(datasource_id)
            if kind != "system" and scope and sel not in scope and sel != ds_id:
                continue
        out.append(model)
    return out


def _creator_matches(model: dict, viewer_idents: Optional[set]) -> bool:
    """无物理归属模型的 fail-closed 归属裁决：创建者本人可见，其余一律不可见。"""
    ident = str(model.get("created_by") or "").strip()
    if not ident or not viewer_idents:
        return False
    return ident in {str(x) for x in viewer_idents if str(x).strip()}


def list_external_objects(model_id: int, allowed_datasource_ids: Optional[set] = None,
                          viewer_idents: Optional[set] = None) -> list:
    """其他**生效**模型的对象清单（跨模型关系的可选目标），只读。

    为什么需要它（2026-12-16）：跨系统关系只能把 `links[].target` 写成对侧对象 key，
    而界面与体检都没有「对侧对象」这份清单 —— 没有清单就只能手输 key（违反
    ui-resource-display §2），体检也会把合法的跨模型引用一律误报成孤儿关系。

    口径（不另造第二套裁决）：
    - 可见域复用 `list_models`（按模型触达源 ∩ 授权集收口，空授权 fail-closed）；
    - 只取 `status='active'` 的模型 —— 草案对象没进图谱与展开表，拿它当目标必悬空；
    - 同域才可比：请求模型是 system 就只回系统模型对象，否则只回业务模型对象
      （业务聚合图 ds:0 与系统图 ds:-1 分图，跨域 link 的端点在图上根本连不上）；
    - 同一 key 在多个模型出现时合并为一行并记 `model_count`（选择框 value 必须唯一）。
    """
    mid = int(model_id or 0)
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT kind FROM adh_ontology_models WHERE id = %s", (mid,))
            own = cur.fetchone() or {}
    own_kind = str(own.get("kind") or "")

    visible = [
        m for m in (list_models(allowed_datasource_ids=allowed_datasource_ids,
                                viewer_idents=viewer_idents) or [])
        if int(m.get("id") or 0) != mid and str(m.get("status") or "") == "active"
        and ((str(m.get("kind") or "") == "system") if own_kind == "system"
             else (str(m.get("kind") or "") != "system"))
    ]
    model_names = {int(m.get("id") or 0): str(m.get("name") or "") for m in visible}
    if not model_names:
        return []

    ids = sorted(model_names)
    placeholders = ", ".join(["%s"] * len(ids))
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT object_key AS `key`, display_name, model_id "
                f"FROM adh_ontology_objects "
                f"WHERE is_active = 1 AND model_id IN ({placeholders}) "
                f"ORDER BY object_key",
                ids,
            )
            rows = cur.fetchall() or []

    merged: dict = {}
    for r in rows:
        key = str(r.get("key") or "").strip()
        if not key:
            continue
        hit = merged.get(key)
        if hit is None:
            merged[key] = {
                "key": key,
                "display_name": str(r.get("display_name") or "").strip() or key,
                "model_id": int(r.get("model_id") or 0),
                "model_name": model_names.get(int(r.get("model_id") or 0), ""),
                "model_count": 1,
            }
        else:
            hit["model_count"] += 1
    return sorted(merged.values(), key=lambda x: (x["display_name"], x["key"]))


def _model_scope_ids_from_row(row: dict, name_id_map: dict) -> set:
    """从已取出的行算模型触达数据源 id 集（主源 ∪ deploy_sites 路由源），避免 N+1 查询。"""
    ids: set = set()
    d = int(row.get("datasource_id") or 0)
    if d > 0:
        ids.add(d)
    raw = row.get("deploy_sites")
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except (ValueError, TypeError):
            raw = []
    for item in raw or []:
        if isinstance(item, dict):
            nm = str(item.get("datasource") or "").strip()
            if nm and nm in name_id_map:
                ids.add(int(name_id_map[nm]))
    return ids


def can_view_model(model: dict, allowed_datasource_ids: Optional[set],
                   viewer_idents: Optional[set] = None) -> bool:
    """单模型可见性裁决（与 list_models 同口径，供详情/版本等读端点复用）。

    源本体已退役：business/system 合并语义下不再区分对待 —— system 全员可见（平台
    元数据层）；business（含原 source 迁移而来）按模型触达数据源（主源∪deploy_sites
    路由源）与授权集求交，按 id 粒度收口（杜绝同站跨源泄漏）。None=内部调用不限制。

    无物理归属（既无主源又无 deploy_sites）的抽象业务本体：旧口径「跨源共享语义、
    全员可见」（2026-12-24 修正 **安全缺口**）——语料抽取产出的本体极可能正是这种形状，
    含敏感业务口径时等于绕过数据源授权。改为 **fail-closed**：仅创建者可见
    （viewer_idents 携带 user_id/用户名，与服务端真值 created_by 比对）；
    他人可见需后续按语料库归属/模型级显式授权派生，不得默认全员。
    """
    if allowed_datasource_ids is None:
        return True   # 内部调用
    kind = str(model.get("kind") or "")
    if kind == "system":
        return True
    allowed = {int(x) for x in (allowed_datasource_ids or set())}
    from backend.core.site_service import model_source_scope_ids
    ds_id = int(model.get("datasource_id") or 0)
    scope = model_source_scope_ids(int(model.get("id") or 0), ds_id)
    if scope:
        return bool(scope & allowed)
    # 无具体数据源归属的抽象业务本体：仅创建者可见（fail-closed，不再全员）
    return _creator_matches(model, viewer_idents)


def list_versions(model_id: int) -> list:
    """同一本体模型（按 datasource_id + name 归组）的全部版本，含归档。

    主列表只展示非归档模型；被归档的历史版本归入此接口，作为对应模型的
    「版本管理」视图。当前 active 版本排在首位，其余按更新时间倒序。
    """
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT datasource_id, name FROM adh_ontology_models WHERE id = %s",
                (model_id,),
            )
            base = cur.fetchone()
            if not base:
                raise ValueError("模型不存在")
            cur.execute(
                "SELECT id, datasource_id, name, status, object_count, created_by, "
                "created_at, updated_at FROM adh_ontology_models "
                "WHERE datasource_id = %s AND name = %s "
                "ORDER BY (status = 'active') DESC, updated_at DESC",
                (base["datasource_id"], base["name"]),
            )
            rows = cur.fetchall()
    return [_row_to_model(r, include_content=False) for r in rows]


def get_model(model_id: int) -> Optional[dict]:
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM adh_ontology_models WHERE id = %s", (model_id,))
            row = cur.fetchone()
    return _row_to_model(row) if row else None


def get_model_meta(model_id: int) -> Optional[dict]:
    """只取**小字段**（不拉 json/yaml/md 正文）：供只读视图缓存算签名 + 可见性裁决。

    正文百 KB 级，命中缓存时没必要先把它拉出来再丢掉；`updated_at`
    带 `ON UPDATE CURRENT_TIMESTAMP`，保存/发布/激活都会刷新，可作正文内容版本。
    """
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, datasource_id, name, kind, domain, status, created_by, updated_at "
                "FROM adh_ontology_models WHERE id = %s", (model_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def _doc_fingerprint(json_content: str) -> str:
    """生效内容指纹：发布时校验草案基线是否仍匹配（防覆盖他人改动）。"""
    import hashlib
    return hashlib.md5(str(json_content or "").encode("utf-8")).hexdigest()


class ObjectConflictError(ValueError):
    """对象级乐观锁冲突：只拒**该对象**，不牵连整份模型。

    携带 ``latest``（服务端最新片段）与 ``current_fingerprint``，让调用方能直接拿最新内容
    重试，而不是只得到一句“冲突了”。
    """

    def __init__(self, message: str, *, object_key: str, current_fingerprint: str,
                 latest: dict | None = None):
        super().__init__(message)
        self.object_key = object_key
        self.current_fingerprint = current_fingerprint
        self.latest = latest or {}


def _find_object(doc: dict, object_key: str) -> dict | None:
    """按 key 找对象（大小写不敏感，与 patch_object 的匹配口径一致）。"""
    key = str(object_key or "").strip()
    if not key or not isinstance(doc, dict):
        return None
    for o in doc.get("objects") or []:
        if isinstance(o, dict) and str(o.get("key") or "").strip().lower() == key.lower():
            return o
    return None


def _object_fingerprint(doc: dict, object_key: str) -> str:
    """单个对象的规范化指纹（对象级乐观锁）。

    与 ``_doc_fingerprint``（整份正文 md5）同族，但**只钉一个对象**：变更点提交时用它判断
    “我看到的这个对象是否已被别人改过”。对象不存在回空串（调用方据此区分“不存在”与“冲突”）。
    """
    import hashlib

    obj = _find_object(doc, object_key)
    if obj is None:
        return ""
    canon = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.md5(canon.encode("utf-8")).hexdigest()


def get_object_fragment(model_id: int, object_key: str, as_: str = "json") -> dict:
    """对象级读：canonical 片段 + 指纹 + 计数（变更点提交的读侧，人可见全量）。

    读的是**当前可见的那一份**：有草案优先草案（与 ``patch_object`` 的 base 同源），否则生效版；
    ``source`` 字段如实标明。片段含 join / 物理列（人可见全量；AI 侧摘要口径不动）。

    指纹必须由本口给出：提交时原样回传 ``base_object_fingerprint``，服务端据此判冲突。

    ``as_``（json|yaml|md）只影响 ``text`` 投影，``object`` 永远是原文 dict（变更点提交的 base）：
    - json / yaml = **对象定义原文**（未 hydrate），与指纹同源；
    - md = 先 hydrate 再走 ``to_md`` 的单对象段（口径/枚举/指标说明与整份 MD 一致），``hydrated=true``。
    两者口径不同，必须靠 ``hydrated`` 如实区分（不拿未 hydrate 的正文冒充带口径的视图）。
    """
    fmt = str(as_ or "json").strip().lower()
    if fmt not in ("json", "yaml", "md"):
        raise ValueError("as 仅支持 json|yaml|md")
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    draft = get_draft(model_id).get("draft")
    raw = draft or model.get("json_content") or "{}"
    try:
        doc = json.loads(raw)
    except ValueError as e:
        raise ValueError(f"模型正文不是合法 JSON：{e}")
    if not isinstance(doc, dict):
        raise ValueError("模型正文必须是对象")
    obj = _find_object(doc, object_key)
    if obj is None:
        raise ValueError(f"对象不存在: {object_key}")
    obj_key = str(obj.get("key") or object_key)

    if fmt == "yaml":
        text, hydrated = to_yaml(obj), False
    elif fmt == "md":
        # 与整份 MD 逐字同源：先 hydrate 整份（字典是口径唯一权威），再只取这一个对象渲染。
        # 不自己拼 MD——那会形成第二套渲染口径，改 to_md 就两边不一致。
        hyd = hydrate_doc(doc, int(model.get("datasource_id") or 0))
        hobj = _find_object(hyd, obj_key) or obj
        text = to_md({
            "domain": hyd.get("domain"),
            "description": hyd.get("description"),
            "objects": [hobj],
        })
        hydrated = True
    else:
        text, hydrated = json.dumps(obj, ensure_ascii=False, indent=2), False

    # 图谱里的对象 IRI 由写入侧 _class_iri 唯一派生（adh:obj:{_safe_uri(key)}）。
    # 这里取同一函数、不在服务端另拼一份：前端拿它生成对象级 SPARQL，拼错就查空。
    # class_iri_full = 前缀展开后的绝对 IRI，供前端直接包 <> 用；
    # 不让前端自己声明 PREFIX 拼前缀（既有示例里硬编码的 adh: 串是第二份真值源，前缀一改就查空）。
    from backend.common.rdf.ontology_to_rdf import _class_iri
    from backend.common.rdf.namespaces import ADH_NS

    iri_local = _class_iri(obj_key)
    iri_full = ADH_NS + iri_local[len("adh:"):] if iri_local.startswith("adh:") else iri_local

    return {
        "model_id": int(model_id),
        "object_key": obj_key,
        "source": "draft" if draft else "active",
        "has_draft": bool(draft),
        "object": obj,
        "fingerprint": _object_fingerprint(doc, object_key),
        "counts": {
            "properties": len(obj.get("properties") or []),
            "links": len(obj.get("links") or []),
            "metrics": len(obj.get("metrics") or []),
        },
        "as": fmt,
        "text": text,
        "hydrated": hydrated,
        "class_iri": iri_local,
        "class_iri_full": iri_full,
    }


def _trigger_kb_sync(model_id: int) -> None:
    """生效版落库/激活后触发知识库同步（延迟导入，避 免与 ontology_kb_sync 循环）。

    为什么不依赖对账作业：`kb_sync_reconcile` 是人工可暂停的内置任务（目前
    is_active=0），暂停后语义层改动就再也不会自动上云；而知识库现在是检索主路，
    不能按旁路对待。这里做的是**同批触发**，对账作业退为跨进程兼底。
    失败不回滚已生效正文：同步结果落 `adh_ontology_kb_sync_state`（success/failed +
    错因），可从模型头的同步徽章与 reconcile 查到，不是静默丢失。
    """
    try:
        from backend.modules.catalog.services.ontology_kb_sync import trigger_sync_async
        trigger_sync_async(int(model_id))
    except Exception as e:  # noqa: BLE001 — 同步启动失败不得毁掉已保存/已激活的正文
        logger.warning("[ontology] model %s 知识库同步未能启动: %s", model_id, e)


def _rename_model_family(cur, model: dict, model_id: int, name: str) -> str:
    """版本家族改名的**唯一实现**（save_draft / save_draft_only / rename_model 同源）。

    版本家族按 datasource_id + name 归组（``list_versions``），所以改名必须同时做两件事：
    ① 撞名 fail-loud —— 另一家族已占用新名时拒绝，绝不静默合并家族；
    ② 同名历史版本行同步改名 —— 否则改完「版本管理」视图就丢历史（家族被切碎）。

    只改**其它家族行**（``id <> model_id``）；当前行由调用方主 UPDATE 一起带 name，
    保证与正文写入同一事务。返回归一后的名字（未变则原样返回）。
    """
    new_name = str(name or "").strip()
    if not new_name:
        raise ValueError("模型名字不能为空")
    old_name = str(model.get("name") or "")
    if new_name == old_name:
        return new_name
    ds = model.get("datasource_id")
    cur.execute(
        "SELECT id FROM adh_ontology_models "
        "WHERE COALESCE(datasource_id, 0) = COALESCE(%s, 0) "
        "AND name = %s AND id <> %s LIMIT 1",
        (ds, new_name, model_id),
    )
    if cur.fetchone():
        raise ValueError(f"已存在同名模型（含历史版本）: {new_name}")
    cur.execute(
        "UPDATE adh_ontology_models SET name = %s "
        "WHERE COALESCE(datasource_id, 0) = COALESCE(%s, 0) "
        "AND name = %s AND id <> %s",
        (new_name, ds, old_name, model_id),
    )
    return new_name


def save_draft_only(model_id: int, json_content: str, name: str = None,
                    created_by: str = "", strict: bool = False) -> dict:
    """只存草案，**不碰生效内容、不级联**（两段式第一段）。

    与 save_draft 的区别：save_draft 对 active 模型会就地改内容并立即级联（重展开 objects /
    重建图谱 / 同步知识库）；本函数只写 draft_json_content，生效口径保持不变，
    等 publish_draft 才落地。AS-BOT 通道一律走这里。

    草案里若带顶层 `_declared_removals`（建模页删属性的显式声明）要**原样暂存**：
    护栏在 publish_draft → save_draft 那一步生效，声明必须活到发布时才能区分
    “人点名要删”与“顺手抹掉”；save_draft 会在写入前剥除，不污染 canonical 正文。

    ``strict=True``（AS-BOT 写通道用）：与生效版对比会造成已有定义丢失时**直接拒写**，
    而不是先存进草案、等到发布才被打回 —— “存好了却发不出去”本身就是一种静默失败
    （no-silent-degradation）。局部合并通道（patch_object）也走 strict：它本不该造成丢失，
    一旦造成说明合并逻辑有 bug，宁可直接拒绝。
    """
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    if model["status"] == "archived":
        raise ValueError("已归档模型不可编辑；如需修改请先在「版本管理」中回滚激活")
    base = model.get("json_content") or ""
    # 草案阶段**不做破坏性拦截**：草案不碰生效内容、不级联，且有版本管理可回滚，
    # 写坏了也只是沙箱里的废稿。护栏移到 publish_draft/save_draft（真会生效的那一步），
    # 否则连“先存个草案看看”都做不到，反而逼调用方去开新模型规避。
    try:
        doc = json.loads(json_content)
    except ValueError as e:
        raise ValueError(f"json_content 不是合法 JSON: {e}")
    if not isinstance(doc, dict):
        raise ValueError("json_content 必须是对象")
    fmt_errors = validate_doc_formats(doc)
    if fmt_errors:
        raise ValueError("本体条目格式不符合规范，拒绝写入草案: " + "; ".join(fmt_errors[:10]))
    # 草案与生效版的风险差异：草案是沙箱（可以写坏、可丢弃），但**不能静默**——
    # 历史缺陷：AS-BOT 用脱敏摘要重建对象写进草案，工具回 success，直到发布才被护栏
    # 打回（“存好了但发不出去”）。这里把“发布会被阻断 / 哪些定义会丢”随回执带出。
    blocking, advisory = _overwrite_risk({"json_content": base},
                                         json.dumps(doc, ensure_ascii=False))
    if strict and blocking:
        raise ValueError(
            "已拒绝写入草案：本次提交会造成已有定义丢失（宁阻断勿损毁）："
            + "；".join(blocking[:10])
            + "。修改已有对象请用 update_ontology_object（服务端按业务名局部合并，"
              "未提交的字段/属性/关系一律保留）；新增对象请用 add_ontology_objects；"
              "确需删减请在提交里显式声明 _declared_removals / _declared_link_removals")
    now = _now()
    renamed = ""
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            if name is not None:
                # 草案改名与 save_draft 同源校验（撞名 fail-loud + 家族历史版本同步改名）：
                # 裸 UPDATE name 会绕过撞名检查并切碎版本家族（历史缺陷）。
                candidate = _rename_model_family(cur, model, model_id, name)
                if candidate != str(model.get("name") or ""):
                    renamed = candidate
            cur.execute(
                "UPDATE adh_ontology_models SET draft_json_content=%s, draft_base_stamp=%s, "
                "draft_updated_at=%s, draft_updated_by=%s" + (", name=%s" if renamed else "") +
                " WHERE id=%s",
                ((json.dumps(doc, ensure_ascii=False), _doc_fingerprint(base), now,
                  str(created_by or "")) + ((renamed,) if renamed else ()) + (model_id,)))
        conn.commit()
    out = get_model(model_id)
    out["draft_pending"] = True
    out["note"] = "改动已存为草案，未生效；需发布（publish）后才级联到对象表/图谱/知识库"
    warnings = list(advisory) + [f"发布会被阻断：{b}" for b in blocking]
    out["destructive"] = bool(blocking)
    if warnings:
        out["validation_warnings"] = warnings
        logger.warning("[ontology] 草案 model=%s 与生效版存在风险差异: %s",
                       model_id, "；".join(warnings))
    return out


def _draft_row(model_id: int) -> dict:
    """草案列不进 _row_to_model 白名单（避免随正文接口外泄），需要时单独取。"""
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT draft_json_content, draft_base_stamp, draft_updated_at, "
                        "draft_updated_by FROM adh_ontology_models WHERE id=%s", (model_id,))
            row = cur.fetchone()
    if not row:
        raise ValueError("模型不存在")
    return row


def get_draft(model_id: int) -> dict:
    """读草案状态（供 AS-BOT 与前端展示“有无待发布改动”）。"""
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, status, json_content, draft_json_content, "
                        "draft_base_stamp, draft_updated_at, draft_updated_by "
                        "FROM adh_ontology_models WHERE id=%s", (model_id,))
            row = cur.fetchone()
    if not row:
        raise ValueError("模型不存在")
    return {
        "id": row["id"], "name": row["name"], "status": row["status"],
        "has_draft": bool(row.get("draft_json_content")),
        "draft_updated_at": str(row.get("draft_updated_at") or ""),
        "draft_updated_by": row.get("draft_updated_by") or "",
        "draft": row.get("draft_json_content"),
    }


def get_draft_content(model_id: int) -> dict:
    """草案正文（只读预览用）：建模页要让用户看到 AS-BOT 到底改了什么再决定发布。"""
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    row = _draft_row(model_id)
    return {
        "id": model_id,
        "name": model.get("name") or "",
        "status": model.get("status") or "",
        "has_draft": bool(str(row.get("draft_json_content") or "").strip()),
        "draft_json_content": row.get("draft_json_content") or "",
        "effective_json_content": model.get("json_content") or "",
    }


#: 对象标量白名单（进化中心「更新本体对象」通道只允许改这三个字段）
OBJECT_SCALAR_FIELDS = ("display_name", "description", "aliases")


def merge_object_scalars(model_id: int, object_key: str, patch: dict,
                         created_by: str = "") -> dict:
    """按 key 合并**已有对象**的标量字段，落草案（两段式第一段，不级联、不生效）。

    为什么不走 `save_draft`：保存生效内容会立即级联（重展开对象/重建图谱/同步知识库），
    而这里改的是一句业务说明或一个别名 —— 必须让人在「发布」那步显式确认并持有
    `ontology:publish`，否则一个手滑就改了线上口径（as-bot-system-waker §2 两段式）。

    边界（宁缺勿错）：
    * 只改 ``display_name`` / ``description`` / ``aliases``，**不新增对象**、
      不碰 ``properties`` / ``links`` / 其它对象（按 key 替换单字段，结构上写不坏全量）；
    * `aliases` 取并集（大小写不敏感去重），不删既有别名 —— 删别名属建模决策，
      请去本体建模页改；
    * 系统能力本体（kind='system'）直接拒：它由声明目录 + refresh 脚本维护，
      界面改完下次刷新会被覆盖，给了入口就是骗人。
    """
    key = str(object_key or "").strip()
    if not key:
        raise ValueError("object_key 必填")
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    if str(model.get("kind") or "") == "system":
        raise ValueError("系统能力本体由声明目录维护（system_ontology_catalog.py + "
                         "refresh_system_ontology.py），界面改动会被下次刷新覆盖；"
                         "请改声明目录后重跑刷新脚本")
    if str(model.get("status") or "") == "archived":
        raise ValueError("已归档模型不可编辑；如需修改请先在版本管理中回滚激活")

    base = get_draft(model_id).get("draft") or model.get("json_content") or "{}"
    try:
        doc = json.loads(base)
    except ValueError as e:
        raise ValueError(f"模型正文不是合法 JSON：{e}")
    if not isinstance(doc, dict):
        raise ValueError("模型正文必须是对象")
    objects = doc.get("objects") or []
    if not isinstance(objects, list):
        raise ValueError("模型正文 objects 必须是数组")
    idx = next((i for i, o in enumerate(objects)
                if isinstance(o, dict)
                and str(o.get("key") or "").strip().lower() == key.lower()), None)
    if idx is None:
        raise ValueError(f"对象「{key}」不在模型里：本通道只更新已有对象；"
                         "要新增对象请去「本体建模」页面")

    obj = dict(objects[idx])
    changed: list[str] = []
    if patch.get("display_name") is not None:
        name = str(patch.get("display_name") or "").strip()
        if not name:
            raise ValueError("显示名不能改成空（对象必须有业务名）")
        if name != str(obj.get("display_name") or ""):
            obj["display_name"] = name
            changed.append("display_name")
    if patch.get("description") is not None:
        desc = str(patch.get("description") or "").strip()
        if desc != str(obj.get("description") or ""):
            obj["description"] = desc
            changed.append("description")
    if patch.get("aliases") is not None:
        raw = patch.get("aliases") or []
        if isinstance(raw, str):
            raw = raw.replace("，", ",").split(",")
        merged = [str(a).strip() for a in (obj.get("aliases") or []) if str(a).strip()]
        seen = {a.lower() for a in merged}
        added: list[str] = []
        for a in raw:
            name = str(a or "").strip()
            if name and name.lower() not in seen:
                merged.append(name)
                seen.add(name.lower())
                added.append(name)
        if added:
            obj["aliases"] = merged
            changed.append("aliases")
    if not changed:
        return {"mode": "unchanged", "key": key, "model_id": model_id,
                "model_name": model.get("name") or "", "changed_fields": [],
                "draft_pending": bool(get_draft(model_id).get("has_draft")),
                "note": "提交的值与当前一致，未写草案"}

    objects[idx] = obj
    doc["objects"] = objects
    save_draft_only(model_id, json.dumps(doc, ensure_ascii=False), created_by=created_by)
    logger.info("[ontology] merge_object_scalars model=%s key=%s fields=%s by=%s",
                model_id, key, changed, created_by)
    return {"mode": "updated", "key": key, "model_id": model_id,
            "model_name": model.get("name") or "", "changed_fields": changed,
            "draft_pending": True,
            "note": "已存为草案（未生效）：对象表/图谱/知识库都不会变；"
                    "需在「本体建模」或用发布入口执行 publish 才级联生效"}


#: `patch_object` 允许改的对象标量字段（路由/主表也是建模页可写范围）
OBJECT_PATCH_SCALARS = ("display_name", "description", "primary_table")


def _patch_names(raw) -> list[str]:
    """名单参数归一（支持 list / 逗号分隔字符串）。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.replace("，", ",").split(",")
    try:
        items = list(raw)
    except TypeError:
        return []
    return [str(x or "").strip() for x in items if str(x or "").strip()]


def _model_metadata_source_ids(model: dict) -> list[int]:
    """模型可用于列元数据核验的数据源 id（自有源 + 该模型部署绑定登记的源）。"""
    ids: list[int] = []
    own = int(model.get("datasource_id") or 0)
    if own:
        ids.append(own)
    try:
        with get_metadata_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT DISTINCT datasource_id FROM adh_ontology_bindings "
                            "WHERE model_id = %s AND status = 'active'", (model["id"],))
                for r in cur.fetchall() or []:
                    ds = int(r.get("datasource_id") or 0)
                    if ds and ds not in ids:
                        ids.append(ds)
    except Exception as e:  # noqa: BLE001 — 绑定表不可用不阻断（自有源仍可解析）
        logger.warning("[ontology] 读取 model=%s 部署绑定源失败: %s", model.get("id"), e)
    return ids


def _table_business_columns(datasource_id: int, table: str) -> dict[str, str]:
    """该表「业务属性名 → 物理列」映射；同一业务名对应多列视为歧义，不映射。"""
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT column_name, business_desc, column_comment FROM adh_column_metadata "
                "WHERE datasource_id = %s AND table_name = %s AND is_active = 1",
                (datasource_id, table))
            rows = cur.fetchall() or []
    by_biz: dict[str, str] = {}
    ambiguous: set[str] = set()
    for r in rows:
        col = str(r.get("column_name") or "").strip()
        if not col:
            continue
        for biz in (r.get("business_desc"), r.get("column_comment")):
            name = str(biz or "").strip()
            if not name:
                continue
            if name in by_biz and by_biz[name] != col:
                ambiguous.add(name)
            by_biz.setdefault(name, col)
    for name in ambiguous:
        by_biz.pop(name, None)
    return by_biz


# join 推导时不作为关联键的通用列：几乎每张表都有，拿它连表必错（宁缺勿错）
_JOIN_NON_KEY_COLUMNS = {
    "id", "create_time", "update_time", "del_flag", "is_deleted", "deleted",
    "created_at", "updated_at", "create_by", "update_by", "created_by", "updated_by",
    "tenant_id", "workspace_id", "version",
}


def _norm_ref(s) -> str:
    """限定名/对象引用归一（去空白与 _-、小写；保留中文）。"""
    return re.sub(r"[\s_\-]+", "", str(s or "").strip().lower())


def _bare_table(table) -> str:
    """物理表裸名（去 schema 前缀与反引号）：列元数据按裸表名登记。"""
    s = str(table or "").strip().strip("`")
    return s.rsplit(".", 1)[-1].strip("`").strip() if s else ""


def _table_columns(datasource_ids: list[int], table: str) -> set:
    """该表在模型可用源里的物理列集（取第一个有元数据的源）。"""
    for ds in datasource_ids:
        try:
            with get_metadata_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT column_name FROM adh_column_metadata "
                        "WHERE datasource_id = %s AND table_name = %s AND is_active = 1",
                        (ds, table))
                    rows = cur.fetchall() or []
        except Exception as e:  # noqa: BLE001 — 元数据不可用按“无从推导”处理，不猜
            logger.warning("[ontology] 读取表 %s 列元数据失败(ds=%s): %s", table, ds, e)
            continue
        cols = {str(r.get("column_name") or "").strip() for r in rows}
        cols.discard("")
        if cols:
            return cols
    return set()


def _find_doc_object(doc: dict, ref: str) -> dict | None:
    """doc 内按对象引用（key/显示名/别名，归一比较）定位对象。"""
    want = _norm_ref(ref)
    if not want:
        return None
    for o in (doc.get("objects") or []):
        if not isinstance(o, dict):
            continue
        cands = [o.get("key"), o.get("display_name"), o.get("label"), o.get("name")]
        cands += list(o.get("aliases") or [])
        if any(_norm_ref(c) == want for c in cands if c):
            return o
    return None


def _column_of_property(obj: dict, name: str) -> str:
    """对象属性业务名 → 物理列（裸列名）；未命中回空。"""
    want = _norm_ref(name)
    if not want:
        return ""
    for p in (obj.get("properties") or []):
        if not isinstance(p, dict):
            continue
        names = [p.get("name"), p.get("display_name"), p.get("key")]
        if any(_norm_ref(n) == want for n in names if n):
            return _bare_table(p.get("column"))
    return ""


def _join_side(obj: dict) -> str:
    """join 表达式里的限定名：用对象 key（planner 的限定名正则只认 ASCII 标识符）；
    key 非 ASCII 时退物理表裸名。"""
    key = str(obj.get("key") or "").strip()
    if re.fullmatch(r"[A-Za-z_]\w*", key):
        return key
    return _bare_table(obj.get("primary_table"))


def derive_link_join(doc: dict, model: dict, src_obj: dict, link: dict) -> tuple[str, str]:
    """为一条**新关系**推导单跳物理 join；返回 (join, 未推导原因)。

    为什么在写入口推导（历史缺陷 2026-11-26）：chat 新建关系只给业务名（读接口剥 join），
    落库的 links 没有 join → `planner._link_chain` 视作“语义关系”跳过，跨对象查询永远
    走不通；用户问「按集成方区分」时只能退化成裸 SQL。

    纪律：只认**确定性**信号，不猜（宁缺勿错）：
    1. `join_on`：调用方给**目标/源对象的业务属性名**，服务端按属性 `column` 反查；
    2. 两表同名业务列（排除 id/时间/删除标记等通用列）**唯一**时用它；
    3. 多个同名列时，只有恰好一列以两端对象 key 命名（如 user_code）才算确定；
    其余一律回原因（由调用方提示“跨对象查询用不到这条关系”），不写半截 join。
    """
    tgt_ref = str(link.get("target") or "").strip()
    tgt = _find_doc_object(doc, tgt_ref)
    if tgt is None:
        return "", f"关系目标对象「{tgt_ref}」不在本模型中"
    src_table = _bare_table(src_obj.get("primary_table"))
    tgt_table = _bare_table(tgt.get("primary_table"))
    if not src_table or not tgt_table:
        return "", "对象未声明主表（dataset 形状），无法推导单跳 join"
    if src_table == tgt_table:
        return "", "两端是同一张物理表，无需求 join"
    ds_ids = _model_metadata_source_ids(model)
    shared = (_table_columns(ds_ids, src_table) & _table_columns(ds_ids, tgt_table))
    shared -= _JOIN_NON_KEY_COLUMNS
    if not shared:
        return "", "两张表没有同名的业务关联列"
    hint = str(link.get("join_on") or "").strip()
    if hint:
        col = _column_of_property(src_obj, hint) or _column_of_property(tgt, hint)
        if not col:
            return "", f"join_on「{hint}」在两端对象的属性里解析不到物理列"
        if col not in shared:
            return "", f"join_on「{hint}」对应的列在两张表里不同名，无法作为关联键"
        return f"{_join_side(src_obj)}.{col} = {_join_side(tgt)}.{col}", ""
    src_key, tgt_key = _norm_ref(src_obj.get("key")), _norm_ref(tgt.get("key"))
    hinted = [c for c in shared
              if (len(src_key) >= 3 and src_key in _norm_ref(c))
              or (len(tgt_key) >= 3 and tgt_key in _norm_ref(c))]
    if len(hinted) == 1:
        col = hinted[0]
    elif len(shared) == 1:
        col = next(iter(shared))
    else:
        return "", (f"两张表有多个同名业务列（{len(shared)} 个），无法确定关联键；"
                     "请用 join_on=<目标对象业务属性名> 指明")
    return f"{_join_side(src_obj)}.{col} = {_join_side(tgt)}.{col}", ""


def find_links_without_sql_join(doc: dict) -> list[str]:
    """关系清单：没有 join 或含跨跳占位符（planner 不会把它们编译进 SQL）。

    只用于告警（保存/发布提示），不阻断：关系本身仍是检索/关系上下文的有效信息；
    但跨对象**取数**用不到，属建模质量缺口，必须让人看见（no-silent-degradation）。
    """
    out: list[str] = []
    for o in (doc.get("objects") or []):
        if not isinstance(o, dict):
            continue
        src = str(o.get("display_name") or o.get("key") or "")
        for l in (o.get("links") or []):
            if not isinstance(l, dict):
                continue
            j = str(l.get("join") or "")
            if j.strip() and "→" not in j and "—" not in j:
                continue
            out.append(f"{src}→{l.get('target') or '?'}")
    return out


def resolve_object_property_columns(model: dict, table: str,
                                    names: list[str]) -> tuple[dict, list[str]]:
    """把**业务属性名**解析成物理列（服务端对着列元数据映射，不让人/模型猜）。

    为什么要它：AS-BOT 拿不到物理列名（读接口剥列），而新对象的属性必须带 column
    才能进部署绑定 column_map。让模型凭猜写列名 = 要么查不到数、要么**静默查错字段**；
    正确做法是服务端按该表列元数据的业务描述反查（与 planner 的 physical_desc 档同口径）。

    返回 (解析结果 {业务名: 列}, 该表可用业务名清单)。多源对同一业务名给出**不同列**时
    不猜（宁缺勿错）；列名只用于回填 doc，不进错误文案（护栏 §7）。
    """
    want = [str(n or "").strip() for n in names if str(n or "").strip()]
    if not table or not want:
        return {}, []
    found: dict[str, set[str]] = {}
    options: set[str] = set()
    for ds in _model_metadata_source_ids(model):
        mapping = _table_business_columns(ds, table)
        options.update(mapping.keys())
        for name in want:
            col = mapping.get(name)
            if col:
                found.setdefault(name, set()).add(col)
    return ({n: next(iter(cols)) for n, cols in found.items() if len(cols) == 1},
            sorted(options))


def fill_missing_property_columns(model: dict, obj: dict) -> tuple[dict, list[str], list[str]]:
    """把对象里缺 `column` 的属性按主表列元数据回填（业务名 → 物理列，不猜）。

    返回 (对象, 已回填的业务名, 仍未解析的业务名)；只补 `column`，不动其它字段。
    """
    table = str(obj.get("primary_table") or "").strip()
    props = obj.get("properties") or []
    missing = [p for p in props
               if isinstance(p, dict) and not str(p.get("column") or "").strip()]
    names = [str(p.get("name") or p.get("display_name") or "") for p in missing]
    if not table or not missing:
        return obj, [], names
    resolved, _options = resolve_object_property_columns(model, table, names)
    filled: list[str] = []
    left: list[str] = []
    for p, name in zip(missing, names):
        col = resolved.get(name)
        if col:
            p["column"] = col
            filled.append(name)
        else:
            left.append(name)
    return obj, filled, left


def validate_new_object(obj: dict) -> list[str]:
    """新建对象的形状校验（返回错误清单，空=通过）。

    为什么在写入口挡：部署绑定的 column_map 由 `properties[].column` 派生，
    column 缺失会被**静默跳过** —— 对象/属性看着齐全，语义取数却永远查不到该列。
    历史缺陷（2026-11-25）：AS-BOT 只用业务名造了两个对象（8/12 个属性全无 column、
    也无主表），草案看着成功，发布后这两个对象永远取不到数。宁缺勿错。
    """
    from backend.modules.catalog.services.ontology_yaml_import import _dataset_ref_of_obj

    errs: list[str] = []
    key = str(obj.get("key") or "").strip()
    if not key:
        errs.append("对象缺 key")
    table = str(obj.get("primary_table") or "").strip()
    if not table and not _dataset_ref_of_obj(obj):
        errs.append(
            f"对象「{key}」未声明物理形状：primary_table（挂哪张表）或 execution_dataset 二者必填其一；"
            "AS-BOT 新建对象必须能取数，纯概念对象请在建模页由人创建")
    if table:
        props = obj.get("properties") or []
        no_col = [str(p.get("name") or p.get("display_name") or p.get("column") or "")
                  for p in props
                  if isinstance(p, dict) and not str(p.get("column") or "").strip()]
        if no_col:
            errs.append(
                f"对象「{key}」有 {len(no_col)} 个属性缺物理列 column（"
                + ", ".join(no_col[:6]) + (" …" if len(no_col) > 6 else "")
                + "）：column 缺失会在部署绑定里被静默跳过，对象看着有字段却查不到；"
                  "服务端会按主表列元数据的业务描述自动解析同名的业务属性名，"
                  "解析不到时请先用 generate_ontology_draft 取真实表结构素材（或检查属性业务名是否与列业务描述一致）")
    return errs


def patch_object(model_id: int, object_key: str, patch: dict, *,
                 remove_properties=None, remove_links=None,
                 created_by: str = "",
                 base_object_fingerprint: str = "") -> dict:
    """按 key **局部合并**单个对象（属性按业务名、关系按 type+target），落草案。

    为什么必须由服务端合并（2026-11-25 用户报“chat 建了草案但发布不了”）：读接口只回对象
    摘要（无 links、属性无物理列），而旧实现是**整对象替换**——模型据此重建 User/Company，
    把 13/6 条关系、51/50 个属性的物理列全部清零；草案“保存成功”，发布才被护栏打回。
    写入方本来就只能看到摘要，所以“不丢东西”只能靠服务端：

    * 标量：提交才改，未提交保留；aliases / metrics 取并集；
    * 属性：按业务名合并，未提交字段（column/type/enum/description）保留；新增属性**必须**带 column；
    * 关系：按 `type→target` 合并（同身份只覆盖提交的字段）；默认追加，不删；
    * 删除必须显式：`remove_properties` / `remove_links`，并写入顶层
      `_declared_removals` / `_declared_link_removals` 供发布护栏区分“点名删除”与“意外抹掉”；
    * 系统能力本体的文档由声明目录维护，本通道拒（与 merge_object_scalars 同口径）。

    返回变更明细 + 草案风险告警（`warnings`/`destructive`）：写入口即告知“ 发布会不会被阻断”，
    不再等发布才报。
    
    `base_object_fingerprint`（对象级乐观锁，可选）：调用方从 ``get_object_fragment`` 拿到
    指纹后原样回传；不一致时抛 ``ObjectConflictError``，**只拒该对象**（不牵连整份模型）
    并回显服务端最新片段，便于直接基于最新内容重试。
    """
    key = str(object_key or "").strip()
    if not key:
        raise ValueError("object_key 必填")
    if not isinstance(patch, dict):
        raise ValueError("object 必须是对象（含 key 与要改的字段）")
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    if str(model.get("kind") or "") == "system":
        raise ValueError("系统能力本体由声明目录维护（system_ontology_catalog.py + "
                         "refresh_system_ontology.py），改动会被下次刷新覆盖；"
                         "请改声明目录后重跑刷新脚本")
    if str(model.get("status") or "") == "archived":
        raise ValueError("已归档模型不可编辑；如需修改请先在版本管理中回滚激活")

    base = get_draft(model_id).get("draft") or model.get("json_content") or "{}"
    try:
        doc = json.loads(base)
    except ValueError as e:
        raise ValueError(f"模型正文不是合法 JSON：{e}")
    if not isinstance(doc, dict):
        raise ValueError("模型正文必须是对象")
    want_fp = str(base_object_fingerprint or "").strip()
    if want_fp:
        cur_fp = _object_fingerprint(doc, key)
        if cur_fp != want_fp:
            raise ObjectConflictError(
                f"对象「{key}」在提交期间已被他人改动，本次提交已阻断（只拒该对象，"
                "其它对象不受影响）；请基于回显的最新内容重新提交",
                object_key=key,
                current_fingerprint=cur_fp,
                latest=_find_object(doc, key) or {},
            )
    objects = doc.get("objects")
    if not isinstance(objects, list):
        objects = []
    idx = next((i for i, o in enumerate(objects)
                if isinstance(o, dict)
                and str(o.get("key") or "").strip().lower() == key.lower()), None)
    created = idx is None
    # 深拷贝：不能就地改 doc 里的对象再存（失败时会让内存 doc 半改）
    obj: dict = {} if created else json.loads(json.dumps(objects[idx], ensure_ascii=False))
    obj["key"] = str(obj.get("key") or key)

    changed: list[str] = []
    for f in OBJECT_PATCH_SCALARS:
        if f not in patch or patch.get(f) is None:
            continue
        val = str(patch.get(f) or "").strip()
        if f == "display_name" and not val:
            raise ValueError("显示名不能改成空（对象必须有业务名）")
        if f == "primary_table" and not val:
            raise ValueError(
                "primary_table 不能改成空：主表是对象的物理绑定（column_map 与取数都由它派生），"
                "清空后该对象永远查不到数；确需换表请直接提交新表名")
        if val != str(obj.get(f) or ""):
            obj[f] = val
            changed.append(f)

    for f in ("aliases", "metrics"):
        if patch.get(f) is None:
            continue
        merged = [str(x).strip() for x in (obj.get(f) or []) if str(x).strip()]
        seen = {x.lower() for x in merged}
        added: list[str] = []
        for name in _patch_names(patch.get(f)):
            if name.lower() not in seen:
                merged.append(name)
                seen.add(name.lower())
                added.append(name)
        if added:
            obj[f] = merged
            changed.append(f)

    props = obj.get("properties")
    if not isinstance(props, list):
        props = []
    added_props: list[str] = []
    modified_props: list[str] = []
    pending_cols: list[dict] = []   # 缺 column 的新增属性：循环后按列元数据统一解析
    auto_cols: dict[str, str] = {}
    if patch.get("properties") is not None:
        raw_props = patch.get("properties")
        if not isinstance(raw_props, list):
            raise ValueError("properties 必须是数组")
        index: dict[str, int] = {}
        for i, p in enumerate(props):
            if isinstance(p, dict):
                ident = str(p.get("name") or p.get("display_name") or "").strip().lower()
                if ident:
                    index.setdefault(ident, i)
        for raw_p in raw_props:
            if not isinstance(raw_p, dict):
                raise ValueError("properties 的每一项必须是对象")
            pname = str(raw_p.get("name") or raw_p.get("display_name") or "").strip()
            if not pname:
                raise ValueError("属性必须含 name（业务名）")
            i = index.get(pname.lower())
            if i is None:
                col = str(raw_p.get("column") or "").strip()
                newp: dict = {"name": pname}
                if col:
                    newp["column"] = col
                for f in ("type", "is_key", "description", "enum"):
                    if raw_p.get(f) is not None:
                        newp[f] = raw_p[f]
                props.append(newp)
                index[pname.lower()] = len(props) - 1
                added_props.append(pname)
                if not col:
                    pending_cols.append(newp)
                continue
            cur = props[i]
            touched: list[str] = []
            for f in ("name", "column", "type", "is_key", "description", "enum"):
                if f not in raw_p:
                    continue
                val = raw_p.get(f)
                if f == "name":
                    val = str(val or "").strip()
                    if not val:
                        raise ValueError(f"属性「{pname}」的 name 不能改成空")
                elif f == "column":
                    # 显式 "" = 有意解绑（护栏只在提醒里报，不阻断）
                    val = str(val or "").strip()
                if cur.get(f) != val:
                    cur[f] = val
                    touched.append(f)
            if touched:
                modified_props.append(pname)
    if pending_cols:
        # 新增属性缺列：服务端按主表列元数据的业务描述反查（模型拿不到物理列，不能猜）
        resolved, options = resolve_object_property_columns(
            model,
            str(patch.get("primary_table") or obj.get("primary_table") or "").strip(),
            [str(p.get("name") or "") for p in pending_cols])
        for p in pending_cols:
            col = resolved.get(str(p.get("name") or ""))
            if col:
                p["column"] = col
                auto_cols[p["name"]] = col
        missing = [p["name"] for p in pending_cols if not str(p.get("column") or "").strip()]
        if missing:
            raise ValueError(
                "新增属性未给出物理列，且该表列元数据里找不到同名业务属性: "
                + ", ".join(missing)
                + ("；该表可用业务属性示例: " + ", ".join(options[:20]) if options else
                   "；请先用 generate_ontology_draft 取真实表结构素材后重试"))
        obj["properties"] = props
    removed_props: list[str] = []
    drop_props = _patch_names(remove_properties)
    if drop_props:
        drop_l = {n.lower() for n in drop_props}
        kept: list = []
        for p in props:
            ident = (str(p.get("name") or p.get("display_name") or "").strip().lower()
                     if isinstance(p, dict) else "")
            if ident and ident in drop_l:
                removed_props.append(str(p.get("name") or p.get("display_name")))
            else:
                kept.append(p)
        missing = drop_l - {x.lower() for x in removed_props}
        if missing:
            raise ValueError("要删除的属性不存在: " + ", ".join(sorted(missing)))
        props = kept
    obj["properties"] = props

    links = obj.get("links")
    if not isinstance(links, list):
        links = []
    added_links: list[str] = []
    updated_links: list[str] = []
    derived_join_links: list[str] = []      # 新建关系：服务端确定性补了 join
    join_missing_links: list[tuple[str, str]] = []   # 新建关系：无从推导（跨对象取数用不到）
    if patch.get("links") is not None:
        raw_links = patch.get("links")
        if not isinstance(raw_links, list):
            raise ValueError("links 必须是数组")
        existing = {_link_identity(x): x for x in links if _link_identity(x)}
        for raw_l in raw_links:
            if not isinstance(raw_l, dict):
                raise ValueError("links 的每一项必须是对象")
            if not str(raw_l.get("target") or "").strip():
                raise ValueError("关系必须含 target（指向的对象 key）")
            ident = _link_identity(raw_l)
            cur = existing.get(ident)
            if cur is None:
                newl = dict(raw_l)
                # join_on 是**输入提示**（目标/源对象的业务属性名），不落库：
                # chat 拿不到物理列/join（读接口剥），只能给业务名，由服务端反查列。
                hint = newl.pop("join_on", None)
                if not str(newl.get("join") or "").strip():
                    join_sql, why = derive_link_join(
                        doc, model, obj,
                        {**newl, "join_on": hint} if hint else newl)
                    if join_sql:
                        newl["join"] = join_sql
                        derived_join_links.append(ident)
                    else:
                        join_missing_links.append((ident, why or "无从推导关联键"))
                links.append(newl)
                existing[ident] = newl
                added_links.append(ident)
                continue
            touched_any = False
            for f in ("type", "target", "join", "cardinality", "description", "display_name", "key"):
                if f in raw_l and cur.get(f) != raw_l.get(f):
                    cur[f] = raw_l[f]
                    touched_any = True
            if touched_any:
                updated_links.append(ident)
    removed_links: list[str] = []
    drop_links: list[str] = []
    for x in (remove_links or []):
        ident = _link_identity(x) if isinstance(x, dict) else str(x or "").strip().lower()
        if ident:
            drop_links.append(ident)
    if drop_links:
        kept_links: list = []
        for l in links:
            ident = _link_identity(l)
            hit = bool(ident) and (ident in drop_links
                                   or ident.split("→")[-1] in drop_links
                                   or ident.split("→")[0] in drop_links)
            if hit:
                removed_links.append(ident)
            else:
                kept_links.append(l)
        if not removed_links:
            raise ValueError("要删除的关系不存在: " + ", ".join(drop_links))
        links = kept_links
    obj["links"] = links

    if not (changed or added_props or modified_props or removed_props
            or added_links or updated_links or removed_links):
        return {"mode": "unchanged", "key": key, "model_id": model_id,
                "changed_fields": [], "draft_pending": bool(get_draft(model_id).get("has_draft")),
                "note": "提交的值与当前草案/生效版一致，未写草案"}

    if created:
        obj.setdefault("display_name", key)
        obj.setdefault("description", "")
        errs = validate_new_object(obj)
        if errs:
            raise ValueError("；".join(errs))
        objects.append(obj)
    else:
        objects[idx] = obj
    doc["objects"] = objects
    # 点名删除必须随草案活到发布：否则 publish 时护栏会把“人明确要删的”也当成意外丢失。
    if removed_props:
        raw_dec = doc.get(_REMOVALS_KEY)
        raw_dec = dict(raw_dec) if isinstance(raw_dec, dict) else {}
        raw_dec[key] = sorted(set(_patch_names(raw_dec.get(key)) + removed_props))
        doc[_REMOVALS_KEY] = raw_dec
    if removed_links:
        raw_lr = doc.get(_LINK_REMOVALS_KEY)
        raw_lr = dict(raw_lr) if isinstance(raw_lr, dict) else {}
        raw_lr[key] = sorted(set(_patch_names(raw_lr.get(key)) + removed_links))
        doc[_LINK_REMOVALS_KEY] = raw_lr

    saved = save_draft_only(model_id, json.dumps(doc, ensure_ascii=False),
                            created_by=created_by, strict=True)
    logger.info("[ontology] patch_object model=%s key=%s mode=%s props(+%s ~%s -%s) links(+%s ~%s -%s) by=%s",
                model_id, key, "created" if created else "updated",
                len(added_props), len(modified_props), len(removed_props),
                len(added_links), len(updated_links), len(removed_links), created_by)
    return {
        "mode": "created" if created else "updated",
        "key": key, "model_id": model_id,
        "changed_fields": changed,
        "properties_added": added_props,
        "properties_column_resolved": sorted(auto_cols.keys()),
        "properties_modified": modified_props,
        "properties_removed": removed_props,
        "links_added": added_links,
        "links_updated": updated_links,
        "links_removed": removed_links,
        "links_join_derived": derived_join_links,
        "kept_properties": len(props),
        "kept_links": len(links),
        "draft_pending": True,
        "warnings": ([f"关系「{ident}」未生成单跳 join（{why}）：跨对象语义查询不会走这条关系；"
                      "可补 join_on=<目标对象业务属性名> 重提交，或在建模页手工补 join"
                      for ident, why in join_missing_links]
                     + list(saved.get("validation_warnings") or [])),
        "destructive": bool(saved.get("destructive")),
        "note": ("对象已局部合并进草案（未生效）：未提交的字段/属性/关系由服务端保留；"
                 "需 publish_ontology_model 发布后才级联生效"),
    }


MODEL_PATCH_SCALARS = ("domain", "description", "sources", "name")


def rename_model(model_id: int, name: str, *, created_by: str = "") -> dict:
    """模型改名（只改模型行 ``name``，不碰正文/草案列）。

    为什么单独一条：``name`` 是模型行上的元数据、不在 canonical doc 里，改名**立即生效**；
    走 ``save_draft_only`` 会把「正文没有任何改动」的模型标成有待发布草案（假待发布）。
    校验与家族同步复用 ``_rename_model_family``（撞名 fail-loud + 同名历史版本同步改名）。

    生效模型改名会改变知识库文档标题（``title = f"{TITLE_PREFIX}{name}.md"``），
    故改名后触发一次知识库同步（后台线程，结果落 ``adh_ontology_kb_sync_state`` 可查）。
    """
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    if str(model.get("kind") or "") == "system":
        raise ValueError("系统能力本体由声明目录维护（system_ontology_catalog.py + "
                         "refresh_system_ontology.py），改名会被下次刷新覆盖；"
                         "请改声明目录后重跑刷新脚本")
    if str(model.get("status") or "") == "archived":
        raise ValueError("已归档模型不可编辑；如需修改请先在版本管理中回滚激活")
    old_name = str(model.get("name") or "")
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            new_name = _rename_model_family(cur, model, model_id, name)
            if new_name != old_name:
                cur.execute("UPDATE adh_ontology_models SET name = %s WHERE id = %s",
                            (new_name, model_id))
        conn.commit()
    if new_name == old_name:
        return {"mode": "unchanged", "model_id": int(model_id), "changed_fields": [],
                "draft_pending": bool(get_draft(model_id).get("has_draft")),
                "note": "提交的值与当前名称一致，未改动"}
    if str(model.get("status") or "") == "active":
        _trigger_kb_sync(model_id)
    logger.info("[ontology] rename_model model=%s %s -> %s by=%s",
                model_id, old_name, new_name, created_by)
    return {"mode": "updated", "model_id": int(model_id), "changed_fields": ["name"],
            "draft_pending": bool(get_draft(model_id).get("has_draft")),
            "warnings": [], "destructive": False,
            "note": ("模型名称已更新（名称立即生效，不依赖发布）；"
                     "生效模型已触发知识库同步，结果可在同步徽章查看")}


def patch_model_scalars(model_id: int, patch: dict, *, created_by: str = "") -> dict:
    """doc **顶层**标量白名单（``domain`` / ``description`` / ``sources``）与模型改名**落草案/立即**。

    与 ``patch_object``（对象级）分工：这里只改文档级元信息，不碰任何对象。

    ``name`` 是模型行元数据（不在 doc 里，立即生效）：草案通道已补与 ``save_draft``
    同源的撞名检查 + 家族同步改名（``_rename_model_family``），故可放开；
    仅改名不改正文时走 ``rename_model``（不凭空造待发布草案）。
    """
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    if str(model.get("kind") or "") == "system":
        raise ValueError("系统能力本体由声明目录维护（system_ontology_catalog.py + "
                         "refresh_system_ontology.py），改动会被下次刷新覆盖；"
                         "请改声明目录后重跑刷新脚本")
    if str(model.get("status") or "") == "archived":
        raise ValueError("已归档模型不可编辑；如需修改请先在版本管理中回滚激活")
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是对象")
    unknown = sorted(k for k in patch if k not in MODEL_PATCH_SCALARS)
    if unknown:
        raise ValueError(
            f"不支持的顶层字段: {', '.join(unknown)}"
            f"（本通道白名单: {', '.join(MODEL_PATCH_SCALARS)}）")

    base = get_draft(model_id).get("draft") or model.get("json_content") or "{}"
    try:
        doc = json.loads(base)
    except ValueError as e:
        raise ValueError(f"模型正文不是合法 JSON：{e}")
    if not isinstance(doc, dict):
        raise ValueError("模型正文必须是对象")

    changed: list[str] = []
    new_name: str | None = None
    if patch.get("name") is not None:
        cand = str(patch.get("name") or "").strip()
        if not cand:
            raise ValueError("模型名字不能为空")
        if cand != str(model.get("name") or ""):
            new_name = cand
            changed.append("name")
    for f in ("domain", "description"):
        if f not in patch or patch.get(f) is None:
            continue
        val = str(patch.get(f) or "").strip()
        if val != str(doc.get(f) or ""):
            doc[f] = val
            changed.append(f)
    if patch.get("sources") is not None:
        src = patch.get("sources")
        if not isinstance(src, list):
            raise ValueError("sources 必须是数组")
        if src != (doc.get("sources") or []):
            doc["sources"] = src
            changed.append("sources")

    if not changed:
        return {"mode": "unchanged", "model_id": int(model_id), "changed_fields": [],
                "draft_pending": bool(get_draft(model_id).get("has_draft")),
                "note": "提交的值与当前草案/生效版一致，未写草案"}

    doc_changed = [f for f in changed if f != "name"]
    if not doc_changed:
        # 仅改名：名称立即生效、不动正文，不凭空造待发布草案
        return rename_model(model_id, new_name or "", created_by=created_by)

    saved = save_draft_only(model_id, json.dumps(doc, ensure_ascii=False),
                            name=new_name, created_by=created_by, strict=True)
    if new_name and str(model.get("status") or "") == "active":
        # 正文改动生效仍需发布；但改名立即改变了知识库文档标题，故同 save_draft 一样触发同步
        _trigger_kb_sync(model_id)
    logger.info("[ontology] patch_model_scalars model=%s fields=%s by=%s",
                model_id, changed, created_by)
    return {
        "mode": "updated", "model_id": int(model_id), "changed_fields": changed,
        "draft_pending": True,
        "warnings": list(saved.get("validation_warnings") or []),
        "destructive": bool(saved.get("destructive")),
        "note": ("顶层字段已写入草案（未生效）；需 publish_ontology_model 发布后才级联生效"),
    }


# ── 段级（M2/M3/M4）局部合并通道 ────────────────────────────────
# 为什么需要它：行为/规则/场景/状态流转/长尾边界此前**只有整份 PUT /draft** 一条写通道。
# 而读接口出于脱敏只回摘要（护栏 §7），写入方拿不到可直接回提的完整正文 →
# 重建整份必被 `_reject_destructive_overwrite` 拦，不重建又写不进去，AI/MCP 通道等于没有
# 这两类建模位（实测 ontology_tools 只有对象级合并，页面则靠整份 JSON 编辑）。
# 本通道与 `patch_object` 同哲学：**只提交要改的条目，其余由服务端保留**。
SECTION_SPECS: dict[str, dict] = {
    # scope=model：条目直接并入 doc[section]；scope=object：并入 doc.objects[object_key][section]
    # identity：条目的稳定身份字段（按序取第一个非空），同身份 = 修改（浅合并），否则追加
    "rules": {"scope": "model", "identity": ("key",),
              "hint": "规则必填 key/type/statement，且 trigger={on_kind,on,phase}（on_kind ∈ "
                      "action/object/scenario，phase ∈ before/after/when/invariant）或给 enforcement；"
                      "type ∈ permission/business_constraint/metric_constraint/quality"},
    "scenarios": {"scope": "model", "identity": ("key",),
                  "hint": "场景必填 key/title/goal；flow[] 需 order(从1连续)/action/purpose，"
                          "uses_objects/uses_actions/uses_rules 只能指本模型已有 key"},
    "actions": {"scope": "object", "identity": ("key",),
                "hint": "行为必填 key/label/nature/effect（static=只读业务语义；"
                        "dynamic=可执行，但业务本体需先有真实执行通道，否则会被校验拒）"},
    "state_machines": {"scope": "object", "identity": ("dimension", "property", "name"),
                       "hint": "状态机按 dimension 归并；property 必须是本对象属性业务名，"
                               "states[] 为对象数组 {name,meaning,is_initial} 且 name 落在属性 enum 内，"
                               "transitions[] 至少 1 条"},
    "edge_cases": {"scope": "object", "identity": ("name",),
                   "hint": "长尾边界必填 name/situation/handling；related_rules/related_states 不得悬空"},
}


def _section_identity(item: dict, fields: tuple) -> str:
    """条目身份值：按 SECTION_SPECS.identity 顺序取第一个非空字段（去首尾空白）。"""
    for f in fields:
        val = str(item.get(f) or "").strip()
        if val:
            return val
    return ""


def _m234_error_signature(doc: dict, kind: str) -> set:
    """doc 的 M2/M3/M4 error 集合（用作“本次是否新引入错”的比对基准）。

    只取 error：warning 不阻断（如“未生成单跳 join”这类可接受事实）。
    """
    return {
        (str(i.get("category") or ""), str(i.get("object") or ""), str(i.get("message") or ""))
        for i in find_m234_issues(doc, kind) if str(i.get("severity") or "") == "error"
    }


def patch_model_section(model_id: int, section: str, items=None, *,
                        object_key: str = "", remove=None,
                        created_by: str = "") -> dict:
    """按段**局部合并** M2/M3/M4 声明（rules/scenarios/actions/state_machines/edge_cases），只落草案。

    语义（与 `patch_object` 一致，不另造第二套）：
    * 同身份条目 = **浅合并**（未提交的字段保留，避免“改一句 statement 丢掉 uses_*”）；
    * 新身份条目 = 追加；
    * 删除必须显式传 `remove=[身份值…]`，不提交 ≠ 删除；
    * 未点名的其他条目/其他段一律不动（所以不需要先读全文再回提）。

    写前校验（fail-loud，拒写不落半截草案）：
    1. `validate_doc_formats` 有错 → 拒（格式是硬门槛，不分新旧）；
    2. 跑 `find_m234_issues` 比对**改动前后**的 error 集合，只拒“本次新引入的错”。
       为什么不整份拦：存量 doc 本身可能带历史 error（实测有模型 51 个场景无 path、
       旧 flow 引用已退役动作），拿存量包袱锁死新增条目会把通道变成“只能改不能建”，
       而激活仍会硬拦这些历史错 —— 因此把它们作为 warnings 原样带出，不静默。

    不级联：只写 draft_json_content，生效需 publish（两段式第一段，同 as-bot-system-waker §2）。
    系统本体（kind='system'）拒改：它的 M2/M3/M4 由 `system_ontology_catalog.py` 声明目录
    全量重算，界面/工具直改会被下次刷新覆盖。
    """
    sec = str(section or "").strip().lower()
    spec = SECTION_SPECS.get(sec)
    if not spec:
        raise ValueError(
            f"不支持的建模段: {section or '(空)'}（可用段: {', '.join(SECTION_SPECS)}）")
    if items is not None and not isinstance(items, list):
        raise ValueError("items 必须是数组（每项为一个条目对象）")
    if remove is not None and not isinstance(remove, list):
        raise ValueError("remove 必须是数组（填要删的条目身份值）")

    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    kind = str(model.get("kind") or "")
    if kind == "system":
        raise ValueError("系统能力本体的行为/规则/场景由声明目录维护（system_ontology_catalog.py + "
                         "refresh_system_ontology.py），段级直改会被下次刷新覆盖；"
                         "请改声明目录后重跑刷新脚本")
    if str(model.get("status") or "") == "archived":
        raise ValueError("已归档模型不可编辑；如需修改请先在「版本管理」中回滚激活")

    base_raw = get_draft(model_id).get("draft") or model.get("json_content") or "{}"
    try:
        doc = json.loads(base_raw)
    except ValueError as e:
        raise ValueError(f"模型正文不是合法 JSON：{e}")
    if not isinstance(doc, dict):
        raise ValueError("模型正文必须是对象")

    # ── 定位容器（段可能挂在顶层，也可能挂在对象上）──────────────────
    obj = None
    if spec["scope"] == "object":
        okey = str(object_key or "").strip()
        if not okey:
            raise ValueError(
                f"段 {sec} 是对象级声明，必须传 object_key（现有对象: "
                f"{', '.join(str(o.get('key') or '') for o in (doc.get('objects') or [])[:20]) or '（无）'}）")
        obj = next((o for o in (doc.get("objects") or [])
                    if isinstance(o, dict) and str(o.get("key") or "").strip().lower() == okey.lower()),
                   None)
        if obj is None:
            raise ValueError(
                f"对象 {okey!r} 不在本模型（先建对象再建段；"
                f"现有对象: {', '.join(str(o.get('key') or '') for o in (doc.get('objects') or [])[:20]) or '（无）'}")
        container = obj
    else:
        container = doc

    old_list = container.get(sec)
    if old_list is not None and not isinstance(old_list, list):
        raise ValueError(f"段 {sec} 当前不是数组（正文形状非法，请先在建模页修正）")
    old_list = list(old_list or [])

    ident_fields = tuple(spec["identity"])
    # ── 显式删除（先删后合，同一身份既删又加按“覆盖”理解，不静默丢）───────
    removed: list[str] = []
    drop = {str(x or "").strip().lower() for x in (remove or []) if str(x or "").strip()}
    if drop:
        kept = [it for it in old_list if _section_identity(it, ident_fields).lower() not in drop]
        # 回传**身份值**而不是整条条目（调用方拿 id 清单对账，不把定义当响应噪声）
        removed = [_section_identity(it, ident_fields) for it in old_list
                   if _section_identity(it, ident_fields).lower() in drop
                   and _section_identity(it, ident_fields)]
        # 点名要删却没删到的项必须告知，否则“以为删了”会造成本体与预期不一致
        hit = {_section_identity(it, ident_fields).lower() for it in old_list}
        missed = sorted(x for x in drop if x not in hit)
        if kept == old_list and missed:
            raise ValueError(f"remove 未命中任何条目: {', '.join(missed)}"
                             f"（现有: {', '.join(_section_identity(i, ident_fields) for i in old_list[:20]) or '（本段为空）'}）")
        old_list = kept

    # ── 按身份浅合并 ──────────────────────────────────────────
    upserted: list[str] = []
    new_list = list(old_list)
    for idx, item in enumerate(items or [], start=1):
        if not isinstance(item, dict):
            raise ValueError(f"items 第 {idx} 项不是对象结构")
        ident = _section_identity(item, ident_fields)
        if not ident:
            raise ValueError(
                f"items 第 {idx} 项缺少条目身份（{'/'.join(ident_fields)} 至少一个非空）：{spec['hint']}")
        pos = next((i for i, ex in enumerate(new_list)
                    if isinstance(ex, dict)
                    and _section_identity(ex, ident_fields).lower() == ident.lower()), None)
        if pos is None:
            new_list.append(item)
        else:
            # 浅合并：未提交字段保留（防“改一句丢掉整条”），但显式 null 视为“该字段清空”
            merged = dict(new_list[pos])
            for k, v in item.items():
                if v is None and k not in merged:
                    continue
                merged[k] = v
            new_list[pos] = merged
        upserted.append(ident)

    if not upserted and not removed:
        return {"mode": "unchanged", "model_id": int(model_id), "section": sec,
                "object_key": str(object_key or ""), "upserted": [], "removed": [],
                "draft_pending": bool(get_draft(model_id).get("has_draft")),
                "note": "未提交任何条目（items 为空且未点名删除），未写草案"}

    container[sec] = new_list

    # ── 写前校验：格式一律拦，M2/M3/M4 只拦本次新引入的 error ────────
    fmt = validate_doc_formats(doc)
    if fmt:
        raise ValueError("段内容不符合本体条目格式，拒绝写入草案: " + "; ".join(map(str, fmt[:10])))
    try:
        base_doc = json.loads(base_raw)
    except ValueError:
        base_doc = {}
    before = _m234_error_signature(base_doc, kind) if isinstance(base_doc, dict) else set()
    after = _m234_error_signature(doc, kind)
    fresh = sorted(after - before)
    if fresh:
        raise ValueError(
            "本次提交会引入新的建模引用错误，拒绝写入草案（修正后重试）: "
            + "; ".join(f"[{c or '-'}] {m}" for c, _o, m in fresh[:8])
            + (" 等" if len(fresh) > 8 else ""))
    legacy = sorted(after & before)
    warnings = [f"存量建模缺口 {len(legacy)} 项（本次未新增也未消除，激活会被硬阻断）："
                + "; ".join(f"[{c or '-'}] {m}" for c, _o, m in legacy[:5])
                + (" 等" if len(legacy) > 5 else "")] if legacy else []

    saved = save_draft_only(model_id, json.dumps(doc, ensure_ascii=False),
                            created_by=created_by, strict=True)
    warnings.extend(str(w) for w in (saved.get("validation_warnings") or []))
    logger.info("[ontology] patch_model_section model=%s section=%s obj=%s upsert=%s remove=%s by=%s",
                model_id, sec, object_key or "-", upserted, removed, created_by)
    return {
        "mode": "updated", "model_id": int(model_id), "section": sec,
        "object_key": str(object_key or ""), "upserted": upserted, "removed": removed,
        "total_after": len(new_list), "draft_pending": True,
        "warnings": warnings,
        "destructive": bool(saved.get("destructive")),
        "note": f"{sec} 已写入草案（未生效）；需 publish_ontology_model 发布后才级联到图谱/知识库",
    }


def _doc_objects_by_key(raw: str) -> dict:
    """JSON 正文 → {对象身份键: 对象}；解析失败回空 dict（调用方按“无差异”处理并出告警）。"""
    try:
        doc = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    out: dict = {}
    for o in (doc.get("objects") or []) if isinstance(doc, dict) else []:
        if not isinstance(o, dict):
            continue
        key = str(o.get("key") or o.get("name") or o.get("display_name") or "").strip()
        if key:
            out[key.lower()] = o
    return out


def _obj_label(o: dict) -> str:
    return str(o.get("display_name") or o.get("name") or o.get("key") or "")


def _obj_shape(o: dict) -> str:
    """对象结构指纹（判“改了没有”）：只取影响语义的字段，忽略键序。

    description 必须在内：它是 chat/页面最常改的标量（`update_ontology_object` 三大
    可改字段之一），漏掉就会把“只改了一句业务说明”的草案渲染成 unchanged——审阅面板
    什么都不显示，人却会把改动发布出去（`_obj_delta.description_changed` 也就成了死字段）。
    """
    return json.dumps({
        "display_name": _obj_label(o),
        "description": str(o.get("description") or ""),
        "aliases": sorted(str(a) for a in (o.get("aliases") or [])),
        "primary_table": str(o.get("primary_table") or ""),
        "properties": o.get("properties") or [],
        "links": o.get("links") or [],
    }, ensure_ascii=False, sort_keys=True)


def _prop_identity(p: dict) -> str:
    """属性身份：物理列优先（column 是绑定键），无列时退业务名。"""
    if not isinstance(p, dict):
        return str(p)
    return str(p.get("column") or p.get("name") or p.get("key") or "").strip().lower()


def _link_identity(l) -> str:
    """关系身份：`type→target`（小写；cardinality 变化算同一关系的修改，不重复计数）。

    变更对比（`_obj_delta`）、覆盖风险判定（`_overwrite_risk`）与显式删除声明
    （`_declared_link_removals`）**必须共用同一口径**：否则“人点名要删的关系”
    在发布时会被当成意外丢失而阻断（历史缺陷：两处各写一份，分隔符都不一样）。
    """
    if not isinstance(l, dict):
        return str(l or "").strip().lower()
    target = str(l.get("target") or l.get("to") or l.get("to_key") or "").strip().lower()
    typ = str(l.get("type") or l.get("key") or l.get("relation") or "").strip().lower()
    return f"{typ}→{target}" if (typ or target) else ""


def _named_set(items, key_of) -> dict:
    """列表 → {身份: 元素}；空身份元素丢弃（无法定位身份的项不参与 diff）。"""
    out: dict = {}
    for it in (items or []):
        k = key_of(it)
        if k:
            out[k] = it
    return out


def _obj_delta(old: dict, new: dict) -> dict:
    """对象级变更明细（供「变更对比」可视化，不要求人读 JSON）。

    只报“发生了什么”，不报整份正文：属性/关系按身份键取增减集合，别名同理，
    标量字段（显示名/主表/描述）单独判是否改动，避免把无关键序变动说成改动。
    """
    op, np_ = _named_set(old.get("properties"), _prop_identity), _named_set(new.get("properties"), _prop_identity)
    ol, nl = _named_set(old.get("links"), _link_identity), _named_set(new.get("links"), _link_identity)
    oa = {str(a).strip() for a in (old.get("aliases") or []) if str(a).strip()}
    na = {str(a).strip() for a in (new.get("aliases") or []) if str(a).strip()}

    def _label(p: dict) -> str:
        return str(p.get("name") or p.get("column") or "")

    props_modified = []
    for k in sorted(set(op) & set(np_)):
        if (json.dumps(op[k], ensure_ascii=False, sort_keys=True)
                == json.dumps(np_[k], ensure_ascii=False, sort_keys=True)):
            continue        # 无实义改动（如键序）不算变更
        item: dict = {"key": k, "name": _label(np_[k]),
                      "from": _prop_summary(op[k]), "to": _prop_summary(np_[k])}
        # 计数之外必须给码值级明细：只报“枚 举 7 → 枚 举 10”等于让人自己猜改了哪几个值
        item.update(_prop_enum_delta(op[k], np_[k]))
        field_changes = _prop_field_changes(op[k], np_[k])
        if field_changes:
            item["field_changes"] = field_changes
        props_modified.append(item)
    return {
        "properties_added": [{"key": k, "name": _label(np_[k])} for k in sorted(set(np_) - set(op))],
        "properties_removed": [{"key": k, "name": _label(op[k])} for k in sorted(set(op) - set(np_))],
        "properties_modified": props_modified,
        "links_added": [{"key": k, "label": _link_label(nl[k])} for k in sorted(set(nl) - set(ol))],
        "links_removed": [{"key": k, "label": _link_label(ol[k])} for k in sorted(set(ol) - set(nl))],
        "aliases_added": sorted(na - oa),
        "aliases_removed": sorted(oa - na),
        "renamed_from": (str(old.get("display_name") or old.get("name") or "")
                         if _obj_label(old) != _obj_label(new)
                         and str(old.get("display_name") or old.get("name") or "") else ""),
        "table_changed": bool(str(old.get("primary_table") or "") != str(new.get("primary_table") or "")),
        "primary_table_from": str(old.get("primary_table") or ""),
        "primary_table_to": str(new.get("primary_table") or ""),
        "description_changed": bool(str(old.get("description") or "") != str(new.get("description") or "")),
    }


def _prop_summary(p: dict) -> str:
    """属性一行摘要（业务名 + 类型 + 是否主键），供 diff 文案，不含物理表。"""
    parts = [str(p.get("type") or "")]
    if p.get("is_key"):
        parts.append("PK")
    if p.get("enum"):
        parts.append(f"枚举 {len(p['enum'])}")
    return " · ".join(x for x in parts if x)


def _code_sort_key(code: str):
    """枚举码排序：数字码按数值、其余按字符串（0,1,2…9 而不是 0,1,10,2）。"""
    s = str(code or "").strip()
    try:
        return (0, float(s), s)
    except ValueError:
        return (1, 0.0, s)


def _enum_pairs(p: dict) -> dict:
    """枚举 → {码: 业务标签}；兼容 dict 与 [{code,label}] 两种历史存法。"""
    raw = p.get("enum")
    out: dict = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            out[str(k).strip()] = str(v if v is not None else "").strip()
    elif isinstance(raw, list):
        for it in raw:
            if not isinstance(it, dict):
                continue
            code = it.get("code", it.get("value", it.get("key")))
            if code is None:
                continue
            out[str(code).strip()] = str(it.get("label") or it.get("name") or "").strip()
    return out


def _prop_enum_delta(old: dict, new: dict) -> dict:
    """枚举码值级差异：新增/删除/标签改写逐条给出，不退化成一个计数。"""
    oe, ne = _enum_pairs(old), _enum_pairs(new)
    return {
        "enum_added": [{"code": c, "label": ne[c]}
                       for c in sorted(set(ne) - set(oe), key=_code_sort_key)],
        "enum_removed": [{"code": c, "label": oe[c]}
                         for c in sorted(set(oe) - set(ne), key=_code_sort_key)],
        "enum_changed": [{"code": c, "from": oe[c], "to": ne[c]}
                         for c in sorted(set(oe) & set(ne), key=_code_sort_key)
                         if oe[c] != ne[c]],
    }


def _prop_field_changes(old: dict, new: dict) -> list:
    """属性标量字段变化（属性名/类型/描述/是否主键）；枚举明细另由 _prop_enum_delta 出。"""
    out: list = []
    for field in ("name", "type", "description", "is_key"):
        if field == "is_key":
            ov, nv = bool(old.get(field)), bool(new.get(field))
        else:
            ov, nv = old.get(field) or "", new.get(field) or ""
        if ov != nv:
            out.append({"field": field,
                        "from": "" if ov is None else str(ov),
                        "to": "" if nv is None else str(nv)})
    return out


def _link_label(l: dict) -> str:
    return f"{str(l.get('type') or 'references')} → {str(l.get('target') or '')}"


# 审阅列表的状态优先级：新增加的排前面（用户最关心“加了什么”）
_STATE_RANK = {"added": 0, "changed": 1, "removed": 2, "unchanged": 3}


def draft_diff(model_id: int) -> dict:
    """草案 vs 生效版的结构化差异（对象级 + 属性/关系级明细）。

    为什么要它：AS-BOT 通道的本体改动**只落 draft_json_content**，而建模页对象列表读的是
    生效版；此前前端只用一个本地布尔判断“有无待发布”，于是出现“服务端有草案、UI 说
    无待发布”的死开关（对象既看不见也发不了）。

    为什么是**明细**而不只是清单：审阅草案的人要判断的是“加了哪些属性、动了哪条关系”，
    给他看 JSON 正文等于让他自己做 diff。本函数把每条变更算成人能读的结构（added/removed/
    modified 的名称集合），前端据此渲可视化审阅面板，JSON 正文只作附录。
    """
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    row = _draft_row(model_id)
    draft_raw = str(row.get("draft_json_content") or "")
    eff_raw = str(model.get("json_content") or "")
    eff = _doc_objects_by_key(eff_raw)
    dr = _doc_objects_by_key(draft_raw)
    # 草案正文解不出对象 ≠ 没有改动：必须区分，否则坏草案会被渲成“空审阅列表”
    draft_parse_error = False
    if draft_raw.strip():
        try:
            _doc = json.loads(draft_raw)
            _objs = _doc.get("objects") if isinstance(_doc, dict) else None
            draft_parse_error = _objs is not None and not isinstance(_objs, list)
        except ValueError:
            draft_parse_error = True

    objects: list[dict] = []
    for k in sorted(set(eff) | set(dr)):
        o = dr.get(k) or eff.get(k) or {}
        e, d = eff.get(k), dr.get(k)
        if e is None:
            state, delta = "added", None
        elif d is None:
            state, delta = "removed", None
        elif _obj_shape(e) != _obj_shape(d):
            state, delta = "changed", _obj_delta(e, d)
        else:
            state, delta = "unchanged", None
        objects.append({
            "key": str(o.get("key") or k),
            "display_name": _obj_label(o),
            "state": state,
            "primary_table": str(o.get("primary_table") or ""),
            "property_count": len(o.get("properties") or []),
            "link_count": len(o.get("links") or []),
            "delta": delta,
        })
    objects.sort(key=lambda x: (_STATE_RANK.get(x["state"], 9), x["display_name"].lower()))

    def _pick(state: str) -> list[dict]:
        return [{"key": x["key"], "display_name": x["display_name"], "delta": x["delta"]}
                for x in objects if x["state"] == state]

    base_now = _doc_fingerprint(eff_raw)
    stamp = str(row.get("draft_base_stamp") or "")
    return {
        "has_draft": bool(draft_raw.strip()),
        "draft_updated_at": str(row.get("draft_updated_at") or ""),
        "draft_updated_by": row.get("draft_updated_by") or "",
        "effective_object_count": len(eff),
        "draft_object_count": len(dr),
        "objects": objects,
        "added": _pick("added"),
        "removed": _pick("removed"),
        "changed": _pick("changed"),
        "unchanged_count": sum(1 for x in objects if x["state"] == "unchanged"),
        "draft_parse_error": draft_parse_error,
        # 发布前会被 publish_draft 的并发保护拒绝（生效版在草案之后又被改动）
        "base_stale": bool(draft_raw.strip()) and bool(stamp) and stamp != base_now,
    }


def discard_draft(model_id: int, discarded_by: str = "") -> dict:
    """丢弃草案（两段式的“撤销”）：只清草案列，生效版与派生视图一律不碰。

    为什么要有：没有丢弃入口时，一份写坏的草案会一直挂在“待发布”上，用户只能
    重新覆盖它或去改 JSON 正文；商业产品的提案流（Foundry proposal / PR）都提供
    abandon。清列后 draft_diff 自然回到“无待发布”。
    """
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    row = _draft_row(model_id)
    if not str(row.get("draft_json_content") or "").strip():
        raise ValueError("当前没有待发布的草案，无需丢弃")
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE adh_ontology_models SET draft_json_content=NULL, "
                        "draft_base_stamp=NULL, draft_updated_at=NULL, draft_updated_by=NULL "
                        "WHERE id=%s", (model_id,))
        conn.commit()
    logger.info("[ontology] draft discarded model=%s by=%s", model_id, discarded_by or "")
    return {"id": model_id, "discarded": True, "discarded_by": discarded_by or "",
            **draft_diff(model_id)}


def publish_draft(model_id: int, published_by: str = "", *,
                  allow_full_regenerate: bool = False,
                  expected_active_fingerprint: str | None = None) -> dict:
    """把草案提升为生效版并级联（两段式第二段）。

    并发保护：草案写入时记录了生效内容指纹；若发布前生效版已被他人改动，
    本次发布会被拒（宁阻断勿覆盖他人工作），需重新基于最新生效版做草案。

    `allow_full_regenerate` / `expected_active_fingerprint`（**仅服务端发布编排
    可用，函数关键字参数、不对外暴露**）：前者见 save_draft 同名参数（整份
    重算的系统本体派生通道）；后者是乐观戳——调用方钉住“我基于哪个生效版
    发布”，期间被他人改动即拒。普通 API/AS-BOT 工具通道不转发这两个参数，
    LLM 无从设置（调用点由源码级用例锁定，只有 ontology_release_service
    与 refresh_system_ontology 脚本这一受信任维护通道）。
    """
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    if expected_active_fingerprint is not None:
        # 乐观戳：发布前生效版指纹必须与调用方钉住的一致，否则拒
        if expected_active_fingerprint != _doc_fingerprint(model.get("json_content") or ""):
            raise ValueError(
                "生效版在发布准备期间已被改动，本次发布已阻断（不覆盖他人工作）；"
                "请基于最新生效版重新操作")
    # 草案列不进 _row_to_model 白名单（避免随 API 响应外泄），这里单独取
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT draft_json_content, draft_base_stamp FROM adh_ontology_models "
                        "WHERE id=%s", (model_id,))
            drow = cur.fetchone() or {}
    draft = str(drow.get("draft_json_content") or "").strip()
    if not draft:
        raise ValueError("没有待发布的草案，无需发布")
    base_now = _doc_fingerprint(model.get("json_content") or "")
    if (drow.get("draft_base_stamp") or "") and drow["draft_base_stamp"] != base_now:
        raise ValueError(
            "生效版在草案写入后已被改动，本次发布已阻断（不覆盖他人工作）。"
            "请基于最新生效版重新做草案后再发布")
    # ── 发布前留底（安全网）：快照 = 当前生效版正文 ──
    # 放在所有前置校验之后、save_draft 之前：前置校验失败的发布不该产生快照，
    # 而 save_draft 一旦跑完生效版就已被改写，再留底就留成了“发布后”的内容。
    # 留底失败**不得吞**：没有留底的发布等于把安全网拆了还报成功（no-silent-degradation）。
    from backend.modules.catalog.services.ontology_snapshots import create_snapshot
    snapshot = create_snapshot(model_id, model.get("json_content") or "",
                               created_by=published_by)
    # 落地 + 级联（重展开 objects / 重建图谱 / 同步知识库）
    result = save_draft(model_id, draft, allow_full_regenerate=allow_full_regenerate)
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE adh_ontology_models SET draft_json_content=NULL, "
                        "draft_base_stamp=NULL, draft_updated_at=NULL, draft_updated_by=NULL "
                        "WHERE id=%s", (model_id,))
        conn.commit()
    result["published"] = True
    result["published_by"] = published_by or ""
    # 快照信息随回执透出：调用方能直接告诉人“本次发布已留底，可回滚到哪一份”
    result["snapshot"] = snapshot
    return result


def _prop_identity_names(obj: dict) -> set:
    """对象属性的身份名集（用于“属性是否仍在”的按名判定）。

    身份取第一个非空值（name > display_name > column）：三个都收会把列名当成第二个
    身份，使「指标条目归并进 metrics[]」时旧属性的 rum.* 幽灵列被判为丢失。
    """
    out: set = set()
    for p in obj.get("properties") or obj.get("attributes") or []:
        for k in ("name", "display_name", "column"):
            v = str((p or {}).get(k) or "").strip()
            if v:
                out.add(v)
                break
    return out


# 建模页「删除属性」的显式删除声明键（doc 顶层，写入前剥离，不进 canonical 正文）。
# 为什么需要它：`_reject_destructive_overwrite` 按“属性名消失”硬阻断，页面删属性因此
# 永远发不出去（提示“请在建模页操作”，而建模页没有这条路 = 假引导）。声明机制把
# **人明确点名要删的** 属性与“整份覆盖顺手抹掉”的意外丢失区分开：只有声明里的名字
# 允许消失，其余照旧阻断（宁阻断勿损毁不打折）。
_REMOVALS_KEY = "_declared_removals"


def _normalize_declared_removals(raw) -> dict:
    """{对象 key: [属性名…]} → {归一对象身份: {属性名小写}}；非法形态一律当“未声明”。

    值接受 list/tuple/set：`pop_declared_removals` 产出的是 set，save_draft 会把它的
    结果直接回传给护栏（重归一）——只认 list 会让归一后的声明被当成“未声明”丢弃。
    """
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if not isinstance(v, (list, tuple, set, frozenset)):
            continue
        names = {str(x).strip().lower() for x in v if str(x or "").strip()}
        if names:
            out[object_identity_key(str(k))] = names
    return out


def pop_declared_removals(doc: dict) -> dict:
    """取出并剥离 doc 顶层的显式删除声明（绝不进 canonical 正文/派生视图）。"""
    if not isinstance(doc, dict):
        return {}
    return _normalize_declared_removals(doc.pop(_REMOVALS_KEY, None))


# 显式删除**整对象**的声明键（doc 顶层，写入前剥离，不进 canonical 正文）。
# 为什么需要它：对象本身的删除此前没有任何声明通道（`_overwrite_risk` 一律按“整对象丢失”
# 硬阻断），于是删对象只能靠 `allow_full_regenerate` 这种“全量重算”旁路，或去改库——
# 前者语义不对（人工删两个对象不是资产清单重算），后者违反“本体唯一可编辑源”。
# 该声明把**人明确点名要删的对象**与“整份覆盖顺手抹掉”的意外丢失区分开：
# 只有声明里的对象允许消失，其余照旧阻断（宁阻断勿损毁不打折），并留 advisory 痕迹。
_OBJ_REMOVALS_KEY = "_declared_object_removals"


def _normalize_declared_object_removals(raw) -> set:
    """`[对象 key…]` 或 `{对象 key: 原因}` → 归一对象身份集合；非法形态视为“未声明”。"""
    items = list(raw.keys()) if isinstance(raw, dict) else (
        list(raw) if isinstance(raw, (list, tuple, set, frozenset)) else [])
    out: set = set()
    for x in items:
        k = object_identity_key(str(x or "").strip())
        if k:
            out.add(k)
    return out


def pop_declared_object_removals(doc: dict) -> set:
    """取出并剥离 doc 顶层的整对象删除声明（绝不进 canonical 正文/派生视图）。"""
    if not isinstance(doc, dict):
        return set()
    return _normalize_declared_object_removals(doc.pop(_OBJ_REMOVALS_KEY, None))


# 显式删除**关系**的声明键（doc 顶层，写入前剥离，不进 canonical 正文）。
# 为什么需要它：关系收缩此前一律阻断（页面没有删关系入口），但 AS-BOT/脚本确实需要
# 撤掉建错的关系；不开口子就只能靠人改库。与属性删除同口径：只放行**被点名**的关系。
_LINK_REMOVALS_KEY = "_declared_link_removals"


def _normalize_declared_link_removals(raw) -> dict:
    """{对象 key: [关系身份…]} → {归一对象身份: {关系身份}}；非法形态当“未声明”。"""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if not isinstance(v, (list, tuple, set, frozenset)):
            continue
        items = set()
        for x in v:
            ident = _link_identity(x) if isinstance(x, dict) else str(x or "").strip().lower()
            if ident:
                items.add(ident)
        if items:
            out[object_identity_key(str(k))] = items
    return out


def pop_declared_link_removals(doc: dict) -> dict:
    """取出并剥离 doc 顶层的关系删除声明（绝不进 canonical 正文/派生视图）。"""
    if not isinstance(doc, dict):
        return {}
    return _normalize_declared_link_removals(doc.pop(_LINK_REMOVALS_KEY, None))


def _prop_by_identity(obj: dict) -> dict[str, dict]:
    """属性身份名 → 属性（与 `_prop_identity_names` 同口径：name > display_name > column）。"""
    out: dict[str, dict] = {}
    for p in obj.get("properties") or obj.get("attributes") or []:
        if not isinstance(p, dict):
            continue
        for k in ("name", "display_name", "column"):
            v = str(p.get(k) or "").strip()
            if v:
                out[v] = p
                break
    return out


def _overwrite_risk(model: dict, json_content: str,
                    declared_removals: dict | None = None) -> tuple[list[str], list[str]]:
    """整份覆盖的风险判定（不抛异常）：返回 (阻断项, 提醒项)。

    历史风险：读接口（get_ontology_model）出于脱敏只回对象**摘要**（properties 为空数组、
    无 links、无物理列），而整份写接口要求提交完整 JSON 并整份覆盖。调用方（含 AS-BOT）
    若凭摘要重建一份提交，会把已有对象的属性、枚举、关系、物理列定义**整份抹掉**——
    这不是“挂错对象”，而是破坏性写入。

    阻断项 = 无声丢失已有定义：整对象消失（未声明）/ 属性名消失（未声明）/ 同名属性丢了
    `column` 键 / 关系收缩（未声明）/ 主表被清空（对象将失去物理绑定，没有正当解绑场景）。
    提醒项 = 有意动作但人必须看见：按 `_declared_object_removals` 点名删整对象、按
    `_declared_removals` 点名删属性、按 `_declared_link_removals` 点名删关系、显式
    `column: ""` 解绑物理列。
    """
    try:
        current = json.loads(model.get("json_content") or "{}")
        incoming = json.loads(json_content or "{}")
    except ValueError:
        return [], []  # JSON 非法由后续解析报错，这里不重复报
    if not isinstance(current, dict) or not isinstance(incoming, dict):
        return [], []
    cur_objs = {object_identity_key(o.get("key") or ""): o for o in (current.get("objects") or [])}
    # 提示文案用**原始 object_key**（identity 会吞掉分隔符，`operation_event → operationevent`
    # 会让人对不上建模页里的对象名，属于可诊断性缺陷）
    cur_labels = {
        object_identity_key(o.get("key") or ""): str(o.get("key") or "")
        for o in (current.get("objects") or [])}
    if not cur_objs:
        return [], []
    new_objs = {object_identity_key(o.get("key") or ""): o for o in (incoming.get("objects") or [])}
    declared = _normalize_declared_removals(
        declared_removals if declared_removals is not None
        else incoming.get(_REMOVALS_KEY))
    declared_links = _normalize_declared_link_removals(
        incoming.get(_LINK_REMOVALS_KEY))
    declared_objects = _normalize_declared_object_removals(
        incoming.get(_OBJ_REMOVALS_KEY))
    lost_detail: list[str] = []
    advisory: list[str] = []
    for key, old in cur_objs.items():
        label = cur_labels.get(key) or key
        new = new_objs.get(key)
        if new is None:
            old_props = len(old.get("properties") or [])
            if not (old_props or (old.get("links") or [])):
                continue
            if key in declared_objects:
                # 点名删除是**人的明确动作**：不阻断，但必须留痕（删了哪个对象、多少定义）
                advisory.append(
                    f"{label}(按声明删除整对象，含 {old_props} 个属性与 "
                    f"{len(old.get('links') or [])} 条关系)")
            else:
                lost_detail.append(f"{label}(整对象丢失，含 {old_props} 个属性)")
            continue
        old_p, new_p = len(old.get("properties") or []), len(new.get("properties") or [])
        old_l, new_l = len(old.get("links") or []), len(new.get("links") or [])
        if new_p < old_p:
            # 属性个数收缩要区分「真丢失」与「指标条目从 properties 归并进 metrics[] 名字引用」：
            # 口径唯一登记在指标字典（建模规范 §3），对象 properties 只该放属性；
            # 把指标当属性登记会写出指向不存在列的幽灵 column（实测 RUM 本体
            # 47 条属性全带 rum.* 前缀，其中 19 条是指标），那是要修的错配，不是丢失。
            # 判定按**名字**而非计数：被移走的属性名必须已作为指标名留在 metrics[] 里。
            old_names = _prop_identity_names(old)
            kept = _prop_identity_names(new) | {
                n for n in (_metric_name(m) for m in (new.get("metrics") or [])) if n}
            vanished = old_names - kept
            allowed = declared.get(key) or set()
            if vanished:
                undeclared = {n for n in vanished if str(n).strip().lower() not in allowed}
                if undeclared:
                    lost_detail.append(
                        f"{label}(属性 {old_p}→{new_p}，丢失属性名: "
                        + ", ".join(sorted(undeclared)[:8])
                        + (" …" if len(undeclared) > 8 else "") + ")")
                else:
                    # 声明的删除是**人的明确动作**：不阻断，但必须留痕（谁删了哪些名字）
                    advisory.append(
                        f"{label}(按声明删除属性: " + ", ".join(sorted(vanished)[:20]) + ")")
        # 属性名没变但物理列**无声消失**：护栏按名字看不见这类损毁（历史缺陷：AS-BOT 用
        # 脱敏摘要重建对象 → 属性名齐全、column 全空，发布后 column_map 直接缺列，
        # 语义取数对这两张表静默失效）。`column` 键缺失 = 意外丢失（阻断）；
        # 显式 `column: ""` = 有意解绑（提醒，不阻断，页面/脚本按此表达解绑）。
        old_props_map = _prop_by_identity(old)
        new_props_map = _prop_by_identity(new)
        dropped_cols: list[str] = []
        unbound_cols: list[str] = []
        for pname, old_prop in old_props_map.items():
            old_col = str((old_prop or {}).get("column") or "").strip()
            if not old_col:
                continue
            new_prop = new_props_map.get(pname)
            if new_prop is None:
                continue  # 属性整体消失已由上面的名字判定覆盖
            if "column" not in new_prop:
                dropped_cols.append(f"{pname}(原 {old_col})")
            elif not str(new_prop.get("column") or "").strip():
                unbound_cols.append(f"{pname}(原 {old_col})")
        if dropped_cols:
            lost_detail.append(
                f"{label}(属性物理列定义丢失: " + ", ".join(dropped_cols[:8])
                + (" …" if len(dropped_cols) > 8 else "") + ")")
        if unbound_cols:
            advisory.append(
                f"{label}(显式解绑属性物理列: " + ", ".join(unbound_cols[:8])
                + (" …" if len(unbound_cols) > 8 else "") + ")")
        old_tbl = str(old.get("primary_table") or "").strip()
        if old_tbl and not str(new.get("primary_table") or "").strip():
            # 主表是对象的物理绑定：部署绑定的 column_map、语义取数都按它派生。
            # 清空 = 对象从此查不到任何列，且没有任何「解绑主表」的正当场景/声明通道
            # → 与物理列丢失同口径，一律按丢失阻断（历史草案把 company 主表清空，
            # 若只提醒，发布会产出一个永远取不到数的对象）。
            lost_detail.append(f"{label}(主表 {old_tbl} 被清空，对象将失去物理绑定)")
        if new_l < old_l:
            old_ids = {_link_identity(x) for x in (old.get("links") or [])}
            new_ids = {_link_identity(x) for x in (new.get("links") or [])}
            old_ids.discard("")
            new_ids.discard("")
            gone = old_ids - new_ids
            allowed_links = declared_links.get(key) or set()
            undeclared_links = gone - allowed_links
            # 身份解析不出（条目缺 target/to 且缺 type）时无法定位删的是哪条：
            # 按丢失条数差异兜底阻断，不得因为 gone 为空就当成“没有关系丢失”。
            unresolved = (old_l - new_l) - len(gone)
            if unresolved > 0:
                lost_detail.append(
                    f"{label}(关系 {old_l}→{new_l}，有 {unresolved} 条关系消失且身份无法解析"
                    "（缺 target/to），按丢失处理)")
            if undeclared_links:
                lost_detail.append(
                    f"{label}(关系 {old_l}→{new_l}，丢失: "
                    + ", ".join(sorted(undeclared_links)[:6])
                    + (" …" if len(undeclared_links) > 6 else "") + ")")
            elif not unresolved:
                advisory.append(
                    f"{label}(按声明删除关系: " + ", ".join(sorted(gone)[:6]) + ")")
    return lost_detail, advisory


def _reject_destructive_overwrite(model: dict, json_content: str,
                                  declared_removals: dict | None = None) -> list[str]:
    """整份覆盖前校验：不得无损丢失已有对象的属性/关系/物理列定义（fail-loud）。

    判据见 `_overwrite_risk`：阻断项一律抛错；提醒项（被显式声明的删除/解绑）返回给调用方，
    由 save_draft 带进 validation_warnings 让人看见。关系收缩只有在
    `_declared_link_removals` 里点名时才放行。
    """
    blocking, advisory = _overwrite_risk(model, json_content, declared_removals)
    if advisory:
        logger.warning("[ontology] 本次提交含显式删减/解绑（人可见提醒）: %s",
                       "；".join(advisory))
    if blocking:
        raise ValueError(
            "本次提交会造成已有定义丢失，已阻断（宁阻断勿损毁）："
            + "；".join(blocking[:10])
            + "。若确需删减，请在「本体建模页」操作，或提交与现有定义等量/更完整的 JSON。"
              "注意读接口出于脱敏只回对象摘要（properties 为空），不能拿摘要重建整份 JSON；"
              "指标口径归并进对象 metrics[] 名字引用（指向指标字典）不计为属性丢失；"
              "修改已有对象请用 update_ontology_object 局部提交（服务端按业务名合并属性与关系，"
              "未提交的字段与关系一律保留）；点名删除走 _declared_removals / "
              "_declared_link_removals / _declared_object_removals（后者=整对象删除）")
    return advisory


def save_draft(model_id: int, json_content: str, name: str = None,
               *, allow_full_regenerate: bool = False) -> dict:
    """保存本体编辑（JSON 事实源），服务端重新派生 YAML/MD。

    draft：直接改内容。active：允许就地编辑，保存时按 primary_table 依据真实元数据
    重算 execution_binding、重展开 adh_ontology_objects、重写绑定并同步图谱，
    使本体与「表 & 字段 / 指标」等数据目录联动。archived 不可编辑。

    `allow_full_regenerate`（**仅服务端派生生产者可用，函数关键字参数、不对外暴露**）：
    跳过「整对象丢失/关系缩水」护栏。适用于**整份 doc 由资产清单全量重算**的模型
    （典型：数据资产路由图）—— 资产被删除/血缘边变动时，那些对象**本就应该消失**；
    而护栏的保护对象是人工/LLM 编辑的模型（防据摘要重建抹掉成果）。
    护栏本身不变弱：AS-BOT 工具通道（`sdk_tools/ontology_tools` / `save_draft_only`）
    不转发该参数，LLM 无从设置（调用点由源码级用例锁定，只有全量重算的生成器）。
    """
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    if model["status"] == "archived":
        raise ValueError("已归档模型不可编辑；如需修改请在「版本管理」中回滚激活该版本")
    # 先解析（护栏需要声明清单），声明键**永不出现在 canonical 正文**里：
    # 它在写入前被剥离，只用来区分“人点名要删”与“整份覆盖顺手抹掉”。
    try:
        doc = json.loads(json_content)
    except json.JSONDecodeError as e:
        raise ValueError(f"JSON 解析失败: {e}")
    if not isinstance(doc, dict):
        raise ValueError("JSON 解析失败: 顶层必须是对象")
    declared = pop_declared_removals(doc)
    declared_links = pop_declared_link_removals(doc)
    declared_objects = pop_declared_object_removals(doc)
    if declared:
        logger.info("[ontology] 模型 %s 提交含显式删除声明（建模页删除属性）: %s",
                    model_id, {k: sorted(v) for k, v in declared.items()})
    if declared_links:
        logger.info("[ontology] 模型 %s 提交含显式关系删除声明: %s",
                    model_id, {k: sorted(v) for k, v in declared_links.items()})
    if declared_objects:
        logger.info("[ontology] 模型 %s 提交含显式整对象删除声明: %s",
                    model_id, sorted(declared_objects))
    if allow_full_regenerate:
        # 不静默：谁跳了护栏、为什么跳，必须留在日志里可查
        logger.warning(
            "[ontology] 模型 %s(%s) 跳过破坏性覆盖护栏：调用方声明为全量重算的派生模型", model_id, name or "")
        _overwrite_advisory: list[str] = []
    else:
        _overwrite_advisory = _reject_destructive_overwrite(model, json_content, declared)

    if not isinstance(doc.get("objects"), list) or not doc["objects"]:
        raise ValueError("JSON 必须包含非空 objects 数组")

    # 字段名归一（防旧字段名漂移）：历史 doc / LLM 直存常写 object_key / name，
    # 不归一会让图谱类名变成 Unknown、字典 bound_object_key 找不到对象。
    renamed = normalize_object_field_aliases(doc)
    if renamed:
        logger.info("[ontology] 模型 %s 保存前对象字段名归一: %s",
                    model_id, sorted(set(renamed)))

    # 迁移后写闸（fail-loud）：metrics 仅名字字符串、enum 仅 {code: label} 对象
    fmt_errors = validate_doc_formats(doc)
    if fmt_errors:
        raise ValueError("本体条目格式不符合规范，拒绝保存: " + "; ".join(fmt_errors[:10]))

    # 补齐上下文，供绑定重算 / 派生使用。**按 kind 归一**（x4 归属改造）：
    # 源本体已退役（kind='source' 合并为 'business'），business/system 本体归属一律是
    # domain+kind，不得把 datasource_id 写回 doc —— 否则会把新结构（domain+kind+sources）
    # 的业务本体改回旧结构，造成 canonical 新旧结构混杂。主源 datasource_id 只在模型行
    # 与 deploy_sites 表达，某源的物理形状通过 active_source_ontology_index 按源解析。
    kind = str(model.get("kind") or "")
    doc.pop("datasource_id", None)   # 业务/系统本体：归属是 domain+kind，不是数据源
    doc["kind"] = kind or doc.get("kind") or ""
    doc.setdefault("sources", [])
    doc.setdefault("domain", model.get("domain") or "")
    doc.setdefault("description", "")

    # v0.5(B6b): execution_binding 不再是 doc 可编辑事实源——物理绑定唯一在部署
    # 绑定层(adh_ontology_bindings)。存量/误编辑带入的字段在此迁移性剥离(非静默，log 注明)。
    _stripped = _strip_execution_bindings(doc)
    if _stripped:
        logger.info("[ontology] save_draft: 剥离 %d 处 execution_binding（部署绑定层唯一事实）", _stripped)

    # 业务本体路由化校验（§4 宁阻断勿悬空）：结构/引用错误拒绝保存，不静默落库。
    # 旧形态业务本体（带物理绑定）在迁移前保存即被拒（fail-loud），提示走迁移脚本。
    if kind == "business":
        route_errors = [it for it in find_business_route_issues(doc)
                        if it["severity"] == "error"]
        if route_errors:
            raise ValueError(
                "业务本体路由校验未通过，拒绝保存: "
                + "; ".join(it["message"] for it in route_errors[:10])
                + (" 等" if len(route_errors) > 10 else ""))

    # 激活态编辑：依据真实表元数据重算绑定并联动刷新对象/绑定/图谱
    binding_stats: dict = {}
    if model["status"] == "active":
        binding_stats = _sync_active_model(doc, model_id, model["datasource_id"])

    # 重新规范化并重派生
    json_norm = json.dumps(doc, ensure_ascii=False, indent=2)
    yaml_content = to_yaml(doc)
    md_content = to_md(doc)
    now = _now()

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            # 改名（可选 name）：版本家族按 datasource_id+name 归组（list_versions），
            # 故同名归档历史版本须同步改名，否则 rename 后版本管理视图丢失历史；
            # 撞名（另一家族已占用新名）fail-loud 拒绝，不静默合并家族。
            if name is not None:
                name = _rename_model_family(cur, model, model_id, name)
            cur.execute(
                "UPDATE adh_ontology_models SET json_content = %s, yaml_content = %s, "
                "md_content = %s, object_count = %s, updated_at = %s"
                + (", name = %s" if name else "")
                + " WHERE id = %s",
                [json_norm, yaml_content, md_content, len(doc["objects"]), now]
                + ([name] if name else []) + [model_id],
            )
        conn.commit()

    # 激活态编辑：json_content 已落库，此时再重建图谱，确保 _merge_ontology_models
    # 读到最新对象集（否则图谱会滞后一次保存）。
    #
    # 重建结果必须进下面的 validation_warnings：以前这里直接丢弃返回值，图谱没建成
    # 只有服务端日志知道，页面上是"保存成功"——那是把失败掩成成功的降级掩盖
    # (no-silent-degradation §1)。也不反过来让保存失败：图谱不可用时本体编辑
    # 仍应可行（图是派生投影，事实源是 json_content），所以取**显式告警**口径。
    graph_rebuild: dict | None = None
    if model["status"] == "active":
        from backend.modules.catalog.services import ontology_yaml_import as _yimp
        graph_rebuild = _yimp._rebuild_graph(model["datasource_id"],
                                             str(model.get("kind") or ""))
    updated = get_model(model_id)

    # 缺陷显式暴露(no-silent-degradation)：
    #   - 对象 key 重复：任何状态都告警，激活时硬阻断（见 activate）；
    #   - 字典孤儿引用：沿用"草案告警 / 激活阻断"口径。
    warnings: list = [f"[提交] 已按声明放行: {w}" for w in _overwrite_advisory]
    try:
        for dup in find_duplicate_object_keys(doc):
            warnings.append(
                "对象 key 重复(不区分大小写与分隔符判定，激活会被阻断): "
                + " / ".join(dup["keys"]))
    except Exception as e:  # noqa: BLE001 — 校验不影响保存主链路
        logger.warning("[Ontology] save_draft duplicate check failed: %s", e)
    try:
        unreg = find_unregistered_tables(doc)
        if unreg:
            warnings.append(
                "对象绑在未登记为数据产品的裸表上，激活会被阻断: " + ", ".join(unreg[:10]))
    except Exception as e:  # noqa: BLE001 — 校验不影响保存主链路
        logger.warning("[Ontology] save_draft product check failed: %s", e)
    if str(model.get("kind") or "") != "system":
        try:
            # 关系缺 join / 含跨跳占位符 = 跨对象**取数**走不通（planner 只把单跳 join 编进 SQL）。
            # 不阻断（关系仍是检索/关系上下文的有效信息），但必须让人看见。
            nojoin = find_links_without_sql_join(doc)
            if nojoin:
                warnings.append(
                    f"有 {len(nojoin)} 条对象关系不构成单跳物理 join（无 join 或含跨跳占位符），"
                    "跨对象语义查询不会走它们: " + ", ".join(nojoin[:8])
                    + (" …" if len(nojoin) > 8 else ""))
        except Exception as e:  # noqa: BLE001 — 校验不影响保存主链路
            logger.warning("[Ontology] save_draft link-join check failed: %s", e)
    if model["status"] == "draft":
        try:
            orphans = find_orphan_dict_bindings(doc)
        except Exception as e:  # noqa: BLE001 — 校验不影响保存主链路
            logger.warning("[Ontology] save_draft orphan check failed: %s", e)
            orphans = []
        if orphans:
            logger.warning("[Ontology] draft model=%s 存在字典孤儿引用(不阻断): %s",
                           model_id, orphans)
            warnings += [f"字典行绑定到不存在的对象, 激活前需修正: {o}" for o in orphans]
    try:
        # M2/M3/M4 建模位：引用悬空/结构非法 → 草案告警、激活硬阻断（§4 同口径）
        # kind 必须随传：动作 nature 的允许范围按 kind 分（系统本体全 dynamic，其余禁 dynamic）
        for it in find_m234_issues(doc, model.get("kind")):
            if it["severity"] == "error":
                warnings.append(f"[{it['category']}] {it['message']}")
    except Exception as e:  # noqa: BLE001 — 校验不影响保存主链路
        logger.warning("[Ontology] save_draft m234 check failed: %s", e)
    # 语义资产收编（doc 顶层指标/维度 → 字典）：**必须在正文落库之后跑**。
    # 字典写入口的口径校验（公式列必须在归属对象已登记的物理列里）读的是生效正文，
    # 放在级联里就会拿保存前的旧正文判定，同一次提交里刚补的度量属性看不见，
    # 合法口径被误拒（历史缺陷）。收编后的 doc 若退役了顶层条目，再过一次正文写回。
    assets: dict = {}
    if model["status"] == "active" and str(model.get("kind") or "") != "system":
        try:
            assets = absorb_doc_semantic_assets(doc)
        except Exception as e:  # noqa: BLE001 — 收编异常不毁掉已保存的正文，但必须出声
            logger.error("[Ontology] model %s 语义资产收编异常: %s", model_id, e, exc_info=True)
            warnings.append(f"[口径字典] 本次收编中断，指标/维度尚未全部登记：{str(e)[:200]}")
        if assets.get("retired"):
            if _persist_retired_doc(model_id, doc):
                updated = get_model(model_id)   # 正文已归一收尾，响应体同步拿最新内容
            else:
                warnings.append(
                    "[口径字典] 口径已登记字典，但本体正文的“退役写回”未完成（不影响取数）："
                    "顶层清单仍保留，下次发布会幂等重跑收编")
    # 部署绑定对账结果必须出声（这条通道只服务建模页 REST，不进 LLM/普通客户端）：
    # 登记了几条、哪些对象的属性列与实际表结构对不上，都要看得见，不能"发布成功"了事。
    if binding_stats:
        for d in (binding_stats.get("drift") or [])[:12]:
            _col = str(d.get("column") or "")
            _tbl = str(d.get("table") or "")
            _verdict = d.get("verdict")
            if _verdict == "unverified":
                # 引导必须指向真能解决问题的动作：这张表一条列元数据都没同步时，
                # “改选实存列”是假引导（选择框没有候选，改了也没依据）。
                warnings.append(
                    f"[部署绑定] 对象「{d.get('object_key') or ''}」属性「{d.get('property') or ''}」"
                    f"登记的列 {_col} 无法核验：表 {_tbl} 在本源下尚未同步列元数据；"
                    "请到「表 & 字段」对该数据源同步这张表的字段，再重新发布（不是列名写错）")
            else:
                warnings.append(
                    f"[部署绑定] 对象「{d.get('object_key') or ''}」属性「{d.get('property') or ''}」"
                    f"登记的列 {_col} 不在表 {_tbl} 的实存列里；"
                    "请在「编辑对象 → 属性列映射」改选实存列；"
                    "若这张表确实没有该概念，则取消该属性的物理列绑定（留空），"
                    "不要留着不存在的列名（会被编译进 SQL 导致取数报错）")
        for key in (binding_stats.get("kept_drifted") or [])[:8]:
            warnings.append(
                f"[部署绑定] 对象「{key}」的列映射存在漂移，且新映射本身含未实存列，"
                "已保留现有列映射不覆盖（宁缺勿错，请改 doc 列名后重新发布）")
        if binding_stats.get("registered") or binding_stats.get("refreshed"):
            logger.info(
                "[Ontology] model %s 部署绑定对账：登记 %s / 刷新 %s / 废弃 %s",
                model_id, binding_stats.get("registered"),
                binding_stats.get("refreshed"), binding_stats.get("deprecated"))
    if assets:
        # 口径没进字典 = 建模页看着有指标、问数永远解不出，必须与漂移同级出声
        warnings.extend((assets.get("issues") or [])[:12])
        if assets.get("metrics_created") or assets.get("dimensions_created"):
            logger.info(
                "[Ontology] model %s 语义资产收编：指标+%s 维度+%s（补齐 %s/%s）",
                model_id, assets.get("metrics_created"), assets.get("dimensions_created"),
                assets.get("metrics_merged"), assets.get("dimensions_merged"))
    if graph_rebuild and not graph_rebuild.get("success"):
        warnings.append(
            "[图谱] 本次保存后的图重建未完成（文档已存库，图是滞后状态）："
            f"{str(graph_rebuild.get('error') or graph_rebuild.get('message') or '未给出原因')[:240]}；"
            "可手动触发 POST /api/graph/sync 重建，或调 GRAPH_BUILD_DEADLINE_S / "
            "GRAPH_WRITE_CHUNK 后重试")

    if graph_rebuild is not None:
        # 重建结果随返回值出去（只带成功标记与计数，不带原始异常文本，避免内部细节进接口响应）；
        # 失败原因仍走上面的 validation_warnings。发布报告曾固定打印「图谱重建=未返回」——
        # 本函数从不返回那个键，读起来像失败，实则成功也这样显示（误导性报告）。
        updated["graph_rebuild"] = {
            "success": bool(graph_rebuild.get("success")),
            "tables": int(graph_rebuild.get("tables") or 0),
            "relations": int(graph_rebuild.get("relations") or 0),
        }
    if warnings:
        updated["validation_warnings"] = warnings
    if assets:
        # 发布/保存结果里带收编小结，供接口与页面如实告知（收了几条 / 几条因何未收）
        updated["semantic_assets"] = {
            "metrics_created": assets.get("metrics_created") or [],
            "metrics_merged": assets.get("metrics_merged") or [],
            "dimensions_created": assets.get("dimensions_created") or [],
            "dimensions_merged": assets.get("dimensions_merged") or [],
            "blocked": (assets.get("conflicts") or []) + (assets.get("failed") or []),
        }
    # 知识库级联（2026-11-25）：上云文档是检索主路（不再另建向量索引）。此前只有手动
    # 端点和 is_active=0 的对账作业会推，本体/字典改完知识库仍是旧口径（联耀业务本体
    # 曾滞后 7 天 → knowledge_search 长期 doc_stale，模型只能回退 get_metrics）。
    # 异步推、失败落水位线（adh_ontology_kb_sync_state）可查，不回滚已保存正文。
    if model["status"] == "active":
        _trigger_kb_sync(model_id)
    return updated


def set_model_kb(model_id: int, kb_id: Optional[int]) -> dict:
    """【已退役】单值选库入口。请改用 ``set_model_kb_targets``（模型级多选同步目标）。

    历史：2026-11 曾以「业务本体与 AS-BOT 系统本体共用全局 sync_ontology 知识库」为理由
    废除 per-model 选库；**2026-12-24 需求反馈推翻了该理由**：用户要求同步目标可配置多选
    （发布后自动同步多个知识库，未来还要更细分）。因此能力已由新函数
    ``set_model_kb_targets(model_id, kb_ids)`` 以「清单（空=默认路由）」的新口径恢复。
    本函数保留为退役入口并显式 raise，防止旧调用方静默回退到单值语义；
    存量 ``kb_id`` 列继续冻结，仅作审计追溯。
    """
    raise ValueError(
        "单值选库入口已退役：请改用 set_model_kb_targets 设置模型级多选同步目标"
        "（kb_ids 为空表示沿用默认同步目标）")


def set_model_kb_targets(model_id: int, kb_ids: Optional[list]) -> dict:
    """设置模型级同步目标知识库清单（多选；空/None = 清空绑定，沿用全局默认路由）。

    为什么新函数：单值 ``set_model_kb`` 的退役理由已被本需求推翻（2026-12-24），但旧入口
    不复活（防止旧调用方静默回退到单值语义）；新口径「清单 + 空=默认」由本函数承担。

    校验（宁缺勿错，不静默丢弃）：
      · 每个 id 必须是可用目标：qmind + active + 有真实 notebook；
      · 含不可用项 → 显式报错并回库名与原因（不静默筛掉，也不静默换库）。
    级联：生效模型目标变更后异步重推到新目标，并从被移除的旧库下线同名文档
    （失败落水位线/日志，不回滚配置）；同步失败由徽章/水位线可查。
    """
    import threading

    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    raw = [] if kb_ids is None else kb_ids
    if not isinstance(raw, list):
        raise ValueError("kb_ids 需为数组（空数组表示清空绑定，沿用默认同步目标）")

    from backend.modules.catalog.services.ontology_kb_sync import (
        _resolve_kb_id_targets, resolve_kb_target,
    )

    new_ids: list[int] = []
    invalid: list[str] = []
    for x in raw:
        try:
            kid = int(x)
        except (TypeError, ValueError):
            raise ValueError(f"kb_ids 含非法项：{x!r}")
        if kid <= 0:
            raise ValueError(f"kb_ids 含非法项：{x!r}")
        if kid in new_ids:
            continue
        if resolve_kb_target(kid):
            new_ids.append(kid)
            continue
        _, unavailable = _resolve_kb_id_targets([kid])
        u = unavailable[0] if unavailable else {
            "name": f"知识库(id={kid})", "reason": "目标库不可用"}
        invalid.append(f"{u['name']}（{u['reason']}）")
    if invalid:
        raise ValueError("同步目标知识库不可用：" + "、".join(invalid))

    old_ids = _parse_kb_ids(model.get("kb_ids"))
    removed_ids = [k for k in old_ids if k not in new_ids]
    payload = json.dumps(new_ids, ensure_ascii=False) if new_ids else None
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE adh_ontology_models SET kb_ids = %s, updated_at = %s WHERE id = %s",
                (payload, _now(), model_id),
            )
        conn.commit()

    updated = get_model(model_id) or {}
    target_names: list[str] = []
    if new_ids:
        try:
            from backend.modules.catalog.services.ontology_kb_sync import (
                sync_targets_for_model,
            )
            target_names = [t.get("name") or str(t.get("id"))
                            for t in sync_targets_for_model(updated)]
        except Exception as e:  # noqa: BLE001 — 名称回显失败不影响已保存配置
            logger.warning("[Ontology] model %s 同步目标名称回显失败: %s", model_id, e)

    # 目标变更级联（异步，不阻塞保存）：从被移除的旧库下线文档 + 重推到当前目标。
    # 仅生效模型有上云文档；失败不回滚配置，水位线/服务端日志可查（no-silent-degradation）。
    if str(model.get("status") or "") == "active" and (removed_ids or new_ids):
        name = str(model.get("name") or f"model-{model_id}")

        def _cascade_targets() -> None:
            try:
                if removed_ids:
                    from backend.modules.catalog.services.ontology_kb_sync import (
                        _remove_from_targets,
                    )
                    old_targets = [kb for kb in (resolve_kb_target(k) for k in removed_ids) if kb]
                    if old_targets:
                        _remove_from_targets(name, old_targets, model_id=int(model_id or 0))
            except Exception as e:  # noqa: BLE001
                logger.warning("[Ontology] model %s 旧同步目标下线失败: %s", model_id, e)
            try:
                from backend.modules.catalog.services.ontology_kb_sync import sync_model_to_qmind
                sync_model_to_qmind(model_id)
            except Exception as e:  # noqa: BLE001
                logger.error("[Ontology] model %s 改目标后重推失败: %s", model_id, e)

        threading.Thread(target=_cascade_targets, daemon=True,
                         name=f"onto-kb-retarget-{model_id}").start()

    return {
        "success": True,
        "model_id": model_id,
        "kb_ids": new_ids,
        "mode": "explicit" if new_ids else "default",
        "target_names": target_names,
        "removed_kb_ids": removed_ids,
    }


def _expand_objects(doc: dict, model_id: int, datasource_id: int, kind: str = "") -> int:
    """把 canonical doc 的对象展开写入 adh_ontology_objects（幂等：先清本模型再插）。

    kind 决定互斥域（见下）；不传时退回 doc.kind / 旧口径。
    返回写入对象数。activate 与激活态编辑保存共用。
    """
    # 读取边界字段名归一（幂等）：存量 doc 用旧名 object_key/name，不归一会把
    # 展开行的 object_key/display_name 写成**空串**（对象检索/图谱/预览全部拿不到对象）。
    # save_draft 路径已归一过一次，这里兼顾“只激活不重存”的存量模型。
    normalize_object_field_aliases(doc)
    objects = doc.get("objects") or []
    records = []
    kind = str(kind or doc.get("kind") or "")
    for i, obj in enumerate(objects):
        records.append({
            "id": _gen_id() + i,
            "model_id": model_id,
            "datasource_id": datasource_id,
            "object_key": obj.get("key", ""),
            "display_name": obj.get("display_name", obj.get("key", "")),
            "aliases": ", ".join(obj.get("aliases") or []),
            "description": (obj.get("description") or "")[:1000],
            "md_section": _object_md(obj),
            "is_active": 1,
            "embedding": _placeholder_embedding(),
        })
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            # 下线互斥域内其它模型对象 + 清理本模型旧对象（重激活/重保存幂等）。
            # 互斥域（WS0 解除 business kind 级单例后）：
            # - system：平台元数据层，仍 kind 级单例 → 同 kind 其它模型对象下线；
            # - business：多业务本体并存，只清**同一身份 (name+datasource_id)** 的旧版本对象，
            #   绝不跨业务本体互删（否则合并 source→business 会击穿既有本体的对象）；
            # - 其余（过渡期残留 source）：按 datasource_id 同源互斥。
            if kind == "system":
                cur.execute(
                    "DELETE FROM adh_ontology_objects WHERE model_id IN "
                    "(SELECT id FROM adh_ontology_models WHERE kind = 'system' AND id != %s)",
                    (model_id,),
                )
            elif kind == "business":
                cur.execute(
                    "SELECT name FROM adh_ontology_models WHERE id = %s", (model_id,))
                self_name = (cur.fetchone() or {}).get("name")
                cur.execute(
                    "DELETE FROM adh_ontology_objects WHERE model_id IN "
                    "(SELECT id FROM adh_ontology_models WHERE kind = 'business' "
                    "AND name = %s AND datasource_id = %s AND id != %s)",
                    (self_name, datasource_id, model_id),
                )
            else:
                cur.execute(
                    "DELETE FROM adh_ontology_objects WHERE datasource_id = %s AND model_id != %s",
                    (datasource_id, model_id),
                )
            cur.execute(
                "DELETE FROM adh_ontology_objects WHERE model_id = %s",
                (model_id,),
            )
            for rec in records:
                cols = ", ".join(f"`{k}`" for k in rec.keys())
                placeholders = ", ".join(["%s"] * len(rec))
                cur.execute(
                    f"INSERT INTO adh_ontology_objects ({cols}) VALUES ({placeholders})",
                    list(rec.values()),
                )
        conn.commit()
    return len(records)


def _enum_item_to_label(item: str) -> tuple[str, str] | None:
    """把本体 enum 项("3=UPLOAD（已上传）"/"0:否")解析为 (code, 业务标签)。

    括号内有中文 → 取中文作标签(可读性优先); 否则用等号右侧原文。
    """
    import re
    s = str(item or "").strip()
    if not s:
        return None
    mm = re.match(r"^(\w+)\s*[=:：]\s*(.+)$", s)
    if not mm:
        return None
    code, rest = mm.group(1), mm.group(2).strip()
    cn = re.search(r"[（(]([^（）()]*[\u4e00-\u9fff][^（）()]*)[）)]", rest)
    if cn:
        label = cn.group(1).strip()
    else:
        label = re.sub(r"[（(].*?[）)]", "", rest).strip() or rest
    return code, label


def sync_enums_to_dimensions(doc: dict, datasource_id: int,
                            table_of_object: Optional[dict] = None) -> dict:
    """把本体对象属性的 enum/中文名沉定进语义维度字典。

    回写目标(adh_dimensions, 按 target_table+target_column 命中):
    - properties[].enum → value_labels {code: label}
    - properties[].name(英文属性名)/description(业务名) → aliases
    已有人工 value_labels 与本体冲突时不覆盖, 只记日志。
    字典中无维度行的枚举属性 → 不自动建维度, 列入 gaps 供人工决策。

    `table`(带点 column 归属的物理表) 不得用 `split(".", 1)` 猜（历史缺陷：SLS 嵌套列
    `view.url` 被当成 `表=view / 列=url`，永远匹配不到字典行，enum/别名联动静默空转）：
    以对象物理表(`table_of_object`，来自部署绑定层)为前缀限定，按候选 (表,列) 存
    在性命中（口径收口在 physical_ref.dim_lookup_candidates）。

    **裸列名(`user_type`)不是“没有列引用”**：它表示“该列属于本对象主表”。历史缺陷是
    这里 `if "." not in col_ref: continue` 把它们整体跳过 —— 这批属性的 enum/中文名
    从未同步进字典，于是跨对象维度按业务名解析时字典查不到（无 value_labels），
    落到物理列分支，把 `user_type` 的 1/2/3 裸码直接输出给用户（2026-11-26 联耀模型实测）。
    统一交给 `dim_lookup_candidates(col_ref, obj_table)` 用主表补前缀；主表也定位不到时
    记入 `unresolved_props` 并 warning（不静默丢）。
    """
    updated, conflicts, gaps, unresolved = 0, [], [], []
    tables = {str(k): str(v) for k, v in (table_of_object or {}).items()}
    # 同一列可能被多对象引用: 合并后再写
    by_col: dict[tuple[str, str], dict] = {}
    for obj in doc.get("objects") or []:
        obj_table = (str(obj.get("primary_table") or "").strip()
                     or tables.get(str(obj.get("key") or ""), ""))
        for p in obj.get("properties") or obj.get("attributes") or []:
            col_ref = str(p.get("column") or "").strip()
            if not col_ref:
                continue
            cands = [c for c in _physical_ref.dim_lookup_candidates(col_ref, obj_table)
                     if c[0] and c[1]]
            if not cands:
                if p.get("enum"):
                    unresolved.append(f"{obj.get('key')}.{p.get('name')}({col_ref})")
                continue
            entry_owner = by_col.get(cands[0])
            if entry_owner is None:
                # 首次定位：以首选候选建条目（同一列多写法共享同一 entry，后续对象命中
                # 同一候选时合并）
                entry = by_col.setdefault(
                    cands[0], {"labels": {}, "aliases": set(), "candidates": cands})
            else:
                entry = entry_owner
                for c in cands:
                    if c not in entry["candidates"]:
                        entry["candidates"].append(c)
            for code, label in enum_pairs(p.get("enum")):
                entry["labels"][code] = label
            _bare = _physical_ref.bare_column(col_ref)
            _skip = {col_ref, _bare, _bare.rpartition(".")[2]}
            for a in (p.get("name"), p.get("description")):
                a = str(a or "").strip()
                if not a or a in _skip:
                    continue
                entry["aliases"].add(a)
        # 对象级别名不进列, 只收属性
    if not by_col:
        if unresolved:
            logger.warning("[ontology] 有枚举的属性定位不到物理列（缺主表/部署绑定），"
                           "枚举未同步进字典: %s", unresolved)
        return {"updated": 0, "conflicts": [], "gaps": [], "unresolved_props": unresolved}

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            for (_t0, _c0), entry in by_col.items():
                rows: list = []
                hit: tuple[str, str] | None = None
                for cand in entry["candidates"]:
                    cur.execute(
                        "SELECT id, name, aliases, value_labels, description "
                        "FROM adh_dimensions "
                        "WHERE is_active = 1 AND target_table = %s AND target_column = %s",
                        (cand[0], cand[1]),
                    )
                    rows = cur.fetchall() or []
                    if rows:
                        hit = cand
                        break
                if not rows:
                    if entry["labels"]:
                        gaps.append({"table": _t0, "column": _c0,
                                     "enum_size": len(entry["labels"])})
                    continue
                if hit != (_t0, _c0):
                    logger.info("[ontology] enum→dims 列引用 %r 按字典行实际登记定位到 "
                                "%s.%s", _c0, hit[0], hit[1])
                for d in rows:
                    # -- value_labels 合并(人工非空优先)
                    old_labels = d.get("value_labels")
                    if isinstance(old_labels, (str, bytes)):
                        try:
                            old_labels = json.loads(old_labels)
                        except (ValueError, TypeError):
                            old_labels = None
                    new_labels = dict(entry["labels"])
                    if isinstance(old_labels, dict) and old_labels:
                        diff = {k: v for k, v in new_labels.items()
                                if k in old_labels and old_labels[k] != v}
                        if diff:
                            conflicts.append({"dimension_id": d["id"], "diff": diff})
                        new_labels = {**new_labels, **old_labels}  # 人工值覆盖本体值
                    if new_labels == (old_labels or {}):
                        labels_sql = None
                    else:
                        labels_sql = json.dumps(new_labels, ensure_ascii=False)
                    # -- aliases 追加合并
                    old_alias = d.get("aliases")
                    if isinstance(old_alias, (str, bytes)):
                        try:
                            old_alias = json.loads(old_alias)
                        except (ValueError, TypeError):
                            old_alias = None
                    old_alias = list(old_alias or [])
                    # 与维度名同义的别名不收录(如 名称"案例状态" vs 别名"案例状态（核心状态机）")
                    def _trivial(x: str) -> bool:
                        y = re.sub(r"[（(].*?[）)]", "", str(x)).strip()
                        return y == d["name"] or str(x).strip() == d["name"]
                    merged_alias = sorted({str(x) for x in old_alias
                                           if not _trivial(x)} | {a for a in entry["aliases"]
                                                                   if not _trivial(a)})
                    alias_sql = None
                    if merged_alias != old_alias:
                        alias_sql = json.dumps(merged_alias, ensure_ascii=False)
                    if labels_sql is None and alias_sql is None:
                        continue
                    sets, params = [], []
                    if labels_sql is not None:
                        sets.append("value_labels = %s"); params.append(labels_sql)
                    if alias_sql is not None:
                        sets.append("aliases = %s"); params.append(alias_sql)
                    sets.append("updated_at = %s"); params.append(_now())
                    cur.execute(
                        f"UPDATE adh_dimensions SET {', '.join(sets)} WHERE id = %s",
                        params + [d["id"]],
                    )
                    updated += 1
        conn.commit()

    if conflicts:
        logger.warning("[ontology] enum→dims 冲突(保留人工标签): %s", conflicts)
    if gaps:
        logger.info("[ontology] 有枚举语义但字典缺维度行: %s", gaps)
    if unresolved:
        logger.warning("[ontology] 有枚举的属性定位不到物理列（缺主表/部署绑定），"
                       "枚举未同步进字典: %s", unresolved)
    logger.info("[ontology] sync_enums_to_dimensions: updated=%d conflicts=%d gaps=%d "
                "unresolved=%d", updated, len(conflicts), len(gaps), len(unresolved))
    return {"updated": updated, "conflicts": conflicts, "gaps": gaps,
            "unresolved_props": unresolved}


def _table_of_object(model_id: int, datasource_id: int) -> dict:
    """对象 key → 物理表（部署绑定层）。

    本体 doc 不再携带物理绑定（v0.5 B6b），但带点列名的身份裁决需要它
    （`view.url` 在表 `logstore-rum` 上是列名本体，不是「表=view」）。
    查不到返回空 dict，由调用方走「未验证」口径（不拿猜值写字典）。
    """
    try:
        from backend.modules.catalog.services import ontology_yaml_import as _yimp
        return _yimp.object_physical_tables(datasource_id=datasource_id,
                                           model_id=model_id)
    except Exception as e:  # noqa: BLE001 — 绑定层不可用不影响保存主链路
        logger.warning("[ontology] 对象物理表映射加载失败 model=%s: %s", model_id, e)
        return {}


def _sync_active_model(doc: dict, model_id: int, datasource_id: int) -> dict:
    """激活态编辑保存时的联动刷新：重展开对象 → 部署绑定对账 → 内嵌绑定回填 → enum→字典联动。

    分工口径（doc 与部署绑定层各管一段，互不覆盖）：
    - doc = 业务契约 + **形状声明**（对象挂哪张表 / 走哪个查询数据集，即建模页
      「编辑对象 → 绑定物理表」写进去的东西）；
    - `adh_ontology_bindings` = **部署事实**（列映射/护栏/数据产品身份），由
      `ontology_yaml_import.reconcile_deploy_bindings` 按 doc 声明幂等对账，
      作用域只到模型自有源（跨站部署行与别的源的行不碰）；
    - 对象展开行的 execution_binding 内嵌列是绑定行的派生投影（_backfill 回填，不写回）。
    历史断链（用户报「页面发布完还是未绑定物理表」的根因）：B6b 把物理绑定移出 doc 后，
    登记口只留在 import-yaml 与离线脚本上，建模页的保存/发布级联什么都不写 ——
    页面文案承诺"发布后在部署绑定层登记物理表"，实际没有任何路径去登记。
    系统本体不在此登记：它随项目版本发布、绑定行由迁移脚本维护，页面级联不得改写。
    图谱重建不在此处触发：需等 save_draft 将最新 json_content 落库后再调，
    否则 _merge_ontology_models 会读到旧内容，使图谱滞后一次保存。
    """
    from backend.modules.catalog.services import ontology_yaml_import as _yimp

    ds_name = _yimp._datasource_name_by_id(datasource_id)
    if ds_name:
        doc["datasource_name"] = ds_name
    kind = str(doc.get("kind") or "")
    _expand_objects(doc, model_id, datasource_id, kind=kind)
    binding_stats: dict = {}
    if kind != "system":
        binding_stats = _yimp.reconcile_deploy_bindings(doc, model_id, datasource_id)
    # 回填必须在对账之后：新登记的绑定行要立刻反映到对象展开行的内嵌投影
    _backfill_execution_binding(model_id)
    # 语义资产收编不在本函数里做：字典写入口要按“归属对象已登记的物理列”校验口径，
    # 而正文要到 save_draft 后面的写窗口才落库——在这里跑会拿保存前的旧正文判定，
    # 用户刚补的度量属性看不见 → 好口径被误拒（实测踩过）。口径收编见 save_draft。
    # 本体 enum/属性中文名 → 语义维度字典(别名与枚举标签的唯一联动点，各 kind 统一)
    sync_enums_to_dimensions(doc, datasource_id, _table_of_object(model_id, datasource_id))
    return binding_stats


def _strip_execution_bindings(doc: dict) -> int:
    """剥离 doc.objects[].execution_binding（v0.5 B6b：物理绑定唯一在部署绑定层）。"""
    n = 0
    for o in doc.get("objects") or []:
        if "execution_binding" in (o or {}):
            o.pop("execution_binding", None)
            n += 1
    return n


def _backfill_execution_binding(model_id: int) -> int:
    """对象展开行 execution_binding 内嵌列从部署绑定行回填（派生投影）。

    事实源唯一是 adh_ontology_bindings；内嵌列仅供检索/展示与
    binding_resolver Level 2 兑底，不参与写回。
    """
    import json as _json
    from backend.common.db.metadata_db import get_metadata_conn

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT object_key, product_ref, physical_table, column_map, bind_kind, "
                "query_mode, sync_state, dataset_ref FROM adh_ontology_bindings "
                "WHERE model_id = %s AND status = 'active'", (model_id,))
            rows = cur.fetchall() or []
        agg: dict[str, dict] = {}
        for r in rows:
            key = str(r["object_key"])
            cm = r.get("column_map")
            if isinstance(cm, str):
                try:
                    cm = _json.loads(cm or "{}")
                except ValueError:
                    cm = {}
            eb = {
                "product_ref": str(r.get("product_ref") or ""),
                "physical_table": str(r.get("physical_table") or ""),
                "column_map": cm or {},
                "bind_kind": str(r.get("bind_kind") or ""),
                "query_mode": str(r.get("query_mode") or ""),
                "sync_state": str(r.get("sync_state") or ""),
                "dataset_ref": str(r.get("dataset_ref") or ""),
            }
            if key not in agg or (not agg[key].get("product_ref") and eb["product_ref"]):
                agg[key] = eb
        with conn.cursor() as cur:
            for key, eb in agg.items():
                cur.execute(
                    "UPDATE adh_ontology_objects SET execution_binding = %s "
                    "WHERE model_id = %s AND object_key = %s AND is_active = 1",
                    (_json.dumps(eb, ensure_ascii=False), model_id, key))
        conn.commit()
    return len(agg)


def find_unregistered_tables(doc: dict) -> list:
    """检查本体对象的来源表是否已登记为数据产品（本体只绑数据产品）。

    返回未登记的 `datasource.table` 清单（空 = 全部已登记）。

    为什么要强制：本体对象绑在「数据源连接 + 裸物理表名」上，回答不了
    谁产出/列变了谁负责/能否被引用。数据产品是这些表的治理身份，
    绑了产品才有契约与责任归属。存量已批量认领（本地运维脚本
    `ops/claim_ontology_tables_as_products.py`，该目录不随仓库分发），故开硬阻断不会误伤。

    登记入口只有 REST：`POST /api/catalog/data-products/`（管理员）——平台暂无数据产品页，
    报错文案不得指向界面路径或不分发的脚本路径（那是走不通的死引导）。

    匹配口径：优先 `datasource_name + physical_table`；doc 无 datasource_name 时
    退回只按 physical_table（宽松匹配）。已知口径风险：该宽松档被 activate 当硬阻断用，
    且跨源同名表会被别源产品行顶包而假通过（待收：用模型行 datasource_id 反查名）。
    """
    objects = doc.get("objects") or []
    ds_name = str(doc.get("datasource_name") or "").strip()
    # 系统本体（kind='system'）描述平台自身的元数据表（adh_*），它们不是、也不该被登记为
    # 数据产品——数据产品是业务数据对外提供的契约。若一并套用本门禁，系统本体永远激活不了
    # （save_draft 告警 + activate 硬阻断），而它本来就不面向业务取数。
    if str(doc.get("kind") or "").strip() == "system":
        return []
    pairs: list = []
    for o in objects:
        t = str(o.get("primary_table") or "").strip()
        if t:
            pairs.append((ds_name, t))
    if not pairs:
        return []
    uniq = sorted(set(pairs))
    # 走 data_product_service.find_by_table 作为**唯一查询口径**，不另造判断
    from backend.modules.catalog.services import data_product_service as dps
    missing: list = []
    for ds, table in uniq:
        if not dps.find_by_table(ds, table):
            missing.append(f"{ds + '.' if ds else ''}{table}")
    return missing


def find_orphan_dict_bindings(doc: dict) -> list[str]:
    """检查指标/维度字典的悬空绑定, 返回孤儿清单(空 = 干净)。

    范围: 生效字典行中 target_table 属于本模型对象 primary_table 且 bound_object_key 非空的行;
    bound_object_key 不再指向模型内任何对象 key/别名即孤儿(字符串松耦合的级联校验)。
    比较不区分大小写(与 MySQL utf8mb4_0900_ai_ci 行为对齐)。
    """
    objects = doc.get("objects") or []
    keys_norm = {str(o.get("key") or "").strip().lower() for o in objects} - {""}
    keys_norm |= {str(a).strip().lower() for o in objects for a in (o.get("aliases") or [])}
    tables = {str(o.get("primary_table") or "").strip() for o in objects} - {""}
    orphans: list[str] = []
    if not tables:
        # 业务本体/路由索引层对象无主表：走全局孤儿口径（见 _orphan_dict_bindings_global）
        return _orphan_dict_bindings_global(doc)
    placeholders = ", ".join(["%s"] * len(tables))
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            for tbl in ("adh_metrics", "adh_dimensions"):
                try:
                    cur.execute(
                        f"SELECT name, bound_object_key FROM {tbl} "
                        f"WHERE is_active = 1 AND bound_object_key IS NOT NULL "
                        f"  AND bound_object_key != '' AND target_table IN ({placeholders})",
                        tuple(tables),
                    )
                    for r in cur.fetchall():
                        if str(r["bound_object_key"]).strip().lower() not in keys_norm:
                            orphans.append(
                                f"{tbl}:{r.get('name')} → {r['bound_object_key']}")
                except Exception:
                    conn.rollback()  # 旧库无该列/表: 跳过不致命
    return orphans


def _orphan_dict_bindings_global(doc: dict) -> list[str]:
    """无主表模型（业务本体/路由索引层）的字典孤儿检查（全局口径）。

    业务对象没有 primary_table，按 target_table 圈不出“本模型的字典行”——
    改为全局口径：生效字典行的 bound_object_key 不在**任何 active 模型**
    对象 key/别名集合内即孤儿（bound_object_key 字符串松耦合，悬空必须显式
    暴露，§4 宁阻断勿悬空；报出的孤儿即使属别的模型也一并列出）。
    """
    objects = doc.get("objects") or []
    all_keys: set = {
        str(o.get("key") or "").strip().lower() for o in objects} - {""}
    all_keys |= {str(a).strip().lower() for o in objects for a in (o.get("aliases") or [])}
    orphans: list[str] = []
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT json_content FROM adh_ontology_models WHERE status = 'active'")
            for r in cur.fetchall():
                try:
                    d = json.loads(r.get("json_content") or "{}")
                except (ValueError, TypeError):
                    continue
                for o in (d.get("objects") or []):
                    all_keys.add(str(o.get("key") or "").strip().lower())
                    all_keys |= {str(a).strip().lower() for a in (o.get("aliases") or [])}
            for tbl in ("adh_metrics", "adh_dimensions"):
                try:
                    cur.execute(
                        f"SELECT name, bound_object_key FROM {tbl} "
                        f"WHERE is_active = 1 AND bound_object_key IS NOT NULL "
                        f"  AND bound_object_key != ''")
                    for r in cur.fetchall():
                        if str(r["bound_object_key"]).strip().lower() not in all_keys:
                            orphans.append(
                                f"{tbl}:{r.get('name')} → {r['bound_object_key']}")
                except Exception:
                    conn.rollback()  # 旧库无该列/表: 跳过不致命
    return orphans


# ═══════════════════════════════════════════════════════════════════
# M2/M3/M4 建模位校验（行为/规则/场景）—— 引用一致性 + 建模规范
# ═══════════════════════════════════════════════════════════════════
# 五层口径: M1 对象 / M2 行为(objects[].actions[]) / M3 规则(rules[]) /
#           M4 场景(scenarios[]) / M_Metric 指标。三层全部是 canonical 内嵌声明，
#           AS_BOT 动作注册与角色动作矩阵是其派生投影（单一可编辑源，§1）。
# 校验口径与字典孤儿引用同款（§4 宁阻断勿悬空）：
#   引用悬空/结构非法 = error → save_draft 告警、activate 硬阻断；
#   建模建议项（写动作缺风险声明等）= warn → 只报告，不阻断。

RULE_TYPES = {"permission", "metric_constraint", "business_constraint", "quality"}
PERMISSION_LEVELS = {"allow", "require_approval", "deny"}
ACTION_RISKS = {"low", "medium", "high"}

#: 动作性质（用户 2026-12-07 拍板）：分域只落在**动作级** nature 上，不按模型 kind 分——
#: 同一个业务本体里可以既有静态过程描述、又有未来经 MCP 接进来的可执行动作。
#:   static  = 静态描述：说明对象属性 / 业务过程，不对应任何可执行能力，AI 不可执行；
#:   dynamic = 动态描述：对应真实可执行能力（平台工具 / 未来 MCP 业务系统），AI 或人可执行。
#: 性质必填，缺省即 error：不声明就无从判断这个动作能不能被执行（渲染与裁决都会靠猜）。
ACTION_NATURES = {"static", "dynamic"}

#: 执行契约字段：只允许出现在 dynamic 动作上。static 动作带这些字段 = 「看起来可执行」的假动作，
#: 上云后模型会声称能做/已做（空承诺），保存与激活一律拒。
_EXEC_CONTRACT_FIELDS = (
    "perm_code", "required_perm_codes", "channel", "executor_ref", "qualified_name",
    "tool_name", "input_schema", "output_schema", "params_schema", "idempotency",
    "timeout_ms", "auto_executable", "human_entry_ref", "error_codes", "contract_digest",
)


def _m234_action_keys(doc: dict) -> set:
    """doc 内全部对象级 action key（供规则/场景/状态机引用校验）。"""
    return {
        str(a.get("key") or "").strip()
        for o in (doc.get("objects") or [])
        for a in (o.get("actions") or [])
        if str(a.get("key") or "").strip()
    }


def _m234_rule_keys(doc: dict) -> set:
    """doc 内全部规则 key（供动作/长尾边界引用校验）。"""
    return {
        str(r.get("key") or "").strip()
        for r in (doc.get("rules") or [])
        if str(r.get("key") or "").strip()
    }


def _m234_object_keys(doc: dict) -> set:
    """doc 内全部对象 key（供动作/规则引用校验）。"""
    return {
        str(o.get("key") or "").strip()
        for o in (doc.get("objects") or [])
        if str(o.get("key") or "").strip()
    }


def _check_str_list(value, field: str, owner: str, issues: list, category: str) -> None:
    """人话字符串数组校验（actors / preconditions / notes 等）：要么不写，要么给非空业务名。"""
    if value is None:
        return
    if not isinstance(value, list):
        issues.append({"category": category, "severity": "error", "object": owner,
                       "message": f"{owner} 的 {field} 必须是字符串数组"})
        return
    if any(not str(v or "").strip() for v in value):
        issues.append({"category": category, "severity": "error", "object": owner,
                       "message": f"{owner} 的 {field} 含空项（要么给业务名，要么不写）"})


def _check_refs(value, field: str, owner: str, valid: set, label: str,
                issues: list, category: str, lower: bool = False) -> None:
    """引用一致性校验（§4 宁阻断勿悬空）。lower=True 时与既有 uses_* 一样大小写不敏感。"""
    pool = {str(x).lower() for x in valid} if lower else valid
    for ref in (value or []):
        rk = str(ref or "").strip()
        if not rk:
            continue
        if (rk.lower() if lower else rk) not in pool:
            issues.append({"category": category, "severity": "error", "object": owner,
                           "message": f"{owner} 的 {field} 引用了不存在的{label} {rk!r}（悬空引用）"})


def _iter_state_machines(obj: dict) -> list:
    """归一对象级状态机声明。

    `state_machines[]` 是规范形态（同一对象可有多个相互独立的状态维度，用 dimension 区分）；
    `state_machine`（单维度简写）继续被接受，视为 dimension 为空的那一项。
    """
    out: list = []
    sms = obj.get("state_machines")
    if isinstance(sms, list):
        out.extend([s for s in sms if isinstance(s, dict)])
    sm = obj.get("state_machine")
    if isinstance(sm, dict):
        out.append(sm)
    return out


def _sm_props(sm: dict) -> list:
    """状态机流转的属性业务名清单（归一 `property` / `properties`）。

    `property` 是单属性形态；`properties[]` 是**组合派生**形态——状态由多个属性共同决定
    （如「是否已发布」×「状态」→ 待发布/已发布/已停用），这类状态不是任何单个属性的枚举值，
    所以不能用单属性 enum 值域校验，必须另带 `derivation` 说明组合规则。
    二者同时存在由 validate_state_machines 判 error（两份口径）；此处只做归一，
    供校验 / 上云渲染 / 检索 / 图谱投影共用同一份属性清单，避免各处各读一套。
    """
    out: list = []
    props = sm.get("properties")
    if isinstance(props, list):
        for p in props:
            n = str(p or "").strip()
            if n and n not in out:
                out.append(n)
    single = str(sm.get("property") or "").strip()
    if single and single not in out:
        out.append(single)
    return out


def _sm_is_composite(sm: dict) -> bool:
    """组合派生态：流转状态由多个属性共同决定（不是任何单属性的枚举值）。"""
    return len(_sm_props(sm)) > 1


def _sm_derivation(sm: dict) -> str:
    """组合派生规则（人话，业务名；组合态必填，缺了模型无法把状态名对应到实际数据）。"""
    return str(sm.get("derivation") or "").strip()


def _sm_state_names(sm: dict) -> set:
    """该状态机声明的全部状态业务名：显式 states[].name ∪ transitions 的 from/to。

    显式 states 是必要的：初始态可能没有入边、终态可能没有出边（例如设备「已注销」），
    只看 transitions 会把它们整条丢掉，模型就不知道这个状态存在、也不知道它的含义。
    """
    names: set = set()
    for st in (sm.get("states") or []):
        if isinstance(st, dict):
            n = str(st.get("name") or "").strip()
            if n:
                names.add(n)
    for t in (sm.get("transitions") or []):
        if isinstance(t, dict):
            for f in ("from", "to"):
                v = str(t.get(f) or "").strip()
                if v:
                    names.add(v)
    return names


def _doc_state_names(doc: dict) -> set:
    """doc 内全部对象声明的状态业务名（供规则 governs_states / 长尾边界引用校验）。"""
    out: set = set()
    for o in (doc.get("objects") or []):
        for sm in _iter_state_machines(o):
            out |= _sm_state_names(sm)
    return out


def _renderable_prop_names(obj: dict) -> set:
    """会上云渲染的属性业务名集合（与 `_cloud_object_md` 同口径）。

    无业务名、或业务名照搬物理列名的属性不渲染（护栏 §7：渲染出去就是物理列名泄露），
    所以状态机与 affects 只能引用**会被渲染**的属性，否则上云后引用悬空。
    """
    out: set = set()
    for p in (obj.get("properties") or []):
        if not isinstance(p, dict):
            continue
        biz = str(p.get("name") or "").strip()
        col = str(p.get("column") or "").strip().rsplit(".", 1)[-1]
        if not biz or biz == col:
            continue
        out.add(biz)
    return out


def _prop_enum_labels(obj: dict, prop_name: str) -> set:
    """该属性枚举的**业务标签**集合（`{code: label}` 取 value，list 取元素）。

    状态机的 from/to 一律用业务标签：上云文档只能出人话（护栏 §7），码值不是业务名。
    """
    for p in (obj.get("properties") or []):
        if not isinstance(p, dict) or str(p.get("name") or "").strip() != prop_name:
            continue
        enum = p.get("enum")
        if isinstance(enum, dict):
            return {str(v).strip() for v in enum.values() if str(v).strip()}
        if isinstance(enum, list):
            return {str(v).strip() for v in enum if str(v).strip()}
        return set()
    return set()


def validate_actions(doc: dict, kind: str = "") -> list:
    """M2 行为建模校验，按 nature 分档。返回 issues [{category, severity, message}]。

    - `static`（静态描述）：不要求 risk / requires_approval（那是平台审批语义，业务动作套上去
      是语义污染），且**禁止**携带任何执行契约字段。
    - `dynamic`（动态描述）：保留 risk / requires_approval 口径。
    - kind 交叉约束：系统本体的动作必须全是 dynamic（`capability_runtime` 只消费系统本体契约，
      标 static 等于把能力从契约里摘掉）；其它 kind 当前**禁止** dynamic——业务执行通道尚未接入，
      写 dynamic 就是空承诺（未来经 MCP 对接业务系统时同批放开，并补执行通道与权限码）。
    """
    issues: list = []
    seen: dict = {}          # action_key -> 首次出现的对象（doc 级唯一）
    is_system = str(kind or "").strip().lower() == "system"
    object_keys = _m234_object_keys(doc)
    rule_keys = _m234_rule_keys(doc)
    for o in (doc.get("objects") or []):
        okey = str(o.get("key") or "")
        prop_names = _renderable_prop_names(o)
        for a in (o.get("actions") or []):
            if not isinstance(a, dict):
                issues.append({"category": "action", "severity": "error", "object": okey,
                               "message": f"对象 {okey} 存在非对象结构的行为声明"})
                continue
            akey = str(a.get("key") or "").strip()
            if not akey:
                issues.append({"category": "action", "severity": "error", "object": okey,
                               "message": f"对象 {okey} 存在无 key 的行为声明"})
                continue
            if akey in seen:
                issues.append({"category": "action", "severity": "error", "object": okey,
                               "message": f"行为 key 重复: {akey!r}（{seen[akey]} 与 {okey}）；"
                                          f"动作 key 在本体内必须全局唯一（规则/场景/状态机按它引用）"})
            else:
                seen[akey] = okey
            if not str(a.get("label") or "").strip():
                issues.append({"category": "action", "severity": "warn", "object": okey,
                               "message": f"行为 {akey!r} 缺 label（对外展示名）"})
            nature = str(a.get("nature") or "").strip().lower()
            if nature not in ACTION_NATURES:
                issues.append({"category": "action", "severity": "error", "object": okey,
                               "message": f"行为 {akey!r} 未声明 nature"
                                          f"（{'/'.join(sorted(ACTION_NATURES))}）；"
                                          "不声明性质就无从判断它是否可执行"})
                continue   # 性质不明时不再往下判，避免连带误报
            if is_system and nature != "dynamic":
                issues.append({"category": "action", "severity": "error", "object": okey,
                               "message": f"系统本体的行为 {akey!r} 必须 nature=dynamic"
                                          "（capability_runtime 只消费系统本体契约）"})
            if not is_system and nature == "dynamic":
                issues.append({"category": "action", "severity": "error", "object": okey,
                               "message": f"行为 {akey!r} 声明 nature=dynamic，但当前模型"
                                          f"（kind={kind or '未声明'}）没有业务执行通道；"
                                          "业务可执行动作需经 MCP 对接后同批放开，"
                                          "现在写 dynamic 只会让模型声称能做、实际做不了"})
            if not str(a.get("effect") or "").strip():
                issues.append({"category": "action", "severity": "error", "object": okey,
                               "message": f"行为 {akey!r} 缺 effect（业务后果的人话说明）；"
                                          "模型靠它理解这个动作在业务上意味着什么"})
            risk = str(a.get("risk") or "")
            if risk and risk not in ACTION_RISKS:
                issues.append({"category": "action", "severity": "error", "object": okey,
                               "message": f"行为 {akey!r} 的 risk={risk!r} 不合法"
                                          f"（允许: {'/'.join(sorted(ACTION_RISKS))}）"})
            if nature == "static":
                leaked = [f for f in _EXEC_CONTRACT_FIELDS
                          if a.get(f) not in (None, "", {}, [], 0, False)]
                if leaked:
                    issues.append({"category": "action", "severity": "error", "object": okey,
                                   "message": f"静态行为 {akey!r} 携带执行契约字段 {leaked}；"
                                              "static 不可执行，带这些字段会被当成可执行动作（空承诺）"})
            else:
                ps = a.get("params_schema")
                if ps is not None and not isinstance(ps, dict):
                    issues.append({"category": "action", "severity": "error", "object": okey,
                                   "message": f"行为 {akey!r} 的 params_schema 必须是对象结构"})
                if not a.get("read_only", False):
                    # 写动作必须声明风险级与审批要求——没风险声明的动作无法决定要不要人确认
                    if not risk:
                        issues.append({"category": "action", "severity": "warn", "object": okey,
                                       "message": f"写行为 {akey!r} 未声明 risk，无法确定审批要求"
                                                  f"（高危写动作应 requires_approval=true）"})
                    if not isinstance(a.get("requires_approval"), bool):
                        issues.append({"category": "action", "severity": "warn", "object": okey,
                                       "message": f"写行为 {akey!r} 未声明 requires_approval（true/false）"})
            for ref in (a.get("affects") or []):
                rk = str(ref or "").strip()
                if rk and rk not in prop_names:
                    issues.append({"category": "action", "severity": "error", "object": okey,
                                   "message": f"行为 {akey!r} 的 affects 引用了本对象不存在"
                                              f"（或不会上云）的属性业务名 {rk!r}（悬空引用）"})
            # ── 业务过程语义（static/dynamic 通用）：谁做、前置条件、涉及对象、受哪些规则约束 ──
            # 这些字段回答「这个动作在业务上是怎么发生的」，是模型理解数据变换过程的关键；
            # 缺了它们，模型只能从 effect 一句话推测谁在什么条件下做、会被哪些规则拦住。
            _check_str_list(a.get("actors"), "actors", f"行为 {akey!r}", issues, "action")
            _check_str_list(a.get("preconditions"), "preconditions", f"行为 {akey!r}", issues, "action")
            _check_refs(a.get("related_objects"), "related_objects", f"行为 {akey!r}",
                        object_keys, "对象", issues, "action")
            _check_refs(a.get("rules"), "rules", f"行为 {akey!r}",
                        rule_keys, "规则", issues, "action")
            if nature == "static" and not str(a.get("trigger") or "").strip():
                issues.append({"category": "action", "severity": "warn", "object": okey,
                               "message": f"静态行为 {akey!r} 缺 trigger（业务上何时发生）；"
                                          "static 不可执行，模型只能靠它判断这个业务过程何时出现"})
    return issues


def validate_rules(doc: dict) -> list:
    """M3 规则建模校验（规则=触发条件 / 权限/口径/业务约束/质量）。

    两种形态并存（存量兼容）：
    * ``trigger``（2026-11-28 语义）：规则 = 触发条件，绑到动作/对象/场景，
      ``trigger{on_kind, on, phase}``——悬空引用硬阻断（宁阻断勿悬空）；
    * ``enforcement``（旧形态）：权限/约束语义，按原口径校验。
    """
    issues: list = []
    action_keys = _m234_action_keys(doc)
    object_keys = {str(o.get("key") or "") for o in (doc.get("objects") or [])}
    scenario_keys = {str(s.get("key") or "") for s in (doc.get("scenarios") or [])}
    state_names = _doc_state_names(doc)
    seen: set = set()
    for r in (doc.get("rules") or []):
        rkey = str(r.get("key") or "").strip()
        if not rkey:
            issues.append({"category": "rule", "severity": "error", "object": "",
                           "message": "存在无 key 的规则声明"})
            continue
        if rkey in seen:
            issues.append({"category": "rule", "severity": "error", "object": rkey,
                           "message": f"规则 key 重复: {rkey!r}"})
        seen.add(rkey)
        rtype = str(r.get("type") or "")
        if rtype not in RULE_TYPES:
            issues.append({"category": "rule", "severity": "error", "object": rkey,
                           "message": f"规则 {rkey!r} 的 type={rtype!r} 不合法"
                                      f"（允许: {'/'.join(sorted(RULE_TYPES))}）"})
            continue
        if not str(r.get("statement") or "").strip():
            issues.append({"category": "rule", "severity": "warn", "object": rkey,
                           "message": f"规则 {rkey!r} 缺 statement（可解释给用户的人话）"})
        # ── 规则的业务语义落点（两种形态通用）：管哪些状态、管哪些动作、涉及哪些对象 ──
        # governs_* 是「规则 → 状态/动作」的反向索引：模型问「这个状态受什么约束」时，
        # 只有 trigger.on 是不够的（那是「规则什么时候触发」，不是「规则管哪片业务」）。
        cat = r.get("category")
        if cat is not None and not str(cat).strip():
            issues.append({"category": "rule", "severity": "error", "object": rkey,
                           "message": f"规则 {rkey!r} 的 category 为空（要么给业务分类，要么不写）"})
        _check_refs(r.get("governs_states"), "governs_states", f"规则 {rkey!r}",
                    state_names, "状态", issues, "rule")
        _check_refs(r.get("governs_actions"), "governs_actions", f"规则 {rkey!r}",
                    action_keys, "行为", issues, "rule")
        _check_refs(r.get("related_objects"), "related_objects", f"规则 {rkey!r}",
                    object_keys, "对象", issues, "rule")
        trig = r.get("trigger")
        if isinstance(trig, dict):
            # 新语义：规则 = 触发条件，必须精确绑到存在的动作/对象/场景
            on_kind = str(trig.get("on_kind") or "")
            phase = str(trig.get("phase") or "")
            on = trig.get("on")
            ons = [str(x) for x in on] if isinstance(on, (list, tuple)) else [str(on)] if on else []
            if on_kind not in ("action", "object", "scenario"):
                issues.append({"category": "rule", "severity": "error", "object": rkey,
                               "message": f"规则 {rkey!r} 的 trigger.on_kind={on_kind!r} 不合法"
                                          "（允许: action/object/scenario）"})
            if phase not in ("before", "after", "when", "invariant"):
                issues.append({"category": "rule", "severity": "error", "object": rkey,
                               "message": f"规则 {rkey!r} 的 trigger.phase={phase!r} 不合法"
                                          "（允许: before/after/when/invariant）"})
            if not ons:
                issues.append({"category": "rule", "severity": "error", "object": rkey,
                               "message": f"规则 {rkey!r} 未绑定任何对象/动作/场景（触发条件必须有落点）"})
            pool = {"action": action_keys, "object": object_keys,
                    "scenario": scenario_keys}.get(on_kind, set())
            for t in ons:
                if t not in pool:
                    issues.append({"category": "rule", "severity": "error", "object": rkey,
                                   "message": f"规则 {rkey!r} 绑定的{on_kind} {t!r} 不存在（悬空引用）"})
            continue
        enf = r.get("enforcement")
        if not isinstance(enf, dict):
            issues.append({"category": "rule", "severity": "error", "object": rkey,
                           "message": f"规则 {rkey!r} 缺 trigger/enforcement（触发条件或执行语义，投影/裁决的依据）"})
            continue
        if rtype == "permission":
            level = str(enf.get("level") or "")
            if level not in PERMISSION_LEVELS:
                issues.append({"category": "rule", "severity": "error", "object": rkey,
                               "message": f"权限规则 {rkey!r} 的 level={level!r} 不合法"
                                          f"（允许: {'/'.join(sorted(PERMISSION_LEVELS))}）"})
            if not str(enf.get("subject") or "").strip():
                issues.append({"category": "rule", "severity": "error", "object": rkey,
                               "message": f"权限规则 {rkey!r} 缺 subject（授权给谁，如 role:admin）"})
            act = str(enf.get("action") or "").strip()
            if not act:
                issues.append({"category": "rule", "severity": "error", "object": rkey,
                               "message": f"权限规则 {rkey!r} 缺 action（授权哪个行为，key 或 *）"})
            elif act != "*" and act not in action_keys:
                # 引用一致性（§4）：授权指向不存在的行为 = 悬空，宁阻断勿悬空
                issues.append({"category": "rule", "severity": "error", "object": rkey,
                               "message": f"权限规则 {rkey!r} 指向不存在的行为 {act!r}"})
    return issues


def _flow_issues(s: dict, skey: str, action_keys: set, rule_keys: set,
                  principle_keys: set) -> list:
    """场景任务流（`scenarios[].flow`）通用校验，与系统本体 `_flow_errors` 同口径（§10.3）。

    flow 是「串联」层而非平铺清单：步序必须连续、动作/规则门必须可解析且已列入 uses_*
    （两套清单必然漂移）、consumes 必须由更早步骤的 produces 提供（断了就不是串联）。
    业务本体同样适用——flow 会上云渲染，未校验的 flow 等于把悬空引用写进知识库。
    步骤不校验 perm_code/channel：二者由系统本体 `_attach_flow_bindings` 从
    `ACTION_PERM_CODES` 派生，业务本体的 static 动作没有执行契约，本就不该有。
    """
    issues: list = []
    flow = s.get("flow")
    if flow is None:
        return issues
    if not isinstance(flow, list) or not flow:
        issues.append({"category": "flow", "severity": "error", "object": skey,
                       "message": f"场景 {skey!r} 的 flow 必须是非空数组（无步骤请直接不写 flow）"})
        return issues
    uses_actions = {str(x).strip().lower() for x in (s.get("uses_actions") or [])}
    uses_rules = {str(x).strip().lower() for x in (s.get("uses_rules") or [])}
    uses_principles = {str(x).strip().lower() for x in (s.get("uses_principles") or [])}
    orders: list = []
    produced: set = set()
    for i, st in enumerate(flow, start=1):
        if not isinstance(st, dict):
            issues.append({"category": "flow", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 flow 第 {i} 步不是对象结构"})
            continue
        action = str(st.get("action") or "").strip()
        if not action:
            issues.append({"category": "flow", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 flow 第 {i} 步缺 action"})
        elif action.lower() not in action_keys:
            issues.append({"category": "flow", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 flow 第 {i} 步引用了不存在的行为 {action!r}（悬空引用）"})
        elif action.lower() not in uses_actions:
            issues.append({"category": "flow", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 flow 第 {i} 步动作 {action!r} 未列在 uses_actions"
                                      "（两套清单会漂移，图谱/检索按 uses_actions 走）"})
        if not str(st.get("purpose") or "").strip():
            issues.append({"category": "flow", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 flow 第 {i} 步缺 purpose（用户要看到的这步在做什么）"})
        raw = st.get("order")
        try:
            orders.append(int(raw if raw is not None else i))
        except (TypeError, ValueError):
            issues.append({"category": "flow", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 flow 第 {i} 步 order={raw!r} 非整数"})
        for pk in (st.get("gated_by_principles") or []):
            pkk = str(pk or "").strip().lower()
            if pkk and pkk not in principle_keys:
                issues.append({"category": "flow", "severity": "error", "object": skey,
                               "message": f"场景 {skey!r} 的 flow 第 {i} 步 gated_by_principles "
                                          f"引用了不存在的权限原则 {pk!r}（悬空引用）"})
            elif pkk and pkk not in uses_principles:
                issues.append({"category": "flow", "severity": "error", "object": skey,
                               "message": f"场景 {skey!r} 的 flow 第 {i} 步的原则门 {pk!r} 未列在 uses_principles"})
        for rk in (st.get("gated_by") or []):
            rkk = str(rk or "").strip().lower()
            if rkk and rkk not in rule_keys:
                issues.append({"category": "flow", "severity": "error", "object": skey,
                               "message": f"场景 {skey!r} 的 flow 第 {i} 步 gated_by "
                                          f"引用了不存在的规则 {rk!r}（悬空引用）"})
            elif rkk and rkk not in uses_rules:
                issues.append({"category": "flow", "severity": "error", "object": skey,
                               "message": f"场景 {skey!r} 的 flow 第 {i} 步的规则门 {rk!r} 未列在 uses_rules"})
        need = str(st.get("consumes") or "").strip()
        if need and need not in produced:
            issues.append({"category": "flow", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 flow 第 {i} 步要消费「{need}」，"
                                      "但更早步骤没有 produces 它（串联断了：下一步拿不到上一步的产出）"})
        got = str(st.get("produces") or "").strip()
        if got:
            produced.add(got)
    if orders and orders != list(range(1, len(orders) + 1)):
        issues.append({"category": "flow", "severity": "error", "object": skey,
                       "message": f"场景 {skey!r} 的 flow 步序必须从 1 连续不重复（实得 {orders}）"})
    return issues


def validate_scenarios(doc: dict) -> list:
    """M4 场景建模校验：场景是引用（对象/行为/规则 key），引用悬空即 error。"""
    issues: list = []
    obj_keys = {str(o.get("key") or "").strip().lower() for o in (doc.get("objects") or [])}
    action_keys = {k.lower() for k in _m234_action_keys(doc)}
    rule_keys = {str(r.get("key") or "").strip().lower() for r in (doc.get("rules") or [])}
    principle_keys = {str(p.get("key") or "").strip().lower()
                      for p in (doc.get("permission_principles") or []) if isinstance(p, dict)}
    seen: set = set()
    for s in (doc.get("scenarios") or []):
        skey = str(s.get("key") or "").strip()
        if not skey:
            issues.append({"category": "scenario", "severity": "error", "object": "",
                           "message": "存在无 key 的场景声明"})
            continue
        if skey in seen:
            issues.append({"category": "scenario", "severity": "error", "object": skey,
                           "message": f"场景 key 重复: {skey!r}"})
        seen.add(skey)
        if not str(s.get("title") or "").strip():
            issues.append({"category": "scenario", "severity": "warn", "object": skey,
                           "message": f"场景 {skey!r} 缺 title"})
        checks = (("uses_objects", s.get("uses_objects"), obj_keys, "对象"),
                  ("uses_actions", s.get("uses_actions"), action_keys, "行为"),
                  ("uses_rules", s.get("uses_rules"), rule_keys, "规则"))
        for field, refs, valid, label in checks:
            for ref in (refs or []):
                rk = str(ref or "").strip().lower()
                if rk and rk not in valid:
                    issues.append({"category": "scenario", "severity": "error", "object": skey,
                                   "message": f"场景 {skey!r} 的 {field} 引用了不存在的{label} {ref!r}"})
        # 场景的业务语义：谁参与、什么情况下发生（模型靠它们判断这个场景适用不适用）
        _check_str_list(s.get("actors"), "actors", f"场景 {skey!r}", issues, "scenario")
        if s.get("trigger") is not None and not str(s.get("trigger") or "").strip():
            issues.append({"category": "scenario", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 trigger 为空（要么给人话触发条件，要么不写）"})
        # 最终结果：这条业务链路走完得到什么。缺了它，模型只能从步骤自己推结果，
        # 而“推出来的结果”与已登记的业务结论不一致时，错的是模型（宁缺勿错）。
        if s.get("result") is not None and not str(s.get("result") or "").strip():
            issues.append({"category": "scenario", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 result 为空（要么给人话最终结果，要么不写）"})
        issues.extend(_flow_issues(s, skey, action_keys, rule_keys, principle_keys))
    return issues


def validate_paths(doc: dict) -> list:
    """行为路径（scenarios[].path）结构校验：路径是"有序步骤口径"，不是关联关系。

    语义层只能编译单层聚合，漏斗/路径的"按实体判序 → 再去重计数"靠模板对象承载；
    本校验保证路径声明本身可确定解析（步序连续、实体/时间可对齐），否则宁拒勿猜。
    """
    issues: list = []
    seen: set = set()
    for s in (doc.get("scenarios") or []):
        path = s.get("path")
        if path is None:
            continue
        skey = str(s.get("key") or "").strip()
        if not isinstance(path, dict):
            issues.append({"category": "path", "severity": "error", "object": skey,
                           "message": f"场景 {skey!r} 的 path 不是对象结构"
                                      "（应为 {entity, event_time, window_sec, steps[]}）"})
            continue
        pkey = str(path.get("key") or skey).strip()
        if not pkey:
            issues.append({"category": "path", "severity": "error", "object": skey,
                           "message": "路径缺 key（且所在场景无 key 可推导）"})
            continue
        if pkey in seen:
            issues.append({"category": "path", "severity": "error", "object": skey,
                           "message": f"路径 key 重复: {pkey!r}（重复会使检索命中歧义）"})
        seen.add(pkey)
        for fld in ("entity", "event_time"):
            val = path.get(fld)
            if val is not None and not str(val).strip():
                issues.append({"category": "path", "severity": "error", "object": pkey,
                               "message": f"路径 {pkey!r} 的 {fld} 为空（要么不写，要么给业务名）"})
        win = path.get("window_sec")
        if win is not None:
            try:
                if int(win) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                issues.append({"category": "path", "severity": "error", "object": pkey,
                               "message": f"路径 {pkey!r} 的 window_sec={win!r} 需为正整数（秒）"})
        steps = path.get("steps") or []
        if not isinstance(steps, list) or not steps:
            issues.append({"category": "path", "severity": "error", "object": pkey,
                           "message": f"路径 {pkey!r} 缺 steps（至少 2 步才能构成转化路径）"})
            continue
        orders: list = []
        for i, st in enumerate(steps, start=1):
            if not isinstance(st, dict):
                issues.append({"category": "path", "severity": "error", "object": pkey,
                               "message": f"路径 {pkey!r} 第 {i} 步不是对象结构"})
                continue
            if not str(st.get("name") or st.get("key") or "").strip():
                issues.append({"category": "path", "severity": "error", "object": pkey,
                               "message": f"路径 {pkey!r} 第 {i} 步缺业务名（对用户只能展示业务名）"})
            if not str(st.get("event") or "").strip():
                issues.append({"category": "path", "severity": "warn", "object": pkey,
                               "message": f"路径 {pkey!r} 第 {i} 步未声明 event（该步靠什么事件判定），"
                                          "漏斗口径易歧义"})
            raw_order = st.get("order")
            try:
                orders.append(int(raw_order if raw_order is not None else i))
            except (TypeError, ValueError):
                issues.append({"category": "path", "severity": "error", "object": pkey,
                               "message": f"路径 {pkey!r} 第 {i} 步 order={raw_order!r} 非整数"})
        if orders and orders != list(range(1, len(orders) + 1)):
            issues.append({"category": "path", "severity": "error", "object": pkey,
                           "message": f"路径 {pkey!r} 步序必须从 1 连续不重复（实得 {orders}），"
                                      "否则层间转化率无法确定归属"})
    return issues


def validate_state_machines(doc: dict) -> list:
    """对象级状态流转校验（规范形态 `objects[].state_machines[]`，单维度简写 `state_machine`）。

    状态机是 static 与 dynamic 的**公共语义层**：static 时解释「业务上状态怎么变」（AI 只读，
    用来分析流转与卡点）；dynamic 时告诉模型「调这个动作会让状态从 A 变到 B」（AI 可做但知道后果）。
    引用一致性按 §4 宁阻断勿悬空：`property` 必须是本对象会上云渲染的属性业务名；
    `from`/`to` 必须落在该属性的枚举**业务标签**内（声明了 `states[]` 时还必须在状态名单内）；
    `by_action` 必须指向本 doc 已声明的动作。
    """
    issues: list = []
    action_keys = _m234_action_keys(doc)
    for o in (doc.get("objects") or []):
        okey = str(o.get("key") or "")
        has_list = isinstance(o.get("state_machines"), list) and bool(o.get("state_machines"))
        if has_list and isinstance(o.get("state_machine"), dict):
            issues.append({"category": "state_machine", "severity": "error", "object": okey,
                           "message": f"对象 {okey} 同时声明了 state_machine 与 state_machines，"
                                      "会形成两份口径；请只保留 state_machines（多维度）"})
        # 结构非法必须报错而不是静默丢弃：归一函数只收 dict，
        # 若不拦，写错形状的状态机会被当成“本对象没建状态机”而上云漏掉（no-silent-degradation）
        raw_list = o.get("state_machines")
        if raw_list is not None and not isinstance(raw_list, list):
            issues.append({"category": "state_machine", "severity": "error", "object": okey,
                           "message": f"对象 {okey} 的 state_machines 必须是数组"})
        elif isinstance(raw_list, list):
            for i, item in enumerate(raw_list, start=1):
                if not isinstance(item, dict):
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 state_machines 第 {i} 项不是对象结构"})
        raw_single = o.get("state_machine")
        if raw_single is not None and not isinstance(raw_single, dict):
            issues.append({"category": "state_machine", "severity": "error", "object": okey,
                           "message": f"对象 {okey} 的 state_machine 不是对象结构"
                                      "（应为 {property, transitions[]}；多维度请用 state_machines[]）"})
        sms = _iter_state_machines(o)
        if not sms:
            continue
        prop_names = _renderable_prop_names(o)
        dims: set = set()
        props: set = set()
        seen_keys: set = set()
        for si, sm in enumerate(sms, start=1):
            dim = str(sm.get("dimension") or "").strip()
            tag = f"状态机「{dim}」" if dim else f"状态机#{si}"
            if dim:
                if dim in dims:
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的状态维度 {dim!r} 重复声明"
                                              "（同一维度只能有一个状态机，否则模型无法判断看哪个）"})
                dims.add(dim)
            raw_props = sm.get("properties")
            sm_props = _sm_props(sm)
            if str(sm.get("property") or "").strip() and isinstance(raw_props, list) and raw_props:
                issues.append({"category": "state_machine", "severity": "error", "object": okey,
                               "message": f"对象 {okey} 的 {tag} 同时声明了 property 与 properties，"
                                          "会形成两份口径；组合派生请只保留 properties"})
            if not sm_props:
                issues.append({"category": "state_machine", "severity": "error", "object": okey,
                               "message": f"对象 {okey} 的 {tag} 缺 property（流转的是哪个属性）；"
                                          "组合派生用 properties[]"})
                continue
            dangling = [p for p in sm_props if p not in prop_names]
            if dangling:
                issues.append({"category": "state_machine", "severity": "error", "object": okey,
                               "message": f"对象 {okey} 的 {tag} 属性 {dangling!r} 不是本对象"
                                          f"会上云渲染的属性业务名（悬空引用；可选: "
                                          f"{'、'.join(sorted(prop_names)) or ' 无'}）"})
                continue   # 属性对不上，后面的枚举值域校验无意义
            for p in sm_props:
                if p in props:
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的属性「{p}」被两个状态维度共用；"
                                              "同一属性的值域不能同时被两套状态机解释"})
                props.add(p)
            # 展示名：单属性=属性名；组合派生=「A」+「B」（后续文案与迁移 key 复用）
            prop = " + ".join(sm_props)
            composite = len(sm_props) > 1
            # 组合派生态不是任何单属性的枚举值 → 不做单属性 enum 值域校验，改为强制要求
            # derivation（缺了模型无法把状态名对应到实际数据，属宁阻断勿悬空）。
            labels = set() if composite else _prop_enum_labels(o, sm_props[0])
            if composite:
                if not _sm_derivation(sm):
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 是组合派生（properties="
                                              f"{sm_props!r}）但缺 derivation——这些状态由多个属性"
                                              "怎么组合出来的？缺了模型无法把状态名对应到实际数据"})
            elif not labels:
                issues.append({"category": "state_machine", "severity": "warn", "object": okey,
                               "message": f"属性「{prop}」没有声明 enum，状态名无法校验值域，"
                                          "模型可能猜错状态名"})
            # 显式状态字典：名称必须在值域内，重复即 error
            declared: set = set()
            for st in (sm.get("states") or []):
                if not isinstance(st, dict):
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 {tag}.states 含非对象结构项"})
                    continue
                n = str(st.get("name") or "").strip()
                if not n:
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 {tag}.states 含无 name 的状态"})
                    continue
                if n in declared:
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 状态名重复: {n!r}"})
                declared.add(n)
                if not str(st.get("meaning") or "").strip():
                    issues.append({"category": "state_machine", "severity": "warn", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 状态 {n!r} 缺 meaning"
                                              "（这个状态在业务上意味着什么）；缺了模型只能从状态名猜"})
                if st.get("is_initial") is not None and not isinstance(st.get("is_initial"), bool):
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 状态 {n!r} 的 is_initial 必须是 true/false"})
                if labels and n not in labels:
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 状态 {n!r} 不在属性"
                                              f"「{prop}」的枚举业务标签内（可选: "
                                              f"{'、'.join(sorted(labels))}）"})
            transitions = sm.get("transitions") or []
            if not isinstance(transitions, list) or not transitions:
                issues.append({"category": "state_machine", "severity": "error", "object": okey,
                               "message": f"对象 {okey} 的 {tag} 缺 transitions（至少 1 条迁移）"})
                continue
            # 声明了 states 就以它为准（避免迁移里出现一个从未声明的状态），否则回退到枚举标签
            allowed = declared or labels
            for i, t in enumerate(transitions, start=1):
                if not isinstance(t, dict):
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 第 {i} 条迁移不是对象结构"})
                    continue
                frm = str(t.get("from") or "").strip()
                to = str(t.get("to") or "").strip()
                if not frm or not to:
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 第 {i} 条迁移缺 from/to"
                                              "（用业务标签，不是码值）"})
                    continue
                if allowed:
                    for val, fld in ((frm, "from"), (to, "to")):
                        if val not in allowed:
                            issues.append({"category": "state_machine", "severity": "error",
                                           "object": okey,
                                           "message": f"对象 {okey} 的 {tag} 状态迁移 {fld}={val!r} "
                                                      f"不在属性「{prop}」的"
                                                      f"{'已声明状态' if declared else '枚举业务标签'}内"
                                                      f"（可选: {'、'.join(sorted(allowed))}）"})
                if frm == to:
                    issues.append({"category": "state_machine", "severity": "warn", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 状态迁移 {frm!r} → {to!r} 是自环，"
                                              "确认是否真要登记"})
                tkey = str(t.get("key") or f"{dim or prop}:{frm}->{to}").strip()
                if tkey in seen_keys:
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的状态迁移 key 重复: {tkey!r}"})
                seen_keys.add(tkey)
                by = str(t.get("by_action") or "").strip()
                if by and by not in action_keys:
                    issues.append({"category": "state_machine", "severity": "error", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 状态迁移 by_action={by!r} "
                                              "指向不存在的行为（悬空引用）"})
                if not str(t.get("trigger") or "").strip():
                    issues.append({"category": "state_machine", "severity": "warn", "object": okey,
                                   "message": f"对象 {okey} 的 {tag} 状态迁移 {frm} → {to} 缺 trigger"
                                              "（人话触发条件）"})
    return issues


def validate_edge_cases(doc: dict) -> list:
    """对象级长尾边界（`objects[].edge_cases[]`）与口径说明（`objects[].notes[]`）校验。

    长尾边界回答「异常/罕见情况下业务怎么处理」——没有它，模型遇到例外只能自行推测处置口径。
    related_states / related_rules 引用悬空即 error（§4 宁阻断勿悬空）。
    """
    issues: list = []
    rule_keys = _m234_rule_keys(doc)
    for o in (doc.get("objects") or []):
        okey = str(o.get("key") or "")
        _check_str_list(o.get("notes"), "notes", f"对象 {okey}", issues, "edge_case")
        ecs = o.get("edge_cases")
        if ecs is None:
            continue
        if not isinstance(ecs, list):
            issues.append({"category": "edge_case", "severity": "error", "object": okey,
                           "message": f"对象 {okey} 的 edge_cases 必须是数组"})
            continue
        state_names: set = set()
        for sm in _iter_state_machines(o):
            state_names |= _sm_state_names(sm)
        seen: set = set()
        for i, ec in enumerate(ecs, start=1):
            if not isinstance(ec, dict):
                issues.append({"category": "edge_case", "severity": "error", "object": okey,
                               "message": f"对象 {okey} 的第 {i} 条长尾边界不是对象结构"})
                continue
            name = str(ec.get("name") or "").strip()
            if not name:
                issues.append({"category": "edge_case", "severity": "error", "object": okey,
                               "message": f"对象 {okey} 的第 {i} 条长尾边界缺 name"})
                continue
            if name in seen:
                issues.append({"category": "edge_case", "severity": "error", "object": okey,
                               "message": f"对象 {okey} 的长尾边界名称重复: {name!r}"})
            seen.add(name)
            if not str(ec.get("situation") or "").strip():
                issues.append({"category": "edge_case", "severity": "error", "object": okey,
                               "message": f"长尾边界 {name!r} 缺 situation（什么情况下会发生）"})
            if not str(ec.get("handling") or "").strip():
                issues.append({"category": "edge_case", "severity": "error", "object": okey,
                               "message": f"长尾边界 {name!r} 缺 handling（业务上怎么处理）"})
            _check_refs(ec.get("related_states"), "related_states", f"长尾边界 {name!r}",
                        state_names, "状态", issues, "edge_case")
            _check_refs(ec.get("related_rules"), "related_rules", f"长尾边界 {name!r}",
                        rule_keys, "规则", issues, "edge_case")
    return issues


def find_m234_issues(doc: dict, kind: str = "") -> list:
    """M2/M3/M4 建模位全部校验（行为/规则/场景/路径/状态机/长尾边界），供 quality/save_draft/activate 共用。

    kind 决定动作 nature 的允许范围（见 validate_actions）；缺省按非系统本体处理。
    旧模型无这些字段时返回空——存量零影响。"""
    return (validate_actions(doc, kind) + validate_rules(doc) + validate_scenarios(doc)
            + validate_paths(doc) + validate_state_machines(doc) + validate_edge_cases(doc))


def _active_source_ontology_index() -> dict:
    """active 业务本体（带主源）索引（薄委托）。

    实现已下沉到 `backend/core/ontology_index.py`：多个上层消费方都要用，
    留在本模块会构成跨模块的反向依赖（分层契约 R3 硬禁）。
    保留同名函数是为不破坏既有调用点（本体生成器/路由校验/测试桩）。
    """
    from backend.core.ontology_index import active_source_ontology_index
    return active_source_ontology_index()


def _datasource_name_set() -> set:
    """系统注册数据源名集合（薄委托，同上）。"""
    from backend.core.ontology_index import datasource_name_set
    return datasource_name_set()


def _retired_find_business_route_issues_v04(doc: dict) -> list:
    """【已退役 v0.5，保留供审计追溯，不再被调用】业务本体（kind=business）路由化校验：路由索引层的结构与引用一致性。

    业务本体是「概念 → 数据源」的路由索引层（数据资产路由图，不是源本体副本），
    三类缺陷按 §4 宁阻断勿悬空给 error：
    - 形态错误：对象携带物理绑定（primary_table / properties[].column）——
      物理事实唯一在源本体，存量旧形态须先跑迁移脚本；
    - 路由缺失/解析失败：route 缺目标（datasource_name 与 source_ontology 至少一项）、
      datasource_name 不是注册数据源、source_ontology 解析不到 active 源本体、
      两者给出但数据源不一致（防错配）；
    - 路由悬空：route.object_key / 场景 route 的 source/object_keys 不在目标源本体。
    存量旧形态业务本体在迁移（scripts/convert_business_ontology_to_route.py）前
    会命中形态错误——保存即拒绝（fail-loud），迁移后再编辑。
    """
    issues: list = []
    index = _active_source_ontology_index()
    known = sorted(index)
    ds_names = _datasource_name_set()

    def _err(obj: str, message: str) -> None:
        issues.append({"category": "route", "severity": "error",
                       "object": obj, "message": message})

    for o in (doc.get("objects") or []):
        key = str(o.get("key") or "")
        # ① 形态：业务本体不得携带物理绑定（物理事实唯一在源本体）
        if str(o.get("primary_table") or "").strip():
            _err(key, f"对象 {key} 携带 primary_table（物理绑定）——业务本体是路由索引层，"
                      "物理绑定只属于源本体；请删除该字段并声明 route"
                      "（存量迁移: scripts/convert_business_ontology_to_route.py）")
        for p in (o.get("properties") or []):
            if str(p.get("column") or "").strip():
                _err(key, f"对象 {key} 的属性 {p.get('name') or p.get('column')} 携带物理列绑定"
                          "（properties[].column）——业务本体只留业务概念与路由，物理属性请建在源本体")
                break
        # ② route 必填与解析（数据源名为核心、源本体可选；名字为稳定键，禁雪花 id）
        route = o.get("route")
        if not isinstance(route, dict):
            route = {}
        src_name = str(route.get("source_ontology") or "").strip()
        ds_name = str(route.get("datasource_name") or "").strip()
        if not src_name and not ds_name:
            _err(key, f"对象 {key} 缺少路由目标（route.datasource_name 或 route.source_ontology 至少一项），无法路由")
            continue
        src = index.get(src_name) if src_name else None
        if src_name and not src:
            _err(key, f"对象 {key} 的 route.source_ontology={src_name!r} 解析不到 active 源本体"
                      f"（可用: {'、'.join(known[:10]) or '无'}）")
            continue
        mode = str(route.get("mode") or "source")
        if mode not in ("source", "object_filter"):
            _err(key, f"对象 {key} 的 route.mode={mode!r} 非法（只支持 source / object_filter）")
        if ds_name:
            if ds_name not in ds_names:
                _err(key, f"对象 {key} 的 route.datasource_name={ds_name!r} 不是系统注册数据源"
                          f"（可用: {'、'.join(sorted(ds_names)[:10]) or '无'}）")
            elif src and src["datasource_name"] and ds_name != src["datasource_name"]:
                _err(key, f"对象 {key} 的 route.datasource_name={ds_name!r} 与目标源本体数据源"
                          f" {src['datasource_name']!r} 不一致（防错配，二者取其一修正）")
        obj_ref = str(route.get("object_key") or "").strip()
        if obj_ref and src and obj_ref not in src["object_keys"]:
            _err(key, f"对象 {key} 的 route.object_key={obj_ref!r} 不在目标源本体 {src_name!r} 的对象集中")
        elif obj_ref and not src:
            issues.append({"category": "route", "severity": "warn", "object": key,
                           "message": f"对象 {key} 的 route.object_key 无 source_ontology 可校验，"
                                      "建议补 source_ontology 以校验目标对象存在性"})
        if mode == "object_filter" and not (route.get("filter_hints") or []):
            issues.append({"category": "route", "severity": "warn", "object": key,
                           "message": f"对象 {key} 是 object_filter 路由但无 filter_hints，"
                                      "LLM 无法得知该按哪个源内维度过滤"})
    # ③ 场景路由（单源/跨源场景，scenarios[].route 携带多源与 join_hint）
    for s in (doc.get("scenarios") or []):
        skey = str(s.get("key") or "")
        sroute = s.get("route")
        if not sroute:
            continue
        if not isinstance(sroute, dict):
            _err(skey, f"场景 {skey} 的 route 不是对象结构")
            continue
        entries = sroute.get("sources") or []
        if not entries:
            _err(skey, f"场景 {skey} 声明了 route 但 sources 为空")
            continue
        for entry in entries:
            name = str((entry or {}).get("source_ontology") or "").strip()
            if not name:
                _err(skey, f"场景 {skey} 的 route.sources 存在缺少 source_ontology 的条目")
                continue
            src = index.get(name)
            if not src:
                _err(skey, f"场景 {skey} 的 route.sources 引用 {name!r} 解析不到 active 源本体")
                continue
            for k in (entry.get("object_keys") or []):
                if str(k) not in src["object_keys"]:
                    _err(skey, f"场景 {skey} 在 {name!r} 中引用对象 {k!r} 不存在于该源本体")
    return issues


def find_business_route_issues(doc: dict) -> list:
    """【v0.5 退役】业务本体"路由索引层"校验已随多站点语义网退场（B5/B6）。

    v0.4 终态（GLOBAL_SEMANTIC_LAYER_DESIGN §3）：业务本体=人编业务知识图谱（契约），
    可携带物理绑定（B6b 前暂存 doc，之后移出至部署绑定层）；route 层已退役。
    恒返回空——不再阻断契约形态的保存；旧范式实现在
    _retired_find_business_route_issues_v04（仅供审计追溯）。
    """
    return []


# 历史背景：objects[].actions[] 与 rules[] permission 声明曾投影到
# adh_as_bot_action_registry / adh_as_bot_role_actions（AS-BOT 动作权限矩阵 +
# 审批通道）。AS-BOT 与 AS-BOT 统一后该机制整体退役：动作权限由菜单与功能
# 权限码（adh_perm_registry + adh_role_perms）+ AS-BOT 工具授权直接把关执行；
# actions[]/rules[] 仅保留为 canonical 里的建模描述，无运行时消费方。


def find_deploy_site_issues(model_id: int) -> list[str]:
    """模型级适用站点（deploy_sites）与对象级站点白名单的引用一致性检查（§4 宁阻断勿悬空）。

    配置时已校过一次，但站点/数据源可能在之后被停用、改名或删除：取数时
    `_route_by_site` 会拿不到路由目标而拒查，因此在激活环节提前显式暴露，
    而不是等用户提问才发现。只报业务名，不回内部 id。

    对象级白名单（object_site_rules）两条约束：所列站点必须是本模型已声明的站点
    （白名单只能收紧、不能扩权）；对象 key 不得悬空（对象改名/删除后规则会永久无效）。
    """
    from backend.core.site_service import (
        get_site, model_deploy_sites, model_object_site_rules,
    )

    declared = model_deploy_sites(int(model_id or 0))
    if not declared:
        return []  # 未配置 = 沿用逐对象部署绑定行（源本体/存量），不是缺陷
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT name, site_code FROM adh_datasources")
            ds_site = {str(r["name"]): str(r["site_code"] or "") for r in (cur.fetchall() or [])}
    known = set(ds_site)
    issues: list[str] = []
    seen: set[str] = set()
    for entry in declared:
        code = entry["site_code"]
        ds = entry["datasource"]
        site = get_site(code) or {}
        if not site:
            issues.append(f"站点 {code} 不在站点清单（先在系统管理-站点维护）")
        elif not int(site.get("is_active") or 0):
            issues.append(f"站点「{site.get('display_name') or code}」已停用")
        elif int(site.get("is_aggregate") or 0):
            issues.append(f"站点「{site.get('display_name') or code}」是聚合态，不能挂数据源")
        if code in seen:
            issues.append(f"站点 {code} 重复登记")
        seen.add(code)
        if not ds:
            issues.append(f"站点 {code} 未选择路由数据源")
        elif ds not in known:
            issues.append(f"站点 {code} 路由的数据源「{ds}」已不存在（删除或改名）")
        elif ds_site[ds] != code:
            issues.append(
                f"数据源「{ds}」的归属站点与声明站点 {code} 不一致（先在数据源管理校正）")

    # ── 对象级站点白名单（同构多站 + 部分站点才有某对象）──
    rules = model_object_site_rules(int(model_id or 0))
    if rules:
        declared_codes = {e["site_code"] for e in declared}
        with get_metadata_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT object_key FROM adh_ontology_bindings "
                    "WHERE model_id = %s AND status = 'active' AND object_key <> ''",
                    (int(model_id or 0),))
                model_objects = {str(r["object_key"]) for r in (cur.fetchall() or [])}
                # 显示用业务名（ui-resource-display）：查不到才回落 key
                cur.execute(
                    "SELECT object_key, display_name FROM adh_ontology_objects "
                    "WHERE model_id = %s AND is_active = 1",
                    (int(model_id or 0),))
                obj_names = {str(r["object_key"]): str(r["display_name"] or r["object_key"])
                             for r in (cur.fetchall() or [])}
        for ok in sorted(rules):
            obj = obj_names.get(ok) or ok
            for code in sorted(rules[ok]):
                if code not in declared_codes:
                    issues.append(
                        f"对象「{obj}」的适用站点 {code} 不在本模型声明的站点内"
                        "（白名单只能在本模型已勾选的站点里收紧）")
            if ok not in model_objects:
                issues.append(f"对象「{obj}」已配置站点限制，但本模型没有它的活跃绑定（规则悬空）")
    return issues


def find_dataset_scope_issues(model_id: int) -> list[str]:
    """数据集绑定对象 × 模型适用站点的一致性门禁（§4 宁阻断勿悬空）。

    数据集自带「可用数据源范围」（执行源 ∪ available_datasources）：本体把对象路由到
    范围内没有的源时，语义层会直接拒绘计划（一份预制 SQL 只在声明过的源上可信，静默换源
    = 口径漂移）。与其等用户提问拿到“该对象不适用本站点”，不如激活前就指到哪个对象、缺哪个源。
    直读元库（不反向依赖 viz 模块）；文案只出业务名，不回内部 id（护栏 §7）。
    """
    from backend.core.site_service import model_deploy_sites

    declared = model_deploy_sites(int(model_id or 0))
    routes = {str(e.get("datasource") or "").strip() for e in (declared or [])
              if str(e.get("datasource") or "").strip()}
    if not routes:
        return []                      # 未配部署站点 = 沿用逐对象绑定行，不存在跨源路由
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT b.object_key, b.dataset_ref, d.name AS dataset_name, "
                "       d.datasource_id AS exec_id, d.available_datasources AS avail, "
                "       e.name AS exec_name "
                "FROM adh_ontology_bindings b "
                "JOIN adh_datasets d ON d.name = b.dataset_ref AND d.status = 'active' "
                "LEFT JOIN adh_datasources e ON e.id = d.datasource_id "
                "WHERE b.model_id = %s AND b.status = 'active' "
                "  AND b.dataset_ref IS NOT NULL AND b.dataset_ref <> ''",
                (model_id,))
            rows = cur.fetchall() or []
    issues: list[str] = []
    for r in rows:
        raw = r.get("avail")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                raw = []
        names = {str(x or "").strip() for x in (raw or []) if str(x or "").strip()}
        if r.get("exec_name"):
            names.add(str(r["exec_name"]))
        missing = sorted(routes - names)
        if missing:
            issues.append(
                f"对象「{r.get('object_key') or ''}」绑定的数据集「{r.get('dataset_name') or ''}」"
                f"未声明可在 {'、'.join(missing)} 上执行"
                "（在数据集页把这些源登记进「可用数据源范围」，或从本体适用站点移除）")
    return issues


def activate(model_id: int) -> dict:
    """激活模型：旧 active 归档，逐对象 MD 段写入 adh_ontology_objects（供对象检索/预览）。

    硬阻断两类缺陷：
    - 字典孤儿引用：激活会使指向已消失对象的字典行悬空；
    - 对象 key 重复：重复对象会让检索命中歧义、图谱出重复节点，宁可拒绝激活。
    """
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    if model["status"] == "active":
        return model

    # 模型级适用站点的引用一致性（§4）：站点/数据源被停用、删除或改归属时拒绝激活。
    # 它是模型级配置、与 doc 内容无关，故先于 doc 级校验（不拿一堆取不到数的站点上线）。
    site_issues = find_deploy_site_issues(model_id)
    if site_issues:
        raise ValueError(
            "本体适用站点配置存在悬空引用, 拒绝激活（在「适用站点」页修正后重试）: "
            + "; ".join(site_issues[:10]) + (" 等" if len(site_issues) > 10 else ""))

    # 数据集绑定对象的可用数据源范围必须覆盖模型全部部署源（与 planner 的拒绘同口径），
    # 否则上线后那些站点一律取不到数（激活是“对外可查”的唯一开关）。
    ds_scope_issues = find_dataset_scope_issues(model_id)
    if ds_scope_issues:
        raise ValueError(
            "本体部署站点存在数据集未声明可用的数据源, 拒绝激活: "
            + "; ".join(ds_scope_issues[:10]) + (" 等" if len(ds_scope_issues) > 10 else ""))

    doc = json.loads(model["json_content"])
    objects = doc.get("objects") or []
    if not objects:
        raise ValueError("模型无对象，无法激活")

    # 存量旧 doc 可能从未被再保存：激活前同样先归一字段名（幂等），再走写闸校验。
    normalize_object_field_aliases(doc)

    # 迁移后写闸（fail-loud）：metrics 仅名字字符串、enum 仅 {code: label} 对象
    fmt_errors = validate_doc_formats(doc)
    if fmt_errors:
        raise ValueError("本体条目格式不符合规范，拒绝激活: " + "; ".join(fmt_errors[:10]))

    dups = find_duplicate_object_keys(doc)
    if dups:
        raise ValueError(
            "存在对象 key 重复(不区分大小写与分隔符判定), 拒绝激活(先合并重复对象): "
            + "; ".join(" / ".join(d["keys"]) for d in dups[:10])
            + (" 等" if len(dups) > 10 else ""))

    # 本体只绑数据产品：未登记为数据产品的裸表不得作为对象来源（P2.3）
    unregistered = find_unregistered_tables(doc)
    if unregistered:
        raise ValueError(
            "存在对象绑在未登记为数据产品的裸表上, 拒绝激活"
            "（登记入口：管理员调 POST /api/catalog/data-products/ 逐条认领——平台暂无数据产品登记页；"
            "表清单见下方，需带 datasource_name + physical_table + product_name=<数据源名>.<表>）: "
            + ", ".join(unregistered[:10])
            + (" 等" if len(unregistered) > 10 else ""))

    orphans = find_orphan_dict_bindings(doc)
    if orphans:
        raise ValueError(
            "存在字典行绑定到本模型已不存在的对象, 拒绝激活(先修正 bound_object_key 或重新建对象): "
            + "; ".join(orphans[:10]) + (" 等" if len(orphans) > 10 else ""))

    # M2/M3/M4 建模位引用一致性（§4 宁阻断勿悬空）：悬空引用/结构非法拒绝激活
    m234_errors = [it for it in find_m234_issues(doc, model.get("kind"))
                   if it["severity"] == "error"]
    if m234_errors:
        raise ValueError(
            "行为/规则/场景/状态机建模存在引用悬空或结构非法, 拒绝激活: "
            + "; ".join(f"[{it['category']}] {it['message']}" for it in m234_errors[:10])
            + (" 等" if len(m234_errors) > 10 else ""))

    # 业务本体路由化（§4 宁阻断勿悬空）：路由缺失/悬空拒绝激活
    if str(model.get("kind") or "") == "business":
        route_errors = [it for it in find_business_route_issues(doc)
                        if it["severity"] == "error"]
        if route_errors:
            raise ValueError(
                "业务本体路由缺失或悬空, 拒绝激活: "
                + "; ".join(it["message"] for it in route_errors[:10])
                + (" 等" if len(route_errors) > 10 else ""))

    datasource_id = model["datasource_id"]
    model_kind = str(model.get("kind") or "")
    now = _now()

    # 1. 旧 active 归档 + 其对象下线
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            if model_kind == "system":
                # 系统本体：平台元数据层，保持 kind 级单例（全局唯一 active）。
                cur.execute(
                    "UPDATE adh_ontology_models SET status = 'archived', updated_at = %s "
                    "WHERE kind = 'system' AND status = 'active' AND id != %s",
                    (now, model_id),
                )
            else:
                # 业务本体（含原 source 迁移而来，源本体已退役）：**解除 kind 级单例**，
                # 多业务本体并存。激活只取代**同一身份 (name + datasource_id)** 的旧 active
                # 版本（与 list_versions 的归组口径一致），不得跨业务本体归档 ——
                # 否则把 source 迁成 business 后激活其一会顶掉其它业务本体（击穿存量）。
                cur.execute(
                    "UPDATE adh_ontology_models SET status = 'archived', updated_at = %s "
                    "WHERE kind = %s AND name = %s AND datasource_id = %s "
                    "AND status = 'active' AND id != %s",
                    (now, model_kind, model.get("name") or "", datasource_id, model_id),
                )
            cur.execute(
                "UPDATE adh_ontology_models SET status = 'active', updated_at = %s WHERE id = %s",
                (now, model_id),
            )
        conn.commit()

    # 2. 展开对象写入元数据库（不再向量化；embedding 列写零向量占位）
    count = _expand_objects(doc, model_id, datasource_id, kind=model_kind)
    # 3. 部署绑定对账：激活即"把这份契约部署到模型自有源"，绑定行在这里落地，
    #    页面「发布/激活」之后对象才不再是「未绑定物理表 · 无法取数」。
    #    系统本体例外（随项目版本发布，绑定行由迁移脚本维护）。
    if model_kind != "system":
        from backend.modules.catalog.services import ontology_yaml_import as _yimp
        _yimp.reconcile_deploy_bindings(doc, model_id, datasource_id)
        _backfill_execution_binding(model_id)
        # 语义资产收编（与 _sync_active_model 同口径）：本函数不改写生效正文，
        # 所以顶层清单的“退役”不在此落库——字典已经生效，下一次 save_draft/发布
        # 才把 doc 里的条目收归名字引用（重复执行不会重复建行）。
        _asset_stats = absorb_doc_semantic_assets(doc)
        if _asset_stats.get("retired"):
            logger.info("[ontology] activate model %s: 收编指标%d/维度%d（未收编 %d 条已进日志）",
                        model_id, len(_asset_stats.get("metrics_created") or []),
                        len(_asset_stats.get("dimensions_created") or []),
                        len(_asset_stats.get("conflicts") or []) + len(_asset_stats.get("failed") or []))
            for _msg in (_asset_stats.get("issues") or [])[:10]:
                logger.warning("[ontology] %s", _msg)
    # 4. 枚举/别名同步进维度字典
    sync_enums_to_dimensions(doc, datasource_id, _table_of_object(model_id, datasource_id))

    logger.info("[ontology] activated model %s: %d objects written", model_id, count)
    # 激活是「对外可查」的唯一开关，知识库文档必须与生效版本同批上线；
    # 否则新激活的本体在 knowledge_search 里根本不存在（同上，异步 + 水位线）。
    _trigger_kb_sync(model_id)
    return get_model(model_id)


def archive(model_id: int) -> dict:
    """归档模型并下线其对象向量。"""
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    now = _now()
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE adh_ontology_models SET status = 'archived', updated_at = %s WHERE id = %s",
                (now, model_id),
            )
            if model["status"] == "active":
                cur.execute(
                    "UPDATE adh_ontology_objects SET is_active = 0 WHERE model_id = %s",
                    (model_id,),
                )
        conn.commit()
    return get_model(model_id)


def restore(model_id: int) -> dict:
    """还原已归档模型为草案（可继续编辑，确认后再激活）。

    仅允许 archived → draft：归档数据必须可见可逆（UI 版本管理/归档视图消费）；
    对象展开与派生物重建不在此处直接改写，走后续 save_draft/activate 级联。
    """
    model = get_model(model_id)
    if not model:
        raise ValueError("模型不存在")
    if model["status"] != "archived":
        raise ValueError("仅已归档模型可还原")
    now = _now()
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE adh_ontology_models SET status = 'draft', updated_at = %s WHERE id = %s",
                (now, model_id),
            )
        conn.commit()
    return get_model(model_id)


def delete_model(model_id: int) -> bool:
    """删除模型（及其对象向量）。"""
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM adh_ontology_objects WHERE model_id = %s", (model_id,))
            cur.execute("DELETE FROM adh_ontology_models WHERE id = %s", (model_id,))
        conn.commit()
    return True


# ═══════════════════════════════════════════════════════════════════
# 对象检索（供本体对象关键词检索与前端预览）
# ═══════════════════════════════════════════════════════════════════

# 派生的「数据资产路由图」模型的产出者哨兵（与 business_asset_ontology._MODEL_PRODUCER 同值）。
# 它不是审计字段，而是“这份模型全量重算、对象不携带人工成果”的结构标记：
# 检索时要给它低于人工建模对象的优先级（见 search_objects）。
_ASSET_ROUTE_PRODUCER = "business_asset_ontology"


def _asset_route_model_ids() -> set:
    """派生资产路由图的模型 id 集合（查不到回空集，不阻断检索）。"""
    try:
        with get_metadata_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM adh_ontology_models WHERE created_by = %s",
                            (_ASSET_ROUTE_PRODUCER,))
                return {int(r["id"]) for r in cur.fetchall() or []}
    except Exception as e:  # noqa: BLE001 — 标记查询失败不影响主链路，降级为不分层（但必须留日志）
        logger.warning("[ontology] 资产路由图模型 id 查询失败，本次检索不分层: %s", e)
        return set()


def search_objects(question: str, datasource_id: int = 0, limit: int = 5) -> list[dict]:
    """本体对象关键词检索（元数据库 LIKE，无向量），返回命中对象 + 所属模型 json_content。

    排序口径（两条都是必需，不是优化）：
    1. **人工/业务建模对象优先于派生的资产路由图对象**：后者把每个数据集都展开成一个
       `数据集·X` 对象（现网 61 个），与业务对象同为 `datasource_id=0`；不分层时，
       聚合态/无源会话的 top-N 会被资产目录挤掉真业务对象（定位漂移）。
    2. **确定性排序 + 唯一 tiebreaker**：原先是无 ORDER BY + LIMIT，行序由引擎自定，
       同一次提问两次检索可拿到不同 top-5（模型行为不可复现）。现按
       「命中位置（名称/别名 优于 描述/正文）→ 是否派生模型 → id」定序。
    """
    tokens: list[str] = []
    q = (question or "").strip()
    for part in re.split(r"[\s,，、;；/、]+", q):
        p = part.strip()
        if len(p) >= 2 and p not in tokens:
            tokens.append(p)
    if q and len(q) >= 2 and q not in tokens:
        tokens.insert(0, q)
    if not tokens:
        return []

    cols = ["object_key", "display_name", "aliases", "description", "md_section"]
    conditions = ["is_active = 1"]
    params: list = []
    if datasource_id:
        conditions.append("datasource_id = %s")
        params.append(datasource_id)
    subs = []
    for t in tokens:
        like = f"%{t}%"
        for c in cols:
            subs.append(f"{c} LIKE %s")
            params.append(like)
    conditions.append("(" + " OR ".join(subs) + ")")
    where = "WHERE " + " AND ".join(conditions)

    asset_ids = _asset_route_model_ids()
    if asset_ids:
        placeholders = ", ".join(["%s"] * len(asset_ids))
        derived_expr = f"(model_id IN ({placeholders}))"
        derived_params: list = sorted(asset_ids)
    else:
        # 不得写裸常量（如 "0"）：MySQL 把 ORDER BY 里的数字当**列位置**解析，会报
        # "Unknown column '0' in 'order clause'"。用 model_id=0 恒假（model_id 是雪花 id，永不为 0）。
        derived_expr, derived_params = "(model_id = 0)", []
    hit_rank = ("CASE WHEN display_name LIKE %s OR aliases LIKE %s THEN 0 "
                "WHEN object_key LIKE %s THEN 1 ELSE 2 END")
    hit_params: list = [f"%{tokens[0]}%", f"%{tokens[0]}%", f"%{tokens[0]}%"]
    order_by = f"ORDER BY {hit_rank} ASC, {derived_expr} ASC, id ASC"
    order_params = hit_params + derived_params

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, model_id, object_key, display_name, aliases, description "
                f"FROM adh_ontology_objects {where} {order_by} LIMIT {int(limit)}",
                params + order_params,
            )
            hits = cur.fetchall()
            if not hits:
                return []

            # 附带所属模型的 JSON（展开物理元数据用）
            model_ids = list({h["model_id"] for h in hits})
            placeholders = ", ".join(["%s"] * len(model_ids))
            cur.execute(
                f"SELECT id, json_content FROM adh_ontology_models WHERE id IN ({placeholders})",
                model_ids,
            )
            model_jsons = {r["id"]: r["json_content"] for r in cur.fetchall()}

    for h in hits:
        try:
            doc = json.loads(model_jsons.get(h["model_id"], "{}"))
        except json.JSONDecodeError:
            doc = {}
        obj = next(
            (o for o in doc.get("objects", []) if o.get("key") == h["object_key"]),
            None,
        )
        h["object"] = obj
    return hits


# ═══════════════════════════════════════════════════════════════════
# 本体质量校验（P4）：把建模规范变成可执行检查
# ═══════════════════════════════════════════════════════════════════
# 规范出处：ontology-modeling.md §2（面向业务命名、属性须有业务中文名）、
# §4（引用一致性宁阻断勿悬空）、§7（解析宁缺勿错）。
# 质量问题是**建模待办**，不是缺陷清单——所以只报告、不阻断（阻断在 activate）。

# display_name 照搬表名/类名的判定：纯 ASCII 标识符，或与 key/主表同名
_BORROWED_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


def check_doc_quality(doc: dict) -> dict:
    """本体质量体检：返回问题清单与分类计数（只报告，不修改 doc）。

    检查项：
      1. display_name 照搬表名/英文类名（应面向业务命名，如「订单」而非 Order）
      2. 属性缺业务名（无业务名的属性上云渲染会被整条跳过）
      3. link 目标悬空（指向 doc 内不存在的对象 key/别名）
      4. 指标 formula 形状异常（整条 SELECT 而非聚合表达式，可能含物理列）
      5. 对象 key 重复（复用 find_duplicate_object_keys）
    """
    objects = doc.get("objects") or []
    issues: list = []
    keys_norm: set = set()
    for o in objects:
        keys_norm.add(str(o.get("key") or "").strip().lower())
        for a in (o.get("aliases") or []):
            keys_norm.add(str(a).strip().lower())

    for o in objects:
        key = str(o.get("key") or "")
        disp = str(o.get("display_name") or "")
        table = str(o.get("primary_table") or "")

        # 1) 命名照搬表名/类名
        if disp and (disp == key or disp == table
                     or (disp.lower() == key.replace("_", "").lower())
                     or _BORROWED_NAME_RE.match(disp)):
            issues.append({
                "category": "naming", "severity": "warn", "object": key,
                "message": f"对象 {key} 的 display_name={disp!r} 像表名/类名，"
                           f"应面向业务命名（如「订单」）"})

        # 2) 属性缺业务名（含业务名照搬物理列名——那等于没起）
        props = o.get("properties") or []
        missing = [str(p.get("column") or "?") for p in props
                   if not str(p.get("name") or "").strip()
                   or str(p.get("name") or "").strip()
                   == str(p.get("column") or "").strip().rsplit(".", 1)[-1]]
        if missing:
            issues.append({
                "category": "property", "severity": "warn", "object": key,
                "message": f"对象 {key} 有 {len(missing)}/{len(props)} 个属性缺业务名，"
                           f"上云渲染会整条跳过（如 {missing[:3]}）"})

        # 3) link 目标悬空
        for lk in (o.get("links") or []):
            tgt = str(lk.get("target") or "").strip().lower()
            if tgt and tgt not in keys_norm:
                issues.append({
                    "category": "link", "severity": "error", "object": key,
                    "message": f"对象 {key} 的关系指向不存在的对象 {lk.get('target')!r}"
                               f"（悬空引用，§4 宁阻断勿悬空）"})

        # 4) 指标 formula 形状（仅旧格式 dict 条目；新格式名字引用的口径在字典层）
        for m in (o.get("metrics") or []):
            if not isinstance(m, dict):
                continue
            formula = str(m.get("formula") or "").strip()
            if not formula:
                continue
            if re.match(r"(?is)^\s*select\b", formula):
                issues.append({
                    "category": "metric", "severity": "warn", "object": key,
                    "message": f"指标 {m.get('name')!r} 的 formula 是整条 SELECT 而非聚合表达式，"
                               f"口径形状与同类不一致"})

    # 5) 重复 key
    for dup in find_duplicate_object_keys(doc):
        issues.append({
            "category": "duplicate", "severity": "error", "object": dup["keys"][0],
            "message": f"对象 key 重复（不区分大小写与分隔符）: {' / '.join(dup['keys'])}"})

    # 6) M2/M3/M4 建模位（行为/规则/场景/状态机）：引用悬空/结构非法 + 建模建议
    issues.extend(find_m234_issues(doc, doc.get("kind")))

    # 7) 业务本体路由化（kind=business 或已声明 route 的对象）：路由索引层校验
    if str(doc.get("kind") or "").lower() == "business" or any(
            isinstance(o.get("route"), dict) for o in objects):
        issues.extend(find_business_route_issues(doc))

    by_cat: dict = {}
    for it in issues:
        by_cat[it["category"]] = by_cat.get(it["category"], 0) + 1
    errors = sum(1 for i in issues if i["severity"] == "error")
    return {
        "issues": issues,
        "by_category": by_cat,
        "total": len(issues),
        "errors": errors,
        "warnings": len(issues) - errors,
        # 评分是粗略指标：阻断级按 20 分扣，建议项按 2 分扣且封顶 40——
        # 否则对象一多就会被打到 0 分，反而看不出"阻断级已清零"这个事实
        "score": max(0, 100 - errors * 20 - min(len(issues) - errors, 20) * 2),
        "note": ("质量良好" if not issues else
                 f"{errors} 个阻断级问题、{len(issues) - errors} 个建议项；"
                 f"建议项不阻断保存，但会影响上云渲染与检索质量"),
    }
