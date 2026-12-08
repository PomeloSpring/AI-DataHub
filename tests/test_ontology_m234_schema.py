"""M2/M3/M4 建模位（行为/规则/场景）校验与上云脱敏回归。

五层口径：M1 对象 / M2 行为(objects[].actions[]) / M3 规则(rules[]) /
M4 场景(scenarios[]) / M_Metric 指标。行为/规则/场景全部是 canonical 内嵌声明，
AS_BOT 动作注册与角色动作矩阵是其派生投影（单一可编辑源）。

锁住的行为：
1. 引用一致性（§4 宁阻断勿悬空）：场景/权限规则引用不存在的对象/行为/规则 → error；
2. action_key 全局唯一（它是审批通道注册键）；risk/level/type 枚举越界 → error；
3. 写动作缺风险声明/审批要求 → warn（建模建议，不阻断）；
4. 旧模型无这三层字段 → 零影响（存量兼容）；
5. 上云脱敏：只出 label/effect/statement/title/goal，params_schema、
   enforcement（可能含过滤表达式/物理列）、eval_seed 不上云（护栏 §7）。
6. 动作性质分档（2026-12-07 拍板）：`nature` 必填（static/dynamic），缺省即 error；
   static 禁止携带执行契约字段（否则是「看起来可执行」的假动作）；系统本体必须全 dynamic，
   其余 kind 当前禁 dynamic（业务执行通道尚未接入 = 空承诺）；
7. 上云按 nature 分档：dynamic 出「可执行动作」（通道/权限码/只读），static 出
   「业务动作（AI 不可执行）」——static 绝不能渲染成可执行。
8. 业务过程语义字段（2026-12-07 对齐外部动态本体）：动作 actors/preconditions/
   related_objects/rules、规则 category/governs_states/governs_actions/related_objects、
   场景 actors/trigger、状态机 states[].meaning/is_initial、对象级 edge_cases[]/notes[]；
   引用一律按 key / 状态业务名解析，悬空即 error（§4 宁阻断勿悬空）。
9. 场景 flow 通用校验：业务本体的 flow 同样受 §10.3 约束（步序连续、动作/规则门可解析
   且已列入 uses_*、consumes 必须由更早步骤 produces）——未校验的 flow 会把悬空引用带上云。

纯函数，不触碰数据库。
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.catalog.services.ontology_service import (  # noqa: E402
    check_doc_quality,
    find_m234_issues,
    to_cloud_md,
    validate_actions,
    validate_edge_cases,
    validate_rules,
    validate_scenarios,
    validate_state_machines,
)


def _doc(**kw):
    base = {"domain": "测试域", "objects": [
        {"key": "case", "display_name": "案例", "properties": [], "links": []},
        {"key": "user", "display_name": "用户", "properties": [], "links": []},
    ]}
    base.update(kw)
    return base


class TestValidateActions:
    def test_action_key_unique_across_objects(self):
        """action_key 是审批通道注册键，跨对象重复必须 error。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static", "effect": "状态→已关闭"}]
        doc["objects"][1]["actions"] = [
            {"key": "case.close", "label": "又关闭", "nature": "static", "effect": "状态→已关闭"}]
        errs = [i for i in validate_actions(doc) if i["severity"] == "error"]
        assert any("case.close" in i["message"] and "重复" in i["message"] for i in errs)

    def test_params_schema_must_be_object(self):
        """params_schema 属执行契约，只有 dynamic 动作能带（业务本体禁 dynamic，故用系统本体）。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "dynamic", "effect": "状态→已关闭",
             "params_schema": ["bad"]}]
        errs = [i for i in validate_actions(doc, "system") if i["severity"] == "error"]
        assert any("params_schema" in i["message"] for i in errs)

    def test_risk_enum_enforced(self):
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static",
             "effect": "状态→已关闭", "risk": "extreme"}]
        errs = [i for i in validate_actions(doc) if i["severity"] == "error"]
        assert any("risk" in i["message"] for i in errs)

    def test_write_action_without_risk_is_warn_not_error(self):
        """写动作缺风险声明是建模建议（warn），不阻断保存。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "dynamic", "effect": "状态→已关闭"}]
        issues = validate_actions(doc, "system")
        assert issues and all(i["severity"] == "warn" for i in issues)
        assert any("risk" in i["message"] for i in issues)
        assert any("requires_approval" in i["message"] for i in issues)

    def test_read_only_action_needs_no_risk(self):
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.trend", "label": "趋势分析", "nature": "dynamic",
             "effect": "看走势", "read_only": True}]
        assert validate_actions(doc, "system") == []

    def test_clean_write_action_passes(self):
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭案例", "nature": "dynamic",
             "risk": "high", "requires_approval": True,
             "params_schema": {"required": ["case_id"]}, "effect": "状态→已关闭"}]
        assert validate_actions(doc, "system") == []

    # ── nature 分档（用户 2026-12-07 拍板）──────────────────────────
    def test_nature_is_required(self):
        """不声明性质就无从判断这个动作能不能被执行（渲染与裁决都会靠猜）→ error。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "effect": "状态→已关闭"}]
        errs = [i for i in validate_actions(doc) if i["severity"] == "error"]
        assert any("nature" in i["message"] for i in errs)

    def test_static_action_rejects_exec_contract_fields(self):
        """static 带执行契约 = 「看起来可执行」的假动作，模型会声称能做/已做（空承诺）。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static", "effect": "状态→已关闭",
             "params_schema": {"required": ["case_id"]}, "channel": "ai"}]
        errs = [i for i in validate_actions(doc) if i["severity"] == "error"]
        assert any("执行契约" in i["message"] for i in errs)

    def test_static_action_needs_no_risk_or_approval(self):
        """risk/requires_approval 是平台审批语义，业务动作套上去是语义污染 → static 不要求。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static", "effect": "状态→已关闭",
             "trigger": "客户确认后"}]
        assert validate_actions(doc) == []

    # ── 业务过程语义（actors / preconditions / related_objects / rules）──────
    def test_action_business_semantics_pass(self):
        """谁做、前置条件、涉及对象、受哪些规则约束：模型靠它们理解这个业务过程怎么发生。"""
        doc = _doc(rules=[{"key": "r1", "type": "quality", "statement": "s",
                           "enforcement": {"check": "x"}}])
        doc["objects"][0]["actions"] = [{
            "key": "case.close", "label": "关闭", "nature": "static", "effect": "状态→已关闭",
            "trigger": "客户确认后", "actors": ["客服"], "preconditions": ["案例未关闭"],
            "related_objects": ["user"], "rules": ["r1"]}]
        assert validate_actions(doc) == []

    def test_action_semantics_dangling_refs_are_errors(self):
        doc = _doc()
        doc["objects"][0]["actions"] = [{
            "key": "case.close", "label": "关闭", "nature": "static", "effect": "e",
            "trigger": "t", "related_objects": ["ghost"], "rules": ["no.such"]}]
        msgs = " ".join(i["message"] for i in validate_actions(doc) if i["severity"] == "error")
        assert "ghost" in msgs and "no.such" in msgs

    def test_action_actors_and_preconditions_must_be_string_lists(self):
        doc = _doc()
        doc["objects"][0]["actions"] = [{
            "key": "case.close", "label": "关闭", "nature": "static", "effect": "e",
            "trigger": "t", "actors": "客服", "preconditions": ["", "x"]}]
        msgs = " ".join(i["message"] for i in validate_actions(doc) if i["severity"] == "error")
        assert "actors" in msgs and "preconditions" in msgs

    def test_static_action_missing_trigger_is_warn(self):
        """static 不可执行，模型只能靠 trigger 判断这个业务过程何时出现 → 缺失只告警不阻断。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static", "effect": "状态→已关闭"}]
        issues = validate_actions(doc)
        assert issues and all(i["severity"] == "warn" for i in issues)
        assert any("trigger" in i["message"] for i in issues)

    def test_business_ontology_rejects_dynamic(self):
        """业务执行通道尚未接入（未来经 MCP 对接），现在写 dynamic 只会让模型声称能做。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "dynamic",
             "effect": "状态→已关闭", "risk": "high", "requires_approval": True}]
        errs = [i for i in validate_actions(doc, "business") if i["severity"] == "error"]
        assert any("没有业务执行通道" in i["message"] for i in errs)

    def test_system_ontology_requires_dynamic(self):
        """capability_runtime 只消费系统本体契约，标 static 等于把能力从契约里摘掉。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static", "effect": "状态→已关闭"}]
        errs = [i for i in validate_actions(doc, "system") if i["severity"] == "error"]
        assert any("必须 nature=dynamic" in i["message"] for i in errs)

    def test_effect_is_required(self):
        """模型靠 effect 理解这个动作在业务上意味着什么，缺了就只剩一个名字。"""
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static"}]
        errs = [i for i in validate_actions(doc) if i["severity"] == "error"]
        assert any("effect" in i["message"] for i in errs)

    def test_affects_must_reference_renderable_property(self):
        """affects 只能引用会上云渲染的属性业务名；指向物理列名/不存在 → 悬空 error。"""
        doc = _doc()
        doc["objects"][0]["properties"] = [
            {"name": "案例状态", "column": "t.case_status", "type": "int"},
            {"name": "case_status", "column": "t.case_status", "type": "int"},  # 业务名照搬列名 → 不渲染
        ]
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static", "effect": "状态→已关闭",
             "affects": ["case_status"]}]
        errs = [i for i in validate_actions(doc) if i["severity"] == "error"]
        assert any("affects" in i["message"] and "悬空" in i["message"] for i in errs)


class TestValidateRules:
    def test_type_enum_enforced(self):
        doc = _doc(rules=[{"key": "r1", "type": "unknown", "enforcement": {}}])
        errs = [i for i in validate_rules(doc) if i["severity"] == "error"]
        assert any("type" in i["message"] for i in errs)

    def test_permission_rule_requires_level_subject_action(self):
        doc = _doc(rules=[{"key": "r1", "type": "permission", "enforcement": {}}])
        errs = [i for i in validate_rules(doc) if i["severity"] == "error"]
        msgs = " ".join(i["message"] for i in errs)
        assert "level" in msgs and "subject" in msgs and "action" in msgs

    def test_dangling_action_ref_is_error(self):
        """权限规则授权给不存在的行为 = 悬空引用，宁阻断勿悬空（§4）。"""
        doc = _doc(rules=[{
            "key": "r1", "type": "permission",
            "enforcement": {"subject": "role:admin", "action": "no.such", "level": "allow"}}])
        errs = [i for i in validate_rules(doc) if i["severity"] == "error"]
        assert any("不存在的行为" in i["message"] for i in errs)

    def test_wildcard_action_allowed(self):
        doc = _doc(rules=[{
            "key": "r_admin_all", "type": "permission", "statement": "admin 全放行",
            "enforcement": {"subject": "role:admin", "action": "*", "level": "allow"}}])
        assert validate_rules(doc) == []

    def test_action_ref_resolves_against_declared_actions(self):
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "risk": "high", "requires_approval": True}]
        doc["rules"] = [{
            "key": "r1", "type": "permission", "statement": "仅 admin 可关单",
            "enforcement": {"subject": "role:admin", "action": "case.close", "level": "allow"}}]
        assert validate_rules(doc) == []

    def test_metric_constraint_needs_enforcement(self):
        doc = _doc(rules=[{"key": "m1", "type": "metric_constraint", "statement": "排除删除"}])
        errs = [i for i in validate_rules(doc) if i["severity"] == "error"]
        assert any("enforcement" in i["message"] for i in errs)

    def test_statement_missing_is_warn(self):
        doc = _doc(rules=[{"key": "q1", "type": "quality",
                           "enforcement": {"check": "not_null"}}])
        issues = validate_rules(doc)
        assert issues and all(i["severity"] == "warn" for i in issues)

    # ── 规则的业务落点（category / governs_states / governs_actions / related_objects）──
    def _rule_doc(self, **rule_kw):
        doc = _doc()
        doc["objects"][0]["properties"] = [
            {"name": "案例状态", "column": "t.case_status", "type": "int",
             "enum": {"1": "待处理", "2": "已关闭"}}]
        doc["objects"][0]["state_machine"] = {
            "property": "案例状态",
            "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "客户确认"}]}
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static",
             "effect": "状态→已关闭", "trigger": "客户确认后"}]
        rule = {"key": "r1", "type": "business_constraint", "statement": "关单需客户确认",
                "enforcement": {"check": "x"}}
        rule.update(rule_kw)
        doc["rules"] = [rule]
        return doc

    def test_rule_business_scope_fields_pass(self):
        doc = self._rule_doc(category="流程约束", governs_states=["待处理", "已关闭"],
                             governs_actions=["case.close"], related_objects=["case"])
        assert validate_rules(doc) == []

    def test_dangling_governs_and_related_refs_are_errors(self):
        """规则说「我管这个状态/动作/对象」却指向不存在的东西 = 悬空，宁阻断勿悬空。"""
        doc = self._rule_doc(governs_states=["幽灵状态"], governs_actions=["no.such"],
                             related_objects=["ghost"])
        msgs = " ".join(i["message"] for i in validate_rules(doc) if i["severity"] == "error")
        assert "幽灵状态" in msgs and "no.such" in msgs and "ghost" in msgs

    def test_blank_category_is_error(self):
        doc = self._rule_doc(category="   ")
        errs = [i for i in validate_rules(doc) if i["severity"] == "error"]
        assert any("category" in i["message"] for i in errs)


class TestValidateScenarios:
    def test_dangling_object_ref_is_error(self):
        doc = _doc(scenarios=[{"key": "s1", "title": "巡检", "uses_objects": ["ghost"]}])
        errs = [i for i in validate_scenarios(doc) if i["severity"] == "error"]
        assert any("ghost" in i["message"] and "对象" in i["message"] for i in errs)

    def test_dangling_action_and_rule_ref_is_error(self):
        doc = _doc(scenarios=[{"key": "s1", "title": "巡检",
                               "uses_actions": ["a.x"], "uses_rules": ["r.x"]}])
        msgs = " ".join(i["message"] for i in validate_scenarios(doc) if i["severity"] == "error")
        assert "行为" in msgs and "规则" in msgs

    def test_valid_refs_pass(self):
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "risk": "high", "requires_approval": True}]
        doc["rules"] = [{"key": "r1", "type": "quality", "enforcement": {"check": "x"}}]
        doc["scenarios"] = [{"key": "s1", "title": "关单", "goal": "处理超时案例",
                             "uses_objects": ["case"], "uses_actions": ["case.close"],
                             "uses_rules": ["r1"]}]
        assert validate_scenarios(doc) == []

    def test_missing_title_is_warn(self):
        doc = _doc(scenarios=[{"key": "s1", "uses_objects": ["case"]}])
        issues = validate_scenarios(doc)
        assert issues and all(i["severity"] == "warn" for i in issues)

    # ── 场景业务语义 + flow 通用校验（§10.3 对业务本体同样生效）──────────────
    def _flow_doc(self, **scn_kw):
        doc = _doc()
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static",
             "effect": "状态→已关闭", "trigger": "客户确认后"}]
        doc["rules"] = [{"key": "r1", "type": "quality", "statement": "s",
                         "enforcement": {"check": "x"}}]
        scn = {"key": "s1", "title": "关单", "trigger": "案例超时", "actors": ["客服"],
               "uses_objects": ["case"], "uses_actions": ["case.close"], "uses_rules": ["r1"]}
        scn.update(scn_kw)
        doc["scenarios"] = [scn]
        return doc

    def test_scenario_with_valid_flow_is_clean(self):
        doc = self._flow_doc(flow=[{"order": 1, "action": "case.close", "purpose": "关闭超时案例",
                                    "gated_by": ["r1"], "produces": "关闭结果"}])
        assert validate_scenarios(doc) == []

    def test_flow_action_must_be_listed_in_uses_actions(self):
        """两套清单必然漂移：flow 里的动作必须在 uses_actions 里。"""
        doc = self._flow_doc(uses_actions=[], flow=[{"order": 1, "action": "case.close",
                                                     "purpose": "关闭"}])
        errs = [i for i in validate_scenarios(doc) if i["severity"] == "error"]
        assert any("uses_actions" in i["message"] for i in errs)

    def test_flow_consumes_must_be_produced_earlier(self):
        """串联断了：下一步要的东西没有任何前置步骤产出。"""
        doc = self._flow_doc(flow=[{"order": 1, "action": "case.close", "purpose": "关闭",
                                    "consumes": "审核结果"}])
        errs = [i for i in validate_scenarios(doc) if i["severity"] == "error"]
        assert any("串联断了" in i["message"] for i in errs)

    def test_flow_order_must_be_continuous(self):
        doc = self._flow_doc(flow=[{"order": 1, "action": "case.close", "purpose": "关闭"},
                                   {"order": 3, "action": "case.close", "purpose": "再关一次"}])
        errs = [i for i in validate_scenarios(doc) if i["severity"] == "error"]
        assert any("步序" in i["message"] for i in errs)

    def test_flow_gated_by_dangling_rule_is_error(self):
        doc = self._flow_doc(flow=[{"order": 1, "action": "case.close", "purpose": "关闭",
                                    "gated_by": ["no.such"]}])
        errs = [i for i in validate_scenarios(doc) if i["severity"] == "error"]
        assert any("no.such" in i["message"] and "悬空" in i["message"] for i in errs)

    def test_flow_step_requires_purpose(self):
        doc = self._flow_doc(flow=[{"order": 1, "action": "case.close"}])
        errs = [i for i in validate_scenarios(doc) if i["severity"] == "error"]
        assert any("purpose" in i["message"] for i in errs)

    def test_scenario_actors_must_be_string_list_and_trigger_not_blank(self):
        doc = self._flow_doc(actors="客服", trigger="   ")
        msgs = " ".join(i["message"] for i in validate_scenarios(doc) if i["severity"] == "error")
        assert "actors" in msgs and "trigger" in msgs

    def test_scenario_result_is_optional_but_not_blank(self):
        """result 可不写；写了就不能是空串（空结果会被当成已登记的业务结论）。"""
        assert validate_scenarios(self._flow_doc()) == []
        errs = [i for i in validate_scenarios(self._flow_doc(result="  "))
                if i["severity"] == "error"]
        assert any("result" in i["message"] for i in errs)

    def test_scenario_result_renders_to_cloud(self):
        """最终结果必须上云：否则模型只能从步骤自己推结果。"""
        doc = self._flow_doc(result="案例已关闭并释放资源")
        md = to_cloud_md(doc)
        assert "最终结果：案例已关闭并释放资源" in md


class TestFindM234Issues:
    def test_legacy_doc_without_m234_is_clean(self):
        """旧模型无 actions/rules/scenarios 字段 → 存量零影响。"""
        assert find_m234_issues(_doc()) == []

    def test_empty_collections_are_clean(self):
        assert find_m234_issues(_doc(objects=[{"key": "case", "actions": []}],
                                     rules=[], scenarios=[])) == []

    def test_quality_check_merges_m234(self):
        doc = _doc()
        doc["objects"][0]["actions"] = [{"key": "a", "label": "x", "risk": "bad"}]
        q = check_doc_quality(doc)
        assert "action" in q["by_category"]

    def test_m234_errors_count_toward_quality_errors(self):
        doc = _doc(scenarios=[{"key": "s1", "title": "t", "uses_objects": ["ghost"]}])
        q = check_doc_quality(doc)
        assert q["errors"] >= 1


class TestStateMachineInM234:
    """对象级状态流转接入 M2/M3/M4 同一套校验入口（细节见 test_state_machine_modeling.py）。"""

    def _doc(self):
        doc = _doc()
        doc["objects"][0]["properties"] = [
            {"name": "案例状态", "column": "t.case_status", "type": "int",
             "enum": {"1": "待处理", "2": "已关闭"}}]
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static", "effect": "状态→已关闭"}]
        return doc

    def test_valid_state_machine_is_clean(self):
        doc = self._doc()
        doc["objects"][0]["state_machine"] = {
            "property": "案例状态",
            "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "客户确认后",
                             "by_action": "case.close"}]}
        assert validate_state_machines(doc) == []

    def test_missing_trigger_is_warn_not_error(self):
        """trigger 是建模建议（warn）：缺了只是模型不知道何时发生，不阻断保存。"""
        doc = self._doc()
        doc["objects"][0]["state_machine"] = {
            "property": "案例状态", "transitions": [{"from": "待处理", "to": "已关闭"}]}
        issues = validate_state_machines(doc)
        assert issues and all(i["severity"] == "warn" for i in issues)
        assert any("trigger" in i["message"] for i in issues)

    def test_state_in_enum_labels_is_error(self):
        """from/to 必须是枚举业务标签：码值上云后不是人话，模型也匹配不上。"""
        doc = self._doc()
        doc["objects"][0]["state_machine"] = {
            "property": "案例状态", "transitions": [{"from": "1", "to": "2"}]}
        errs = [i for i in validate_state_machines(doc) if i["severity"] == "error"]
        assert any("枚举" in i["message"] for i in errs)

    def test_dangling_property_is_error(self):
        """宁阻断勿悬空：property 必须是本对象会上云渲染的属性业务名（报错带可选清单）。"""
        doc = self._doc()
        doc["objects"][0]["state_machine"] = {
            "property": "case_status", "transitions": [{"from": "待处理", "to": "已关闭"}]}
        errs = [i for i in validate_state_machines(doc) if i["severity"] == "error"]
        assert any("case_status" in i["message"] and "悬空" in i["message"] for i in errs)

    def test_dangling_by_action_is_error(self):
        """by_action 必须指向本 doc 已声明的动作；指向不存在的动作 = 悬空。"""
        doc = self._doc()
        doc["objects"][0]["state_machine"] = {
            "property": "案例状态",
            "transitions": [{"from": "待处理", "to": "已关闭", "by_action": "no.such"}]}
        errs = [i for i in validate_state_machines(doc) if i["severity"] == "error"]
        assert any("no.such" in i["message"] and "悬空" in i["message"] for i in errs)

    def test_find_m234_issues_covers_state_machine(self):
        doc = self._doc()
        doc["objects"][0]["state_machine"] = {
            "property": "案例状态", "transitions": [{"from": "待处理", "to": "已关闭"}]}
        doc["objects"][1]["state_machine"] = {
            "property": "不存在属性", "transitions": [{"from": "a", "to": "b"}]}
        cats = {i["category"] for i in find_m234_issues(doc)}
        assert "state_machine" in cats

    # ── 多维度状态机 + 显式状态字典（states[]）──────────────────────────
    def _multi_doc(self):
        doc = _doc()
        doc["objects"][0]["properties"] = [
            {"name": "案例状态", "column": "t.case_status", "type": "int",
             "enum": {"1": "待处理", "2": "已关闭"}},
            {"name": "审核状态", "column": "t.audit_status", "type": "int",
             "enum": {"1": "待审核", "2": "已通过"}}]
        doc["objects"][0]["actions"] = [
            {"key": "case.close", "label": "关闭", "nature": "static",
             "effect": "状态→已关闭", "trigger": "客户确认后"}]
        return doc

    def test_multi_dimension_state_machines_are_clean(self):
        """同一对象可有多个相互独立的状态维度（外部本体的真实形状）。"""
        doc = self._multi_doc()
        doc["objects"][0]["state_machines"] = [
            {"dimension": "处理进度", "property": "案例状态",
             "states": [{"name": "待处理", "meaning": "已创建未处理", "is_initial": True},
                        {"name": "已关闭", "meaning": "已处理完"}],
             "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "客户确认",
                              "by_action": "case.close"}]},
            {"dimension": "审核", "property": "审核状态",
             "states": [{"name": "待审核", "meaning": "等待审核"},
                        {"name": "已通过", "meaning": "审核通过"}],
             "transitions": [{"from": "待审核", "to": "已通过", "trigger": "审核人通过"}]}]
        assert validate_state_machines(doc) == []

    def test_duplicate_dimension_is_error(self):
        doc = self._multi_doc()
        doc["objects"][0]["state_machines"] = [
            {"dimension": "处理进度", "property": "案例状态",
             "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "t"}]},
            {"dimension": "处理进度", "property": "审核状态",
             "transitions": [{"from": "待审核", "to": "已通过", "trigger": "t"}]}]
        errs = [i for i in validate_state_machines(doc) if i["severity"] == "error"]
        assert any("重复声明" in i["message"] for i in errs)

    def test_property_shared_by_two_dimensions_is_error(self):
        """同一属性的值域不能同时被两套状态机解释。"""
        doc = self._multi_doc()
        doc["objects"][0]["state_machines"] = [
            {"dimension": "甲", "property": "案例状态",
             "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "t"}]},
            {"dimension": "乙", "property": "案例状态",
             "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "t"}]}]
        errs = [i for i in validate_state_machines(doc) if i["severity"] == "error"]
        assert any("两个状态维度共用" in i["message"] for i in errs)

    def test_state_machine_and_state_machines_conflict_is_error(self):
        doc = self._multi_doc()
        doc["objects"][0]["state_machine"] = {
            "property": "案例状态", "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "t"}]}
        doc["objects"][0]["state_machines"] = [
            {"dimension": "审核", "property": "审核状态",
             "transitions": [{"from": "待审核", "to": "已通过", "trigger": "t"}]}]
        errs = [i for i in validate_state_machines(doc) if i["severity"] == "error"]
        assert any("两份口径" in i["message"] for i in errs)

    def test_state_missing_meaning_is_warn(self):
        doc = self._multi_doc()
        doc["objects"][0]["state_machines"] = [
            {"dimension": "处理进度", "property": "案例状态",
             "states": [{"name": "待处理"}, {"name": "已关闭", "meaning": "已处理完"}],
             "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "t"}]}]
        issues = validate_state_machines(doc)
        assert issues and all(i["severity"] == "warn" for i in issues)
        assert any("meaning" in i["message"] for i in issues)

    def test_is_initial_must_be_bool(self):
        doc = self._multi_doc()
        doc["objects"][0]["state_machines"] = [
            {"dimension": "处理进度", "property": "案例状态",
             "states": [{"name": "待处理", "meaning": "m", "is_initial": "yes"},
                        {"name": "已关闭", "meaning": "m"}],
             "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "t"}]}]
        errs = [i for i in validate_state_machines(doc) if i["severity"] == "error"]
        assert any("is_initial" in i["message"] for i in errs)

    def test_transition_state_must_be_declared_when_states_given(self):
        """声明了 states[] 就以它为准：迁移里出现一个从未声明的状态 = 悬空。"""
        doc = self._multi_doc()
        doc["objects"][0]["state_machines"] = [
            {"dimension": "处理进度", "property": "案例状态",
             "states": [{"name": "待处理", "meaning": "m"}],
             "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "t"}]}]
        errs = [i for i in validate_state_machines(doc) if i["severity"] == "error"]
        assert any("已声明状态" in i["message"] for i in errs)


class TestEdgeCasesInM234:
    """对象级长尾边界（edge_cases[]）与口径说明（notes[]）：异常情况下业务怎么处理。"""

    def _doc(self):
        doc = _doc()
        doc["objects"][0]["properties"] = [
            {"name": "案例状态", "column": "t.case_status", "type": "int",
             "enum": {"1": "待处理", "2": "已关闭"}}]
        doc["objects"][0]["state_machine"] = {
            "property": "案例状态",
            "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "客户确认"}]}
        doc["rules"] = [{"key": "r1", "type": "quality", "statement": "s",
                         "enforcement": {"check": "x"}}]
        return doc

    def test_valid_edge_case_is_clean(self):
        doc = self._doc()
        doc["objects"][0]["notes"] = ["案例口径不含测试租户"]
        doc["objects"][0]["edge_cases"] = [{
            "name": "中途取消", "situation": "客户在处理完前取消",
            "handling": "回到待处理，历史记录保留",
            "related_states": ["待处理"], "related_rules": ["r1"]}]
        assert validate_edge_cases(doc) == []

    def test_dangling_related_refs_are_errors(self):
        doc = self._doc()
        doc["objects"][0]["edge_cases"] = [{
            "name": "中途取消", "situation": "s", "handling": "h",
            "related_states": ["幽灵状态"], "related_rules": ["no.such"]}]
        msgs = " ".join(i["message"] for i in validate_edge_cases(doc) if i["severity"] == "error")
        assert "幽灵状态" in msgs and "no.such" in msgs

    def test_missing_situation_or_handling_is_error(self):
        doc = self._doc()
        doc["objects"][0]["edge_cases"] = [{"name": "中途取消"}]
        msgs = " ".join(i["message"] for i in validate_edge_cases(doc) if i["severity"] == "error")
        assert "situation" in msgs and "handling" in msgs

    def test_notes_must_be_non_empty_string_list(self):
        doc = self._doc()
        doc["objects"][0]["notes"] = ["", "口径"]
        errs = [i for i in validate_edge_cases(doc) if i["severity"] == "error"]
        assert any("notes" in i["message"] for i in errs)

    def test_find_m234_issues_covers_edge_case(self):
        doc = self._doc()
        doc["objects"][0]["edge_cases"] = [{"name": "x", "situation": "s", "handling": "h",
                                            "related_states": ["幽灵状态"]}]
        cats = {i["category"] for i in find_m234_issues(doc)}
        assert "edge_case" in cats


class TestCloudMdRedaction:
    """上云脱敏（护栏 §7）：M2/M3/M4 渲染白名单。"""

    def _doc(self):
        return _doc(
            objects=[{
                "key": "case", "display_name": "案例", "properties": [],
                "actions": [{"key": "case.close", "label": "关闭案例", "nature": "dynamic",
                             "effect": "状态→已关闭", "risk": "high",
                             "requires_approval": True,
                             "params_schema": {"required": ["case_id", "SECRET_PARAM"]}}],
            }],
            rules=[{
                "key": "r1", "type": "business_constraint",
                "statement": "案例类口径一律排除已删除记录",
                "source": "业务约定",
                "enforcement": {"filter": "del_flag = 0 AND secret_col > 1"}}],
            scenarios=[{
                "key": "s1", "title": "超时案例处理", "goal": "清理积压",
                "uses_objects": ["case"], "eval_seed": ["内部评测问题EVAL_SEED_XYZ"]}])

    def test_renders_whitelisted_content(self):
        md = to_cloud_md(self._doc())
        assert "关闭案例" in md and "状态→已关闭" in md          # action label/effect
        assert "案例类口径一律排除已删除记录" in md                 # rule statement
        assert "超时案例处理" in md and "清理积压" in md           # scenario title/goal

    def test_strips_params_schema_enforcement_eval_seed(self):
        md = to_cloud_md(self._doc())
        assert "SECRET_PARAM" not in md        # params_schema 不上云
        assert "del_flag" not in md            # enforcement.filter 不上云（可能含物理列）
        assert "secret_col" not in md
        assert "EVAL_SEED_XYZ" not in md       # eval_seed 是内部建模信息

    def test_action_marked_readonly(self):
        d = self._doc()
        d["objects"][0]["actions"][0]["read_only"] = True
        assert "（只读）" in to_cloud_md(d)

    def test_dynamic_action_renders_executable_section(self):
        """dynamic = 平台真实能力：出「可执行动作」段，通道/权限码如实告知模型能不能自己做。"""
        d = self._doc()
        d["objects"][0]["actions"][0].update({"channel": "ai", "perm_code": "case:close"})
        md = to_cloud_md(d)
        assert "### 可执行动作" in md
        assert "AI 可直接执行" in md and "权限码 case:close" in md

    def test_static_action_never_rendered_as_executable(self):
        """static 渲染成可执行就是空承诺：不得出「可执行动作」段，也不得出通道/权限码/只读。"""
        d = self._doc()
        d["objects"][0]["actions"][0] = {
            "key": "case.close", "label": "关闭案例", "nature": "static",
            "effect": "状态→已关闭", "trigger": "客户确认后",
            "affects": ["案例状态"]}
        md = to_cloud_md(d)
        assert "### 业务动作（业务过程，AI 不可执行，仅用于理解口径）" in md
        assert "### 可执行动作" not in md
        assert "AI 可直接执行" not in md and "权限码" not in md and "只读" not in md
        assert "何时发生：客户确认后" in md and "影响属性：案例状态" in md


class TestCloudMdBusinessSemantics:
    """业务过程语义上云（护栏 §7 白名单）：只出人话，引用一律反查业务名/口径。"""

    def _doc(self):
        return _doc(
            objects=[{
                "key": "case", "display_name": "案例",
                "properties": [
                    {"name": "案例状态", "column": "t.case_status", "type": "int",
                     "enum": {"1": "待处理", "2": "已关闭"}},
                    {"name": "审核状态", "column": "t.audit_status", "type": "int",
                     "enum": {"1": "待审核", "2": "已通过"}}],
                "actions": [{
                    "key": "case.close", "label": "关闭案例", "nature": "static",
                    "effect": "状态→已关闭", "trigger": "客户确认后",
                    "actors": ["客服"], "preconditions": ["案例未关闭"],
                    "related_objects": ["user"], "rules": ["r1"],
                    "affects": ["案例状态"]}],
                "state_machines": [
                    {"dimension": "处理进度", "property": "案例状态",
                     "states": [{"name": "待处理", "meaning": "已创建未处理", "is_initial": True},
                                {"name": "已关闭", "meaning": "已处理完"}],
                     "transitions": [{"from": "待处理", "to": "已关闭", "trigger": "客户确认",
                                      "by_action": "case.close"}]},
                    {"dimension": "审核", "property": "审核状态",
                     "states": [{"name": "待审核", "meaning": "等待审核"},
                                {"name": "已通过", "meaning": "审核通过"}],
                     "transitions": [{"from": "待审核", "to": "已通过", "trigger": "审核人通过"}]}],
                "notes": ["案例口径不含测试租户"],
                "edge_cases": [{
                    "name": "中途取消", "situation": "客户在处理完前取消",
                    "handling": "回到待处理，历史记录保留",
                    "related_states": ["待处理"], "related_rules": ["r1"]}],
            }, {
                "key": "user", "display_name": "用户", "properties": [], "links": [],
            }],
            rules=[{"key": "r1", "type": "business_constraint",
                    "statement": "关单需客户确认", "source": "业务约定",
                    "enforcement": {"filter": "del_flag = 0"},
                    "category": "流程约束",
                    "governs_states": ["待处理", "已关闭"],
                    "governs_actions": ["case.close"],
                    "related_objects": ["user"]}],
            scenarios=[{
                "key": "s1", "title": "超时案例处理", "goal": "清理积压",
                "trigger": "案例超时未处理", "actors": ["客服", "客户"],
                "uses_objects": ["case"], "uses_actions": ["case.close"], "uses_rules": ["r1"],
                "flow": [{"order": 1, "action": "case.close", "purpose": "关闭超时案例",
                          "gated_by": ["r1"]}]}])

    def test_doc_passes_m234_validation(self):
        """渲染与校验同源：这份 doc 本身不得有 error（否则上云的就是半成品）。"""
        errs = [i for i in find_m234_issues(self._doc(), "business") if i["severity"] == "error"]
        assert errs == [], errs

    def test_multi_dimension_state_sections(self):
        """多维度必须分段落：挤成一段会让模型把两套值域混为一谈。"""
        md = to_cloud_md(self._doc())
        assert "### 状态流转·处理进度（属性「案例状态」）" in md
        assert "### 状态流转·审核（属性「审核状态」）" in md
        assert "状态清单：" in md
        assert "- 待处理（初始态）：已创建未处理" in md
        assert "由业务动作「关闭案例」触发（AI 不可执行）" in md

    def test_action_semantics_rendered_in_business_terms(self):
        md = to_cloud_md(self._doc())
        assert "谁来做：客服" in md
        assert "前置条件：案例未关闭" in md
        assert "涉及对象：用户" in md                    # 反查 display_name
        assert "受规则约束：关单需客户确认" in md         # 反查 statement

    def test_rule_scope_rendered(self):
        md = to_cloud_md(self._doc())
        assert "分类: 流程约束" in md
        assert "约束状态: 待处理、已关闭" in md
        assert "约束动作: 关闭案例" in md
        assert "涉及对象: 用户" in md

    def test_scenario_actors_and_trigger_rendered(self):
        md = to_cloud_md(self._doc())
        assert "参与方：客服、客户" in md
        assert "何时发生：案例超时未处理" in md

    def test_business_flow_step_marked_not_executable(self):
        """业务本体的 flow 步骤没有执行通道：必须显式说不可执行，而不是留空让模型猜。"""
        md = to_cloud_md(self._doc())
        assert "业务过程（AI 不可执行）" in md
        assert "AI 可直接执行" not in md

    def test_edge_cases_and_notes_rendered(self):
        md = to_cloud_md(self._doc())
        assert "### 口径说明" in md and "案例口径不含测试租户" in md
        assert "### 长尾边界（异常与例外情况的业务处置）" in md
        assert "中途取消：客户在处理完前取消 → 处理：回到待处理，历史记录保留" in md
        assert "相关状态：待处理" in md and "相关规则：关单需客户确认" in md

    def test_no_physical_leak(self):
        md = to_cloud_md(self._doc())
        for secret in ("t.case_status", "case_status", "t.audit_status", "del_flag"):
            assert secret not in md, f"上云文档泄露: {secret}"


class TestRdfSemanticExpansion:
    """图谱知识图谱化：M2/M3/M4 语义单元入图（节点+连线），而非只有对象间 link。"""

    def _doc(self):
        return _doc(
            objects=[{
                "key": "case", "display_name": "案例",
                "properties": [{"name": "案例状态", "column": "t.case_status", "type": "int"}],
                "metrics": [{"name": "案例数量", "description": "记录数"}],
                "actions": [{"key": "case.trend", "label": "趋势分析",
                             "read_only": True, "effect": "看走势"}],
            }],
            rules=[{"key": "rule_exclude_deleted", "type": "business_constraint",
                     "statement": "排除已删除",
                     "enforcement": {"filter": "del_flag = 0", "applies_to": ["case"]}}],
            scenarios=[{"key": "ana_case_trend", "title": "案例趋势",
                        "uses_objects": ["case"], "uses_actions": ["case.trend"],
                        "uses_rules": ["rule_exclude_deleted"]}])

    def test_emits_semantic_nodes_and_edges(self):
        from backend.common.rdf.ontology_to_rdf import ontology_json_to_turtle
        ttl = ontology_json_to_turtle(self._doc(), 0)
        # 节点类型声明
        assert "a adh:Action" in ttl and "a adh:Property" in ttl
        assert "a adh:Rule" in ttl and "a adh:Scenario" in ttl
        # 对象为中心的连线
        assert "adh:hasAction adh:act:case_trend" in ttl
        assert "adh:hasProperty adh:prop:case_case_status" in ttl
        # 指标/维度归属权威在字典 bound_object_key → graph_builder(adh:metric:{name});
        # canonical 投影不造 objmetric 双 IRI(否则同一指标重复节点)。
        assert "objmetric" not in ttl
        # 规则作用域 / 场景引用边
        assert "adh:governs adh:obj:case" in ttl
        assert "adh:usesObject adh:obj:case" in ttl
        assert "adh:usesAction adh:act:case_trend" in ttl
        assert "adh:usesRule adh:rule:rule_exclude_deleted" in ttl

    def test_rule_enforcement_filter_not_in_label(self):
        """规则 label 用 statement（人话），enforcement.filter 不进 rdfs:label。"""
        from backend.common.rdf.ontology_to_rdf import ontology_json_to_turtle
        ttl = ontology_json_to_turtle(self._doc(), 0)
        for line in ttl.splitlines():
            if "rule_exclude_deleted" in line and "rdfs:label" in line:
                assert "del_flag" not in line

    def test_legacy_doc_without_m234_emits_nothing_new(self):
        """旧模型（无 actions/rules/scenarios）→ 无语义展开节点，存量零影响。"""
        from backend.common.rdf.ontology_to_rdf import ontology_json_to_turtle
        ttl = ontology_json_to_turtle({"objects": [{"key": "a", "display_name": "甲"}]}, 0)
        assert "adh:Action" not in ttl and "adh:Rule" not in ttl and "adh:Scenario" not in ttl
