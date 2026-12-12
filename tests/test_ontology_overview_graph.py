"""本体总览取数契约单测(离线, 假 SPARQL client): 治"边被剪成孤立圆点"的回归锁。

契约:
- 边端点必在节点集内(随边取回, 不允许悬空边被上层剪光);
- 孤点对象(无 Link)也入图;
- join 物理表达式绝不出现在返回的节点/边属性里(数据源黑盒护栏 §7);
- 边携 link 名字与基数, 节点携 label/object_key/aliases。
"""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.semhub.graph.graph_service import GraphService
from backend.common.rdf.namespaces import ADH_NS


class FakeStore:
    @staticmethod
    def graph_uri(ds):
        return f"{ADH_NS}ds:{ds}"


class FakeClient:
    def query(self, sparql):
        if "owl:Class" in sparql:
            return [
                {"iri": f"{ADH_NS}obj:case", "label": "案例", "comment": "就诊案例",
                 "pt": "t_case", "qm": "materialized", "sc": "large", "st": "bound"},
                {"iri": f"{ADH_NS}obj:patient", "label": "患者", "comment": "",
                 "pt": "", "qm": "", "sc": "", "st": ""},   # 无 Link 的孤点对象
            ]
        if "skos:altLabel" in sparql:
            return [{"iri": f"{ADH_NS}obj:case", "alt": "工单"},
                    {"iri": f"{ADH_NS}obj:case", "alt": "就诊案例"}]
        if "adh:Link" in sparql:
            return [{
                "from": f"{ADH_NS}obj:case", "fromL": "案例",
                "to": f"{ADH_NS}obj:patient", "toL": "患者",
                "lname": "涉及", "ltype": "references", "lcard": "N:1",
            }]
        return []


def _svc():
    s = GraphService.__new__(GraphService)
    s._store = FakeStore()
    s._client = FakeClient()
    return s


class TestOntologyOverview:
    def setup_method(self):
        self.nodes, self.edges = _svc()._get_ontology_overview_graph(
            FakeStore.graph_uri(0), 0, 200)

    def test_all_object_nodes_present_including_isolated(self):
        keys = {n.properties.get("object_key") for n in self.nodes}
        assert keys == {"case", "patient"}          # 孤点患者也入图
        assert all(n.label == "Object" for n in self.nodes)

    def test_edge_endpoints_never_dangling(self):
        ids = {n.id for n in self.nodes}
        for e in self.edges:
            assert e.source in ids and e.target in ids   # 剪枝后无悬空边的前提

    def test_edge_carries_link_name_and_cardinality(self):
        assert len(self.edges) == 1
        e = self.edges[0]
        assert e.type == "涉及"
        assert e.properties.get("cardinality") == "N:1"

    def test_node_props_label_aliases_binding(self):
        case = next(n for n in self.nodes if n.properties["object_key"] == "case")
        assert case.properties["label"] == "案例"
        assert "工单" in case.properties["aliases"]
        assert case.properties["binding"]["sync_state"] == "bound"

    def test_join_expr_never_leaks(self):
        # join 物理表达式不落进总览响应(护栏 §7); primary_table 属管理端可见的绑定徽标, 另议
        for n in self.nodes:
            assert "joinExpr" not in n.properties and "join" not in n.properties
        for e in self.edges:
            assert "joinExpr" not in e.properties and "join" not in e.properties


class _TypeAwareClient:
    """按 FILTER(?ntype = adh:X) 分类型返回的假 client。

    锁历史缺陷：单条 `IN(6 类型)+LIMIT 200` 时 Oxigraph 返回顺序里维度先占满预算，
    指标被整体截掉，业务全景图只剩对象+维度。
    """

    DIMS = 200
    METRICS = 5

    def query(self, sparql):
        if "owl:Class" in sparql:
            return [{"iri": f"{ADH_NS}obj:case", "label": "案例"}]
        if "skos:altLabel" in sparql or "adh:Link" in sparql:
            return []
        ntype = _type_of(sparql)
        if ntype == "Dimension":
            return [{"iri": f"{ADH_NS}dimension:d{i}", "ntype": f"{ADH_NS}Dimension",
                     "label": f"维度{i}"} for i in range(self.DIMS)]
        if ntype == "Metric":
            return [{"iri": f"{ADH_NS}metric:m{i}", "ntype": f"{ADH_NS}Metric",
                     "label": f"指标{i}"} for i in range(self.METRICS)]
        return []


def _type_of(sparql: str) -> str:
    for t in ("Action", "Property", "Metric", "Dimension", "Rule", "Scenario"):
        if f"?ntype = adh:{t}" in sparql:
            return t
    return ""


def test_metrics_not_starved_by_dimensions():
    """维度体量远大于指标时，指标不得被挤出总览（按类型取 + 主干优先排序）。"""
    from collections import Counter

    svc = GraphService.__new__(GraphService)
    svc._store = FakeStore()
    svc._client = _TypeAwareClient()
    nodes, _ = svc._get_ontology_overview_graph(FakeStore.graph_uri(0), 0, 200)

    labels = Counter(n.label for n in nodes)
    assert labels["Metric"] == _TypeAwareClient.METRICS
    assert labels["Dimension"] == _TypeAwareClient.DIMS
    # 截断保护：对象与指标排在维度之前，调用方 nodes[:limit] 砍维度不砍指标
    assert all(n.label in ("Object", "Metric")
               for n in nodes[:1 + _TypeAwareClient.METRICS])


# ── 流程步骤标题与明细：图上不得只显示 user.a05 这类编号 ──────────────

def _flow_doc():
    """业务本体形态：flow 步骤不写 action_label（§10.1 禁止手写），动作业务名在 objects 里。"""
    return {
        "name": "业务本体",
        "objects": [{
            "key": "user", "display_name": "用户",
            "actions": [{"key": "user.a05", "label": "禁用账户", "nature": "static"}],
        }],
        "scenarios": [{
            "key": "user.s03", "title": "员工离职注销账户",
            "uses_actions": ["user.a05"],
            "flow": [{"order": 1, "action": "user.a05", "purpose": "账户进入已禁用"}],
        }],
    }


def test_flow_step_label_uses_action_business_name():
    """步骤标题必须用 doc 里的动作业务名，不得退化成动作 key。"""
    from backend.common.rdf.ontology_to_rdf import ontology_json_to_turtle

    turtle = ontology_json_to_turtle(_flow_doc(), datasource_id=0)
    assert 'a adh:FlowStep ;\n    rdfs:label "禁用账户"@zh ;' in turtle


def test_flow_step_label_prefers_explicit_action_label():
    """系统本体注入的 action_label 优先，不得被 doc 里的动作名盖掉。"""
    from backend.common.rdf.ontology_to_rdf import ontology_json_to_turtle

    doc = _flow_doc()
    doc["scenarios"][0]["flow"][0]["action_label"] = "系统注入的动作名"
    turtle = ontology_json_to_turtle(doc, datasource_id=0)
    assert 'rdfs:label "系统注入的动作名"@zh' in turtle


def test_flow_step_label_falls_back_to_key_when_no_business_name():
    """动作没登记业务名时保留 key（不编造名字），图上靠读侧兜底显示可读名。"""
    from backend.common.rdf.ontology_to_rdf import ontology_json_to_turtle

    doc = _flow_doc()
    doc["objects"][0]["actions"][0]["label"] = ""
    turtle = ontology_json_to_turtle(doc, datasource_id=0)
    assert 'rdfs:label "user.a05"@zh' in turtle


class _FlowStepClient:
    """只回流程步骤链路：锁「步骤标题不得退化成动作 key」与「明细字段随节点带回」。"""

    def __init__(self, step_label: str = "user.a05"):
        self.step_label = step_label

    def query(self, sparql):
        step_iri = f"{ADH_NS}fstep:user_s03_1"
        if "?ntype = adh:FlowStep" in sparql:
            return [{"iri": step_iri, "ntype": f"{ADH_NS}FlowStep",
                     "label": self.step_label, "extra": "「禁用账户」：账户进入已禁用"}]
        if "?ntype = adh:Action" in sparql:
            return [{"iri": f"{ADH_NS}act:user_a05", "ntype": f"{ADH_NS}Action",
                     "label": "禁用账户"}]
        if "?step ?actLabel ?akey" in sparql:
            return [{"step": step_iri, "actLabel": "禁用账户", "akey": "user.a05"}]
        if "SELECT ?iri ?p ?o" in sparql:
            return [
                {"iri": step_iri, "p": f"{ADH_NS}stepOrder", "o": "1"},
                {"iri": step_iri, "p": f"{ADH_NS}stepProduces", "o": "禁用结果"},
                {"iri": step_iri, "p": f"{ADH_NS}stepChannel", "o": "ai"},
                # 白名单外谓词一律不带（护栏 §7：join 表达式不出图）
                {"iri": step_iri, "p": f"{ADH_NS}joinExpr", "o": "t1.id = t2.uid"},
            ]
        return []


def _flow_nodes(step_label: str = "user.a05"):
    svc = GraphService.__new__(GraphService)
    svc._store = FakeStore()
    svc._client = _FlowStepClient(step_label)
    nodes, _ = svc._get_ontology_overview_graph(FakeStore.graph_uri(0), 0, 200)
    return nodes


def test_flow_step_title_falls_back_to_action_business_name():
    """存量图上步骤标题已退化成动作 key 时，读侧用动作业务名覆盖（不重建图也能读）。"""
    step = next(n for n in _flow_nodes() if n.label == "FlowStep")
    assert step.properties["label"] == "禁用账户"
    assert step.properties["action_key"] == "user.a05"   # 原 key 留作次要信息供排查


def test_flow_step_keeps_injected_business_label():
    """标题已是业务名（≠ 动作 key）时不得覆盖。"""
    step = next(n for n in _flow_nodes("禁用账户（系统注入）") if n.label == "FlowStep")
    assert step.properties["label"] == "禁用账户（系统注入）"
    assert "action_key" not in step.properties


def test_semantic_detail_props_are_whitelisted():
    """明细字段随节点带回，且白名单外的谓词不得进响应。"""
    step = next(n for n in _flow_nodes() if n.label == "FlowStep")
    assert step.properties["step_order"] == "1"
    assert step.properties["step_produces"] == "禁用结果"
    assert step.properties["step_channel"] == "ai"
    assert "joinExpr" not in step.properties and "join" not in step.properties
