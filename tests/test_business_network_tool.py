"""多跳业务网络工具（traverse_business_network）口径回归（离线，无 DB/图/SDK）。

锁定五件事：
1. 命名图域限定（业务 ds:0；系统 ds:-1 仅在策略授权 system 组时叠加）——
   全命名图扫描会把系统本体的关系混进业务网络（as-bot-system-waker 域边界）；
2. 多跳 BFS 与起点间最短路径正确，语义型关系（无物理 join）仍属网络边；
3. 起点对不上**不改写不猜**（unresolved + 图上真实候选），全部对不上整体报错；
4. 图不可达 fail-loud：整体 isError，且**不**拿流程旁路充数（no-silent-degradation）；
5. 物理 join 表达式不出服务端（只回 join_registered），输出过出站守卫。
"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools.context import (
    ExecutionContextVar, set_execution_context,
)
from backend.modules.mind.execution.sdk_tools import semantic_tools as stl
from backend.semantics.graph_rag import link_graph

OBJ = "http://ai-datahub.org/ontology/obj:"
DS0 = "http://ai-datahub.org/ontology/ds:0"
DS_SYSTEM = "http://ai-datahub.org/ontology/ds:-1"

JOIN_CASE_ORDER = "t_case_records.id = t_order.case_id"
JOIN_ORDER_PRODUCT = "t_order.product_id = t_product.id"


class _FakeClient:
    """按查询形态分派（与 tests/test_link_graph.py 同约定）。

    load_network 的 links 查询同时含 ``adh:Link`` 与 ``OPTIONAL`` → 走 links2。
    """

    def __init__(self, labels=(), alts=(), links=(), links2=(), boom=None):
        self.labels, self.alts = list(labels), list(alts)
        self.links, self.links2 = list(links), list(links2)
        self.boom = boom
        self.queries = []

    def query(self, sparql):
        self.queries.append(sparql)
        if self.boom:
            raise RuntimeError(self.boom)
        if "altLabel" in sparql:
            return self.alts
        if "OPTIONAL" in sparql:
            return self.links2
        if "adh:Link" in sparql:
            return self.links
        return self.labels


def _graph():
    """案例 → 订单 → 产品；案例 → 客户（无语义 join 的语义型关系）。"""
    return _FakeClient(
        labels=[{"s": f"{OBJ}case", "o": "案例"},
                {"s": f"{OBJ}order", "o": "订单记录"},
                {"s": f"{OBJ}product", "o": "产品"},
                {"s": f"{OBJ}customer", "o": "客户"}],
        alts=[{"s": f"{OBJ}order", "o": "订单"},
              {"s": f"{OBJ}case", "o": "t_case_records"}],
        links2=[
            {"f": f"{OBJ}case", "t": f"{OBJ}order", "ty": "has_order",
             "c": "1:N", "j": JOIN_CASE_ORDER},
            {"f": f"{OBJ}order", "t": f"{OBJ}product", "ty": "references",
             "c": "N:M", "j": JOIN_ORDER_PRODUCT},
            {"f": f"{OBJ}case", "t": f"{OBJ}customer", "ty": "belongs_to",
             "c": "N:1", "j": ""},
        ],
    )


def _payload(result):
    return json.loads(result["content"][0]["text"])


def _biz_ctx(system=False):
    """业务域执行上下文（system=True 时策略授权 system 组 → 叠加系统图）。"""
    selection = {"semantic": ["knowledge_search", "run_semantic_query",
                              "traverse_business_network"]}
    if system:
        selection["system"] = ["system_usage", "system_overview"]
    policy = SimpleNamespace(selection=selection, as_bot={})
    return ExecutionContext(user_id=7, workspace_id=3, datasource_id=5,
                            extra={"secure_runtime": SimpleNamespace(policy=policy)})


def _stub_flows(monkeypatch, *, sms=None, paths=None, sm_boom=False, path_boom=False):
    """替换 canonical 读取（避免连库），保持与真实返回同形。"""
    from backend.modules.mind.rag import behavior_path, state_machine

    def fake_sms(object_keys=None, keywords=None, with_coverage=False):
        if sm_boom:
            raise RuntimeError("canonical 读取失败")
        matched = sms if sms is not None else []
        coverage = {"models": 2, "objects": 9, "objects_with_state_machine": 1,
                    "state_machines": len(matched)}
        return (matched, coverage) if with_coverage else matched

    def fake_paths(object_keys=None, keywords=None):
        if path_boom:
            raise RuntimeError("canonical 读取失败")
        return paths if paths is not None else []

    monkeypatch.setattr(state_machine, "resolve_state_machines", fake_sms)
    monkeypatch.setattr(behavior_path, "resolve_behavior_paths", fake_paths)


def _run(args, monkeypatch, *, system=False, fake=None):
    monkeypatch.setattr(link_graph, "_client", lambda: fake if fake is not None else _graph())
    token = set_execution_context(_biz_ctx(system=system))
    try:
        return asyncio.run(stl.traverse_business_network(args))
    finally:
        ExecutionContextVar.reset(token)


# ── link_graph.load_network：命名图域 + join 不出服务端 ────────────────

class TestLoadNetwork:
    def test_scopes_queries_to_named_graphs(self, monkeypatch):
        fake = _graph()
        monkeypatch.setattr(link_graph, "_client", lambda: fake)
        link_graph.load_network([DS0])
        assert fake.queries, "未发起任何查询"
        for q in fake.queries:
            assert "GRAPH ?g" in q, "必须扫命名图（查默认图必得 0 条）"
            assert f"VALUES ?g {{ <{DS0}> }}" in q, "未按命名图限定域"

    def test_no_scope_keeps_legacy_full_scan(self, monkeypatch):
        fake = _graph()
        monkeypatch.setattr(link_graph, "_client", lambda: fake)
        link_graph.load_network(None)
        assert all("VALUES ?g" not in q for q in fake.queries)

    def test_never_returns_join_expression(self, monkeypatch):
        monkeypatch.setattr(link_graph, "_client", lambda: _graph())
        snap = link_graph.load_network([DS0])
        for rows in snap["edges"].values():
            for edge in rows:
                assert set(edge) == {"target", "type", "cardinality", "join_registered"}
                assert JOIN_CASE_ORDER not in json.dumps(edge, ensure_ascii=False)

    def test_semantic_edge_without_join_is_kept(self, monkeypatch):
        """无物理 join 的语义型关系仍属网络边，只是标 join_registered=false。"""
        monkeypatch.setattr(link_graph, "_client", lambda: _graph())
        snap = link_graph.load_network([DS0])
        by_target = {e["target"]: e for e in snap["edges"]["case"]}
        assert by_target["customer"]["join_registered"] is False
        assert by_target["order"]["join_registered"] is True

    def test_graph_down_fails_loud(self, monkeypatch):
        def _boom():
            raise RuntimeError("知识图谱(Oxigraph)不可达")
        monkeypatch.setattr(link_graph, "_client", _boom)
        with pytest.raises(RuntimeError):
            link_graph.load_network([DS0])

    def test_query_failure_fails_loud(self, monkeypatch):
        monkeypatch.setattr(link_graph, "_client", lambda: _FakeClient(boom="oxigraph down"))
        with pytest.raises(RuntimeError) as e:
            link_graph.load_network([DS0])
        assert "fail-loud" in str(e.value)


# ── link_graph.traverse_network：多跳 + 最短路径 + 宁缺勿错 ─────────────

class TestTraverseNetwork:
    def test_multi_hop_and_shortest_path(self, monkeypatch):
        monkeypatch.setattr(link_graph, "_client", lambda: _graph())
        out = link_graph.traverse_network(["案例", "产品"], max_hops=2, graph_uris=[DS0])
        hops = {n["object_key"]: n["hop"] for n in out["nodes"]}
        assert hops == {"case": 0, "product": 0, "order": 1, "customer": 1}
        assert len(out["paths"]) == 1
        path = out["paths"][0]
        assert path["hop_count"] == 2
        assert [(h["from"], h["to"]) for h in path["hops"]] == [("case", "order"), ("order", "product")]

    def test_max_hops_bounds_the_walk(self, monkeypatch):
        monkeypatch.setattr(link_graph, "_client", lambda: _graph())
        out = link_graph.traverse_network(["案例"], max_hops=1, graph_uris=[DS0])
        assert {n["object_key"] for n in out["nodes"]} == {"case", "order", "customer"}
        assert "product" not in {n["object_key"] for n in out["nodes"]}

    def test_unresolved_returns_candidates_and_never_guesses(self, monkeypatch):
        monkeypatch.setattr(link_graph, "_client", lambda: _graph())
        out = link_graph.traverse_network(["订单管理"], graph_uris=[DS0])
        assert out["resolved"] == []
        assert out["nodes"] == [] and out["edges"] == []
        assert out["unresolved"][0]["input"] == "订单管理"
        assert [c["object_key"] for c in out["unresolved"][0]["candidates"]] == ["order"]

    def test_alias_and_key_both_align(self, monkeypatch):
        monkeypatch.setattr(link_graph, "_client", lambda: _graph())
        out = link_graph.traverse_network(["订单", "product"], graph_uris=[DS0])
        assert {r["object_key"] for r in out["resolved"]} == {"order", "product"}

    def test_node_budget_truncation_is_marked(self, monkeypatch):
        monkeypatch.setattr(link_graph, "_client", lambda: _graph())
        out = link_graph.traverse_network(["案例"], max_hops=3, max_nodes=2, graph_uris=[DS0])
        assert out["coverage"]["nodes_truncated"] is True
        assert out["coverage"]["nodes_returned"] <= 2

    def test_graph_down_fails_loud(self, monkeypatch):
        monkeypatch.setattr(link_graph, "_client", lambda: _FakeClient(boom="oxigraph down"))
        with pytest.raises(RuntimeError):
            link_graph.traverse_network(["案例"], graph_uris=[DS0])


# ── handler：fail-loud 与不泄露 ─────────────────────────────────────

class TestHandler:
    def test_returns_network_with_flows(self, monkeypatch):
        _stub_flows(monkeypatch, sms=[{
            "object_key": "case", "object_name": "案例", "ontology": "联耀",
            "property": "案例状态", "transitions": [{"key": "s1", "from": "新建", "to": "跟进"}],
        }], paths=[{
            "path_key": "case_order_flow", "title": "案例到订单", "ontology": "联耀",
            "entity": "案例", "event_time": "创建时间",
            "step_details": [
                {"order": 2, "name": "生成订单", "object_key": "order", "event": "下单"},
                {"order": 1, "name": "案例立项", "object_key": "case", "event": "立项"},
            ],
        }])
        out = _payload(_run({"objects": "案例,产品"}, monkeypatch))
        assert out["network_resolution"] == "ok" and out["path_resolution"] == "ok"
        assert out["scope"] == {"graphs": ["business"]}
        assert [s["order"] for s in out["behavior_paths"][0]["steps"]] == [1, 2], "步骤必须按 order 排序"
        assert out["cross_object_paths"][0]["objects"] == ["case", "order"]
        assert out["state_machine_coverage"]["objects"] == 9

    def test_system_scope_adds_system_graph(self, monkeypatch):
        _stub_flows(monkeypatch)
        out = _payload(_run({"object": "案例"}, monkeypatch, system=True))
        assert out["scope"] == {"graphs": ["business", "system"]}

    def test_graph_down_is_error_and_no_flow_fallback(self, monkeypatch):
        """图不可达 = 主功能失败：不得拿状态机/路径充数（那会让模型以为网络已看过）。"""
        _stub_flows(monkeypatch, sms=[{"object_key": "case", "property": "状态", "transitions": []}],
                    paths=[{"path_key": "p", "title": "t", "step_details": []}])
        monkeypatch.setattr(link_graph, "_client", lambda: _FakeClient(boom="oxigraph down"))
        token = set_execution_context(_biz_ctx())
        try:
            envelope = asyncio.run(stl.traverse_business_network({"object": "案例"}))
        finally:
            ExecutionContextVar.reset(token)
        assert envelope.get("isError") is True
        out = _payload(envelope)
        assert out["network_resolution"].startswith("failed: ")
        assert "state_machines" not in out and "behavior_paths" not in out
        assert "不得" in out["error"]

    def test_all_unresolved_is_error_with_candidates(self, monkeypatch):
        _stub_flows(monkeypatch)
        envelope = _run({"object": "订单管理"}, monkeypatch)
        assert envelope.get("isError") is True
        out = _payload(envelope)
        assert [c["object_key"] for c in out["unresolved"][0]["candidates"]] == ["order"]
        assert out["objects_scanned"] == 4

    def test_missing_object_argument_is_error(self, monkeypatch):
        _stub_flows(monkeypatch)
        envelope = _run({}, monkeypatch)
        assert envelope.get("isError") is True

    def test_never_leaks_join_expression_and_passes_outbound_guard(self, monkeypatch):
        from backend.modules.mind.execution.outbound_guard import find_sensitive_hits
        _stub_flows(monkeypatch)
        envelope = _run({"objects": "案例,产品"}, monkeypatch)
        text = envelope["content"][0]["text"]
        assert JOIN_CASE_ORDER not in text and JOIN_ORDER_PRODUCT not in text
        assert "t_case_records" not in text, "物理表名（建模时写进 aliases）不得下发"
        assert find_sensitive_hits(text) == []
        assert all("join" not in e for e in _payload(envelope)["edges"])

    def test_clamps_hops_and_object_count(self, monkeypatch):
        _stub_flows(monkeypatch)
        out = _payload(_run({"objects": "案例,产品,订单,客户,案例2,产品2,订单2,客户2",
                             "max_hops": 9}, monkeypatch))
        assert out["max_hops"] == 3
        assert out["inputs_truncated"] is True and len(out["inputs_shown"]) == 6

    def test_flow_resolution_failure_is_marked_not_treated_as_unmodeled(self, monkeypatch):
        _stub_flows(monkeypatch, sm_boom=True, path_boom=True)
        out = _payload(_run({"object": "案例"}, monkeypatch))
        assert out["state_machine_resolution"].startswith("failed: ")
        assert out["path_resolution"].startswith("failed: ")
        assert out["state_machine_coverage"] is None, "失败时给覆盖量会被读成「扫过了，确实没建」"
        assert out["degraded"] is True
        assert set(out["degraded_reason"]) == {"state_machines", "behavior_paths"}

    def test_path_carries_query_landing_points(self, monkeypatch):
        """落点必须下发：裁掉 dataset_hint/query_object/window_sec，模型拿到的是查不到数的路径。"""
        _stub_flows(monkeypatch, paths=[{
            "path_key": "scan_funnel", "title": "13 步关键路径", "ontology": "联耀",
            "entity": "用户", "event_time": "事件时间", "window_sec": 1800,
            "query_object": "app_usage_event",
            "dataset_hint": {"dataset": "用户近3个月关键路径转换率",
                             "params": {"start_date": "date", "window_sec": "int"},
                             "dimensions": ["步骤"], "metrics": ["用户数"], "certified": True},
            "step_details": [{"order": 1, "name": "开始扫描", "object_key": "app_usage_event",
                              "event": "scanBegin"}],
        }])
        path = _payload(_run({"object": "案例"}, monkeypatch))["behavior_paths"][0]
        assert path["window_sec"] == 1800
        assert path["query_object"] == "app_usage_event"
        assert path["dataset_hint"]["dataset"] == "用户近3个月关键路径转换率"
        assert path["dataset_hint"]["params"]["start_date"] == "date"

    def test_path_without_landing_point_does_not_fabricate_empty_keys(self, monkeypatch):
        """canonical 没声明落点就不编造空键（空 dataset_hint 会被读成「有落点但没参数」）。"""
        _stub_flows(monkeypatch, paths=[{
            "path_key": "case_order_flow", "title": "案例到订单", "ontology": "联耀",
            "entity": "案例", "event_time": "创建时间",
            "step_details": [{"order": 1, "name": "案例立项", "object_key": "case", "event": "立项"}],
        }])
        path = _payload(_run({"object": "案例"}, monkeypatch))["behavior_paths"][0]
        for key in ("window_sec", "query_object", "dataset_hint"):
            assert key not in path, f"未声明的落点不得编造空键：{key}"

    def test_path_landing_point_passes_outbound_guard(self, monkeypatch):
        """落点只给业务名与声明层参数，不得带物理表/生成 SQL/内部标识（护栏 §7）。"""
        from backend.modules.mind.execution.outbound_guard import find_sensitive_hits
        _stub_flows(monkeypatch, paths=[{
            "path_key": "scan_funnel", "title": "13 步关键路径", "ontology": "联耀",
            "entity": "用户", "event_time": "事件时间", "window_sec": 1800,
            "dataset_hint": {"dataset": "用户近3个月关键路径转换率",
                             "params": {"start_date": "date"},
                             "dimensions": ["步骤"], "metrics": ["用户数"], "certified": True},
            "step_details": [{"order": 1, "name": "开始扫描", "object_key": "app_usage_event",
                              "event": "scanBegin"}],
        }])
        text = _run({"object": "案例"}, monkeypatch)["content"][0]["text"]
        assert find_sensitive_hits(text) == []


# ── 注册契约（面板可见 + 逐工具授权可注册）──────────────────────────

class TestRegistration:
    def test_registered_in_semantic_group(self):
        from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS
        server, names = TOOL_SERVER_TOOLS["semantic"]
        assert server == "datahub_semantic"
        assert "traverse_business_network" in names

    def test_spec_present_with_handler(self):
        specs = {s["name"]: s for s in stl.TOOL_SPECS}
        assert "traverse_business_network" in specs
        assert specs["traverse_business_network"]["handler"] is stl.traverse_business_network
        desc = specs["traverse_business_network"]["description"]
        # 纪律必须写进描述：模型看不到注释
        for must in ("join_registered", "不得", "只读结构", "cross_object_paths"):
            assert must in desc, f"工具描述缺关键纪律: {must}"

    def test_tool_catalog_has_chinese_label_in_data_category(self):
        """必须与「知识检索」「语义查询」同卡（category=data，不进 platform override）。"""
        from backend.modules.platform.api.as_bots import (
            _TOOL_CATEGORY_OVERRIDES, _TOOL_LABELS,
        )
        assert _TOOL_LABELS["traverse_business_network"] == "业务网络"
        assert "traverse_business_network" not in _TOOL_CATEGORY_OVERRIDES
        for peer in ("knowledge_search", "run_semantic_query"):
            assert peer not in _TOOL_CATEGORY_OVERRIDES, "同卡前提被破坏"
