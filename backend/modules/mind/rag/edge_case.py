"""长尾边界检索：命中"这种情况下业务怎么处理"的口径声明（canonical 确定性读取）。

职责边界（与 state_machine / behavior_path / ontology-modeling 规范一致）：
- 长尾边界是**业务口径声明 + 检索对象**，不是可执行能力：它回答「异常/罕见情况下业务怎么处置」，
  把 LLM 从「自行推测例外口径」拉回已登记的业务口径；
- 数据从 `adh_ontology_models.json_content`（canonical 事实源）读取，**不从知识库文本回传**
  （KB 可能 stale，脱敏文档不得当数据通道，护栏 §7）；
- 只读业务本体（`kind <> 'system'`）：系统运营问题不得拿业务口径充数（与 behavior_path 同口径）。

失败语义：canonical 读取异常一律抛出（调用方必须显式标注降级，不得当作"无长尾边界"）。
"""
from __future__ import annotations

import json
import logging

from backend.modules.mind.rag.behavior_path import _norm

logger = logging.getLogger(__name__)


def _rule_statements(doc: dict) -> dict:
    """doc 内全部规则的 `{key: statement}`（related_rules 反查人话，不回 key 让模型猜）。"""
    return {
        str(r.get("key") or "").strip(): str(r.get("statement") or "").strip()
        for r in (doc.get("rules") or [])
        if isinstance(r, dict) and str(r.get("key") or "").strip()
    }


def _ec_entry(obj: dict, ec: dict, model_name: str, rule_statements: dict) -> dict | None:
    """单条长尾边界的下发形状；缺 name 或既无 situation 也无 handling → 不下发（宁缺勿错）。"""
    name = str(ec.get("name") or "").strip()
    situation = str(ec.get("situation") or "").strip()
    handling = str(ec.get("handling") or "").strip()
    if not name or not (situation or handling):
        return None
    out: dict = {
        "object_key": str(obj.get("key") or ""),
        "object_name": str(obj.get("display_name") or ""),
        "aliases": [str(a) for a in (obj.get("aliases") or []) if str(a or "").strip()],
        "ontology": model_name,
        "name": name,
    }
    if situation:
        out["situation"] = situation
    if handling:
        out["handling"] = handling
    rs = [str(x).strip() for x in (ec.get("related_states") or []) if str(x or "").strip()]
    if rs:
        out["related_states"] = rs
    rr: list = []
    for k in (ec.get("related_rules") or []):
        kk = str(k or "").strip()
        if not kk:
            continue
        item: dict = {"key": kk}
        stmt = rule_statements.get(kk)
        if stmt:
            item["statement"] = stmt
        rr.append(item)
    if rr:
        out["related_rules"] = rr
    return out


def collect_edge_cases() -> list:
    """全量长尾边界清单（active 业务本体；系统本体一律不读）。"""
    from backend.common.db.metadata_db import get_metadata_conn

    out: list = []
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name, json_content FROM adh_ontology_models "
                "WHERE status = 'active' AND kind <> 'system'")
            rows = cur.fetchall()
    finally:
        conn.close()
    for row in rows:
        try:
            doc = json.loads(row.get("json_content") or "{}")
        except (ValueError, TypeError):
            logger.warning("[edge_case] 模型 %s json_content 解析失败，跳过", row.get("name"))
            continue
        rule_statements = _rule_statements(doc)
        for obj in (doc.get("objects") or []):
            if not isinstance(obj, dict):
                continue
            for ec in (obj.get("edge_cases") or []):
                if not isinstance(ec, dict):
                    continue
                entry = _ec_entry(obj, ec, str(row.get("name") or ""), rule_statements)
                if entry:
                    out.append(entry)
    return out


def resolve_edge_cases(object_keys: list = None, keywords: list = None) -> list:
    """按命中对象 key / 业务关键词解析长尾边界（宁缺勿错，不猜处置口径）。

    Returns:
        [{object_key, object_name, aliases[], ontology, name, situation?, handling?,
          related_states[]?, related_rules[{key, statement?}]?}]

    命中规则：① 对象 key 与传入 key 归一后相等；② 关键词与对象 key/业务名/别名/边界名/
    情形/处置/相关状态 归一后互为子串。
    返回 [] = 确实无匹配；canonical 读取失败**抛异常**（调用方须显式标注降级）。
    """
    keys = {_norm(k) for k in (object_keys or []) if str(k).strip()}
    words = [w for w in (_norm(k) for k in (keywords or []) if str(k).strip()) if w]
    if not keys and not words:
        return []
    matched = []
    for ec in collect_edge_cases():
        hit = bool(keys and _norm(ec.get("object_key")) in keys)
        if not hit and words:
            hayl = [_norm(x) for x in
                    [ec.get("object_key"), ec.get("object_name"), ec.get("name"),
                     ec.get("situation"), ec.get("handling")]
                    + list(ec.get("aliases") or [])
                    + list(ec.get("related_states") or [])
                    if str(x or "").strip()]
            for w in words:
                if any(w in h or h in w for h in hayl if h):
                    hit = True
                    break
        if hit:
            matched.append(ec)
    return matched
