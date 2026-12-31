"""Intent parsing / normalization for the semantic layer.

LLM(ChatBI 侧) 输出的是"意图 JSON", 本模块负责:
1. 宽容解析(LLM 常把 JSON 塞在 markdown 代码块里、或把 value/values 混用);
2. 归一化到 SemanticQuery(pydantic), 严格拒收 SQL / 未知字段;
3. 返回可读错误, 供 Agent 自我纠正 (Palantir "确定性规则校验" 的那一环)。

用法:
    from backend.semantics.intent import parse_intent
    q, err = parse_intent(llm_output_str)
    if err: ...回喂给 LLM 重试
"""

from __future__ import annotations

import json
import re
from typing import Any

from backend.semantics.models import SemanticQuery, normalize_object_ref

# LLM 常把 JSON 包在 ```json ... ``` 代码块里
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(\{.*?\})\s*```", re.DOTALL)
# 兜底:找第一个平衡的 {...}
_BRACE_RE = re.compile(r"\{.*\}", re.DOTALL)

# 明确禁止的字段:任何 SQL 出口都必须被拒, 让 LLM 改出意图 (Palantir 决策 A)
_FORBIDDEN_KEYS = {"sql", "query", "rawSql", "raw_sql", "statement", "table", "tables"}


def _loads_lenient(text: str) -> dict[str, Any] | None:
    """把 LLM 自由文本抽出一个 dict。失败返回 None。"""
    if not text:
        return None
    s = text.strip()
    # 直接 JSON
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except (ValueError, TypeError):
        pass
    # 代码块里的 JSON
    m = _FENCE_RE.search(s)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    # 贪婪大括号
    m = _BRACE_RE.search(s)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return None


def _normalize_payload(obj: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """把常见别名/容错项归一到 SemanticQuery 字段; 返回 (payload, notes)。"""
    notes: list[str] = []
    payload = dict(obj)

    # 禁止 SQL 旁路
    hit = [k for k in _FORBIDDEN_KEYS if k in payload]
    if hit:
        notes.append(f"forbidden_keys:{','.join(hit)} — 意图不得携带 SQL, 请改用 metrics/dimensions/filters")
        for k in hit:
            payload.pop(k, None)

    # 别名归一
    if "object" not in payload and "entity" in payload:
        payload["object"] = payload.pop("entity"); notes.append("alias:entity->object")
    if "object" in payload and isinstance(payload["object"], str):
        payload["object"] = normalize_object_ref(payload["object"])
    for k in ("metrics", "dimensions"):
        if k in payload and payload[k] is None:
            payload[k] = []
        elif k in payload and isinstance(payload[k], str):
            payload[k] = [payload[k]]; notes.append(f"coerce:{k}=str->list")
    if "filter" in payload and "filters" not in payload:
        payload["filters"] = payload.pop("filter")

    # filters 归一: 允许 [{dim, op, value}] 也允许 {dim: value} 简易形式
    if isinstance(payload.get("filters"), dict):
        payload["filters"] = [
            {"dim": k, "op": "eq", "value": v} for k, v in payload["filters"].items()
        ]
        notes.append("coerce:filters=dict->list")
    elif isinstance(payload.get("filters"), list):
        cleaned: list[dict[str, Any]] = []
        dropped_filters = 0
        for f in payload["filters"]:
            if isinstance(f, dict) and "dim" in f and str(f.get("dim") or "").strip():
                cleaned.append(f)
            elif isinstance(f, dict) and len(f) == 1:
                (k, v), = f.items()
                if str(k or "").strip():
                    cleaned.append({"dim": k, "op": "eq", "value": v})
                else:
                    dropped_filters += 1
            else:
                dropped_filters += 1
        if dropped_filters:
            notes.append(f"dropped_invalid_filters:{dropped_filters}")
        payload["filters"] = cleaned

    # limit 容错
    if "limit" in payload and payload["limit"] in (None, "", 0):
        payload.pop("limit")

    # 限定业务名语法校验(B1): "对象名.业务名" 两段均非空; 畸形名显式记 note,
    # 不静默丢弃(解析层会回抛候选)。join 路径由编译层从 links 解出, LLM 不得指定。
    def _check_qualified(n):
        if isinstance(n, str) and "." in n:
            obj_part, _, rest = n.partition(".")
            if not obj_part.strip() or not rest.strip():
                notes.append(f"qualified_name_malformed:{n} — 限定名需为 '对象名.业务名'")

    for k in ("metrics", "dimensions"):
        for n in (payload.get(k) or []):
            _check_qualified(n)
    for f in (payload.get("filters") or []):
        if isinstance(f, dict):
            _check_qualified(f.get("dim"))
    for f in (payload.get("having") or []):
        if isinstance(f, dict):
            _check_qualified(f.get("dim"))
    for o in (payload.get("order") or []):
        if isinstance(o, dict):
            _check_qualified(o.get("by"))

    # timeGrain -> time_grain (GraphQL-subset 驼峰别名)
    if "timeGrain" in payload and "time_grain" not in payload:
        payload["time_grain"] = payload.pop("timeGrain")
    # timeRange -> time_range (驼峰别名); time_window 与 time_range 同时给时 time_range 优先(编译层落定)
    if "timeRange" in payload and "time_range" not in payload:
        payload["time_range"] = payload.pop("timeRange")
    if payload.get("time_range") and payload.get("time_window"):
        notes.append("precedence:time_range>time_window (日历区间优先, 滚动窗口忽略)")

    # 剔除未识别字段: pydantic extra=forbid 会显式失败, 但给 LLM 一次自动纠错机会
    allowed = set(SemanticQuery.model_fields.keys())
    unknown = [k for k in payload if k not in allowed]
    if unknown:
        notes.append(f"dropped_unknown_keys:{','.join(sorted(unknown))}")
        for k in unknown:
            payload.pop(k, None)

    return payload, notes


def parse_intent(text_or_dict: Any, *, strict: bool = False) -> tuple[SemanticQuery | None, str | None, list[str]]:
    """宽容解析 -> (query, error, notes)。

    - query: 成功时的 SemanticQuery; 失败为 None
    - error: 人类可读错误; 无错为 None (可直接回喂 LLM 重试)
    - notes: 归一化过程的提示(别名/丢弃未知字段), 供审计展示
    - strict=True（LLM 工具主路）：凡丢弃未知字段或残缺 filter 即显式失败，
      不再静默剔键后按残缺口径执行；默认 False 保持 REST 等既有调用方兼容。
    """
    if isinstance(text_or_dict, SemanticQuery):
        return text_or_dict, None, []
    if isinstance(text_or_dict, str):
        raw = _loads_lenient(text_or_dict)
        if raw is None:
            return None, "intent is not a JSON object", []
    elif isinstance(text_or_dict, dict):
        raw = text_or_dict
    else:
        return None, f"unsupported intent type: {type(text_or_dict).__name__}", []

    payload, notes = _normalize_payload(raw)
    if strict:
        unknown_note = next((n for n in notes if n.startswith("dropped_unknown_keys:")), None)
        bad_filter_note = next((n for n in notes if n.startswith("dropped_invalid_filters:")), None)
        if unknown_note or bad_filter_note:
            allowed_keys = ", ".join(sorted(SemanticQuery.model_fields.keys()))
            parts: list[str] = []
            if unknown_note:
                keys = unknown_note.split(":", 1)[1]
                parts.append(f"存在未知字段 [{keys}]")
            if bad_filter_note:
                cnt = bad_filter_note.split(":", 1)[1]
                parts.append(f"有 {cnt} 个残缺 filter 无法归一（每个 filter 需含非空 dim）")
            return None, (
                "intent 参数不合法：" + "；".join(parts)
                + f"。合法契约字段: {allowed_keys}"
            ), notes
    # SQL 旁路 = 确定性拒绝(Palantir "约束到合法 IRI" 那一环): 回供错误 -> LLM 重试
    sql_hit_note = next((n for n in notes if n.startswith("forbidden_keys:")), None)
    if sql_hit_note:
        return None, sql_hit_note, notes
    # 站点不是 SQL 维度(v0.5): 站点对比由 LLM 按站点编排多次查询(每次带 site 或 datasource 名),
    # 语义层只做单站 SQL 编译——把站点塞进 dimensions 会编译出无绑定的“站点”列(口径事故)。
    _SITE_DIMS = {"站点", "站点名", "所属站点", "site", "Site", "SITE"}
    site_dims = [str(d or "").strip() for d in (payload.get("dimensions") or [])
                 if str(d or "").strip() in _SITE_DIMS]
    if site_dims:
        return None, (
            "站点不是 SQL 维度: 站点对比请按站点编排多次查询——"
            "对每个可查站点分别调用 run_semantic_query(带 site 参数, 如 '中国'/'日本'), "
            "可查站点与会话默认站点见上下文「数据源拓扑」段; 不要在 dimensions 里传站点"), notes
    try:
        q = SemanticQuery.model_validate(payload)
    except Exception as e:
        return None, f"intent validation failed: {e}", notes
    if not q.object:
        return None, "intent.object is required", notes
    return q, None, notes
