"""长尾边界（`objects[].edge_cases[]`）检索层契约：canonical 读取、宁缺勿错、降级显式。

锁定四件事：
1. 只读业务本体（`kind <> 'system'`），数据来自 canonical JSON 而非知识库文本；
2. 宁缺勿错：缺 name 或既无 situation 也无 handling 的条目不下发；related_rules 只反查
   已登记 statement，规则不存在时**不编**人话；
3. 命中口径：对象 key / 业务名 / 别名 / 边界名 / 情形 / 处置 / 相关状态，无匹配回 []；
4. 失败显式：canonical 读取异常一律抛出，调用方必须标注 `edge_case_resolution=failed`
   （**不等于**未建模），不得静默当"没有长尾边界"。
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.mind.rag import edge_case as ecm


def _obj(**over):
    obj = {
        "key": "device", "display_name": "设备", "aliases": ["终端"],
        "edge_cases": [{
            "name": "报修单据缺失",
            "situation": "现场报修但系统里查不到对应工单",
            "handling": "先按设备序列号人工建单，48 小时内补录工单号",
            "related_states": ["运行中"],
            "related_rules": ["rule_repair_order"],
        }],
    }
    obj.update(over)
    return obj


def _doc(**over):
    doc = {"name": "设备本体", "objects": [_obj()],
           "rules": [{"key": "rule_repair_order",
                      "statement": "每次维修必须关联一张工单"}]}
    doc.update(over)
    return doc


def _entry():
    return ecm._ec_entry(_obj(), _obj()["edge_cases"][0], "设备本体",
                         ecm._rule_statements(_doc()))


class _FakeCursor:
    def __init__(self, rows, sink):
        self._rows = rows
        self._sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, *a, **k):
        self._sink.append(sql)

    def fetchall(self):
        return self._rows


class _FakeConn:
    def __init__(self, rows, sink):
        self._rows = rows
        self._sink = sink
        self.closed = False

    def cursor(self):
        return _FakeCursor(self._rows, self._sink)

    def close(self):
        self.closed = True


@pytest.fixture
def stub_collect(monkeypatch):
    """把 canonical 读取换成假连接；同时记录实际下发的 SQL。"""
    from backend.common.db import metadata_db

    sink: list = []
    rows = [{"name": "设备本体", "json_content": json.dumps(_doc(), ensure_ascii=False)}]

    def _conn():
        return _FakeConn(rows, sink)

    monkeypatch.setattr(metadata_db, "get_metadata_conn", _conn)
    return sink


# ── 1. 单条下发形状 ────────────────────────────────────────────

class TestEdgeCaseEntry:
    def test_entry_shape(self):
        e = _entry()
        assert e["object_key"] == "device"
        assert e["object_name"] == "设备"
        assert e["aliases"] == ["终端"]
        assert e["ontology"] == "设备本体"
        assert e["name"] == "报修单据缺失"
        assert e["handling"].startswith("先按设备序列号")
        assert e["related_states"] == ["运行中"]

    def test_related_rules_carry_statement(self):
        """related_rules 必须反查人话 statement：只给 key 等于让模型猜规则内容。"""
        assert _entry()["related_rules"] == [
            {"key": "rule_repair_order", "statement": "每次维修必须关联一张工单"}]

    def test_unknown_rule_keeps_key_without_inventing_statement(self):
        """规则不在本 doc → 只回 key，不得编 statement（宁缺勿错）。"""
        obj = _obj()
        e = ecm._ec_entry(obj, obj["edge_cases"][0], "m", {})
        assert e["related_rules"] == [{"key": "rule_repair_order"}]

    def test_missing_name_is_not_dispatched(self):
        ec = {"situation": "只有情形没有名字", "handling": "处置"}
        assert ecm._ec_entry(_obj(), ec, "m", {}) is None

    def test_no_situation_and_no_handling_is_not_dispatched(self):
        """既无情形也无处置 = 一句空话，下发只会让模型当成已登记口径。"""
        assert ecm._ec_entry(_obj(), {"name": "空壳边界"}, "m", {}) is None

    def test_only_handling_is_enough(self):
        ec = {"name": "只写处置", "handling": "直接走线下审批"}
        e = ecm._ec_entry(_obj(), ec, "m", {})
        assert e["handling"] == "直接走线下审批" and "situation" not in e


# ── 2. canonical 读取与命中 ───────────────────────────────────

class TestEdgeCaseRetrieval:
    def test_collect_reads_business_ontology_only(self, stub_collect):
        ecm.collect_edge_cases()
        sql = stub_collect[0]
        assert "adh_ontology_models" in sql
        assert "status = 'active'" in sql
        assert "kind <> 'system'" in sql

    def test_collect_closes_connection(self, monkeypatch):
        from backend.common.db import metadata_db

        conn = _FakeConn([], [])
        monkeypatch.setattr(metadata_db, "get_metadata_conn", lambda: conn)
        ecm.collect_edge_cases()
        assert conn.closed is True

    def test_broken_json_is_skipped_not_fatal(self, monkeypatch):
        """单个模型 json 损坏不得拖垮整体读取（跳过但要可诊断日志）。"""
        from backend.common.db import metadata_db

        rows = [{"name": "坏的", "json_content": "{不是 JSON"},
                {"name": "好的", "json_content": json.dumps(_doc(), ensure_ascii=False)}]
        monkeypatch.setattr(metadata_db, "get_metadata_conn", lambda: _FakeConn(rows, []))
        out = ecm.collect_edge_cases()
        assert [e["name"] for e in out] == ["报修单据缺失"]

    def test_match_by_object_key(self, stub_collect):
        assert ecm.resolve_edge_cases(object_keys=["device"])

    def test_match_by_business_name_and_alias(self, stub_collect):
        assert ecm.resolve_edge_cases(keywords=["设备"])
        assert ecm.resolve_edge_cases(keywords=["终端"])

    def test_match_by_situation_handling_and_state(self, stub_collect):
        assert ecm.resolve_edge_cases(keywords=["查不到对应工单"])
        assert ecm.resolve_edge_cases(keywords=["人工建单"])
        assert ecm.resolve_edge_cases(keywords=["运行中"])

    def test_no_match_returns_empty_not_guess(self, stub_collect):
        assert ecm.resolve_edge_cases(keywords=["毫不相干的词"]) == []

    def test_no_keys_and_no_keywords_returns_empty(self, stub_collect):
        assert ecm.resolve_edge_cases() == []

    def test_canonical_read_failure_propagates(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("元库不可达")

        monkeypatch.setattr(ecm, "collect_edge_cases", boom)
        with pytest.raises(RuntimeError):
            ecm.resolve_edge_cases(keywords=["设备"])


# ── 3. knowledge_search 附挂与降级 ────────────────────────────

class TestKnowledgeSearchAttach:
    def _attach(self, result, keywords):
        from backend.modules.mind.execution.sdk_tools.semantic_tools import _attach_edge_cases

        return _attach_edge_cases(result, keywords=keywords)

    def test_attached_with_ok_resolution(self, stub_collect):
        out = self._attach({"hit_object_keys": ["device"]}, ["设备"])
        assert out["edge_case_resolution"] == "ok"
        assert out["edge_cases"][0]["name"] == "报修单据缺失"

    def test_no_match_is_ok_not_failed(self, stub_collect):
        """真无匹配 → ok + []（与解析失败可区分）。"""
        out = self._attach({"hit_object_keys": []}, ["毫不相干的词"])
        assert out["edge_cases"] == [] and out["edge_case_resolution"] == "ok"

    def test_failure_is_marked_not_silently_empty(self, monkeypatch):
        from backend.modules.mind.rag import edge_case as mod

        def boom(*a, **k):
            raise RuntimeError("canonical 读取失败")

        monkeypatch.setattr(mod, "resolve_edge_cases", boom)
        out = self._attach({"hit_object_keys": ["device"]}, ["设备"])
        assert out["edge_cases"] == []
        assert str(out["edge_case_resolution"]).startswith("failed:")

    def test_payload_cap_covers_edge_cases(self):
        import inspect

        from backend.modules.mind.execution.sdk_tools import semantic_tools

        assert '"edge_cases"' in inspect.getsource(semantic_tools._limit_knowledge_lists)

    def test_tool_description_explains_edge_cases(self):
        """工具描述必须教模型用 edge_cases 答「例外怎么办」，否则登记了也不会被用。"""
        from backend.modules.mind.execution.sdk_tools import semantic_tools

        desc = next(t["description"] for t in semantic_tools.TOOL_SPECS
                    if t["name"] == "knowledge_search")
        assert "edge_cases" in desc and "edge_case_resolution" in desc
        assert "state_machine_coverage" in desc
