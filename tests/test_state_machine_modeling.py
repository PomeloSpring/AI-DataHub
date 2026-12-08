"""状态流转建模位（objects[].state_machine）+ 动作 nature 分档 —— 校验 / 上云 / 检索（离线单测）。

两条契约一起锁：
  - `nature: static|dynamic`（动作级分域）：static = 业务过程描述（AI 不可执行），
    dynamic = 平台真实能力。业务本体当前禁 dynamic（无执行通道，写了是空承诺）；
    系统本体必须全 dynamic（capability_runtime 只消费系统本体契约）。
  - `state_machine` = static 与 dynamic 的**公共语义层**：static 时解释「业务上状态怎么变」，
    dynamic 时告诉模型「调这个动作会让状态从 A 变到 B」。
检索层：knowledge_search 附 state_machines[]，失败显式标注 state_machine_resolution=failed。
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.catalog.services import ontology_service as osvc


def _obj(**over):
    obj = {
        "key": "device", "display_name": "设备", "aliases": ["终端"],
        "primary_table": "t_device",
        "properties": [
            {"column": "t_device.status", "name": "设备状态", "type": "varchar",
             "enum": {"0": "待激活", "1": "运行中", "2": "已报废"}},
            {"column": "t_device.status_code", "name": "status_code", "type": "varchar"},
        ],
        "metrics": [], "dimensions": [], "links": [],
        "actions": [{
            "key": "device.repair", "label": "维修", "nature": "static",
            "effect": "设备从故障恢复为可运行",
            "trigger": "设备报修并确认故障后",
        }],
        "state_machine": {
            "property": "设备状态",
            "transitions": [
                {"from": "待激活", "to": "运行中", "trigger": "现场验收通过",
                 "by_action": "device.repair"},
                {"from": "运行中", "to": "已报废", "trigger": "报废审批通过", "reversible": False},
            ],
        },
    }
    obj.update(over)
    return obj


def _doc(**over):
    doc = {"name": "demo_state", "domain": "设备", "objects": [_obj()]}
    doc.update(over)
    return doc


def _errors(issues):
    return [i for i in issues if i.get("severity") == "error"]


# ── 1. 状态机结构校验（宁阻断勿悬空）──────────────────────────────

class TestStateMachineValidation:
    def test_valid_state_machine_has_no_errors(self):
        assert _errors(osvc.validate_state_machines(_doc())) == []

    def test_legacy_doc_without_state_machine_is_unaffected(self):
        doc = _doc()
        doc["objects"][0].pop("state_machine")
        assert osvc.validate_state_machines(doc) == []

    def test_non_object_state_machine_is_error(self):
        doc = _doc()
        doc["objects"][0]["state_machine"] = "待激活 → 运行中"
        assert _errors(osvc.validate_state_machines(doc))

    def test_non_object_state_machines_item_is_error(self):
        """结构写错不能被当成「没建状态机」而静默丢弃（no-silent-degradation）。"""
        doc = _doc()
        doc["objects"][0].pop("state_machine")
        doc["objects"][0]["state_machines"] = ["待激活 → 运行中"]
        assert _errors(osvc.validate_state_machines(doc))

    def test_missing_property_is_error(self):
        doc = _doc()
        doc["objects"][0]["state_machine"].pop("property")
        assert _errors(osvc.validate_state_machines(doc))

    def test_dangling_property_is_error(self):
        """属性必须是本对象会上云渲染的业务名（物理列名不渲染 → 引用即悬空）。"""
        doc = _doc()
        doc["objects"][0]["state_machine"]["property"] = "status_code"
        issues = osvc.validate_state_machines(doc)
        assert any(i["severity"] == "error" and "悬空" in i["message"] for i in issues), issues

    def test_empty_transitions_is_error(self):
        doc = _doc()
        doc["objects"][0]["state_machine"]["transitions"] = []
        assert _errors(osvc.validate_state_machines(doc))

    def test_transition_value_out_of_enum_is_error(self):
        doc = _doc()
        doc["objects"][0]["state_machine"]["transitions"][0]["to"] = "已停用"
        issues = osvc.validate_state_machines(doc)
        assert any(i["severity"] == "error" and "枚举" in i["message"] for i in issues), issues

    def test_dangling_by_action_is_error(self):
        doc = _doc()
        doc["objects"][0]["state_machine"]["transitions"][0]["by_action"] = "device.不存在"
        issues = osvc.validate_state_machines(doc)
        assert any(i["severity"] == "error" and "悬空" in i["message"] for i in issues), issues

    def test_missing_trigger_is_warn_only(self):
        doc = _doc()
        doc["objects"][0]["state_machine"]["transitions"][0].pop("trigger")
        issues = osvc.validate_state_machines(doc)
        assert issues and not _errors(issues), issues

    def test_self_loop_is_warn_only(self):
        doc = _doc()
        doc["objects"][0]["state_machine"]["transitions"][0]["to"] = "待激活"
        issues = osvc.validate_state_machines(doc)
        assert any("自环" in i["message"] for i in issues) and not _errors(issues), issues

    def test_duplicate_transition_key_is_error(self):
        doc = _doc()
        doc["objects"][0]["state_machine"]["transitions"].append(
            {"from": "待激活", "to": "运行中", "trigger": "重复登记"})
        assert any("重复" in i["message"] for i in osvc.validate_state_machines(doc))

    def test_state_machine_is_part_of_m234_gate(self):
        doc = _doc()
        doc["objects"][0]["state_machine"]["property"] = "status_code"
        assert any(i["category"] == "state_machine" for i in osvc.find_m234_issues(doc, "business"))


# ── 2. 动作 nature 分档 ─────────────────────────────────────────

class TestActionNature:
    def test_static_business_action_is_clean(self):
        assert osvc.find_m234_issues(_doc(), "business") == []

    def test_missing_nature_is_error(self):
        doc = _doc()
        doc["objects"][0]["actions"][0].pop("nature")
        issues = osvc.validate_actions(doc, "business")
        assert any(i["severity"] == "error" and "nature" in i["message"] for i in issues), issues

    def test_business_dynamic_is_rejected(self):
        """业务执行通道尚未接入：写 dynamic = 空承诺，保存/激活一律拒。"""
        doc = _doc()
        doc["objects"][0]["actions"][0]["nature"] = "dynamic"
        issues = osvc.validate_actions(doc, "business")
        assert any(i["severity"] == "error" and "dynamic" in i["message"] for i in issues), issues

    def test_system_static_is_rejected(self):
        doc = _doc()
        doc["objects"][0]["actions"][0]["nature"] = "static"
        issues = osvc.validate_actions(doc, "system")
        assert any(i["severity"] == "error" for i in issues), issues

    def test_static_with_exec_contract_fields_is_rejected(self):
        """static 带 perm_code/工具名等 = 「看起来可执行」的假动作，上云即空承诺。"""
        doc = _doc()
        doc["objects"][0]["actions"][0]["perm_code"] = "device:manage"
        issues = osvc.validate_actions(doc, "business")
        assert any(i["severity"] == "error" and "perm_code" in i["message"] for i in issues), issues

    def test_static_does_not_require_risk_or_approval(self):
        """risk/requires_approval 是平台审批语义，static 业务动作不要求（避免语义污染）。"""
        doc = _doc()
        act = doc["objects"][0]["actions"][0]
        assert "risk" not in act and "requires_approval" not in act
        assert osvc.validate_actions(doc, "business") == []

    def test_static_affects_must_reference_renderable_property(self):
        doc = _doc()
        doc["objects"][0]["actions"][0]["affects"] = ["status_code"]
        issues = osvc.validate_actions(doc, "business")
        assert any(i["severity"] == "error" for i in issues), issues


# ── 3. 上云渲染分档（护栏 §7：只出人话）───────────────────────────

class TestCloudRendering:
    def test_state_transition_section_rendered(self):
        md = osvc.to_cloud_md(_doc())
        assert "### 状态流转（属性「设备状态」）" in md
        assert "待激活 → 运行中" in md
        assert "触发：现场验收通过" in md
        assert "（不可逆）" in md

    def test_static_action_section_says_not_executable(self):
        md = osvc.to_cloud_md(_doc())
        assert "### 业务动作（业务过程，AI 不可执行，仅用于理解口径）" in md
        assert "### 可执行动作" not in md

    def test_static_by_action_marked_not_executable(self):
        md = osvc.to_cloud_md(_doc())
        assert "由业务动作「维修」触发（AI 不可执行）" in md

    def test_cloud_md_leaks_no_physical(self):
        md = osvc.to_cloud_md(_doc())
        for secret in ("t_device", "status_code", "device.repair"):
            assert secret not in md, f"上云文档泄露: {secret}"

    def test_doc_without_state_machine_renders_no_section(self):
        doc = _doc()
        doc["objects"][0].pop("state_machine")
        assert "### 状态流转" not in osvc.to_cloud_md(doc)


# ── 4. 检索：state_machines[] 与降级可区分 ──────────────────────

@pytest.fixture
def stub_sms(monkeypatch):
    from backend.modules.mind.rag import state_machine as smm

    entry = smm._sm_entry(_obj(), _obj()["state_machine"], "设备本体",
                          smm._action_meta(_doc()))
    stats = {"models": 1, "objects": 1, "objects_with_state_machine": 1, "state_machines": 1}

    def _collect(*a, **k):
        # with_stats=True 必须回 (list, stats)：调用方靠 coverage 区分「扫过了确实没建」与「读取失败」。
        return ([entry], stats) if k.get("with_stats") else [entry]

    monkeypatch.setattr(smm, "collect_state_machines", _collect)
    return smm, entry


class TestStateMachineRetrieval:
    def test_entry_shape(self, stub_sms):
        _, entry = stub_sms
        assert entry["object_key"] == "device"
        assert entry["property"] == "设备状态"
        assert entry["states"] == ["已报废", "待激活", "运行中"]
        assert entry["transitions"][0]["by_action_nature"] == "static"
        assert entry["transitions"][0]["by_action_label"] == "维修"
        assert entry["transitions"][1]["reversible"] is False

    def test_match_by_object_key(self, stub_sms):
        smm, _ = stub_sms
        assert smm.resolve_state_machines(object_keys=["device"])

    def test_match_by_alias_and_state_name(self, stub_sms):
        smm, _ = stub_sms
        assert smm.resolve_state_machines(keywords=["终端"])
        assert smm.resolve_state_machines(keywords=["已报废"])
        assert smm.resolve_state_machines(keywords=["现场验收通过"])

    def test_no_match_returns_empty_not_guess(self, stub_sms):
        smm, _ = stub_sms
        assert smm.resolve_state_machines(keywords=["毫不相干的词"]) == []
        assert smm.resolve_state_machines() == []

    def test_non_renderable_property_is_not_dispatched(self):
        """属性不渲染（照搬物理列名）→ 整条不下发，避免把物理列名当业务名告诉模型。"""
        from backend.modules.mind.rag import state_machine as smm

        obj = _obj()
        sm = {"property": "status_code", "transitions": [{"from": "a", "to": "b"}]}
        assert smm._sm_entry(obj, sm, "m", {}) is None

    def test_states_unverified_flagged_when_no_enum(self):
        from backend.modules.mind.rag import state_machine as smm

        obj = _obj()
        obj["properties"] = [{"column": "t_device.status", "name": "设备状态", "type": "varchar"}]
        entry = smm._sm_entry(obj, obj["state_machine"], "m", {})
        assert entry["states_unverified"] is True and "states" not in entry

    def test_missing_action_nature_defaults_to_static(self):
        """存量 doc 未声明 nature → 对外按 static 说（宁可说不可执行，不给空承诺）。"""
        from backend.modules.mind.rag import state_machine as smm

        obj = _obj()
        obj["actions"] = [{"key": "device.repair", "label": "维修", "effect": "修"}]
        entry = smm._sm_entry(obj, obj["state_machine"], "m", smm._action_meta({"objects": [obj]}))
        assert entry["transitions"][0]["by_action_nature"] == "static"

    def test_canonical_read_failure_propagates(self, monkeypatch):
        from backend.modules.mind.rag import state_machine as smm

        def boom(*a, **k):
            raise RuntimeError("元库不可达")

        monkeypatch.setattr(smm, "collect_state_machines", boom)
        with pytest.raises(RuntimeError):
            smm.resolve_state_machines(keywords=["设备状态"])

    def test_multi_dimension_and_state_details_dispatched(self):
        """多维度必须逐条下发并带 dimension；显式 states 的含义/初始态也要下发。"""
        from backend.modules.mind.rag import state_machine as smm

        obj = _obj()
        obj.pop("state_machine")
        obj["properties"].append(
            {"column": "t_device.cert", "name": "认证状态", "type": "varchar",
             "enum": {"0": "未认证", "1": "已认证"}})
        obj["state_machines"] = [
            {"dimension": "可用状态", "property": "设备状态",
             "states": [{"name": "待激活", "meaning": "已录入未启用", "is_initial": True},
                        {"name": "运行中", "meaning": "在网运行"}],
             "transitions": [{"from": "待激活", "to": "运行中", "trigger": "验收通过"}]},
            {"dimension": "资质认证", "property": "认证状态",
             "transitions": [{"from": "未认证", "to": "已认证", "trigger": "资质审核通过"}]},
        ]
        e1 = smm._sm_entry(obj, obj["state_machines"][0], "m", {})
        e2 = smm._sm_entry(obj, obj["state_machines"][1], "m", {})
        assert e1["dimension"] == "可用状态" and e2["dimension"] == "资质认证"
        # 显式 states 优先于枚举推导（初始态/终态可能没有任何迁移边）
        assert e1["states"] == ["待激活", "运行中"]
        assert e1["state_details"][0] == {"name": "待激活", "meaning": "已录入未启用", "is_initial": True}
        assert "state_details" not in e2

    def test_coverage_reports_scanned_scope(self, stub_sms):
        """coverage 必须如实报出扫了多少模型/对象——[] 才不等于「平台没建」。"""
        smm, _ = stub_sms
        matched, cov = smm.resolve_state_machines(object_keys=["device"], with_coverage=True)
        assert matched and cov["models"] == 1 and cov["objects_with_state_machine"] == 1

    def test_coverage_returned_even_when_no_match(self, stub_sms):
        smm, _ = stub_sms
        matched, cov = smm.resolve_state_machines(keywords=["毫不相干的词"], with_coverage=True)
        assert matched == [] and cov["state_machines"] == 1

    def test_match_by_dimension_and_state_meaning(self, monkeypatch):
        from backend.modules.mind.rag import state_machine as smm

        obj = _obj()
        obj.pop("state_machine")
        obj["state_machines"] = [{
            "dimension": "可用状态", "property": "设备状态",
            "states": [{"name": "已报废", "meaning": "资产已注销不可再用"}],
            "transitions": [{"from": "待激活", "to": "运行中", "trigger": "验收通过"}],
        }]
        entry = smm._sm_entry(obj, obj["state_machines"][0], "m", {})
        monkeypatch.setattr(smm, "collect_state_machines", lambda *a, **k: [entry])
        assert smm.resolve_state_machines(keywords=["可用状态"])
        assert smm.resolve_state_machines(keywords=["资产已注销"])


class TestKnowledgeSearchAttach:
    def _attach(self, result, keywords):
        from backend.modules.mind.execution.sdk_tools.semantic_tools import _attach_state_machines

        return _attach_state_machines(result, keywords=keywords)

    def test_attached_with_ok_resolution(self, stub_sms):
        out = self._attach({"hit_object_keys": ["device"]}, ["设备状态"])
        assert out["state_machine_resolution"] == "ok"
        assert out["state_machines"][0]["property"] == "设备状态"

    def test_attached_carries_coverage(self, stub_sms):
        """[] 与「读取失败」必须可区分：成功时必须带 coverage。"""
        out = self._attach({"hit_object_keys": ["device"]}, ["设备状态"])
        assert out["state_machine_coverage"]["objects"] == 1

    def test_failure_is_marked_not_silently_empty(self, monkeypatch):
        from backend.modules.mind.rag import state_machine as smm

        def boom(*a, **k):
            raise RuntimeError("canonical 读取失败")

        monkeypatch.setattr(smm, "resolve_state_machines", boom)
        out = self._attach({"hit_object_keys": ["device"]}, ["设备状态"])
        assert out["state_machines"] == []
        assert str(out["state_machine_resolution"]).startswith("failed:")
        # 失败不得给 coverage：给个数字会被读成「扫过了，确实没建」
        assert out["state_machine_coverage"] is None

    def test_enrichment_chain_wired(self):
        """增强链必须真的调上（漏接 = 检索结果永远没有状态流转）。"""
        import inspect

        from backend.modules.mind.execution.sdk_tools import semantic_tools

        src = inspect.getsource(semantic_tools._retrieve_and_enrich)
        assert "_attach_state_machines" in src

    def test_edge_cases_wired_in_enrichment_chain(self):
        import inspect

        from backend.modules.mind.execution.sdk_tools import semantic_tools

        assert "_attach_edge_cases" in inspect.getsource(semantic_tools._retrieve_and_enrich)

    def test_payload_cap_covers_state_machines(self):
        import inspect

        from backend.modules.mind.execution.sdk_tools import semantic_tools

        src = inspect.getsource(semantic_tools._limit_knowledge_lists)
        assert '"state_machines"' in src
        assert '"edge_cases"' in src


# ── 5. 组合派生状态机（properties[] + derivation）───────────────
# 状态由多个属性共同决定（如「是否已发布」×「状态」→ 待发布/已发布/已停用），
# 这类状态不是任何单个属性的枚举值 → 不能用单属性 enum 值域校验，
# 但必须带 derivation 说明组合规则（缺了模型无法把状态名对应到实际数据）。

def _composite_obj(**over):
    obj = {
        "key": "version", "display_name": "版本", "aliases": ["软件版本"],
        "primary_table": "t_version",
        "properties": [
            {"column": "t_version.is_publish", "name": "是否已发布", "type": "tinyint",
             "enum": {"0": "否", "1": "是"}},
            {"column": "t_version.status", "name": "状态", "type": "tinyint",
             "enum": {"0": "禁用", "1": "启用"}},
            {"column": "t_version.status_code", "name": "status_code", "type": "varchar"},
        ],
        "metrics": [], "dimensions": [], "links": [],
        "actions": [{
            "key": "version.publish", "label": "发布版本", "nature": "static",
            "effect": "版本对外可见", "trigger": "版本通过测试",
        }],
        "state_machines": [{
            "dimension": "发布状态",
            "properties": ["是否已发布", "状态"],
            "derivation": "「是否已发布」=否 且「状态」=启用 为待发布；"
                          "「是否已发布」=是 且「状态」=启用 为已发布；「状态」=禁用 为已停用",
            "states": [
                {"name": "待发布", "meaning": "版本已就绪但尚未对外发布", "is_initial": True},
                {"name": "已发布", "meaning": "版本已对外发布，设备可升级"},
                {"name": "已停用", "meaning": "版本被停用，不再提供升级"},
            ],
            "transitions": [
                {"from": "待发布", "to": "已发布", "trigger": "版本通过测试",
                 "by_action": "version.publish"},
                {"from": "已发布", "to": "已停用", "trigger": "版本发现缺陷"},
            ],
        }],
    }
    obj.update(over)
    return obj


def _composite_doc(**over):
    doc = {"name": "demo_composite", "domain": "版本", "objects": [_composite_obj()]}
    doc.update(over)
    return doc


class TestCompositeStateMachine:
    def test_valid_composite_is_clean(self):
        assert _errors(osvc.validate_state_machines(_composite_doc())) == []

    def test_composite_state_names_not_checked_against_single_prop_enum(self):
        """派生态不是任何单属性的枚举值 → 不做单属性值域校验（否则必误判 error）。"""
        issues = osvc.validate_state_machines(_composite_doc())
        assert not [i for i in issues if "枚举业务标签内" in i["message"]], issues

    def test_missing_derivation_is_error(self):
        doc = _composite_doc()
        doc["objects"][0]["state_machines"][0].pop("derivation")
        issues = osvc.validate_state_machines(doc)
        assert any(i["severity"] == "error" and "derivation" in i["message"]
                   for i in issues), issues

    def test_property_and_properties_together_is_error(self):
        doc = _composite_doc()
        doc["objects"][0]["state_machines"][0]["property"] = "状态"
        issues = osvc.validate_state_machines(doc)
        assert any(i["severity"] == "error" and "两份口径" in i["message"]
                   for i in issues), issues

    def test_dangling_composite_property_is_error(self):
        doc = _composite_doc()
        doc["objects"][0]["state_machines"][0]["properties"] = ["是否已发布", "status_code"]
        issues = osvc.validate_state_machines(doc)
        assert any(i["severity"] == "error" and "悬空" in i["message"] for i in issues), issues

    def test_composite_renders_derivation(self):
        md = osvc.to_cloud_md(_composite_doc())
        assert "组合派生" in md
        assert "派生规则：" in md
        assert "待发布 → 已发布" in md

    def test_composite_cloud_md_leaks_no_physical(self):
        md = osvc.to_cloud_md(_composite_doc())
        for secret in ("t_version", "status_code", "is_publish", "version.publish"):
            assert secret not in md, f"上云文档泄露: {secret}"

    def test_composite_retrieval_carries_properties_and_derivation(self):
        from backend.modules.mind.rag.state_machine import _sm_entry

        obj = _composite_obj()
        entry = _sm_entry(obj, obj["state_machines"][0], "demo_composite",
                          {"version.publish": {"label": "发布版本", "nature": "static"}})
        assert entry is not None
        assert entry["composite"] is True
        assert entry["properties"] == ["是否已发布", "状态"]
        assert "derivation" in entry
        # 派生态本就不是单属性枚举值 → 不得标「值域未校验」（会误导模型）
        assert "states_unverified" not in entry

    def test_composite_rdf_projects_multi_property_and_derivation(self):
        from backend.common.rdf import ontology_to_rdf as rdf

        lines: list = []
        rdf._emit_state_machines(lines, _composite_obj(), "version")
        turtle = "\n".join(lines)
        assert turtle.count("adh:smProperty") == 2
        assert "adh:smDerivation" in turtle
