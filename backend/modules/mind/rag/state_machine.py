"""状态流转检索：命中"某对象的状态怎么变 / 卡在哪个状态"的口径声明（canonical 确定性读取）。

职责边界（与 behavior_path / ontology-modeling 规范一致）：
- 状态机是**业务口径声明 + 检索对象**，不是可执行能力：它回答「状态从 A 到 B 由什么触发、
  条件是什么、是否可逆」，把 LLM 引到正确的分析口径上（按状态维度分组、看流转卡点）；
- **不因此获得执行能力**：`by_action` 指向的动作若 `nature=static`，那是业务过程描述，
  AI 不可执行；本模块只回 nature，不回任何执行契约（perm_code / 工具名 / 入参一概不下发）；
- 数据从 `adh_ontology_models.json_content`（canonical 事实源）读取，**不从知识库文本回传**
  （KB 可能 stale，脱敏文档不得当数据通道，护栏 §7）；
- 只读业务本体（`kind <> 'system'`）：系统运营问题不得拿业务状态机充数（as-bot 域规则，
  与 behavior_path 同口径）。

失败语义：canonical 读取异常一律抛出（调用方必须显式标注降级，不得当作"无状态机"）。

多维度：同一对象可有多个相互独立的状态维度（`state_machines[]` + `dimension`），
逐条下发并带维度名——合成一条会让模型把两套值域当成同一个状态列。
"""
from __future__ import annotations

import json
import logging

from backend.modules.mind.rag.behavior_path import _norm

logger = logging.getLogger(__name__)


def _action_meta(doc: dict) -> dict:
    """doc 内全部动作的 `{key: {label, nature}}`（by_action 可能指向别的对象上的动作）。"""
    out: dict = {}
    for o in (doc.get("objects") or []):
        if not isinstance(o, dict):
            continue
        for a in (o.get("actions") or []):
            if not isinstance(a, dict):
                continue
            key = str(a.get("key") or "").strip()
            if not key:
                continue
            out[key] = {
                "label": str(a.get("label") or ""),
                "nature": str(a.get("nature") or "").strip().lower(),
            }
    return out


def _transition_entry(t: dict, prop: str, action_meta: dict) -> dict | None:
    frm = str(t.get("from") or "").strip()
    to = str(t.get("to") or "").strip()
    if not frm or not to:
        return None
    out: dict = {
        "key": str(t.get("key") or f"{prop}:{frm}->{to}").strip(),
        "from": frm,
        "to": to,
    }
    for field in ("trigger", "condition"):
        val = str(t.get(field) or "").strip()
        if val:
            out[field] = val
    if t.get("reversible") is False:
        out["reversible"] = False
    by = str(t.get("by_action") or "").strip()
    if by:
        meta = action_meta.get(by) or {}
        out["by_action"] = by
        if meta.get("label"):
            out["by_action_label"] = meta["label"]
        # nature 缺失（存量 doc 未声明）按 static 对外说：宁可说"AI 不可执行"，
        # 也不让模型以为能调（空承诺比少说危害大）。
        out["by_action_nature"] = meta.get("nature") or "static"
    return out


def _sm_entry(obj: dict, sm: dict, model_name: str, action_meta: dict) -> dict | None:
    from backend.modules.catalog.services.ontology_service import (
        _prop_enum_labels, _renderable_prop_names, _sm_derivation, _sm_props,
    )

    props = _sm_props(sm)
    renderable = _renderable_prop_names(obj)
    if not props or any(p not in renderable for p in props):
        # 属性不渲染（无业务名 / 照搬物理列名）→ 整条状态机不下发：
        # 下发就等于把物理列名当业务名告诉模型（护栏 §7）。
        return None
    prop = " + ".join(props)
    composite = len(props) > 1
    transitions = []
    for t in (sm.get("transitions") or []):
        if not isinstance(t, dict):
            continue
        entry = _transition_entry(t, prop, action_meta)
        if entry:
            transitions.append(entry)
    if not transitions:
        return None
    # 组合派生态不是任何单属性的枚举值 → 无单属性值域可校验（校验器改为强制 derivation）
    labels = set() if composite else _prop_enum_labels(obj, props[0])
    out: dict = {
        "object_key": str(obj.get("key") or ""),
        "object_name": str(obj.get("display_name") or ""),
        "aliases": [str(a) for a in (obj.get("aliases") or []) if str(a or "").strip()],
        "ontology": model_name,
        "property": prop,
        "transitions": transitions,
    }
    dim = str(sm.get("dimension") or "").strip()
    if dim:
        # 多维度必须带维度名：同一对象的两套状态机（如「可用状态」/「资质认证状态」）
        # 不带维度名，模型会把两套值域当成同一个状态列来解释。
        out["dimension"] = dim
    declared = [st for st in (sm.get("states") or [])
                if isinstance(st, dict) and str(st.get("name") or "").strip()]
    if declared:
        details: list = []
        for st in declared:
            d: dict = {"name": str(st.get("name") or "").strip()}
            meaning = str(st.get("meaning") or "").strip()
            if meaning:
                d["meaning"] = meaning
            if st.get("is_initial") is True:
                d["is_initial"] = True
            details.append(d)
        out["states"] = sorted({d["name"] for d in details})
        out["state_details"] = details
    elif labels:
        out["states"] = sorted(labels)
    if composite:
        # 组合派生：状态名由多属性共同决定，必须连同属性清单与派生规则一起下发，
        # 否则模型既不知道对应哪几列，也不知道怎么算出来的。
        out["composite"] = True
        out["properties"] = props
        deriv = _sm_derivation(sm)
        if deriv:
            out["derivation"] = deriv
    elif not labels:
        # 属性没声明 enum → from/to 值域未经校验（validate_state_machines 只 warn），
        # 必须让模型知道这些状态名不可当权威枚举用（显式标注，不是静默下发）。
        out["states_unverified"] = True
    return out


def collect_state_machines(with_stats: bool = False):
    """全量状态机清单（active 业务本体；系统本体一律不读）。

    with_stats=True 时返回 `(list, stats)`：stats 记录**实际扫过多少模型/对象**。
    只回 `[]` 会让「扫过了，确实没建状态机」与「没查到/读取失败」混为一谈——
    调用方靠它才能如实说「已扫描 N 个模型 M 个对象，均未声明状态流转」（no-silent-degradation）。
    """
    from backend.common.db.metadata_db import get_metadata_conn
    from backend.modules.catalog.services.ontology_service import _iter_state_machines

    out: list = []
    stats = {"models": 0, "objects": 0, "objects_with_state_machine": 0, "state_machines": 0}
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
        stats["models"] += 1
        try:
            doc = json.loads(row.get("json_content") or "{}")
        except (ValueError, TypeError):
            logger.warning("[state_machine] 模型 %s json_content 解析失败，跳过", row.get("name"))
            continue
        action_meta = _action_meta(doc)
        for obj in (doc.get("objects") or []):
            if not isinstance(obj, dict):
                continue
            stats["objects"] += 1
            sms = _iter_state_machines(obj)
            if sms:
                stats["objects_with_state_machine"] += 1
            for sm in sms:
                entry = _sm_entry(obj, sm, str(row.get("name") or ""), action_meta)
                if entry:
                    out.append(entry)
                    stats["state_machines"] += 1
    return (out, stats) if with_stats else out


def resolve_state_machines(object_keys: list = None, keywords: list = None,
                           with_coverage: bool = False):
    """按命中对象 key / 业务关键词解析状态流转（宁缺勿错，不猜状态机）。

    Returns:
        [{object_key, object_name, aliases[], ontology, dimension?, property,
          states[]|states_unverified, state_details[]?, transitions[...]}]
        with_coverage=True 时返回 `(matched, coverage)`，coverage =
        {models, objects, objects_with_state_machine, state_machines}。

    命中规则：① 对象 key 与传入 key 归一后相等；② 关键词与对象 key/业务名/别名/属性名/
    维度名/状态名/状态含义/触发条件 归一后互为子串。
    返回 [] = 确实无匹配；canonical 读取失败**抛异常**（调用方须显式标注降级）。
    """
    keys = {_norm(k) for k in (object_keys or []) if str(k).strip()}
    words = [w for w in (_norm(k) for k in (keywords or []) if str(k).strip()) if w]
    if with_coverage:
        sms, coverage = collect_state_machines(with_stats=True)
    else:
        sms, coverage = collect_state_machines(), None
    matched = []
    if keys or words:
        for sm in sms:
            hit = bool(keys and _norm(sm.get("object_key")) in keys)
            if not hit and words:
                hayl = [_norm(x) for x in
                        [sm.get("object_key"), sm.get("object_name"), sm.get("property"),
                         sm.get("dimension")]
                        + list(sm.get("aliases") or [])
                        + [t.get("from") for t in sm.get("transitions") or []]
                        + [t.get("to") for t in sm.get("transitions") or []]
                        + [t.get("trigger") for t in sm.get("transitions") or []]
                        + [d.get("name") for d in sm.get("state_details") or []]
                        + [d.get("meaning") for d in sm.get("state_details") or []]
                        if str(x or "").strip()]
                for w in words:
                    if any(w in h or h in w for h in hayl if h):
                        hit = True
                        break
            if hit:
                matched.append(sm)
    return (matched, coverage) if with_coverage else matched
