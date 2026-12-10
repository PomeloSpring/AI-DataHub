"""canonical 本体 doc → LLM 可见投影（ontology_service.to_cloud_md 白名单的 JSON 版）。

为什么需要
----------
本体读接口（get_ontology_model / search_ontology）原先只投影 properties / links，
动作、状态机、规则、场景任务流、长尾边界、口径说明、派生字段、权限原则全部缺席
——而 canonical doc 里明明有（联耀业务本体实测 137 动作 / 153 规则 / 12 状态机 /
65 条长尾边界 / 60 个场景）。模型只能改走 knowledge_search 捞上云文档碎片，而检索
按预算压到「每问 1 个 chunk + 省略 state_machines / edge_cases」，于是拼出来的本体图
缺号（equipment.r10 被判「未下发」）、跨对象编号撞车（equipment.r02 与
software_version.r02 脱掉对象前缀后同名）、规则挂不到动作上（会话 1783069459406 实测）。

白名单口径（不新增第二套脱敏标准）
--------------------------------
本模块用**白名单**投影，与 to_cloud_md 渲染的字段同源：
* 上云渲染的字段 → 一律投影；
* 标识键（规则/动作/场景/权限原则的 key）→ 原样保留，编号纪律靠它；
* 非物理的治理语义（risk / requires_approval / required_perm_codes / capability_mode）
  → 投影：它们决定「模型能不能声称做过」，属护栏 §7 不禁止的业务语义；
* 其余一律不下发：物理表/列、join 表达式、formula、params_schema / input_schema /
  output_schema、执行器引用与工具全限定名、契约摘要、超时与幂等键、错误码。

**白名单而非黑名单**：黑名单对 doc 新增字段是 fail-open（将来有人给动作加个
`join_expr` 就会被原样下发），脱敏边界必须 fail-closed。

编号纪律
--------
规则 / 动作 / 场景的 key **原样保留**（equipment.r01、equipment.a01），不得脱掉
对象前缀——脱了就会跨对象撞车；也不得按文档相邻顺序推断编号。
"""
from __future__ import annotations

from backend.modules.mind.execution.sdk_tools.catalog_tools import (
    enforce_payload_budget, payload_chars,
)

# ── 白名单（唯一真值源，与 to_cloud_md 同口径）───────────────────────
# 动作：云端渲染 label/effect/channel/perm_code/read_only，static 另出 trigger/affects，
# 语义段（_cloud_action_semantics_md）出 actors/preconditions/related_objects/rules。
_ACTION_FIELDS = (
    "key", "label", "nature", "description", "effect", "trigger", "affects",
    "actors", "preconditions", "related_objects", "rules",
    "channel", "perm_code", "required_perm_codes", "read_only",
    "risk", "requires_approval",
)
_ACTION_KEY_FIELDS = ("key", "label", "nature", "effect", "channel", "perm_code",
                      "read_only", "risk", "requires_approval",
                      # 约束边必须留在压缩档：规则↔动作的连线断了，模型又会自己猜编号
                      "rules", "related_object_keys")
# 规则：云端渲染 key/statement/source/category/governs_states/governs_actions/related_objects。
# type 与 trigger 不上云但同属业务语义（trigger.on 只装对象/动作/场景 key），且规则归属
# 判定要读 trigger，缺了模型无法判断「这条规则管哪片业务」。
_RULE_FIELDS = ("key", "type", "statement", "category", "source", "trigger",
                "governs_states", "governs_actions", "related_objects")
_RULE_KEY_FIELDS = ("key", "statement", "category",
                    # 同样保留约束边：governs_actions / governs_states 是「这条规则管哪片业务」的骨架
                    "governs_actions", "governs_states")
# 场景：云端渲染 title/key/aliases/goal/actors/trigger/result/path/flow/route；
# uses_* 是业务 key 引用，不含物理信息，缺了模型无法判断场景覆盖哪些对象与动作。
_SCENARIO_FIELDS = ("key", "title", "aliases", "goal", "actors", "trigger", "result",
                    "uses_objects", "uses_actions", "uses_rules", "uses_principles",
                    "path", "flow", "route")
_SCENARIO_KEY_FIELDS = ("key", "title", "aliases", "goal")
_SCENARIO_COUNT_FIELDS = ("key", "title", "aliases")
# 任务流步骤：云端渲染 order/action/purpose/channel/perm_code/consumes/produces/gated_by。
# 不下发：input_bindings/output_bindings（机器执行依据）、retry/on_failure/timeout_ms/
# auto_executable 等执行管线细节——channel 已表达「AI 能做还是人去界面做」。
_FLOW_FIELDS = ("order", "action", "action_key", "action_label", "purpose", "channel",
                "perm_code", "required_perm_codes", "produces", "consumes",
                "gated_by", "gated_by_principles")
_EDGE_CASE_FIELDS = ("name", "situation", "handling", "related_states", "related_rules")
_EDGE_CASE_KEY_FIELDS = ("name",)
# 权限原则：§9.6「系统能力本体是权限口径的 LLM 可读层」——能力→码→接口必须让模型读得到。
_PRINCIPLE_FIELDS = ("key", "type", "statement", "source", "applies_to", "level", "perm_code")
_PRINCIPLE_KEY_FIELDS = ("key", "statement", "level", "perm_code")
_SM_STATE_FIELDS = ("name", "meaning", "is_initial")
_SM_TRANSITION_FIELDS = ("from", "to", "trigger", "condition", "by_action", "reversible")
_SM_KEY_FIELDS = ("dimension", "properties", "derivation", "composite")
_OBJECT_ROUTE_FIELDS = ("source_ontology", "datasource_name", "object_key", "filter_hints")
_SCENARIO_ROUTE_SOURCE_FIELDS = ("datasource_name", "source_ontology", "object_keys")
# 关系：join（含物理表/列的表达式）不上云也不下发；target/type/cardinality/业务名/说明是结构层。
_LINK_FIELDS = ("target", "type", "cardinality", "display_name", "description")

# 动态层压缩档位：0=全量，1=只留关键字段，2=只留计数
DYN_FULL, DYN_KEY, DYN_COUNT = 0, 1, 2
_LEVEL_NAMES = {DYN_FULL: "full", DYN_KEY: "key", DYN_COUNT: "count"}
#: 模型级压缩档位（与对象动态层**分开**）：实测 153 规则 + 51 场景 = 83,642 字符，
#: 15,000 预算装不下任何「规则正文 + 场景任务流」的组合，必须分档取舍。
ML_FULL, ML_KEY, ML_FLOW, ML_COUNT = 0, 1, 2, 3
_ML_LEVEL_NAMES = {ML_FULL: "full", ML_KEY: "key", ML_FLOW: "flow", ML_COUNT: "count"}
#: flow 骨架只留「顺序/动作/业务名/通道/权限码」——purpose 实测占 5,501 字符（122 步），
#: 是骨架里最大的一块，按 scenario_key 下钻取全文；consumes/produces/gated_by 同理
_FLOW_SKELETON_FIELDS = ("order", "action", "action_label", "channel", "perm_code")
#: 动态层里随档位压缩的键（fit_ontology_view 按档位重写它们）
_DYNAMIC_ROW_KEYS = ("actions", "state_machines", "rules", "edge_cases", "notes",
                     "derived_metrics", "dimensions")


def _texts(v) -> list:
    """字符串或列表统一成非空字符串列表。"""
    if isinstance(v, str):
        s = v.strip()
        return [s] if s else []
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return []


def _empty(v) -> bool:
    return v is None or v == "" or v == [] or v == {}


def truthy(v) -> bool:
    """LLM 传布尔参数可能是 True / "true" / "1"；只认 bool 会把显式 true 静默吞成 false。

    两条读接口（scoped_metadata 业务投影 / ontology_tools 原生）共用这一份判定，
    免得一边认字符串一边不认，同一个参数在两条路径上行为不同。
    """
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "y")


def _pick(src: dict, fields) -> dict:
    """按白名单取字段，丢掉空值（保留 0 / False 这类有意义的假值）。"""
    return {k: src[k] for k in fields if k in src and not _empty(src[k])}


def label_maps(doc: dict) -> dict:
    """引用反查表：动作 key→业务名/性质、对象 key→业务名、规则/原则 key→人话。

    与 to_cloud_md 同源：引用一律反查人话，但 key 本身原样保留（编号纪律）。
    """
    maps = {"action_labels": {}, "action_natures": {}, "object_labels": {},
            "rule_statements": {}, "principle_statements": {}}
    for o in (doc or {}).get("objects") or []:
        if not isinstance(o, dict):
            continue
        okey = str(o.get("key") or "")
        if okey:
            maps["object_labels"][okey] = str(o.get("display_name") or okey)
        for a in o.get("actions") or []:
            if not isinstance(a, dict):
                continue
            akey = str(a.get("key") or a.get("action_key") or "")
            if not akey:
                continue
            maps["action_labels"][akey] = str(a.get("label") or akey)
            maps["action_natures"][akey] = str(a.get("nature") or "").strip().lower()
    for r in (doc or {}).get("rules") or []:
        if isinstance(r, dict) and r.get("key"):
            maps["rule_statements"][str(r["key"])] = str(r.get("statement") or "")
    for p in (doc or {}).get("permission_principles") or []:
        if isinstance(p, dict) and p.get("key"):
            maps["principle_statements"][str(p["key"])] = str(p.get("statement") or "")
    return maps


def rule_index(doc: dict) -> dict:
    """{对象 key: [规则 key...]}：规则在 canonical doc 里挂在**顶层** `rules[]`，
    对象级 `rules` 实测全为 0——只按 key 前缀过滤会漏掉跨对象写的规则。

    三条归属口径取并集（去重）：① key 前缀 `<object_key>.`；② trigger.on 指向该对象；
    ③ governs_actions 落在该对象的动作上。归属只认真实存在的对象/动作 key，
    不制造悬空归属。
    """
    doc = doc or {}
    object_keys, action_owner = set(), {}
    for o in doc.get("objects") or []:
        if not isinstance(o, dict):
            continue
        okey = str(o.get("key") or "")
        if not okey:
            continue
        object_keys.add(okey)
        for a in o.get("actions") or []:
            if isinstance(a, dict):
                ak = str(a.get("key") or a.get("action_key") or "")
                if ak:
                    action_owner.setdefault(ak, okey)
    out: dict = {}
    for r in doc.get("rules") or []:
        if not isinstance(r, dict):
            continue
        rkey = str(r.get("key") or "")
        if not rkey:
            continue
        owners: set = set()
        if "." in rkey:
            prefix = rkey.rsplit(".", 1)[0]
            if prefix in object_keys:
                owners.add(prefix)
        trig = r.get("trigger") if isinstance(r.get("trigger"), dict) else {}
        for v in _texts(trig.get("on")):
            if v in object_keys:
                owners.add(v)
            elif v in action_owner:
                owners.add(action_owner[v])
        for ak in _texts(r.get("governs_actions")):
            owner = action_owner.get(ak)
            if owner:
                owners.add(owner)
        for okey in owners:
            bucket = out.setdefault(okey, [])
            if rkey not in bucket:
                bucket.append(rkey)
    return out


def object_rule_keys(doc: dict, object_key: str, index: dict = None) -> list:
    """归属某个对象的规则 key 集合（口径见 rule_index）。"""
    idx = rule_index(doc) if index is None else index
    return list(idx.get(str(object_key or "")) or [])


# ── 动作 ────────────────────────────────────────────────────────────
def action_view(a: dict, maps: dict = None, inline_rule_keys=frozenset()) -> dict:
    """对象级动作投影。

    nature 必须原样保留：dynamic = AI 可执行，static = 业务过程描述（AI 不可执行）。
    不区分就会把做不到的说成做完了（空承诺）。

    ``inline_rule_keys``：本次 payload 的 rules[] 里已经带正文的规则 key。这些规则不再
    重复反查 statement——同一段文字在一次返回里出现两遍只是白白吃掉预算。
    """
    if not isinstance(a, dict):
        return {}
    maps = maps or {}
    view = _pick(a, _ACTION_FIELDS)
    key = str(a.get("key") or a.get("action_key") or "")
    if key:
        view["key"] = key
    rel = _texts(a.get("related_objects"))
    if rel:
        view["related_objects"] = [str(maps.get("object_labels", {}).get(x) or x) for x in rel]
        view["related_object_keys"] = rel
    rks = _texts(a.get("rules"))
    if rks:
        view["rules"] = rks  # 完整 key，原样保留
        outside = [k for k in rks if k not in inline_rule_keys]
        if outside:
            view["rule_statements"] = [str(maps.get("rule_statements", {}).get(k) or k)
                                       for k in outside]
    return view


# ── 状态机 ──────────────────────────────────────────────────────────
def _iter_state_machines(obj: dict) -> list:
    """复用 ontology_service 的归一（state_machines[] 规范形态 + state_machine 简写）。"""
    from backend.modules.catalog.services.ontology_service import _iter_state_machines as _iter

    return _iter(obj)


def _sm_props(sm: dict) -> list:
    from backend.modules.catalog.services.ontology_service import _sm_props as _props

    return _props(sm)


def _sm_derivation(sm: dict) -> str:
    from backend.modules.catalog.services.ontology_service import _sm_derivation as _deriv

    return _deriv(sm)


def _sm_is_composite(sm: dict) -> bool:
    from backend.modules.catalog.services.ontology_service import _sm_is_composite as _comp

    return _comp(sm)


def _sm_usable(sm) -> bool:
    """有属性、且有状态或迁移边才算一条真状态机（与上云渲染同一过滤口径）。"""
    if not isinstance(sm, dict):
        return False
    if not _sm_props(sm):
        return False
    return bool([t for t in (sm.get("transitions") or []) if isinstance(t, dict)]
                or [s for s in (sm.get("states") or []) if isinstance(s, dict)])


def state_machine_count(obj: dict) -> int:
    return len([sm for sm in _iter_state_machines(obj or {}) if _sm_usable(sm)])


def state_machine_views(obj: dict, maps: dict = None) -> list:
    """对象级状态机投影。

    by_action 必须反查动作业务名与性质：云端口径是「由动作「X」触发（AI 可执行）」，
    只给 key 的话模型无从判断这条迁移能不能由 AI 触发。
    """
    maps = maps or {}
    labels = maps.get("action_labels") or {}
    natures = maps.get("action_natures") or {}
    out = []
    for sm in _iter_state_machines(obj or {}):
        if not _sm_usable(sm):
            continue
        props = _sm_props(sm)
        view = {
            "dimension": str(sm.get("dimension") or "").strip(),
            "properties": props,
            "derivation": _sm_derivation(sm) or "",
        }
        if _sm_is_composite(sm):
            view["composite"] = True
        rows = []
        for st in (sm.get("states") or []):
            if not isinstance(st, dict):
                continue
            row = _pick(st, _SM_STATE_FIELDS)
            if not str(row.get("name") or "").strip():
                continue
            rows.append(row)
        if rows:
            view["states"] = rows
        trows = []
        for t in (sm.get("transitions") or []):
            if not isinstance(t, dict):
                continue
            frm, to = str(t.get("from") or "").strip(), str(t.get("to") or "").strip()
            if not frm or not to:
                continue
            row = _pick(t, _SM_TRANSITION_FIELDS)
            row["from"], row["to"] = frm, to
            by = str(t.get("by_action") or "").strip()
            if by:
                row["by_action"] = by
                row["by_action_label"] = str(labels.get(by) or by)
                row["by_action_nature"] = str(natures.get(by) or "") or "undeclared"
            trows.append(row)
        if trows:
            view["transitions"] = trows
        out.append({k: v for k, v in view.items() if not _empty(v)})
    return out


# ── 规则 ────────────────────────────────────────────────────────────
def rule_view(r: dict, maps: dict = None, inline_action_keys=frozenset()) -> dict:
    """顶层规则投影。key 原样保留（equipment.r01），脱前缀就会跨对象撞车。

    ``inline_action_keys``：本次 payload 的 actions[] 里已带业务名的动作 key，不再重复反查。
    """
    if not isinstance(r, dict):
        return {}
    maps = maps or {}
    view = _pick(r, _RULE_FIELDS)
    key = str(r.get("key") or "")
    if key:
        view["key"] = key
    ga = _texts(r.get("governs_actions"))
    if ga:
        view["governs_actions"] = ga  # 完整 key
        outside = [x for x in ga if x not in inline_action_keys]
        if outside:
            view["governs_action_labels"] = [str(maps.get("action_labels", {}).get(x) or x)
                                             for x in outside]
    ro = _texts(r.get("related_objects"))
    if ro:
        view["related_objects"] = [str(maps.get("object_labels", {}).get(x) or x) for x in ro]
        view["related_object_keys"] = ro
    return view


def object_rules(doc: dict, object_key: str, maps: dict = None, index: dict = None,
                 inline_action_keys=frozenset()) -> list:
    """归属某个对象的规则（按 rule_index 的并集口径取回）。"""
    doc = doc or {}
    wanted = set(object_rule_keys(doc, object_key, index))
    if not wanted:
        return []
    maps = maps or label_maps(doc)
    return [rule_view(r, maps, inline_action_keys) for r in (doc.get("rules") or [])
            if isinstance(r, dict) and str(r.get("key") or "") in wanted]


# ── 场景与任务流 ────────────────────────────────────────────────────
def _flow_order(step: dict) -> int:
    try:
        return int(step.get("order"))
    except (TypeError, ValueError):
        return 99


def _flow_step_view(st: dict, maps: dict) -> dict:
    """任务流步骤投影。channel 必须显式：AI 能做的与必须人去界面做的要分清。"""
    view = _pick(st, _FLOW_FIELDS)
    action = str(st.get("action") or "")
    if action:
        view["action"] = action
        lbl = (maps.get("action_labels") or {}).get(action)
        if lbl:
            view["action_label"] = lbl
        if not st.get("channel"):
            # 与 _cloud_flow_md 同口径：业务本体的步骤没有执行通道，不得留空让模型自行推测
            view["channel"] = ("business_process"
                               if (maps.get("action_natures") or {}).get(action) == "static"
                               else "undeclared")
    gbs = _texts(st.get("gated_by"))
    if gbs:
        view["gated_by"] = gbs
        view["gated_by_statements"] = [str(maps.get("rule_statements", {}).get(k) or k) for k in gbs]
    gps = _texts(st.get("gated_by_principles"))
    if gps:
        view["gated_by_principles"] = gps
        view["gated_by_principle_statements"] = [
            str(maps.get("principle_statements", {}).get(k) or k) for k in gps]
    return view


def _scenario_route_view(route) -> dict:
    """路由场景的数据源清单：只出业务名（数据源名/源本体名/对象 key）与人话 join_hint。"""
    if not isinstance(route, dict) or not route:
        return {}
    out: dict = {}
    sources = []
    for e in route.get("sources") or []:
        if isinstance(e, dict):
            row = _pick(e, _SCENARIO_ROUTE_SOURCE_FIELDS)
            if row:
                sources.append(row)
    if sources:
        out["sources"] = sources
    if str(route.get("join_hint") or "").strip():
        out["join_hint"] = str(route["join_hint"]).strip()
    return out


def scenario_view(s: dict, maps: dict = None) -> dict:
    """场景投影（含任务流 flow）。eval_seed / execution 属内部建模信息，不下发。"""
    if not isinstance(s, dict):
        return {}
    maps = maps or {}
    view = _pick(s, _SCENARIO_FIELDS)
    flow = [f for f in (s.get("flow") or []) if isinstance(f, dict)]
    if flow:
        view["flow"] = [_flow_step_view(f, maps) for f in sorted(flow, key=_flow_order)]
    else:
        view.pop("flow", None)
    path = s.get("path")
    if isinstance(path, dict):
        steps = _texts([(x or {}).get("name") or (x or {}).get("key")
                        for x in (path.get("steps") or []) if isinstance(x, dict)])
        if steps:
            view["path_steps"] = steps
    route = _scenario_route_view(s.get("route"))
    if route:
        view["route"] = route
    else:
        view.pop("route", None)
    return view


# ── 关系 ────────────────────────────────────────────────────────────
def link_view(link: dict, maps: dict = None) -> dict:
    """对象关系的业务投影：`join`（含物理表/列的表达式）一律剥离（护栏 §7）。

    与 ontology_tools._link_view 同口径（后者是本函数的薄包装）：业务投影路径与原生
    路径必须给同一份关系视图，两套各写一份必然漂移。历史缺陷（2026-11-25）：读接口
    完全不回关系，模型以为对象没有关系，改对象时凭印象重建 → 把 13/6 条关系与全部
    物理列一起抹掉。关系必须可见（目标 key/类型/基数/业务名），但物理 join 不下发。

    target 的业务名从 doc 反查——只给 key 的话模型要把「company」翻译成人话才能答复用户。
    """
    if not isinstance(link, dict):
        return {}
    target = str(link.get("target") or "").strip()
    if not target:
        return {}
    view = _pick(link, _LINK_FIELDS)
    view["target"] = target
    if not str(view.get("type") or "").strip():
        view["type"] = "references"
    if not str(view.get("display_name") or "").strip():
        lbl = ((maps or {}).get("object_labels") or {}).get(target)
        if lbl:
            view["display_name"] = lbl
    return view


def object_links(obj: dict, maps: dict = None) -> list:
    """对象的关系清单投影（无关系返回空列表）。"""
    return [v for v in (link_view(l, maps) for l in ((obj or {}).get("links") or [])) if v]


# ── 对象级：静态补充 + 动态行为层 ───────────────────────────────────
def object_extra_view(obj: dict) -> dict:
    """对象级静态补充：能力模式与路由指引（都是 name 级，不含物理表列）。

    capability_mode 告诉模型这个对象「有没有 AI 可执行的动作」，缺了它模型会把
    informational 对象当成可操作对象去许诺；route 是业务本体作为路由索引层的
    「数据在哪」指引（云端同样渲染）。
    """
    if not isinstance(obj, dict):
        return {}
    out: dict = {}
    mode = str(obj.get("capability_mode") or "").strip()
    if mode:
        out["capability_mode"] = mode
    route = obj.get("route")
    if isinstance(route, dict) and route:
        rv = _pick(route, _OBJECT_ROUTE_FIELDS)
        hints = []
        for h in route.get("filter_hints") or []:
            if isinstance(h, dict) and str(h.get("dimension") or "").strip():
                row = {"dimension": str(h["dimension"]).strip()}
                ex = _texts(h.get("examples"))
                if ex:
                    row["examples"] = ex
                hints.append(row)
        if hints:
            rv["filter_hints"] = hints
        if rv:
            out["route"] = rv
    return out


def object_dynamic_counts(obj: dict, doc: dict = None, index: dict = None) -> dict:
    """摘要面只给计数：让模型知道这个对象有没有动态层值得下钻。

    **0 也必须下发**：dynamic_note 的口径是「action_count/rule_count/... 为 0 才表示
    该对象确实没登记行为层」——把 0 过滤掉，模型就无法区分「本体没登记」与「本次没下发」，
    又会回到「读接口没返回 = 本体没登记」的老缺陷（会话 1783069459406 实测）。
    """
    if not isinstance(obj, dict):
        return {}
    return {
        "action_count": len([a for a in (obj.get("actions") or []) if isinstance(a, dict)]),
        "state_machine_count": state_machine_count(obj),
        "rule_count": len(object_rule_keys(doc or {}, str(obj.get("key") or ""), index)),
        "edge_case_count": len([e for e in (obj.get("edge_cases") or []) if isinstance(e, dict)]),
    }


def object_dynamic_view(obj: dict, doc: dict = None, maps: dict = None, index: dict = None) -> dict:
    """对象下钻时的动态行为层投影。

    覆盖：动作 / 状态机 / 归属该对象的规则 / 长尾边界 / 口径说明 / 派生字段 / 业务维度。
    """
    if not isinstance(obj, dict):
        return {}
    doc = doc or {}
    maps = maps or label_maps(doc)
    okey = str(obj.get("key") or "")
    # 同一次返回里已带正文的规则 / 已带业务名的动作，不再重复反查（省下的预算留给约束边）
    inline_rules = set(object_rule_keys(doc, okey, index))
    inline_actions = {str(a.get("key") or a.get("action_key") or "")
                      for a in (obj.get("actions") or []) if isinstance(a, dict)}
    inline_actions.discard("")
    out: dict = {}
    acts = [a for a in (obj.get("actions") or []) if isinstance(a, dict)]
    if acts:
        out["actions"] = [action_view(a, maps, inline_rules) for a in acts]
    sms = state_machine_views(obj, maps)
    if sms:
        out["state_machines"] = sms
    rules = object_rules(doc, okey, maps, index, inline_actions)
    if rules:
        out["rules"] = rules
    ecs = []
    for ec in obj.get("edge_cases") or []:
        if not isinstance(ec, dict):
            continue
        row = _pick(ec, _EDGE_CASE_FIELDS)
        if not str(row.get("name") or "").strip():
            continue
        rr = _texts(ec.get("related_rules"))
        if rr:
            row["related_rule_statements"] = [
                str(maps.get("rule_statements", {}).get(k) or k) for k in rr]
        ecs.append(row)
    if ecs:
        out["edge_cases"] = ecs
    notes = _texts(obj.get("notes"))
    if notes:
        out["notes"] = notes
    # 对象级 metrics = 派生计算字段（不是口径）：只出名称与说明，formula 可能含物理列
    derived = []
    for m in obj.get("metrics") or []:
        if isinstance(m, str):
            if m.strip():
                derived.append({"name": m.strip()})
            continue
        if not isinstance(m, dict):
            continue
        nm = str(m.get("name") or m.get("display_name") or "").strip()
        if not nm:
            continue
        row = {"name": nm}
        if m.get("description"):
            row["description"] = m["description"]
        derived.append(row)
    if derived:
        out["derived_metrics"] = derived
    dims = []
    for d in obj.get("dimensions") or []:
        if isinstance(d, str):
            if d.strip():
                dims.append({"name": d.strip()})
            continue
        if not isinstance(d, dict):
            continue
        biz = str(d.get("display_name") or d.get("name") or "").strip()
        if not biz:
            continue
        row = {"name": biz}
        if d.get("is_time"):
            row["is_time"] = True
        vl = d.get("value_labels")
        if isinstance(vl, dict) and vl:
            row["value_labels"] = vl
        if d.get("description"):
            row["description"] = d["description"]
        dims.append(row)
    if dims:
        out["dimensions"] = dims
    return out


# ── 模型级 ──────────────────────────────────────────────────────────
def model_level_counts(doc: dict) -> dict:
    """模型级计数：让模型知道还有顶层规则/场景/权限原则可取。"""
    doc = doc or {}
    counts = {
        "rule_count": len([r for r in (doc.get("rules") or []) if isinstance(r, dict)]),
        "scenario_count": len([s for s in (doc.get("scenarios") or []) if isinstance(s, dict)]),
        "permission_principle_count": len([p for p in (doc.get("permission_principles") or [])
                                           if isinstance(p, dict)]),
    }
    return {k: v for k, v in counts.items() if v}


def model_level_view(doc: dict, object_key: str = "") -> dict:
    """模型级投影：domain/description/kind + 顶层规则全量 + 场景任务流 + 权限原则。

    顶层 rules 是对象级规则的**真值源**（对象级 rules 实测为 0），scenarios[].flow 是
    「按什么顺序做、哪步 AI 能代做」的串联层——两层都不下发的话模型只能靠知识库碎片拼。

    ``object_key`` 非空时场景收窄为 `uses_objects` 含该对象的那些：实测 51 个场景 / 122 步的
    flow 骨架最精简也要 15,423 字符，而 15,000 预算里还要留规则与对象层，整份装不下；
    按对象收窄（用到 equipment 的 19 个）才装得下真 flow 骨架。不传 object_key 时给全量，
    由预算阶梯压到 count 档（仍带 flow_step_count）并显式指引 scenario_key 下钻。
    """
    doc = doc or {}
    maps = label_maps(doc)
    out: dict = {}
    for fld in ("domain", "description", "kind"):
        if doc.get(fld):
            out[fld] = doc[fld]
    rules = [r for r in (doc.get("rules") or []) if isinstance(r, dict)]
    if rules:
        out["rules"] = [rule_view(r, maps) for r in rules]
    scenarios = [s for s in (doc.get("scenarios") or []) if isinstance(s, dict)]
    want = str(object_key or "").strip()
    if want:
        scoped = [s for s in scenarios if want in _texts(s.get("uses_objects"))]
        # 没登记 uses_objects 的场景无法判定归属：它们的缺席**不是**「与该对象无关」的证据，
        # 必须把数量一起给出，否则收窄会把「没登记引用」伪装成「无关」（假事实）。
        unscoped = len([s for s in scenarios if not _texts(s.get("uses_objects"))])
        out["scenario_scope"] = {
            "object_key": want,
            "total": len(scenarios),
            "matched": len(scoped),
            "without_uses_objects": unscoped,
            "note": ("已收窄为 uses_objects 含该对象的场景；未列出的场景要么与该对象无关，"
                     "要么没登记 uses_objects（见 without_uses_objects），"
                     "两种都不代表本体没登记——要全量目录请不传 object_key。"),
        }
        scenarios = scoped
    if scenarios:
        out["scenarios"] = [scenario_view(s, maps) for s in scenarios]
    principles = [p for p in (doc.get("permission_principles") or []) if isinstance(p, dict)]
    if principles:
        out["permission_principles"] = [_pick(p, _PRINCIPLE_FIELDS) for p in principles]
    return out


def scenario_keys(doc: dict) -> list:
    """模型里的全部场景 key（摘要面用：让模型知道有哪些场景可以下钻）。"""
    return [str(s.get("key")) for s in ((doc or {}).get("scenarios") or [])
            if isinstance(s, dict) and str(s.get("key") or "").strip()]


def scenario_by_key(doc: dict, scenario_key: str, maps: dict = None) -> dict:
    """单个场景的全文投影（含任务流 flow）。

    场景不归属任何对象（uses_objects 只是引用），所以模型级压缩档拿不到 flow 全文；
    没有这个下钻出口，模型就会回到「只看得到标题、自己编步骤顺序」的老路。
    """
    doc = doc or {}
    want = str(scenario_key or "").strip()
    if not want:
        return {}
    for s in doc.get("scenarios") or []:
        if isinstance(s, dict) and str(s.get("key") or "").strip() == want:
            return scenario_view(s, maps or label_maps(doc))
    return {}


# ── 档位压缩（对已构建的视图做纯函数降档，不重新投影）───────────────
def compress_dynamic_view(dyn: dict, level: int) -> dict:
    """把对象动态层视图降到指定档位。

    压缩必须**显式可见**：降档后仍要能看出「这一层存在、只是本次没下发全文」，
    否则又回到「读接口没返回 = 本体没登记」的老缺陷。
    """
    if not isinstance(dyn, dict) or not dyn:
        return {}
    if level <= DYN_FULL:
        return dyn
    if level >= DYN_COUNT:
        # 0 也保留：压缩档的语义是「只给计数」，缺键会被读成「没算过」而非「确实为 0」
        return {"dynamic_counts": {
            "action_count": len(dyn.get("actions") or []),
            "state_machine_count": len(dyn.get("state_machines") or []),
            "rule_count": len(dyn.get("rules") or []),
            "edge_case_count": len(dyn.get("edge_cases") or []),
        }}
    out: dict = {}
    for a in dyn.get("actions") or []:
        out.setdefault("actions", []).append(_pick(a, _ACTION_KEY_FIELDS))
    for r in dyn.get("rules") or []:
        out.setdefault("rules", []).append(_pick(r, _RULE_KEY_FIELDS))
    for sm in dyn.get("state_machines") or []:
        row = _pick(sm, _SM_KEY_FIELDS)
        row["states_count"] = len(sm.get("states") or [])
        row["transitions_count"] = len(sm.get("transitions") or [])
        out.setdefault("state_machines", []).append(row)
    for ec in dyn.get("edge_cases") or []:
        out.setdefault("edge_cases", []).append(_pick(ec, _EDGE_CASE_KEY_FIELDS))
    if dyn.get("notes"):
        out["notes"] = dyn["notes"]
    for key in ("derived_metrics", "dimensions"):
        for item in dyn.get(key) or []:
            out.setdefault(key, []).append(_pick(item, ("name", "is_time")))
    return out


def _flow_skeleton(s: dict) -> dict:
    """场景的 flow 骨架：key/title/aliases/goal + 每步 order/action/label/channel/perm_code。

    purpose / consumes / produces / gated_by 全文按 scenario_key 下钻取回（实测 purpose
    单项就占 122 步里的 5,501 字符，是骨架里最大的一块）。
    """
    view = _pick(s, _SCENARIO_KEY_FIELDS)
    flow = [f for f in (s.get("flow") or []) if isinstance(f, dict)]
    if flow:
        rows = [r for r in (_pick(f, _FLOW_SKELETON_FIELDS)
                            for f in sorted(flow, key=_flow_order)) if r]
        if rows:
            view["flow"] = rows
    return view


def compress_model_level_view(ml: dict, level: int) -> dict:
    """模型级视图降档。

    档位取舍（实测 153 规则 + 51 场景 = 83,642 字符，预算 15,000）：

    * ``ML_KEY``  规则留 key/statement/category + 约束边，场景留 key/title/aliases/goal；
    * ``ML_FLOW`` 规则只留 rule_keys（正文按 object_key 下钻），场景留 **flow 骨架**；
    * ``ML_COUNT`` 规则只留 rule_keys，场景只留 key/title/aliases。

    为什么 ``ML_FLOW`` 把预算让给场景：规则 key 自带对象前缀（equipment.r01），模型能自己
    推断归属并按 object_key 下钻取正文；场景不归属任何对象，flow 只能整体给或按
    scenario_key 逐个取——把 flow 砍光等于 ``include_model_level`` 白传（实测落 COUNT 档
    时场景只剩标题，正是「只看得到标题、自己编步骤顺序」的老缺陷）。
    """
    if not isinstance(ml, dict) or not ml:
        return {}
    if level <= ML_FULL:
        return ml
    out = {k: v for k, v in ml.items() if k not in ("rules", "scenarios", "permission_principles")}
    rules = ml.get("rules") or []
    scenarios = ml.get("scenarios") or []
    principles = ml.get("permission_principles") or []
    if level >= ML_COUNT:
        if rules:
            out["rule_count"] = len(rules)
            out["rule_keys"] = [str(r.get("key")) for r in rules if r.get("key")]
        if scenarios:
            out["scenario_count"] = len(scenarios)
            rows = []
            for s in scenarios:
                row = _pick(s, _SCENARIO_COUNT_FIELDS)
                # 步骤数必须给：否则模型只能看到标题，无法判断这个场景值不值得下钻
                n = len([f for f in (s.get("flow") or []) if isinstance(f, dict)])
                if n:
                    row["flow_step_count"] = n
                rows.append(row)
            out["scenarios"] = rows
    elif level == ML_FLOW:
        if rules:
            out["rule_count"] = len(rules)
            out["rule_keys"] = [str(r.get("key")) for r in rules if r.get("key")]
        if scenarios:
            out["scenario_count"] = len(scenarios)
            out["scenarios"] = [_flow_skeleton(s) for s in scenarios]
    else:
        if rules:
            out["rules"] = [_pick(r, _RULE_KEY_FIELDS) for r in rules]
        if scenarios:
            out["scenarios"] = [_pick(s, _SCENARIO_KEY_FIELDS) for s in scenarios]
    if principles:
        out["permission_principles"] = [_pick(p, _PRINCIPLE_KEY_FIELDS) for p in principles]
    return out


#: 各压缩档位砍掉了什么——必须随结果一起告诉模型，否则它会把「本次没下发」当成「本体没登记」
_LEVEL_DROPS = {
    DYN_KEY: ("本次动态层为压缩档（dynamic_level=key）：动作只留 key/label/nature/effect/"
              "执行通道/权限码/只读/风险/审批 + 受哪些规则约束的 key 清单；规则只留 "
              "key/statement/category + 约束的动作与状态；状态机只留维度/属性/派生规则与计数；"
              "长尾边界只留名称。**被砍掉的是长文本，不是编号与约束边**——"
              "谁来做/前置条件/迁移触发条件等细节本次未下发，不得据此断言本体没登记。"),
    DYN_COUNT: ("本次动态层只下发计数（dynamic_level=count）：动作/状态机/规则/长尾边界的正文"
                "**均未下发**。需要正文请缩窄范围后重试（单对象下钻），"
                "不得据此断言该对象没有行为层。"),
}
#: 模型级压缩档的说明（规则正文/场景任务流是 payload 大头）
_MODEL_LEVEL_DROPS = {
    ML_KEY: ("模型级为压缩档（model_level_level=key）：规则只留 key/statement/category + "
             "约束边，场景只留 key/title/aliases/goal，**任务流 flow 未下发**；"
             "需要某个场景的步骤顺序传 scenario_key=<场景 key> 取回。"),
    ML_FLOW: ("模型级为 flow 骨架档（model_level_level=flow）：规则**只下发 rule_keys（无正文）**，"
              "场景下发 key/title/aliases + 每步 order/action/action_label/channel/perm_code；"
              "purpose 与 consumes/produces/gated_by 的反查文本本次未下发。"
              "规则正文按对象下钻 object_key=<对象 key> 取回（rule_keys 自带对象前缀，"
              "可据此定位归属对象），单场景全文传 scenario_key=<场景 key> 取回；"
              "不得自行编造规则条文或步骤目的。"),
    ML_COUNT: ("模型级为最压缩档（model_level_level=count）：规则只下发 rule_keys（无正文），"
               "场景只下发 key/title/aliases + flow_step_count，**步骤内容未下发**。"
               "规则正文按对象下钻 object_key=<对象 key> 取回；"
               "场景步骤顺序传 scenario_key=<场景 key> 取回（一次一个），"
               "或加 object_key=<对象 key> 把场景收窄到该对象相关后重试以拿到 flow 骨架；"
               "不得自行编造规则条文或步骤顺序。"),
}


def dynamic_note(expand: bool, model_level_counts: dict = None, model_level_sent: bool = False,
                 can_model_level: bool = True) -> str:
    """动态层的取回指引（摘要面必须写清，否则模型会以为本体没登记行为层）。

    ``can_model_level``：本次调用的工具是否收 ``include_model_level``。search_ontology
    是发现面、不收这个参数——给一个它不认的参数名，模型照着传就会被拒（空承诺）。
    """
    if can_model_level:
        tail = ("模型级规则全量与场景任务流传 include_model_level=true 获取；"
                "单个场景的步骤顺序传 scenario_key=<场景 key> 获取。")
        tail_sent = "模型级内容见 model_level。"
        tail_counts = ("模型级还有顶层规则/场景任务流/权限原则未下发（见 model_level_counts），"
                       "需要时传 include_model_level=true 取回；"
                       "单个场景的步骤顺序传 scenario_key=<场景 key> 取回。")
    else:
        tail = ("模型级规则全量与场景任务流用 get_ontology_model(model_id=<模型 id>, "
                "include_model_level=true) 获取。")
        tail_sent = "模型级内容见 model_level。"
        tail_counts = ("模型级还有顶层规则/场景任务流/权限原则未下发（见 model_level_counts），"
                       "需要时用 get_ontology_model(model_id=<模型 id>, include_model_level=true) 取回。")
    if expand:
        base = ("本次已下发该对象的动作/状态机/归属规则/长尾边界/口径说明/派生字段；"
                "规则与动作的 key 为完整标识（如 equipment.r01、equipment.a01），"
                "**引用时原样保留，不得脱掉对象前缀**（脱了会与别的对象的同号规则撞车），"
                "也不得按相邻顺序推断编号。")
        if model_level_sent:
            return base + tail_sent
        if model_level_counts:
            return base + tail_counts
        return base
    return ("动态行为层（动作/状态机/规则/长尾边界）未展开：传 object_key=<对象 key> 下钻获取；"
            "action_count/rule_count/state_machine_count 为 0 才表示该对象确实没登记行为层。"
            + (tail_sent if model_level_sent else tail))


# ── 预算 ────────────────────────────────────────────────────────────
def _row_dynamic(row: dict) -> dict:
    return {k: row[k] for k in _DYNAMIC_ROW_KEYS if k in row}


def _apply_level(row: dict, level: int) -> dict:
    out = {k: v for k, v in row.items() if k not in _DYNAMIC_ROW_KEYS}
    dyn = compress_dynamic_view(_row_dynamic(row), level)
    out.update(dyn)
    if level != DYN_FULL and _row_dynamic(row):
        out["dynamic_level"] = _LEVEL_NAMES.get(level, str(level))
        out["dynamic_level_note"] = _LEVEL_DROPS.get(level, "")
    return out


def fit_ontology_view(payload: dict, max_chars: int, tool_name: str,
                      rows_key: str = "objects", prop_cap: int = 40) -> dict:
    """本体视图的硬预算：按「信息损失从小到大」的阶梯压缩，超限显式拒（不静默截断）。

    阶梯 = 动态层档位 × 属性上限 → 再缩对象数 → 兜底 enforce_payload_budget（显式错误）。
    每一档压缩都在结果里显式标注（budget_limited / *_truncated / dynamic_level），
    模型与审计都能分辨「本体没登记」与「本次没下发」。
    """
    if not isinstance(payload, dict) or payload_chars(payload) <= max_chars:
        return payload
    rows = list(payload.get(rows_key) or [])
    model_level = payload.get("model_level")

    def _ml_at(level: int):
        if isinstance(model_level, dict):
            return compress_model_level_view(model_level, level)
        if isinstance(model_level, list):
            # 多模型（search_ontology 命中多个模型）时按模型分项，不合并成一个大列表——
            # 合并会把不同模型的同号规则（equipment.r01 vs software_version.r01）抹平
            return [compress_model_level_view(m, level) if isinstance(m, dict) else m
                    for m in model_level]
        return model_level

    def _build(dyn_level: int, cap: int, row_cap: int = 0, ml_level: int = ML_FULL) -> dict:
        view = dict(payload)
        picked = rows[:row_cap] if row_cap else rows
        built = []
        for row in picked:
            r = dict(row)
            props = r.get("properties")
            if isinstance(props, list) and len(props) > cap:
                r["properties"] = props[:cap]
                r["properties_truncated"] = True
                r["properties_shown"] = cap
                r["properties_note"] = (
                    f"该对象共 {r.get('property_count', len(props))} 个属性，"
                    f"本次仅下发 {cap} 个；未下发不代表没有。")
            built.append(_apply_level(r, dyn_level))
        view[rows_key] = built
        if model_level:
            view["model_level"] = _ml_at(ml_level)
            if ml_level != ML_FULL:
                view["model_level_level"] = _ML_LEVEL_NAMES.get(ml_level, str(ml_level))
                view["model_level_level_note"] = _MODEL_LEVEL_DROPS.get(ml_level, "")
        return view

    # 模型级是独立的一块：先定下它单独装得下的最优档位，剩余预算再给对象动态层。
    # 对象动态层有 object_key 下钻出口，模型级只有 include_model_level / scenario_key 两个
    # 出口——所以先砍对象层（保模型级），而不是反过来把 flow 砍光。
    # 模型级整份连最小对象层都装不下时再逐档降（FULL → KEY → FLOW → COUNT），降档显式标注。
    ml_ladder = [ML_FULL]
    if model_level:
        ml_ladder = [lv for lv in (ML_FULL, ML_KEY, ML_FLOW, ML_COUNT)
                     if payload_chars({"model_level": _ml_at(lv)}) <= max_chars] or [ML_COUNT]

    ladder = ((DYN_FULL, prop_cap), (DYN_FULL, 20), (DYN_KEY, prop_cap), (DYN_KEY, 20),
              (DYN_FULL, 8), (DYN_KEY, 8), (DYN_COUNT, prop_cap), (DYN_COUNT, 20),
              (DYN_COUNT, 8), (DYN_FULL, 0), (DYN_KEY, 0), (DYN_COUNT, 0))
    for ml_level in ml_ladder:
        for dyn_level, cap in ladder:
            view = _build(dyn_level, cap, 0, ml_level)
            if payload_chars(view) <= max_chars:
                view["budget_limited"] = True
                view["truncated"] = True
                return view

    for row_cap in (10, 5, 2, 1):
        view = _build(DYN_COUNT, 0, row_cap, ML_COUNT)
        if len(rows) > row_cap:
            view[f"{rows_key}_truncated"] = True
            view[f"{rows_key}_shown"] = row_cap
            view[f"{rows_key}_total"] = len(rows)
        models = list(payload.get("models") or [])
        if len(models) > row_cap:
            view["models"] = models[:row_cap]
            view["models_truncated"] = True
            view["models_shown"] = row_cap
            view["models_total"] = len(models)
        if payload_chars(view) <= max_chars:
            view["budget_limited"] = True
            view["truncated"] = True
            return view
    return enforce_payload_budget(payload, max_chars, tool_name)
