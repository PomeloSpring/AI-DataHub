"""Convert JSON ontology models to RDF/Turtle for Oxigraph.

The ontology model is stored in `adh_ontology_models.json_content` as:
{
    "name": "Logistics Ontology",
    "version": "1.0",
    "objects": [
        {
            "id": "obj_1",
            "class": "Shipment",
            "label": "货运单",
            "description": "...",
            "properties": [
                {"name": "weight", "type": "float", "label": "重量"},
                {"name": "origin", "type": "Port", "label": "起运港"}
            ],
            "relations": [
                {"type": "ships_via", "target": "Port", "label": "途经"}
            ],
            "constraints": [
                {"type": "required", "property": "weight"},
                {"type": "min_value", "property": "weight", "value": 0}
            ]
        }
    ],
    "enums": [...],
    "mappings": [...]
}

This module converts that structure into OWL/RDFS RDF triples.
"""

import json
import logging
from typing import Any

from backend.common.rdf.namespaces import ADH_NS, TURTLE_PREFIXES

logger = logging.getLogger(__name__)


def ontology_json_to_turtle(json_content: str | dict, datasource_id: int = 0) -> str:
    """Convert an ontology JSON model to Turtle serialization.

    Args:
        json_content: The ontology model JSON (string or parsed dict).
        datasource_id: Datasource ID for scoping the named graph.

    Returns:
        Turtle-formatted RDF string ready for Oxigraph loading.
    """
    if isinstance(json_content, str):
        model = json.loads(json_content)
    else:
        model = json_content

    lines = [TURTLE_PREFIXES, ""]
    model_name = _safe_uri(model.get("name", "ontology"))
    model_iri = f"adh:{model_name}"

    # Ontology declaration
    lines.append(f"{model_iri} a owl:Ontology ;")
    lines.append(f'    rdfs:label "{model.get("name", "Ontology")}" ;')
    if model.get("description"):
        lines.append(f'    rdfs:comment "{_escape(model["description"])}" .')
    else:
        lines[-1] = lines[-1].rstrip(" ;") + " ."
    lines.append("")

    # Process each object → owl:Class
    objects = model.get("objects") or []
    # 状态索引必须先于对象循环建好：规则 governs_states / 长尾边界 related_states
    # 只给状态业务名，要靠它反查 state IRI（跨对象同名状态不能串味）。
    state_index = _collect_state_index(objects)
    for obj in objects:
        _emit_class(lines, obj, model_name, state_index)
    state_by_label: dict = {}
    for (_okey, _label), _s_iri in state_index.items():
        state_by_label.setdefault(_label, []).append(_s_iri)

    # ── M3 规则 / M4 场景节点（图谱知识图谱化：规则作用域与场景编排可视觉追踪）──
    for rule in (model.get("rules") or []):
        rkey = str(rule.get("key") or "").strip()
        if not rkey:
            continue
        r_iri = f"adh:rule:{_safe_uri(rkey)}"
        lines.append(f"{r_iri} a adh:Rule ;")
        stmt = _escape(str(rule.get("statement") or rkey))[:120]
        lines.append(f'    rdfs:label "{stmt}"@zh ;')
        rtype = _escape(str(rule.get("type") or ""))
        lines.append(f'    adh:ruleType "{rtype}"^^xsd:string ;')
        cat = str(rule.get("category") or "").strip()
        if cat:
            lines.append(f'    adh:ruleCategory "{_escape(cat)}"^^xsd:string ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."
        # 旧形态 enforcement：规则约束哪些对象 / 管控哪个动作
        enf = rule.get("enforcement") or {}
        for tgt in (enf.get("applies_to") or []):
            tgt_iri = _class_iri(str(tgt))
            lines.append(f"{r_iri} adh:governs {tgt_iri} .")
        act_ref = str(enf.get("action") or "").strip()
        if act_ref and act_ref != "*":
            lines.append(f"{r_iri} adh:controls adh:act:{_safe_uri(act_ref)} .")
        # 新形态 trigger{on_kind, on, phase}：规则 = 触发条件。
        # 历史缺口：只投影 enforcement.applies_to，而规则实际用的是 trigger.on →
        # 规则↔对象在图上**一条边都没连**，「这个对象受什么规则约束」图检索查不到。
        owner_keys: list = []
        trig = rule.get("trigger")
        if isinstance(trig, dict):
            on_kind = str(trig.get("on_kind") or "").strip()
            on = trig.get("on")
            if isinstance(on, (list, tuple)):
                ons = [str(x).strip() for x in on if str(x).strip()]
            else:
                ons = [str(on).strip()] if str(on or "").strip() else []
            phase = str(trig.get("phase") or "").strip()
            if phase:
                lines.append(f'{r_iri} adh:rulePhase "{_escape(phase)}"^^xsd:string .')
            for t in ons:
                if on_kind == "object":
                    lines.append(f"{r_iri} adh:triggerOn {_class_iri(t)} .")
                    # 反向归属边（对象→规则）：总览图按「被归属」过滤节点，规则若只作主语
                    # 会整类不入图，连带规则↔状态/动作的边全被悬空剪枝（历史缺口）。
                    lines.append(f"{_class_iri(t)} adh:hasRule {r_iri} .")
                    owner_keys.append(t)
                elif on_kind == "action":
                    lines.append(f"{r_iri} adh:triggerAction adh:act:{_safe_uri(t)} .")
                elif on_kind == "scenario":
                    lines.append(f"{r_iri} adh:triggerScenario adh:scenario:{_safe_uri(t)} .")
        for ro in (rule.get("related_objects") or []):
            rk = str(ro).strip()
            if rk:
                lines.append(f"{r_iri} adh:ruleObject {_class_iri(rk)} .")
                lines.append(f"{_class_iri(rk)} adh:hasRule {r_iri} .")
                owner_keys.append(rk)
        for ga in (rule.get("governs_actions") or []):
            gk = str(ga).strip()
            if gk:
                lines.append(f"{r_iri} adh:governsAction adh:act:{_safe_uri(gk)} .")
        for gs in (rule.get("governs_states") or []):
            for s_iri in _resolve_state_iris(state_index, state_by_label,
                                             owner_keys, str(gs).strip()):
                lines.append(f"{r_iri} adh:governsState {s_iri} .")
    if model.get("rules"):
        lines.append("")
    for scn in (model.get("scenarios") or []):
        skey = str(scn.get("key") or "").strip()
        if not skey:
            continue
        s_iri = f"adh:scenario:{_safe_uri(skey)}"
        lines.append(f"{s_iri} a adh:Scenario ;")
        stitle = _escape(str(scn.get("title") or skey))
        lines.append(f'    rdfs:label "{stitle}"@zh ;')
        if scn.get("goal"):
            sgoal = _escape(str(scn["goal"]))
            lines.append(f'    adh:effect "{sgoal}"^^xsd:string ;')
        # 场景的业务语义：何时发生 / 谁参与 / 走完得到什么。
        # 缺了它们，图上只有「场景→对象/动作」的结构，问「这条链路什么情况下走、
        # 结果是什么」查不到。
        if str(scn.get("trigger") or "").strip():
            lines.append(f'    adh:scenarioTrigger "{_escape(str(scn["trigger"]).strip())}"^^xsd:string ;')
        if str(scn.get("result") or "").strip():
            lines.append(f'    adh:scenarioResult "{_escape(str(scn["result"]).strip())}"^^xsd:string ;')
        for actor in (scn.get("actors") or []):
            a = str(actor).strip()
            if a:
                lines.append(f'    adh:scenarioActor "{_escape(a)}"^^xsd:string ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."
        for tgt in (scn.get("uses_objects") or []):
            lines.append(f"{s_iri} adh:usesObject {_class_iri(str(tgt))} .")
        for act in (scn.get("uses_actions") or []):
            lines.append(f"{s_iri} adh:usesAction adh:act:{_safe_uri(str(act))} .")
        for rk in (scn.get("uses_rules") or []):
            lines.append(f"{s_iri} adh:usesRule adh:rule:{_safe_uri(str(rk))} .")
    if model.get("scenarios"):
        lines.append("")

    # ── 行为路径（scenarios[].path）：关键路径/用户指定路径的有序步骤图 ──
    # 只参与检索与图展开，不参与 SQL JOIN：link_graph._iri_key 只认 obj: 前缀，
    # path:/step: 节点天然不会被 planner 误当关系链（路径是口径声明，不是关联关系）。
    _emit_paths(lines, model.get("scenarios") or [])

    # ── 任务流（scenarios[].flow）：场景→有序步骤→动作/规则门的可遍历链路 ──
    # 与 uses_actions（平铺清单）的区别：flow 表达先后顺序与「上一步产出喂下一步」。
    # 只参与检索与图展开，不参与 SQL JOIN（link_graph._iri_key 只认 obj: 前缀）。
    _emit_flows(lines, model.get("scenarios") or [], objects)

    # Process enums → owl:Class with owl:oneOf
    for enum in model.get("enums", []):
        _emit_enum(lines, enum, model_name)

    # Process mappings → owl:ObjectProperty
    for mapping in model.get("mappings", []):
        _emit_mapping(lines, mapping, model_name)

    return "\n".join(lines)


def build_sparql_insert_from_turtle(turtle_str: str, graph_uri: str) -> str:
    """Wrap Turtle data into a SPARQL INSERT DATA statement for a named graph.

    Note: For large datasets, prefer using OxigraphClient.load_rdf() which
    uses the PUT /store endpoint directly. This method is for small incremental
    updates via SPARQL UPDATE.
    """
    # SPARQL INSERT DATA doesn't support prefixes in all implementations,
    # so we use the PUT /store endpoint for bulk loads instead.
    # This is a convenience wrapper for small updates.
    return f"# Use OxigraphClient.load_rdf() for bulk loading.\n# Graph: {graph_uri}\n{turtle_str}"


# ── Internal emitters ────────────────────────────────────────────────

def _path_iri(key: str) -> str:
    return f"adh:path:{_safe_uri(key)}"


def _step_iri(path_key: str, order: Any) -> str:
    return f"adh:step:{_safe_uri(path_key)}_{_safe_uri(str(order))}"


def _emit_paths(lines: list[str], scenarios: list) -> None:
    """Emit ordered behavior paths (funnel / critical path) as traversable step graphs.

    canonical 位置: scenarios[].path = {entity, event_time, window_sec, steps[]}。
    投影成 adh:Path + reified adh:PathStep（与 adh:Link 同一手法：可遍历边 +
    携带实现细节的具化节点），步序用 adh:stepOrder，相邻用 adh:nextStep，
    便于图检索回答"关键路径有哪些步骤/下一步是什么"。
    只写业务名：实体/时间/事件均为本体维度或枚举业务名，物理谓词不上图。
    """
    emitted = False
    for scn in scenarios or []:
        path = scn.get("path")
        if not isinstance(path, dict):
            continue
        pkey = str(path.get("key") or scn.get("key") or "").strip()
        if not pkey:
            continue
        emitted = True
        p_iri = _path_iri(pkey)
        scenario_iri = f"adh:scenario:{_safe_uri(str(scn.get('key') or pkey))}"
        title = _escape(str(path.get("title") or scn.get("title") or pkey))
        lines.append(f"{p_iri} a adh:Path ;")
        lines.append(f'    rdfs:label "{title}"@zh ;')
        lines.append(f"    adh:pathOf {scenario_iri} ;")
        if path.get("entity"):
            lines.append(f'    adh:pathEntity "{_escape(str(path["entity"]))}"^^xsd:string ;')
        if path.get("event_time"):
            lines.append(f'    adh:pathTime "{_escape(str(path["event_time"]))}"^^xsd:string ;')
        win = path.get("window_sec")
        if str(win or "").strip().isdigit():
            lines.append(f'    adh:pathWindow "{int(win)}"^^xsd:integer ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."

        steps = [s for s in (path.get("steps") or []) if isinstance(s, dict)]
        step_iris: list[tuple[str, dict]] = []
        for i, st in enumerate(steps, start=1):
            raw_order = st.get("order") or i
            try:
                order = int(raw_order)
            except (TypeError, ValueError):
                order = i      # 步序写错时按出现序落图（校验层已在保存侧报错）
            s_iri = _step_iri(pkey, order)
            step_iris.append((s_iri, st))
            sname = _escape(str(st.get("name") or st.get("key") or f"第{order}步"))
            lines.append(f"{s_iri} a adh:PathStep ;")
            lines.append(f'    rdfs:label "{sname}"@zh ;')
            lines.append(f"    adh:stepOf {p_iri} ;")
            lines.append(f'    adh:stepOrder "{int(order)}"^^xsd:integer ;')
            if st.get("event"):
                lines.append(f'    adh:stepEvent "{_escape(str(st["event"]))}"^^xsd:string ;')
            if st.get("key"):
                lines.append(f'    adh:stepKey "{_escape(str(st["key"]))}"^^xsd:string ;')
            lines[-1] = lines[-1].rstrip(" ;") + " ."
            lines.append(f"{p_iri} adh:hasStep {s_iri} .")
            obj_ref = str(st.get("object_key") or "").strip()
            if obj_ref:
                lines.append(f"{s_iri} adh:stepOn {_class_iri(obj_ref)} .")
        for (cur, _st), (_nxt_iri, _nxt) in zip(step_iris, step_iris[1:]):
            lines.append(f"{cur} adh:nextStep {_nxt_iri} .")
    if emitted:
        lines.append("")


def _flow_iri(key: str) -> str:
    return f"adh:flow:{_safe_uri(key)}"


def _flow_step_iri(flow_key: str, order: Any) -> str:
    return f"adh:fstep:{_safe_uri(flow_key)}_{_safe_uri(str(order))}"


def _emit_flows(lines: list[str], scenarios: list, objects: list | None = None) -> None:
    """把场景任务流投影成有序步骤图（任务联动的可遍历链路）。

    canonical 位置: scenarios[].flow = [{order, action, purpose, produces, consumes, gated_by}]。
    与 uses_actions（平铺清单）的区别：flow 回答"这个任务按什么顺序做、下一步是什么、
    上一步产出交给谁、卡在哪道规则"。投影后 adh:nextStep / adh:stepAction / adh:stepGatedBy
    即可在图上从左到右串起来（与血缘页同一 LR 方向语义）。

    步骤标题口径：action_label（系统本体由 _attach_flow_bindings 注入）→ doc 内该动作的
    业务名（objects[].actions[].label）→ action key → 第N步。
    业务本体的 flow 步骤按 ontology-modeling §10.1 **不得手写** action_label，
    若此处不按 doc 反查动作业务名，图上只能显示 user.a05 这类 key——
    用户点开步骤看到的是编号而不是「这一步在做什么」（历史缺陷）。
    """
    action_labels: dict[str, str] = {}
    for obj in (objects or []):
        if not isinstance(obj, dict):
            continue
        for act in (obj.get("actions") or []):
            if not isinstance(act, dict):
                continue
            akey = str(act.get("key") or "").strip()
            alabel = str(act.get("label") or "").strip()
            if akey and alabel:
                action_labels[akey] = alabel
    emitted = False
    for scn in scenarios or []:
        flow = scn.get("flow")
        if not isinstance(flow, list) or not flow:
            continue
        skey = str(scn.get("key") or "").strip()
        if not skey:
            continue
        emitted = True
        scenario_iri = f"adh:scenario:{_safe_uri(skey)}"
        f_iri = _flow_iri(skey)
        lines.append(f"{f_iri} a adh:TaskFlow ;")
        lines.append(f'    rdfs:label "{_escape(str(scn.get("title") or skey))}"@zh ;')
        lines.append(f"    adh:flowOf {scenario_iri} .")

        ordered: list[tuple[int, dict]] = []
        for i, st in enumerate([x for x in flow if isinstance(x, dict)], start=1):
            raw = st.get("order")
            try:
                order = int(raw if raw is not None else i)
            except (TypeError, ValueError):
                order = i      # 步序写错时按出现序落图（保存侧已 error）
            ordered.append((order, st))
        ordered.sort(key=lambda x: x[0])

        prev_iri = ""
        for order, st in ordered:
            s_iri = _flow_step_iri(skey, order)
            act = str(st.get("action") or "").strip()
            label = (str(st.get("action_label") or "").strip()
                     or action_labels.get(act, "")
                     or act
                     or f"第{order}步")
            lines.append(f"{s_iri} a adh:FlowStep ;")
            lines.append(f'    rdfs:label "{_escape(label)}"@zh ;')
            lines.append(f"    adh:stepOfFlow {f_iri} ;")
            lines.append(f'    adh:stepOrder "{order}"^^xsd:integer .')
            # 反向归属边（任务流→步骤）：与 hasRule 同因——步骤只作主语时会被
            # 「被归属」过滤整类丢掉，任务流在总览图上就断成孤点。
            lines.append(f"{f_iri} adh:hasFlowStep {s_iri} .")
            if act:
                lines.append(f"{s_iri} adh:stepAction adh:act:{_safe_uri(act)} .")
            if st.get("purpose"):
                lines.append(f'{s_iri} adh:effect "{_escape(str(st["purpose"]))}"^^xsd:string .')
            if st.get("channel"):
                lines.append(f'{s_iri} adh:stepChannel "{_escape(str(st["channel"]))}"^^xsd:string .')
            if st.get("perm_code"):
                lines.append(f'{s_iri} adh:stepPerm "{_escape(str(st["perm_code"]))}"^^xsd:string .')
            if st.get("produces"):
                lines.append(f'{s_iri} adh:stepProduces "{_escape(str(st["produces"]))}"^^xsd:string .')
            if st.get("consumes"):
                lines.append(f'{s_iri} adh:stepConsumes "{_escape(str(st["consumes"]))}"^^xsd:string .')
            for rk in (st.get("gated_by") or []):
                lines.append(f"{s_iri} adh:stepGatedBy adh:rule:{_safe_uri(str(rk))} .")
            if prev_iri:
                lines.append(f"{prev_iri} adh:nextStep {s_iri} .")
            prev_iri = s_iri
    if emitted:
        lines.append("")


def _iter_state_machines(obj: dict) -> list:
    """归一对象级状态机声明（与 ontology_service._iter_state_machines 同口径）。

    `state_machines[]` 是规范形态（同一对象可有多个相互独立的状态维度，用 dimension 区分）；
    `state_machine`（单维度简写）继续被接受。此处不 import 服务层：rdf 属 common，
    不得反向依赖 modules。
    """
    out: list = []
    sms = obj.get("state_machines")
    if isinstance(sms, list):
        out.extend([s for s in sms if isinstance(s, dict)])
    sm = obj.get("state_machine")
    if isinstance(sm, dict):
        out.append(sm)
    return out


def _sm_states(sm: dict) -> list:
    """状态机的状态清单；**列表序号即 state IRI 后缀**，索引与投影必须同源。

    显式 states[] 优先；缺省时从 transitions 的 from/to 派生（与校验器
    `_sm_state_names` 同口径）——否则只有迁移没有状态节点，规则 governs_states /
    长尾边界 related_states 引用的状态在图上查不到。
    """
    out: list = []
    seen: set = set()
    for st in (sm.get("states") or []):
        if not isinstance(st, dict):
            continue
        n = str(st.get("name") or "").strip()
        if not n or n in seen:
            continue
        seen.add(n)
        out.append(st)
    if out:
        return out
    for tr in (sm.get("transitions") or []):
        if not isinstance(tr, dict):
            continue
        for f in ("from", "to"):
            n = str(tr.get(f) or "").strip()
            if n and n not in seen:
                seen.add(n)
                out.append({"name": n})
    return out


def _resolve_state_iris(state_index: dict, by_label: dict, owner_keys: list, label: str) -> list:
    """规则 governs_states 的状态标签 → state IRI（对象限定优先，不猜）。

    governs_states 只给业务标签（校验口径 = doc 内存在即可），不给对象。
    先在规则自己绑定的对象（trigger.on / related_objects）里找；找不到再看全图——
    全图同名多于一个说明同名状态跨对象存在（如「已启用」）而规则没说清是哪个，
    此时**不连边**（宁缺勿错）并记 warning，避免图上出现「规则约束了错误对象的状态」
    这种假关联。
    """
    if not label:
        return []
    hits = list(dict.fromkeys(
        state_index[(k, label)] for k in owner_keys if (k, label) in state_index
    ))
    if hits:
        return hits
    cands = by_label.get(label) or []
    if len(cands) == 1:
        return cands
    if len(cands) > 1:
        logger.warning("规则约束的状态 %r 在 %d 个对象上同名且规则未限定对象，"
                       "不投影 governsState 边（避免假关联）", label, len(cands))
    return []


def _sm_props(sm: dict) -> list:
    """状态机流转的属性业务名清单（与 ontology_service._sm_props 同口径）。

    `property` 单属性 / `properties[]` 组合派生二选一（同时存在由校验器判 error）。
    此处不 import 服务层：rdf 属 common，不得反向依赖 modules。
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


def _sm_key(obj_key: str, prop_name: str) -> str:
    """状态机 local key：对象 key + 属性业务名（同对象可有多维度状态机）。"""
    return _safe_uri(f"{obj_key}.{prop_name}")


def _collect_state_index(objs: list) -> dict:
    """扫全部对象的状态机，建立 (对象key, 状态标签) → state IRI 索引。

    规则 governs_states / 长尾边界 related_states 只给**状态标签**（字典业务名），
    不给对象；同名状态跨对象存在（如「已启用」），必须按对象限定才不会串味。
    """
    idx: dict = {}
    for obj in (objs or []):
        if not isinstance(obj, dict):
            continue
        okey = _object_class_key(obj)
        for sm in _iter_state_machines(obj):
            props = _sm_props(sm)
            if not props:
                continue
            prop_name = "+".join(props)
            smk = _sm_key(okey, prop_name)
            for i, st in enumerate(_sm_states(sm)):
                idx[(okey, str(st["name"]).strip())] = f"adh:state:{smk}.{i}"
    return idx


def _emit_state_machines(lines: list[str], obj: dict, key: str) -> None:
    """把对象级 state_machines[] 投影成可遍历的状态流转图。

    canonical 位置: objects[].state_machines[] = {dimension?, property, states[],
    transitions[{from, to, trigger?, by_action?}]}。
    投影后 adh:nextState（状态→状态）可直接回答「下一步是什么」，加上
    adh:transitionByAction 就能回答「哪个动作推动这一步」——这正是「状态流转的
    业务逻辑」在图上可检索的形态。
    只写业务名：property 是属性业务名、状态名是字典标签，物理列不上图（护栏 §7）。
    """
    for sm in _iter_state_machines(obj):
        props = _sm_props(sm)
        states = _sm_states(sm)
        if not props or not states:
            continue
        prop_name = "+".join(props)
        smk = _sm_key(key, prop_name)
        sm_iri = f"adh:sm:{smk}"
        dim = str(sm.get("dimension") or "").strip()
        deriv = str(sm.get("derivation") or "").strip()
        lines.append(f"{sm_iri} a adh:StateMachine ;")
        lines.append(f'    rdfs:label "{_escape(prop_name)}状态流转"@zh ;')
        # 组合派生：每个属性各投一条 smProperty（单属性形态仍是一条，口径不变）
        for p in props:
            lines.append(f'    adh:smProperty "{_escape(p)}"^^xsd:string ;')
        if dim:
            lines.append(f'    adh:smDimension "{_escape(dim)}"^^xsd:string ;')
        if deriv:
            lines.append(f'    adh:smDerivation "{_escape(deriv)}"^^xsd:string ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."
        lines.append(f"{_class_iri(key)} adh:hasStateMachine {sm_iri} .")

        # 状态节点：序号保证 IRI 唯一（状态名 safe_uri 后可能撞车），label 用业务名
        state_iri: dict[str, str] = {}
        for i, st in enumerate(states):
            label = str(st.get("name") or "").strip()
            if not label:
                continue
            s_iri = f"adh:state:{smk}.{i}"
            state_iri[label] = s_iri
            lines.append(f"{s_iri} a adh:State ;")
            lines.append(f'    rdfs:label "{_escape(label)}"@zh ;')
            if st.get("meaning"):
                lines.append(f'    adh:effect "{_escape(str(st["meaning"]))}"^^xsd:string ;')
            lines.append(f'    adh:isInitial "{1 if st.get("is_initial") else 0}"^^xsd:boolean .')
            lines.append(f"{sm_iri} adh:hasState {s_iri} .")

        # 迁移：具化节点（携带 trigger / by_action）+ 派生可遍历 nextState 边
        for j, tr in enumerate(sm.get("transitions") or []):
            if not isinstance(tr, dict):
                continue
            frm = str(tr.get("from") or "").strip()
            to = str(tr.get("to") or "").strip()
            f_iri, t_iri = state_iri.get(frm), state_iri.get(to)
            if not f_iri or not t_iri:
                continue
            t_iri_node = f"adh:trans:{smk}.{j}"
            lines.append(f"{t_iri_node} a adh:Transition ;")
            lines.append(f'    rdfs:label "{_escape(frm)} → {_escape(to)}"@zh ;')
            if tr.get("trigger"):
                lines.append(f'    adh:effect "{_escape(str(tr["trigger"]))}"^^xsd:string ;')
            if tr.get("condition"):
                lines.append(f'    adh:transitionCondition "{_escape(str(tr["condition"]))}"^^xsd:string ;')
            lines[-1] = lines[-1].rstrip(" ;") + " ."
            lines.append(f"{sm_iri} adh:hasTransition {t_iri_node} .")
            lines.append(f"{t_iri_node} adh:transitionFrom {f_iri} .")
            lines.append(f"{t_iri_node} adh:transitionTo {t_iri} .")
            by = str(tr.get("by_action") or "").strip()
            if by:
                lines.append(f"{t_iri_node} adh:transitionByAction adh:act:{_safe_uri(by)} .")
            lines.append(f"{f_iri} adh:nextState {t_iri} .")
        lines.append("")


def _emit_edge_cases(lines: list[str], obj: dict, key: str, state_index: dict) -> None:
    """把对象级 edge_cases[]（长尾边界）投影成节点 + 指向状态/规则的边。

    canonical 位置: objects[].edge_cases[] = {name, situation, handling,
    related_states[]?, related_rules[]?}。related_states 只给本对象状态标签，
    按 (对象key, 标签) 查索引，避免跨对象同名状态串味。
    """
    for i, ec in enumerate(obj.get("edge_cases") or []):
        if not isinstance(ec, dict):
            continue
        name = str(ec.get("name") or "").strip()
        if not name:
            continue
        ec_iri = f"adh:ec:{_safe_uri(key)}.{i}"
        lines.append(f"{ec_iri} a adh:EdgeCase ;")
        lines.append(f'    rdfs:label "{_escape(name)}"@zh ;')
        if ec.get("situation"):
            lines.append(f'    adh:situation "{_escape(str(ec["situation"]))}"^^xsd:string ;')
        if ec.get("handling"):
            lines.append(f'    adh:effect "{_escape(str(ec["handling"]))}"^^xsd:string ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."
        lines.append(f"{_class_iri(key)} adh:hasEdgeCase {ec_iri} .")
        for st in (ec.get("related_states") or []):
            s_iri = state_index.get((key, str(st).strip()))
            if s_iri:
                lines.append(f"{ec_iri} adh:edgeCaseState {s_iri} .")
            else:
                # 长尾边界挂在对象上，「相关状态」只认本对象状态机；引用了别对象的状态
                # 时不连边（宁缺勿错）但必须可诊断，不能静默丢。
                logger.warning("对象 %s 的长尾边界 %r 引用状态 %r 不在本对象状态机内，"
                               "未投影 edgeCaseState 边", key, name, str(st).strip())
        for rk in (ec.get("related_rules") or []):
            rkey = str(rk).strip()
            if rkey:
                lines.append(f"{ec_iri} adh:edgeCaseRule adh:rule:{_safe_uri(rkey)} .")


def _emit_notes(lines: list[str], obj: dict, key: str) -> None:
    """把对象级 notes[]（口径说明）投影成节点。

    canonical 位置: objects[].notes[] = [str, ...]。纯文字口径，不带物理信息。
    """
    for i, note in enumerate(obj.get("notes") or []):
        text = str(note or "").strip()
        if not text:
            continue
        n_iri = f"adh:note:{_safe_uri(key)}.{i}"
        lines.append(f"{n_iri} a adh:Note ;")
        lines.append(f'    rdfs:label "{_escape(text[:60])}"@zh ;')
        lines.append(f'    adh:effect "{_escape(text)}"^^xsd:string .')
        lines.append(f"{_class_iri(key)} adh:hasNote {n_iri} .")


def _class_iri(key: str) -> str:
    """IRI for an ontology object class (namespaced to avoid colliding with
    the physical adh:table: / adh:col: nodes built by the graph store)."""
    return f"adh:obj:{_safe_uri(key)}"


def _object_class_key(obj: dict) -> str:
    """单个 canonical 对象的类名 local key（与 _emit_class 的 key 派生链严格同源）。

    历史 doc（尤其旧模型）可能没有 key，退到 object_key/class/id/primary_table；
    与 _emit_class 不一致会让同步状态徽章按错误的 key 集去比对、误报滞后。
    """
    return str(obj.get("key") or obj.get("object_key") or obj.get("class") or obj.get("id")
               or str(obj.get("primary_table") or "").strip() or "Unknown")


def ontology_class_keys(model: dict | str) -> set[str]:
    """返回一个本体模型所有对象类的 local key 集（已 _safe_uri 归一）。

    供同步状态徽章按本模型口径比对图内类（多模型共享 ds:0 时不能拿全图类数比单模型数）。
    接受 model dict（含 objects 或 json_content）或 json_content 字符串。
    """
    if isinstance(model, str):
        try:
            model = json.loads(model)
        except (ValueError, TypeError):
            return set()
    if not isinstance(model, dict):
        return set()
    objects = model.get("objects")
    if objects is None:
        jc = model.get("json_content")
        if isinstance(jc, str):
            try:
                objects = (json.loads(jc) or {}).get("objects")
            except (ValueError, TypeError):
                objects = None
        elif isinstance(jc, dict):
            objects = jc.get("objects")
    keys: set[str] = set()
    for obj in (objects or []):
        if isinstance(obj, dict):
            keys.add(_safe_uri(_object_class_key(obj)))
    return keys


def ontology_scenario_keys(model: dict | str) -> set[str]:
    """返回一个本体模型所有场景的 local key 集（已 _safe_uri 归一）。

    与 ontology_class_keys 同口径（接受 model dict 或 json_content 字符串）。场景是任务流
    链路的挂点（``adh:flow:{key} --adh:flowOf--> adh:scenario:{key}``，见 _emit_flows）：
    按模型聚焦图谱时要拿它当种子，否则「场景没引用本模型对象」的模型整条任务流都不入图
    （TaskFlow 隔 2 跳、FlowStep 隔 3 跳，一跳邻居口径必然砍掉）。
    """
    if isinstance(model, str):
        try:
            model = json.loads(model)
        except (ValueError, TypeError):
            return set()
    if not isinstance(model, dict):
        return set()
    scenarios = model.get("scenarios")
    if scenarios is None:
        jc = model.get("json_content")
        if isinstance(jc, str):
            try:
                scenarios = (json.loads(jc) or {}).get("scenarios")
            except (ValueError, TypeError):
                scenarios = None
        elif isinstance(jc, dict):
            scenarios = jc.get("scenarios")
    keys: set[str] = set()
    for scn in (scenarios or []):
        if isinstance(scn, dict):
            skey = str(scn.get("key") or "").strip()
            if skey:
                keys.add(_safe_uri(skey))
    return keys


def _emit_class(lines: list[str], obj: dict, model_name: str, state_index: dict | None = None):
    """Emit an ontology object as an owl:Class plus its traversable links.

    Accepts the canonical ontology_service schema
    (key / display_name / aliases / primary_table / properties[].column / links[])
    and stays backward-compatible with the legacy class / relations schema.

    The important addition over the old behaviour: each link is emitted as an
    *instance-level* triple (``adh:linkedTo``) so a single SPARQL property path
    can walk the object graph, plus a reified ``adh:Link`` node carrying the
    physical JOIN expression so it survives one-shot traversal.
    """
    # canonical 字段名是 key / display_name；但历史 doc（尤其 kind='source'）用旧名
    # object_key / name。不认它们会让同一模型的所有对象都落到同一个 `Unknown` 类上
    # （实测源图 4 个对象只剩 1 个节点），于是图谱、遍历、同步状态徽章全部失真。
    key = _object_class_key(obj)
    class_iri = _class_iri(key)
    label = obj.get("display_name") or obj.get("name") or obj.get("label") or key

    # Dual-typed: owl:Class (consumed by the ontology_traversal SPARQL) plus
    # adh:Term so the existing "业务知识图" visualization renders it without a
    # frontend change (that view queries adh:Term/Metric/Dimension nodes).
    lines.append(f"{class_iri} a owl:Class , adh:Term ;")
    lines.append(f'    rdfs:label "{_escape(str(label))}"@zh ;')
    if obj.get("description"):
        desc = _escape(str(obj["description"]))
        lines.append(f'    rdfs:comment "{desc}"@zh ;')
        lines.append(f'    adh:comment "{desc}"^^xsd:string ;')
    if obj.get("primary_table"):
        lines.append(f'    adh:primaryTable "{_escape(str(obj["primary_table"]))}"^^xsd:string ;')
    # 业务本体路由指针（路由索引层）：目标源本体/数据源/对象 + 源内过滤提示。
    # 只投影 name 级标识（与护栏 §7 一致），供业务图 ds:0 的路由消费与图谱展示。
    route = obj.get("route")
    if isinstance(route, dict) and route:
        if route.get("source_ontology"):
            lines.append(f'    adh:routeSource "{_escape(str(route["source_ontology"]))}"^^xsd:string ;')
        if route.get("datasource_name"):
            lines.append(f'    adh:routeDatasource "{_escape(str(route["datasource_name"]))}"^^xsd:string ;')
        if route.get("object_key"):
            lines.append(f'    adh:routeObject "{_escape(str(route["object_key"]))}"^^xsd:string ;')
        if route.get("mode"):
            lines.append(f'    adh:routeMode "{_escape(str(route["mode"]))}"^^xsd:string ;')
        for hint in (route.get("filter_hints") or []):
            dim = str((hint or {}).get("dimension") or "")
            if dim:
                lines.append(f'    adh:routeFilterHint "{_escape(dim)}"^^xsd:string ;')
    for alias in (obj.get("aliases") or []):
        # 英文别名以 @en 标签，便于 SPARQL 根据语言过滤；中文默认 @zh。
        lang = "en" if _is_ascii(str(alias)) else "zh"
        lines.append(f'    skos:altLabel "{_escape(str(alias))}"@{lang} ;')
    # 执行绑定徒章（Phase 2）：将语义层已解析好的 query_mode/size_class/
    # catalog_ref/permission_tokens 直接写图，供图谱徒章与 traversal 回传。
    binding = obj.get("execution_binding") or {}
    emitted_binding = False
    if isinstance(binding, dict) and binding:
        qm = binding.get("query_mode")
        sc = binding.get("size_class")
        cr = binding.get("catalog_ref")
        afs = binding.get("allow_full_scan")
        st = binding.get("sync_state")
        if qm:
            lines.append(f'    adh:queryMode "{_escape(str(qm))}"^^xsd:string ;')
            emitted_binding = True
        if sc:
            lines.append(f'    adh:sizeClass "{_escape(str(sc))}"^^xsd:string ;')
            emitted_binding = True
        if cr:
            lines.append(f'    adh:catalogRef "{_escape(str(cr))}"^^xsd:string ;')
            emitted_binding = True
        if afs is not None:
            lines.append(f'    adh:allowFullScan "{1 if int(afs or 0) else 0}"^^xsd:boolean ;')
            emitted_binding = True
        if st:
            lines.append(f'    adh:syncState "{_escape(str(st))}"^^xsd:string ;')
            emitted_binding = True
    lines[-1] = lines[-1].rstrip(" ;") + " ."
    lines.append("")

    # Object → Table 的 boundTo 边（数据血缘链：Object-boundTo-Table-Column-DataSource）
    phys = obj.get("primary_table") or ""
    if emitted_binding and phys:
        table_iri = f"adh:table:{_safe_uri(str(phys))}"
        lines.append(f"{class_iri} adh:boundTo {table_iri} .")
        for tok in (binding.get("permission_tokens") or []):
            lines.append(f'{class_iri} adh:permToken "{_escape(str(tok))}"^^xsd:string .')
        for mc in (binding.get("masked_columns") or []):
            lines.append(f'{class_iri} adh:maskedColumn "{_escape(str(mc))}"^^xsd:string .')
        lines.append("")

    # Physical column mapping (dedup) — used to expand objects back to tables.
    seen_cols: set[str] = set()
    for prop in obj.get("properties", []):
        column = prop.get("column")
        if column and str(column) not in seen_cols:
            seen_cols.add(str(column))
            lines.append(f'{class_iri} adh:mapsColumn "{_escape(str(column))}"^^xsd:string .')
    if seen_cols:
        lines.append("")

    # ── 语义展开节点（M2 行为 / 属性维度 / 派生指标）──
    # 图谱知识图谱化：对象周围以连线呈现可分析的语义单元，而非只有对象间 link。
    for act in (obj.get("actions") or []):
        akey = str(act.get("key") or "").strip()
        if not akey:
            continue
        act_iri = f"adh:act:{_safe_uri(akey)}"
        lines.append(f"{act_iri} a adh:Action ;")
        lines.append(f'    rdfs:label "{_escape(str(act.get("label") or akey))}"@zh ;')
        lines.append(f'    adh:actionKey "{_escape(akey)}"^^xsd:string ;')
        lines.append(f'    adh:readOnly "{1 if act.get("read_only") else 0}"^^xsd:boolean ;')
        # nature：static=业务过程描述（只读用于分析）/ dynamic=可执行。动作性质必须上图，
        # 否则 AI 无法区分「能分析」与「能代做」。
        if act.get("nature"):
            lines.append(f'    adh:actionNature "{_escape(str(act["nature"]))}"^^xsd:string ;')
        if act.get("risk"):
            risk_val = _escape(str(act["risk"]))
            lines.append(f'    adh:risk "{risk_val}"^^xsd:string ;')
        if act.get("effect"):
            effect_val = _escape(str(act["effect"]))
            lines.append(f'    adh:effect "{effect_val}"^^xsd:string ;')
        if act.get("trigger"):
            lines.append(f'    adh:actionTrigger "{_escape(str(act["trigger"]))}"^^xsd:string ;')
        for actor in (act.get("actors") or []):
            lines.append(f'    adh:actionActor "{_escape(str(actor))}"^^xsd:string ;')
        for pre in (act.get("preconditions") or []):
            lines.append(f'    adh:actionPrecondition "{_escape(str(pre))}"^^xsd:string ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."
        lines.append(f"{class_iri} adh:hasAction {act_iri} .")
        # 动作↔对象 / 动作↔规则：图上可回答「这个动作涉及谁、受哪些规则约束」
        for ro in (act.get("related_objects") or []):
            lines.append(f"{act_iri} adh:actionObject {_class_iri(str(ro))} .")
        for rk in (act.get("rules") or []):
            rkey = str(rk).strip()
            if rkey:
                lines.append(f"{act_iri} adh:actionRule adh:rule:{_safe_uri(rkey)} .")
    for prop in (obj.get("properties") or []):
        pname = str(prop.get("name") or "").strip()
        pcol = str(prop.get("column") or "").strip()
        if not pname or not pcol:
            continue
        prop_iri = f"adh:prop:{_safe_uri(str(key) + '.' + pcol.rsplit('.', 1)[-1])}"
        lines.append(f"{prop_iri} a adh:Property ;")
        lines.append(f'    rdfs:label "{_escape(pname)}"@zh ;')
        if prop.get("type"):
            ptype = _escape(str(prop["type"]))
            lines.append(f'    adh:dataType "{ptype}"^^xsd:string ;')
        if prop.get("description"):
            pdesc = _escape(str(prop["description"]))
            lines.append(f'    adh:effect "{pdesc}"^^xsd:string ;')
        lines[-1] = lines[-1].rstrip(" ;") + " ."
        lines.append(f"{class_iri} adh:hasProperty {prop_iri} .")
    # 指标/维度归属不在此投影: 单一权威 = 字典 bound_object_key → graph_builder 发
    # adh:hasMetric/adh:hasDimension 到 adh:metric:{name}/adh:dimension:{name}
    # (见 store.create_object_metric_relation/create_object_dimension_relation)。
    # 此处若再从 canonical objects[].metrics[] 造 adh:objmetric:{key}.{name},
    # 同一指标会双 IRI 重复节点(历史缺陷: Metric=108=47+61), 故不投影。
    if (obj.get("actions") or obj.get("properties")):
        lines.append("")

    # Links → traversable instance edges + reified join expressions.
    for rel in (obj.get("links") or obj.get("relations") or []):
        _emit_link_instance(lines, class_iri, key, rel)

    # ── 状态流转 / 长尾边界 / 口径说明（对象级动态语义）──
    # 状态机与长尾边界是业务知识主干，必须上图：否则「设备状态流转的业务逻辑是什么」
    # 在图检索里查不到（历史缺口：只投影 enum 值，没有流转与推进动作）。
    _emit_state_machines(lines, obj, key)
    _emit_edge_cases(lines, obj, key, state_index or {})
    _emit_notes(lines, obj, key)


def _emit_link_instance(lines: list[str], src_iri: str, src_key: str, rel: dict):
    """Emit a traversable edge plus a reified adh:Link carrying the JOIN."""
    target = rel.get("target") or ""
    if not target:
        return
    tgt_iri = _class_iri(target)
    rel_name = _safe_uri(str(rel.get("type") or rel.get("name") or "linked"))
    km = rel.get("key_map") or []
    km_clean = [
        {"from_prop": str(p.get("from_prop") or "").strip(),
         "to_prop": str(p.get("to_prop") or "").strip()}
        for p in km if isinstance(p, dict)
        and str(p.get("from_prop") or "").strip() and str(p.get("to_prop") or "").strip()
    ] if isinstance(km, list) else []
    # 含 key_map 的业务键映射边绝不带物理 join（应用层循环关联，不进 SQL JOIN 编译）
    join_expr = "" if km_clean else str(rel.get("join") or "")
    cardinality = str(rel.get("cardinality") or "")
    link_label = rel.get("description") or rel.get("label") or rel_name

    # Direct edge for SPARQL property-path traversal (adh:linkedTo*).
    lines.append(f"{src_iri} adh:linkedTo {tgt_iri} .")
    # Mirror as adh:mapsTo (Term→Term) so the object↔object link is drawn by the
    # existing "业务知识图" view, whose relation filter selects mapsTo/defines/belongsTo.
    lines.append(f"{src_iri} adh:mapsTo {tgt_iri} .")
    # Reified link so the JOIN / cardinality survive a single closure query.
    link_iri = f"adh:link_{_safe_uri(src_key)}_{rel_name}_{_safe_uri(str(target))}"
    lines.append(f"{link_iri} a adh:Link ;")
    lines.append(f"    adh:linkFrom {src_iri} ;")
    lines.append(f"    adh:linkTo {tgt_iri} ;")
    lines.append(f'    adh:linkType "{_escape(rel_name)}"^^xsd:string ;')
    if cardinality:
        lines.append(f'    adh:cardinality "{_escape(cardinality)}"^^xsd:string ;')
    lines.append(f'    adh:joinExpr "{_escape(join_expr)}"^^xsd:string ;')
    if km_clean:
        import json as _json
        km_json = _json.dumps(km_clean, ensure_ascii=False)
        lines.append(f'    adh:keyMapSpec "{_escape(km_json)}"^^xsd:string ;')
    lines.append(f'    rdfs:label "{_escape(str(link_label))}"@zh .')
    lines.append("")


def _emit_property(lines: list[str], prop: dict, class_iri: str, class_name: str):
    """Emit an owl:DatatypeProperty declaration."""
    prop_name = _safe_uri(prop.get("name", "unknown"))
    prop_iri = f"adh:{prop_name}"
    prop_type = prop.get("type", "string")
    prop_label = prop.get("label", prop_name)
    xsd_type = _python_to_xsd(prop_type)

    lines.append(f"{prop_iri} a owl:DatatypeProperty ;")
    lines.append(f'    rdfs:label "{_escape(prop_label)}"@zh ;')
    lines.append(f"    rdfs:domain {class_iri} ;")
    lines.append(f"    rdfs:range {xsd_type} .")
    lines.append("")


def _emit_relation(lines: list[str], rel: dict, class_iri: str):
    """Emit an owl:ObjectProperty declaration."""
    rel_name = _safe_uri(rel.get("type", rel.get("name", "related")))
    rel_iri = f"adh:{rel_name}"
    target_class = _safe_uri(rel.get("target", "Thing"))
    target_iri = f"adh:{target_class}"
    label = rel.get("label", rel_name)

    lines.append(f"{rel_iri} a owl:ObjectProperty ;")
    lines.append(f'    rdfs:label "{_escape(label)}"@zh ;')
    lines.append(f"    rdfs:domain {class_iri} ;")
    lines.append(f"    rdfs:range {target_iri} .")
    lines.append("")


def _emit_constraint(lines: list[str], constraint: dict, class_iri: str):
    """Emit an owl:Restriction as rdfs:subClassOf axiom."""
    ctype = constraint.get("type", "")
    prop_name = constraint.get("property", "")

    if not prop_name:
        return

    prop_iri = f"adh:{_safe_uri(prop_name)}"

    if ctype == "required":
        lines.append(f"{class_iri} rdfs:subClassOf [")
        lines.append(f"    a owl:Restriction ;")
        lines.append(f"    owl:onProperty {prop_iri} ;")
        lines.append(f"    owl:minCardinality 1")
        lines.append(f"] .")
    elif ctype == "min_value":
        val = constraint.get("value", 0)
        lines.append(f"{class_iri} rdfs:subClassOf [")
        lines.append(f"    a owl:Restriction ;")
        lines.append(f"    owl:onProperty {prop_iri} ;")
        lines.append(f'    owl:allValuesFrom [ a rdfs:Datatype ; owl:minInclusive "{val}"^^xsd:decimal ]')
        lines.append(f"] .")
    elif ctype == "max_value":
        val = constraint.get("value", 0)
        lines.append(f"{class_iri} rdfs:subClassOf [")
        lines.append(f"    a owl:Restriction ;")
        lines.append(f"    owl:onProperty {prop_iri} ;")
        lines.append(f'    owl:allValuesFrom [ a rdfs:Datatype ; owl:maxInclusive "{val}"^^xsd:decimal ]')
        lines.append(f"] .")
    lines.append("")


def _emit_enum(lines: list[str], enum: dict, model_name: str):
    """Emit an owl:Class with owl:oneOf for enumerated values."""
    enum_name = _safe_uri(enum.get("name", enum.get("id", "Enum")))
    enum_iri = f"adh:{enum_name}"
    label = enum.get("label", enum_name)
    values = enum.get("values", [])

    lines.append(f"{enum_iri} a owl:Class ;")
    lines.append(f'    rdfs:label "{_escape(label)}"@zh ;')

    if values:
        enum_list = " ".join(f'"{_escape(str(v))}"' for v in values)
        lines.append(f"    owl:oneOf ( {enum_list} ) .")
    else:
        lines[-1] = lines[-1].rstrip(" ;") + " ."
    lines.append("")


def _emit_mapping(lines: list[str], mapping: dict, model_name: str):
    """Emit a mapping relationship as owl:ObjectProperty."""
    source = _safe_uri(mapping.get("source", ""))
    target = _safe_uri(mapping.get("target", ""))
    rel_type = _safe_uri(mapping.get("type", "maps_to"))

    if not source or not target:
        return

    prop_iri = f"adh:{rel_type}_{source}_{target}"
    lines.append(f"{prop_iri} a owl:ObjectProperty ;")
    lines.append(f"    rdfs:domain adh:{source} ;")
    lines.append(f"    rdfs:range adh:{target} .")
    lines.append("")


# ── Utility functions ────────────────────────────────────────────────

_PRIMITIVE_TYPES = {"string", "int", "integer", "float", "double", "boolean",
                    "date", "datetime", "text", "decimal", "long", "number"}


def _is_primitive_type(type_name: str) -> bool:
    return type_name.lower() in _PRIMITIVE_TYPES


def _python_to_xsd(type_name: str) -> str:
    """Map Python/JSON type names to XSD datatypes."""
    mapping = {
        "string": "xsd:string",
        "text": "xsd:string",
        "int": "xsd:integer",
        "integer": "xsd:integer",
        "long": "xsd:long",
        "float": "xsd:float",
        "double": "xsd:double",
        "decimal": "xsd:decimal",
        "number": "xsd:decimal",
        "boolean": "xsd:boolean",
        "date": "xsd:date",
        "datetime": "xsd:dateTime",
    }
    return mapping.get(type_name.lower(), "xsd:string")


def _safe_uri(name: str) -> str:
    """Sanitize a name for use as an RDF local name (NCName)."""
    if not name:
        return "unnamed"
    # Replace spaces and special chars with underscores
    result = ""
    for ch in name:
        if ch.isalnum() or ch == "_":
            result += ch
        else:
            result += "_"
    # Ensure it starts with a letter or underscore
    if result and result[0].isdigit():
        result = "_" + result
    return result or "unnamed"


def _escape(text: str) -> str:
    """Escape special characters for RDF string literals."""
    return (text
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t"))


def _is_ascii(text: str) -> bool:
    """判断字符串是否全 ASCII，用于给 skos:altLabel 打 @en/@zh 语言标签。"""
    try:
        return all(ord(ch) < 128 for ch in text)
    except Exception:
        return False
