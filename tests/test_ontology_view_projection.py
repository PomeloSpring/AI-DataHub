"""本体读接口的行为层 / 模型级投影回归（ontology_view 白名单口径）。

锁定会话 1783069459406 的缺陷：读接口只投影 properties / links，动作、状态机、规则、
场景任务流、长尾边界、口径说明、派生字段、权限原则全部缺席——模型只能改走
knowledge_search 捞上云文档碎片，于是缺号（equipment.r10 被判「未下发」）、跨对象编号
撞车（equipment.r02 与 software_version.r02 脱前缀后同名）、规则挂不到动作上。

本文件守四条不变量：
1. 行为层与模型级真的下发了（不是只补了 actions）；
2. 物理/执行细节零泄露（白名单投影，脱敏边界 fail-closed）；
3. 编号原样保留（不脱对象前缀、不按相邻顺序推断）；
4. 压缩必须显式标注，且 0 值计数不被过滤成「没算过」。
"""
import json
from types import SimpleNamespace

import pytest

from backend.modules.mind.execution.sdk_tools import ontology_view as ov
from backend.modules.mind.execution.sdk_tools import scoped_metadata as sm
from backend.modules.mind.execution.sdk_tools.catalog_tools import payload_chars

#: 护栏 §7 + 执行细节：任何一条读接口返回里都不得出现（白名单投影，fail-closed）
FORBIDDEN = {
    "primary_table", "primary_key", "column", "target_column", "join", "formula",
    "params_schema", "input_schema", "output_schema", "executor_ref", "qualified_name",
    "tool_name", "source_registry", "contract_digest", "datasource_id", "timeout_ms",
    "error_codes", "idempotency", "human_entry_ref", "eval_seed", "execution",
    "execution_binding", "auto_executable", "input_bindings", "output_bindings",
    "retry", "on_failure",
}

DOC = {
    "domain": "口腔设备",
    "kind": "business",
    "objects": [
        {
            "key": "equipment",
            "display_name": "设备",
            "aliases": ["Device", "t_equipment"],
            "primary_table": "t_equipment",
            "description": "销售给诊所的设备",
            "capability_mode": "executable",
            "properties": [
                {"column": "t_equipment.id", "name": "主键ID", "type": "int"},
                {"column": "t_equipment.status", "name": "设备状态", "type": "varchar"},
            ],
            "links": [{
                "target": "company", "type": "belongs_to", "cardinality": "N:1",
                "join": "t_equipment.company_id = t_company.id",
            }],
            "actions": [
                {
                    "key": "equipment.a01", "label": "注册激活", "nature": "static",
                    "effect": "设备获得功能权限", "channel": "business_process",
                    "perm_code": "equipment:activate", "read_only": False,
                    "risk": "high", "requires_approval": True,
                    "rules": ["equipment.r01"],
                    "executor_ref": "pkg.mod:run", "qualified_name": "pkg.mod.run",
                    "tool_name": "activate_equipment", "params_schema": {"a": 1},
                    "input_schema": {}, "output_schema": {}, "contract_digest": "abc",
                    "timeout_ms": 1000, "idempotency": "k", "error_codes": ["E1"],
                    "auto_executable": True, "input_bindings": {}, "output_bindings": {},
                    "eval_seed": {}, "execution": {},
                },
                {"key": "equipment.a02", "label": "登记设备", "nature": "dynamic",
                 "channel": "ai", "perm_code": "equipment:add"},
            ],
            "state_machines": [{
                "dimension": "设备状态",
                "property": "设备状态",
                "states": [
                    {"name": "未激活", "meaning": "尚未激活", "is_initial": True},
                    {"name": "已激活", "meaning": "已激活可用"},
                ],
                "transitions": [{
                    "from": "未激活", "to": "已激活", "trigger": "注册激活",
                    "by_action": "equipment.a01", "reversible": False,
                }],
            }],
            "edge_cases": [{
                "name": "重复激活", "situation": "同一设备二次激活",
                "handling": "拒绝并提示", "related_rules": ["equipment.r01"],
            }],
            "notes": ["激活口径：同一时刻确定权益"],
            "metrics": ["赠送云空间", {"name": "激活率", "formula": "count(a)/count(b)",
                                    "description": "派生口径"}],
            "dimensions": [{"display_name": "设备状态", "value_labels": {"1": "未激活"}}],
            "route": {
                "source_ontology": "设备源本体", "datasource_name": "联耀",
                "object_key": "equipment",
                "filter_hints": [{"dimension": "设备状态", "examples": ["已激活"]}],
            },
        },
        {
            "key": "company",
            "display_name": "组织",
            "aliases": ["Org"],
            "primary_table": "t_company",
            "description": "诊所与服务商",
            "properties": [{"column": "t_company.id", "name": "主键ID", "type": "int"}],
        },
    ],
    # 顶层 rules 是规则的真值源（对象级 rules 实测全为 0）
    "rules": [
        {"key": "equipment.r01", "statement": "激活即绑定权益", "category": "权益绑定",
         "trigger": {"on": "equipment.a01"}, "governs_actions": ["equipment.a01"],
         "governs_states": ["已激活"], "source": "业务口径"},
        {"key": "equipment.r02", "statement": "仅靠 key 前缀归属", "category": "c"},
        {"key": "cross.r01", "statement": "trigger.on 指向动作", "category": "c",
         "trigger": {"on": "equipment.a02"}},
        {"key": "gov.r01", "statement": "governs_actions 归属", "category": "c",
         "governs_actions": ["equipment.a02"]},
        {"key": "company.r01", "statement": "组织规则", "category": "c",
         "trigger": {"on": "company"}},
        {"key": "orphan.r01", "statement": "无归属规则", "category": "c"},
    ],
    "scenarios": [
        {
            "key": "equipment.s01", "title": "设备激活流程", "aliases": ["激活"],
            "goal": "设备可用", "uses_objects": ["equipment"],
            "uses_actions": ["equipment.a01"],
            "flow": [
                {"order": 2, "action": "equipment.a01", "purpose": "激活设备",
                 "channel": "business_process", "input_bindings": {"x": 1},
                 "retry": 3, "timeout_ms": 1000, "on_failure": "abort"},
                {"order": 1, "action": "equipment.a02", "purpose": "登记设备",
                 "channel": "ai", "perm_code": "equipment:add"},
            ],
            "eval_seed": {"a": 1}, "execution": {"b": 2},
        },
        {"key": "company.s01", "title": "组织入驻", "uses_objects": ["company"],
         "flow": [{"order": 1, "action": "company.a01", "channel": "human"}]},
        # 没登记 uses_objects：收窄时不能把它伪装成「与该对象无关」
        {"key": "legacy.s01", "title": "未登记引用的场景",
         "flow": [{"order": 1, "action": "company.a01"}]},
    ],
    "permission_principles": [
        {"key": "p01", "statement": "最小权限", "level": "high",
         "perm_code": "equipment:read", "source": "安全"},
    ],
}


def _ctx():
    return SimpleNamespace(datasource_id=5, extra={})


def _patch(monkeypatch, doc):
    def fake_exec(sql, params=None, fetchone=False):
        if "adh_ontology_models" in sql:
            return [{"id": 7, "name": "测试业务本体", "status": "active", "kind": "business",
                     "datasource_id": 5, "deploy_sites": None,
                     "json_content": json.dumps(doc, ensure_ascii=False)}]
        return []

    monkeypatch.setattr(sm, "execute_query", fake_exec)


def _walk_keys(node, out: set):
    if isinstance(node, dict):
        for k, v in node.items():
            out.add(str(k))
            _walk_keys(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_keys(v, out)


def _leaks(payload) -> set:
    keys: set = set()
    _walk_keys(payload, keys)
    return keys & FORBIDDEN


def test_object_drilldown_returns_whole_behaviour_layer(monkeypatch):
    """下钻面必须给动作/状态机/规则/长尾边界/口径说明/派生字段/关系——不只是 actions。"""
    _patch(monkeypatch, DOC)
    out = sm.execute("get_ontology_model", {"model_id": 7, "object_key": "equipment"}, _ctx())
    obj = out["objects"][0]

    assert [a["key"] for a in obj["actions"]] == ["equipment.a01", "equipment.a02"]
    assert obj["actions"][0]["label"] == "注册激活"
    assert obj["actions"][0]["nature"] == "static", "nature 决定 AI 能不能代做，不得丢"
    assert obj["state_machines"][0]["dimension"] == "设备状态"
    assert [s["name"] for s in obj["state_machines"][0]["states"]] == ["未激活", "已激活"]
    assert obj["state_machines"][0]["transitions"][0]["by_action"] == "equipment.a01"
    assert obj["edge_cases"][0]["name"] == "重复激活"
    assert obj["notes"] == ["激活口径：同一时刻确定权益"]
    assert {m["name"] for m in obj["derived_metrics"]} == {"赠送云空间", "激活率"}
    assert obj["dimensions"][0]["name"] == "设备状态"
    assert obj["capability_mode"] == "executable"
    assert obj["route"]["source_ontology"] == "设备源本体"

    # 规则归属三口径并集 + 编号原样保留（不脱对象前缀）
    assert [r["key"] for r in obj["rules"]] == ["equipment.r01", "equipment.r02",
                                                "cross.r01", "gov.r01"]
    assert obj["rules"][0]["governs_actions"] == ["equipment.a01"]


def test_summary_counts_keep_zeros(monkeypatch):
    """摘要面 4 个计数键必须全在，0 也保留——过滤 0 会让模型把「没下发」当「没登记」。"""
    _patch(monkeypatch, DOC)
    out = sm.execute("search_ontology", {"keyword": "组织"}, _ctx())
    obj = out["objects"][0]

    assert obj["object_key"] == "company"
    for k in ("action_count", "state_machine_count", "rule_count", "edge_case_count"):
        assert k in obj, f"摘要面缺 {k}"
    assert obj["action_count"] == 0 and obj["state_machine_count"] == 0
    assert obj["edge_case_count"] == 0
    assert obj["rule_count"] == 1, "顶层规则的 trigger.on 归属也要计入"
    assert "properties" not in obj and "object_key" in obj["properties_note"]


def test_links_projected_without_join_and_with_business_name(monkeypatch):
    """关系必须可见（target/type/cardinality/业务名），物理 join 一律剥离。"""
    _patch(monkeypatch, DOC)
    out = sm.execute("get_ontology_model", {"model_id": 7, "object_key": "equipment"}, _ctx())
    link = out["objects"][0]["links"][0]

    assert link["target"] == "company"
    assert link["type"] == "belongs_to" and link["cardinality"] == "N:1"
    assert link["display_name"] == "组织", "target 的业务名要反查，否则模型只能自己翻译 key"
    assert "join" not in json.dumps(out, ensure_ascii=False)


def test_model_level_returns_rules_scenarios_principles(monkeypatch):
    """include_model_level 必须下发顶层规则 / 场景 / 权限原则。"""
    _patch(monkeypatch, DOC)
    out = sm.execute("get_ontology_model", {"model_id": 7, "include_model_level": True}, _ctx())
    ml = out["model_level"]

    assert [r["key"] for r in ml["rules"]] == [r["key"] for r in DOC["rules"]]
    assert ml["rules"][0]["statement"] == "激活即绑定权益"
    assert [s["key"] for s in ml["scenarios"]] == ["equipment.s01", "company.s01", "legacy.s01"]
    assert ml["permission_principles"][0]["key"] == "p01"
    assert ml["permission_principles"][0]["perm_code"] == "equipment:read"


def test_scenario_drilldown_returns_ordered_flow(monkeypatch):
    """场景下钻给 flow 全文，且按 order 升序（不是 doc 里的书写顺序）。"""
    _patch(monkeypatch, DOC)
    out = sm.execute("get_ontology_model", {"model_id": 7, "scenario_key": "equipment.s01"}, _ctx())
    flow = out["scenarios"][0]["flow"]

    assert [s["order"] for s in flow] == [1, 2]
    assert flow[0]["action"] == "equipment.a02" and flow[0]["purpose"] == "登记设备"
    assert flow[1]["action"] == "equipment.a01"
    assert "不得自行编造步骤顺序" in out["note"]


def test_unknown_scenario_key_is_rejected(monkeypatch):
    """未知场景必须显式拒，不得静默返回空（no-silent-degradation）。"""
    _patch(monkeypatch, DOC)
    with pytest.raises(PermissionError):
        sm.execute("get_ontology_model", {"model_id": 7, "scenario_key": "nope.s99"}, _ctx())


def test_model_level_scoped_by_object_key(monkeypatch):
    """object_key 收窄场景，并显式给出 total/matched/without_uses_objects。"""
    _patch(monkeypatch, DOC)
    out = sm.execute("get_ontology_model",
                     {"model_id": 7, "object_key": "equipment", "include_model_level": True},
                     _ctx())
    ml = out["model_level"]
    scope = ml["scenario_scope"]

    assert [s["key"] for s in ml["scenarios"]] == ["equipment.s01"]
    assert scope["object_key"] == "equipment"
    assert scope["total"] == 3 and scope["matched"] == 1
    assert scope["without_uses_objects"] == 1, "没登记引用的场景必须计数，不能伪装成「无关」"
    assert "不代表本体没登记" in scope["note"]


def test_rule_ownership_is_union_of_three_criteria():
    """规则归属：key 前缀 ∪ trigger.on ∪ governs_actions，且不制造悬空归属。"""
    idx = ov.rule_index(DOC)

    assert idx["equipment"] == ["equipment.r01", "equipment.r02", "cross.r01", "gov.r01"]
    assert idx["company"] == ["company.r01"]
    owned = {k for v in idx.values() for k in v}
    assert "orphan.r01" not in owned


def test_compress_levels_keep_numbering_and_drop_text_only():
    """降档只砍长文本：编号与约束边必须留，flow 骨架按 order 留，COUNT 档给步骤数。"""
    ml = ov.model_level_view(DOC)

    key_lv = ov.compress_model_level_view(ml, ov.ML_KEY)
    assert "flow" not in key_lv["scenarios"][0]
    assert key_lv["rules"][0]["key"] == "equipment.r01"
    assert key_lv["rules"][0]["governs_actions"] == ["equipment.a01"]

    flow_lv = ov.compress_model_level_view(ml, ov.ML_FLOW)
    assert flow_lv["rule_keys"] == [r["key"] for r in DOC["rules"]]
    assert "rules" not in flow_lv, "flow 档规则只留 key，正文按 object_key 下钻"
    steps = flow_lv["scenarios"][0]["flow"]
    assert [s["order"] for s in steps] == [1, 2]
    assert "purpose" not in steps[0], "purpose 是骨架里最大的一块，按 scenario_key 取全文"

    cnt_lv = ov.compress_model_level_view(ml, ov.ML_COUNT)
    assert cnt_lv["scenarios"][0]["flow_step_count"] == 2
    assert "flow" not in cnt_lv["scenarios"][0]


def _big_doc():
    doc = json.loads(json.dumps(DOC))
    doc["rules"] = [{"key": f"equipment.r{i:03d}", "statement": "规则条文" * 60,
                     "category": "c", "governs_actions": ["equipment.a01"]}
                    for i in range(60)]
    doc["scenarios"] = [{"key": f"equipment.s{i:03d}", "title": f"场景{i}",
                         "uses_objects": ["equipment"],
                         "flow": [{"order": j, "action": "equipment.a01",
                                   "purpose": "目的说明" * 40, "channel": "ai"}
                                  for j in (1, 2, 3)]}
                        for i in range(40)]
    return doc


def test_fit_marks_model_level_compression_explicitly():
    """超预算必须显式标注档位与砍掉了什么，且编号不得被压缩抹掉。"""
    doc = _big_doc()
    payload = {"objects": [{"object_key": "equipment", "name": "设备",
                            "property_count": 0, "properties": []}],
               "model_level": ov.model_level_view(doc)}
    view = ov.fit_ontology_view(payload, 15000, "get_ontology_model", rows_key="objects")

    assert payload_chars(view) <= 15000
    assert view["budget_limited"] is True
    assert view["model_level_level"] in ("key", "flow", "count")
    assert view["model_level_level_note"], "降档必须写清砍掉了什么"
    ml = view["model_level"]
    keys = ml.get("rule_keys") or [r["key"] for r in (ml.get("rules") or [])]
    assert len(keys) == 60 and all(str(k).startswith("equipment.r") for k in keys)
    if view["model_level_level"] == "count":
        assert all(s.get("flow_step_count") == 3 for s in ml["scenarios"])


def test_no_forbidden_keys_on_any_surface(monkeypatch):
    """所有读接口面（含压缩档）都不得出现物理/执行细节键。"""
    _patch(monkeypatch, DOC)
    for args in (
        {"model_id": 7, "object_key": "equipment"},
        {"model_id": 7, "include_model_level": True},
        {"model_id": 7, "object_key": "equipment", "include_model_level": True},
        {"model_id": 7, "scenario_key": "equipment.s01"},
    ):
        out = sm.execute("get_ontology_model", args, _ctx())
        assert not _leaks(out), f"{args} 泄露 {sorted(_leaks(out))}"
    assert not _leaks(sm.execute("search_ontology", {"keyword": "设备"}, _ctx()))


def test_search_metadata_carries_no_behaviour_layer(monkeypatch):
    """search_metadata 是「找物理表对应的业务对象」，挂行为层既没用又白吃预算。"""
    _patch(monkeypatch, DOC)
    out = sm.execute("search_metadata", {"keyword": "设备"}, _ctx())
    obj = out["objects"][0]

    assert not {"action_count", "rule_count", "link_count",
                "state_machine_count", "edge_case_count"} & set(obj)
    assert "dynamic_note" not in out and "model_level_counts" not in out


def test_dynamic_note_never_promises_unsupported_param():
    """search_ontology 不收 include_model_level，文案不得叫模型传它（空承诺）。"""
    note = ov.dynamic_note(False, {"rule_count": 6}, False, can_model_level=False)

    assert "get_ontology_model(model_id=" in note
    assert "传 include_model_level=true" not in note


def test_native_link_view_shares_single_source():
    """原生路径与业务投影路径必须给同一份关系视图（两套各写一份必然漂移）。"""
    from backend.modules.mind.execution.sdk_tools import ontology_tools as ot

    link = {"target": "company", "type": "belongs_to", "join": "t_a.b = t_b.c"}
    maps = {"object_labels": {"company": "组织"}}

    assert ot._link_view(link, maps) == ov.link_view(link, maps)
    assert "join" not in json.dumps(ot._link_view(link, maps), ensure_ascii=False)
    assert ot._link_view({"join": "x"}, maps) is None, "无 target 的关系不得下发"
