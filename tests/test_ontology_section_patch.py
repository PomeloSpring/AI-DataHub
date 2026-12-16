"""本体 M2/M3/M4 **段级变更点**通道（patch_model_section）回归。

锁四件事（缺一件即为本批未完成的判据）：
1. 局部合并语义：只提交要改的条目，同身份浅合并、未点名条目与其他段一律保留；
2. 删除必须显式：remove 未命中要报错，不提交 ≠ 删除；
3. 写前校验 fail-loud：格式错与新引入的 M2/M3/M4 error 一律拒写（不落半截草案），
   存量历史 error 不阻断但必须作为 warnings 带出（不静默、也不被历史包袱锁死）；
4. 只落草案不级联：写口固定 save_draft_only(strict=True)，系统本体拒改。
"""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.catalog.services import ontology_service as svc


def _doc(**over):
    """一份最小合法业务本体（字段形状按 validate_rules/validate_actions 的真实契约）。"""
    doc = {
        "kind": "business",
        "datasource_name": "test-alb",
        "domain": "案例",
        "objects": [
            {"key": "case", "display_name": "案例", "primary_table": "t_case",
             "properties": [{"name": "编号", "column": "t_case.id"},
                            {"name": "处理状态", "column": "t_case.status",
                             "enum": {"0": "待处理", "1": "已完成"}}],
             "actions": [{"key": "export", "label": "导出案例", "nature": "static",
                          "effect": "导出案例清单供人工归档"}]},
            {"key": "order", "display_name": "订单", "primary_table": "t_order",
             "properties": [{"name": "编号", "column": "t_order.no"}]},
        ],
        "rules": [{"key": "r_only_own", "type": "permission", "statement": "只看本人案例",
                   "trigger": {"on_kind": "object", "on": "case", "phase": "invariant"}}],
        "scenarios": [{"key": "s_daily", "title": "日报", "goal": "统计当日案例",
                       "uses_objects": ["case"], "uses_actions": ["export"],
                       "uses_rules": ["r_only_own"]}],
    }
    doc.update(over)
    return doc


def _rule(key, **over):
    """合法规则样本（trigger 必须是 {on_kind,on,phase} 对象，字符串会被判缺落点）。"""
    r = {"key": key, "type": "business_constraint", "statement": f"{key} 的口径说明",
         "trigger": {"on_kind": "object", "on": "case", "phase": "invariant"}}
    r.update(over)
    return r


def _sm(states, transitions, **over):
    """合法状态机样本（states 是对象数组，状态名必须落在属性 enum 业务标签内）。"""
    sm = {"dimension": "处理状态", "property": "处理状态",
          "states": [{"name": n, "meaning": f"业务含义{n}", "is_initial": i == 0}
                     for i, n in enumerate(states)],
          "transitions": transitions}
    sm.update(over)
    return sm


@pytest.fixture
def harness(monkeypatch):
    """把 DB 读写口换成内存桩，返回 (doc_getter, writes) 供断言。"""
    state = {"doc": _doc(), "kind": "business", "status": "draft"}
    writes = []

    def _get_model(model_id):
        return {"id": model_id, "kind": state["kind"], "status": state["status"],
                "datasource_id": 1, "name": "测试本体",
                "json_content": json.dumps(state["doc"], ensure_ascii=False)}

    def _get_draft(model_id):
        return {"has_draft": False, "draft": None}

    def _save_draft_only(model_id, json_content, name=None, created_by="", strict=False):
        writes.append({"json_content": json_content, "created_by": created_by, "strict": strict})
        state["doc"] = json.loads(json_content)
        return {"validation_warnings": [], "destructive": False}

    monkeypatch.setattr(svc, "get_model", _get_model)
    monkeypatch.setattr(svc, "get_draft", _get_draft)
    monkeypatch.setattr(svc, "save_draft_only", _save_draft_only)
    return state, writes


def _saved_doc(writes):
    return json.loads(writes[-1]["json_content"])


# ── 1. 局部合并 ────────────────────────────────────────────────

def test_rules_append_keeps_untouched_entries(harness):
    state, writes = harness
    out = svc.patch_model_section(1, "rules", items=[_rule("r_mask_ip")])
    assert out["mode"] == "updated" and out["upserted"] == ["r_mask_ip"]
    keys = [r["key"] for r in _saved_doc(writes)["rules"]]
    assert keys == ["r_only_own", "r_mask_ip"], "未点名的存量规则必须保留（不是整段替换）"


def test_same_key_shallow_merges_missing_fields(harness):
    """改一句 statement 不得丢掉同条目的 type/trigger（浅合并，不是整条替换）。"""
    state, writes = harness
    svc.patch_model_section(1, "rules", items=[{"key": "r_only_own", "statement": "只看本人及其下属案例"}])
    rule = next(r for r in _saved_doc(writes)["rules"] if r["key"] == "r_only_own")
    assert rule["statement"] == "只看本人及其下属案例"
    assert rule["type"] == "permission" and rule["trigger"]["on_kind"] == "object"


def test_object_level_section_requires_object_key(harness):
    """对象级段必须带 object_key；业务本体的行为用 static（dynamic 需真实执行通道）。"""
    state, writes = harness
    action = {"key": "close", "label": "结案", "nature": "static", "effect": "标记订单已结案"}
    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "actions", items=[action])
    assert "object_key" in str(e.value) and "case" in str(e.value)   # 报错带现有对象清单
    assert writes == [], "参数非法不得写草案"

    svc.patch_model_section(1, "actions", object_key="order", items=[action])
    order = next(o for o in _saved_doc(writes)["objects"] if o["key"] == "order")
    assert [a["key"] for a in order["actions"]] == ["close"]
    case = next(o for o in _saved_doc(writes)["objects"] if o["key"] == "case")
    assert [a["key"] for a in (case.get("actions") or [])] == ["export"], "别的对象不得被动过"


def test_unknown_object_key_rejected_with_candidates(harness):
    state, writes = harness
    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "edge_cases", object_key="nope",
                                items=[{"name": "空编号", "situation": "编号缺失", "handling": "跳过"}])
    assert "不在本模型" in str(e.value) and "case" in str(e.value)
    assert writes == []


def test_item_without_identity_rejected(harness):
    state, writes = harness
    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "rules", items=[{"statement": "没有 key 的规则"}])
    assert "条目身份" in str(e.value)
    assert writes == []


def test_empty_submit_reports_unchanged(harness):
    state, writes = harness
    out = svc.patch_model_section(1, "rules", items=[])
    assert out["mode"] == "unchanged" and writes == []


# ── 2. 显式删除 ────────────────────────────────────────────────

def test_remove_is_explicit_and_reports_hit(harness):
    """没被引用的条目可删；被场景引用的规则删除会新造悬空引用 → 拒写（宁阻断勿悬空）。"""
    state, writes = harness
    svc.patch_model_section(1, "rules", items=[_rule("r_tmp")])
    out = svc.patch_model_section(1, "rules", remove=["r_tmp"])
    assert out["removed"] == ["r_tmp"]
    assert [r["key"] for r in _saved_doc(writes)["rules"]] == ["r_only_own"], "删除只影响点名条目"

    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "rules", remove=["r_only_own"])
    assert "新的建模引用错误" in str(e.value) and "r_only_own" in str(e.value)


def test_remove_without_items_keeps_other_sections(harness):
    state, writes = harness
    svc.patch_model_section(1, "scenarios", remove=["s_daily"])
    doc = _saved_doc(writes)
    assert doc["scenarios"] == [] and len(doc["rules"]) == 1 and len(doc["objects"]) == 2


def test_remove_miss_is_loud_not_silent(harness):
    """点名要删却没删到 → 必须报错（否则用户以为删了，本体与预期不一致）。"""
    state, writes = harness
    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "rules", remove=["r_not_exist"])
    assert "remove 未命中" in str(e.value)
    assert writes == []


# ── 3. 写前校验 ────────────────────────────────────────────────

def test_new_dangling_reference_rejected(harness):
    """场景引用不存在的对象 → 本次新引入的 error，拒写（宁阻断勿悬空）。"""
    state, writes = harness
    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "scenarios", items=[
            {"key": "s_new", "title": "新场景", "goal": "g", "uses_objects": ["ghost_object"]}])
    assert "新的建模引用错误" in str(e.value) and "ghost_object" in str(e.value)
    assert writes == [], "被拒的提交不得留下半截草案"


def test_legacy_errors_do_not_block_but_are_reported(harness):
    """存量 doc 已有 error 时，只拦"本次新增"的；历史缺口作为 warnings 带出。"""
    state, writes = harness
    # 造一个历史包袱：场景引用了不存在的规则（本次改动之前就存在）
    state["doc"]["scenarios"][0]["uses_rules"] = ["r_legacy_missing"]
    out = svc.patch_model_section(1, "rules", items=[_rule("r_new")])
    assert out["mode"] == "updated", "历史存量 error 不应锁死新增条目"
    assert any("存量建模缺口" in w for w in out["warnings"]), "历史缺口必须可见"
    assert any("r_legacy_missing" in w for w in out["warnings"])


def test_format_violation_always_rejected(harness):
    """格式非法（不分新旧）一律拒：enum 写成字符串数组是历史高频缺陷。"""
    state, writes = harness
    state["doc"]["objects"][0]["properties"][1]["enum"] = ["待处理", "已完成"]
    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "rules", items=[_rule("r_x")])
    assert "格式不符合规范" in str(e.value) or "拒绝写入草案" in str(e.value)
    assert writes == []


def test_invalid_section_lists_available(harness):
    state, writes = harness
    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "metrics", items=[{"key": "m"}])
    assert "不支持的建模段" in str(e.value)
    assert all(s in str(e.value) for s in svc.SECTION_SPECS)
    assert writes == []


def test_items_must_be_list(harness):
    state, writes = harness
    with pytest.raises(ValueError):
        svc.patch_model_section(1, "rules", items={"key": "r"})


# ── 4. 两段式与域边界 ──────────────────────────────────────────

def test_system_ontology_refuses_section_write(harness):
    """系统能力本体由声明目录全量重算，段级直改会被覆盖 → 必须显式拒。"""
    state, writes = harness
    state["kind"] = "system"
    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "rules", items=[_rule("r_x")])
    assert "声明目录" in str(e.value)
    assert writes == []


def test_archived_model_refuses_write(harness):
    state, writes = harness
    state["status"] = "archived"
    with pytest.raises(ValueError) as e:
        svc.patch_model_section(1, "rules", items=[_rule("r_x")])
    assert "已归档" in str(e.value)


def test_draft_write_uses_strict_guard(harness):
    """局部合并本不该造成丢失：一旦造成说明合并逻辑有 bug → strict 直接拒（不留废草案）。"""
    state, writes = harness
    svc.patch_model_section(1, "rules", items=[_rule("r_x")], created_by="u:1")
    w = writes[-1]
    assert w["strict"] is True and w["created_by"] == "u:1"
    assert "r_x" in [r["key"] for r in json.loads(w["json_content"])["rules"]]


def test_state_machines_merge_by_dimension(harness):
    """状态流转按 dimension 归并：同 dimension 整条替换，不并出两份口径。"""
    state, writes = harness
    svc.patch_model_section(1, "state_machines", object_key="case", items=[
        _sm(["待处理", "已完成"], [{"from": "待处理", "to": "已完成", "trigger": "结案"}])])
    case = next(o for o in _saved_doc(writes)["objects"] if o["key"] == "case")
    assert len(case["state_machines"]) == 1

    svc.patch_model_section(1, "state_machines", object_key="case", items=[
        _sm(["待处理", "已完成"],
            [{"from": "待处理", "to": "已完成", "trigger": "结案"},
             {"from": "已完成", "to": "待处理", "trigger": "重开"}])])
    case = next(o for o in _saved_doc(writes)["objects"] if o["key"] == "case")
    assert len(case["state_machines"]) == 1, "同 dimension 必须归并而不是并出两份"
    assert len(case["state_machines"][0]["transitions"]) == 2


def test_edge_cases_merge_by_name(harness):
    state, writes = harness
    svc.patch_model_section(1, "edge_cases", object_key="case", items=[
        {"name": "编号缺失", "situation": "来源系统未回填编号", "handling": "按创建时间兜底"}])
    case = next(o for o in _saved_doc(writes)["objects"] if o["key"] == "case")
    assert case["edge_cases"][0]["name"] == "编号缺失"

    svc.patch_model_section(1, "edge_cases", object_key="case", items=[
        {"name": "编号缺失", "handling": "改走人工核对"}])
    case = next(o for o in _saved_doc(writes)["objects"] if o["key"] == "case")
    ec = case["edge_cases"][0]
    assert ec["handling"] == "改走人工核对" and ec["situation"] == "来源系统未回填编号"


def test_section_specs_have_single_source_of_truth():
    """白名单与校验器/身份字段一一对应，新增段忘记登记会被这里拦住（不留"能提交但不校验"的段）。"""
    assert set(svc.SECTION_SPECS) == {"rules", "scenarios", "actions", "state_machines", "edge_cases"}
    for name, spec in svc.SECTION_SPECS.items():
        assert spec["scope"] in ("model", "object"), name
        assert spec["identity"] and all(spec["identity"]), name
        assert spec["hint"], f"{name} 缺 hint（AI 侧拒写文案要指路必填字段）"
