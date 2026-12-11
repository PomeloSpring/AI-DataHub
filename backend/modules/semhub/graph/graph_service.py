"""Graph Service — unified knowledge graph service.

Provides graph query, edit, and sync capabilities using Oxigraph/SPARQL.
"""

import logging
from typing import Optional, List, Dict, Any

from backend.semantics.graph_rag.oxigraph_store import OxigraphStore
from backend.semantics.graph_rag.graph_builder import GraphBuilder
from backend.semantics.graph_rag.graph_retriever import GraphRetriever
from backend.common.rdf.sparql_client import get_sparql_client
from backend.common.rdf.namespaces import ADH_NS, SPARQL_PREFIXES
from backend.models.graph import (
    GraphType, NodeType, RelationType, GraphNode, GraphEdge, GraphStats, GraphData,
    NodeDetailResponse, SyncResponse
)

logger = logging.getLogger(__name__)


# 统一大图节点类型优先级: 语义主干(Object/Metric/Dimension) 与**对象直连的属性**先于
# 物理叶子(Table/Column), 抗 nodes[:limit] 截断时主干被剔。
# 属性提到物理层之前：属性是本体语义展开（hasProperty 直连对象），而 Table/Column 只是
# 语义-物理桥接；预算不足时应先舍弃桥接层，否则打开「显示属性」也几乎看不到属性
# （历史缺陷：Property 优先级 6 排最后，400 预算是被对象+指标+维度吃满，属性只挤进 135/541）。
_TYPE_PRIORITY = {
    "Object": 0, "Metric": 1, "Dimension": 2, "Property": 3, "Term": 4,
    "Table": 5, "Column": 6,
    # 状态流转 / 长尾边界 / 口径说明：业务语义明细，显式排在既有类型之后（含
    # Action/Rule/Scenario 走的默认 99），预算不足时先舍弃它们、不挤掉业务主干。
    "StateMachine": 100, "State": 101, "Transition": 102, "EdgeCase": 103, "Note": 104,
}
_TYPE_PRIORITY_DEFAULT = 99

# 任务流链路的节点类型白名单（按模型聚焦时用，见 _filter_graph_to_model）：
# 锚点类型 = 链路边至少有一端是它们（flowOf/stepOfFlow/hasFlowStep/stepAction/
# nextStep/stepGatedBy 全部满足）；可扩类型 = 允许顺着链路边补进图里的类型。
# 只列链路自身（任务流/步骤 + 步骤指向的动作/规则门），不放开成任意多跳。
_FLOW_ANCHOR_TYPES = {"TaskFlow", "FlowStep"}
_FLOW_EXPAND_TYPES = {"TaskFlow", "FlowStep", "Action", "Rule"}

# 语义节点的字面量明细（RDF 谓词 → 响应属性键）。
# 只列业务语义字段：详情面板靠它们回答「这个节点具体是什么」，
# 白名单外的谓词一律不进响应（护栏 §7：join 表达式/物理信息不出图）。
# 多值谓词（执行角色/前置条件/状态属性）在读侧合并成一行。
_SEM_DETAIL_PROPS = {
    # 流程步骤
    "stepOrder": "step_order", "stepChannel": "step_channel", "stepPerm": "step_perm",
    "stepProduces": "step_produces", "stepConsumes": "step_consumes",
    # 行为
    "actionKey": "action_key", "readOnly": "read_only", "actionNature": "action_nature",
    "actionTrigger": "action_trigger", "actionActor": "action_actor",
    "actionPrecondition": "action_precondition",
    # 规则
    "ruleType": "rule_type", "ruleCategory": "rule_category", "rulePhase": "rule_phase",
    # 场景
    "scenarioTrigger": "scenario_trigger", "scenarioResult": "scenario_result",
    "scenarioActor": "scenario_actor",
    # 状态流转 / 长尾边界
    "smProperty": "sm_property", "smDimension": "sm_dimension", "smDerivation": "sm_derivation",
    "isInitial": "is_initial", "transitionCondition": "transition_condition",
    "situation": "situation",
}


class GraphService:
    """知识图谱服务 — Oxigraph SPARQL backend."""

    def __init__(self, store: OxigraphStore = None):
        self._store = store or OxigraphStore()
        self._client = get_sparql_client()
        self.builder = GraphBuilder(store=self._store)
        self.retriever = GraphRetriever(store=self._store)

    def _iri_to_node_id(self, iri: str) -> str:
        """Convert an RDF IRI to a display-friendly node ID."""
        return iri.replace(ADH_NS, "adh:")

    @staticmethod
    def _pick_cjk_alias(raw: str) -> str:
        """从（历史格式不统一的）aliases 文本里提取一个中文业务名。

        现存格式混杂：JSON 数组文本 `['Case', '案例']`、逗号串、单值。
        这里只做**提取**，不改写数据：取第一个 2~8 字、不含英文标识符的中文词。
        """
        import re as _re
        for token in _re.findall(r"[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9·\-]{0,7}", raw or ""):
            if 2 <= len(token) <= 8 and not _re.search(r"[A-Za-z_]{3,}", token):
                return token
        return ""

    def _object_business_names(self) -> Dict[str, str]:
        """object_key → 图面可读名（优先中文业务名，其次 display_name）。

        背景：图谱写入侧的 rdfs:label 是 key/英文名（WorkOrder/Company），直接画出来中英混排，
        用户读不出「这是哪个对象」（ui-resource-display：不得拿内部标识当名称）。
        对象的中文业务名已登记在 doc / 展开表的 display_name 或 aliases 里，
        这里只做**读取与清洗**，不新造名字（ontology-modeling §2：别名是模型的合法口径）。
        """
        import re as _re
        names: Dict[str, str] = {}
        try:
            from backend.common.db.metadata_db import get_metadata_conn
            conn = get_metadata_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT object_key, display_name, aliases FROM adh_ontology_objects "
                        "WHERE is_active=1"
                    )
                    for r in cur.fetchall():
                        key = str(r.get("object_key") or "").strip()
                        if not key:
                            continue
                        display = str(r.get("display_name") or "").strip()
                        if display and _re.search(r"[\u4e00-\u9fff]", display):
                            names[key] = display  # display_name 本身是中文 → 权威口径
                        else:
                            names[key] = self._pick_cjk_alias(str(r.get("aliases") or "")) or display or key
            finally:
                conn.close()
        except Exception as e:
            # 显示名只是可读性增强：查不到就退回图上的 rdfs:label（不阻断图渲染，但要能诊断）
            logger.warning("object business name lookup failed: %s", e)
        return names

    def _to_graph_node(self, iri: str, node_type: str,
                       label: str, properties: Dict[str, Any]) -> GraphNode:
        """Build a GraphNode from RDF data."""
        return GraphNode(
            id=self._iri_to_node_id(iri),
            label=node_type or label or "Unknown",
            properties=properties,
        )

    def _to_graph_edge(self, src_iri: str, tgt_iri: str,
                       rel_type: str, properties: Dict[str, Any] = None) -> GraphEdge:
        """Build a GraphEdge from RDF data."""
        return GraphEdge(
            id=f"{self._iri_to_node_id(src_iri)}-{rel_type}-{self._iri_to_node_id(tgt_iri)}",
            source=self._iri_to_node_id(src_iri),
            target=self._iri_to_node_id(tgt_iri),
            type=rel_type,
            properties=properties or {},
        )

    def get_graph_data(
        self,
        graph_type: GraphType = GraphType.TABLE_RELATION,
        datasource_id: Optional[int] = None,
        node_types: Optional[List[NodeType]] = None,
        max_depth: int = 2,
        center_node: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 200,
        include_properties: bool = False,
        model_id: Optional[int] = None,
    ) -> GraphData:
        """获取图谱数据."""
        try:
            nodes = []
            edges = []
            ds_id = datasource_id or 0
            graph = self._store.graph_uri(ds_id)

            if graph_type == GraphType.TABLE_RELATION:
                nodes, edges = self._get_table_relation_graph(graph, ds_id, limit)
            elif graph_type == GraphType.BUSINESS_KNOWLEDGE:
                nodes, edges = self._get_business_knowledge_graph(graph, ds_id, limit)
            elif graph_type == GraphType.DATA_LINEAGE:
                nodes, edges = self._get_data_lineage_graph(graph, ds_id, limit)
            elif graph_type == GraphType.ONTOLOGY_OVERVIEW:
                nodes, edges = self._get_ontology_overview_graph(
                    graph, ds_id, limit, include_properties=include_properties)
            elif graph_type == GraphType.UNIFIED:
                nodes, edges = self._get_unified_graph(
                    graph, ds_id, limit, include_properties=include_properties)

            # Search filter
            if search and nodes:
                search_lower = search.lower()
                nodes = [
                    n for n in nodes
                    if search_lower in n.id.lower()
                    or search_lower in str(n.properties.get("label", "")).lower()
                    or search_lower in str(n.properties.get("comment", "")).lower()
                ]
                node_ids = {n.id for n in nodes}
                edges = [e for e in edges if e.source in node_ids and e.target in node_ids]

            # 按选中本体模型聚焦（建模工作区「关系图谱」页）：只留本模型对象 + 一跳邻居，
            # 其余模型的节点不串味。model_id 为空=全图（独立知识图谱页/检索不受影响）。
            if model_id:
                nodes, edges = self._filter_graph_to_model(nodes, edges, model_id)

            stats = self._get_stats(ds_id)

            # 节点/边独立截断后, 剪掉端点已被丢弃的悬空边(各视图通用不变式)。
            final_nodes = nodes[:limit]
            kept_ids = {n.id for n in final_nodes}
            budgeted_edges = edges[:limit * 2]
            final_edges = [
                e for e in budgeted_edges
                if e.source in kept_ids and e.target in kept_ids
            ]

            # 截断事实必须回给调用方（no-silent-degradation）：静默砍掉会让「预算装不下」
            # 看起来像「本模型就只有这些」。实测：联耀业务本体按模型聚焦全图 1468 节点，
            # 1200 预算下任务流 22/51、流程步骤 0/122 —— 用户看到的是「没有流程步骤」。
            dropped_nodes = nodes[limit:]
            dropped_by_type: Dict[str, int] = {}
            for n in dropped_nodes:
                dropped_by_type[n.label] = dropped_by_type.get(n.label, 0) + 1

            return GraphData(
                nodes=final_nodes,
                edges=final_edges,
                stats=stats,
                truncated_nodes=len(dropped_nodes),
                truncated_edges=len(edges) - len(budgeted_edges),
                dropped_by_type=dropped_by_type,
            )

        except Exception as e:
            logger.error("Failed to get graph data: %s", e, exc_info=True)
            return GraphData(stats=GraphStats(connected=False))

    def _filter_graph_to_model(
        self, nodes: List[GraphNode], edges: List[GraphEdge], model_id: int
    ) -> tuple[List[GraphNode], List[GraphEdge]]:
        """把已组装的图收窄到指定本体模型：保留该模型对象类 + 其一跳邻居 + 本模型任务流链路。

        背景：业务本体共享一张聚合图 ds:0（多模型共存），建模工作区选中某模型时应只看
        该模型的对象及其直连的指标/维度/属性/绑定表，不被其他业务模型串味（用户反馈：
        选 ARMS 却画出联耀对象）。一跳邻居 = 与本模型对象直接相连的节点（hasMetric/
        hasDimension/hasProperty/血缘）；本模型对象间、对象↔邻居的边保留，邻居之间的边不扩。
        本模型对象一个都不在图里（未重建）→ 返回空，让前端如实显示“需重建” ，不掺别模型。

        任务流链路（场景→TaskFlow→FlowStep→动作/规则门）在对象种子之外隔 2~3 跳，一跳口径
        必然整类砍掉（用户反馈「任务流/流程步骤不显示」）。补齐只沿链路边走、只补链路自身
        节点类型；场景种子取本模型 canonical 的 scenarios[].key（场景没引用本模型对象时，
        它的任务流也该看得见）。不放开成任意多跳，避免顺着 usesObject 串进别的模型。
        """
        try:
            from backend.modules.catalog.services.ontology_service import get_model
            from backend.common.rdf.ontology_to_rdf import (
                ontology_class_keys,
                ontology_scenario_keys,
            )
            model = get_model(model_id)
            if not model:
                return nodes, edges
            # node.id / edge 端点都是 _iri_to_node_id 形态（ADH_NS 替为 "adh:"）→ 种子用 "adh:obj:{key}"
            seeds = {f"adh:obj:{k}" for k in ontology_class_keys(model)}
            node_ids = {n.id for n in nodes}
            present = seeds & node_ids
            if not present:
                return [], []
            kept = set(present)
            for e in edges:
                if e.source in present:
                    kept.add(e.target)
                elif e.target in present:
                    kept.add(e.source)

            # ── 任务流链路补齐（场景→TaskFlow→FlowStep→动作/规则门）──────────────
            # 这条链在对象种子之外隔 2~3 跳，一跳口径必然整类砍掉（用户反馈「任务流/
            # 流程步骤不显示」）。只沿**链路边**（至少一端是 TaskFlow/FlowStep）走，
            # 且只允许补进链路自身的节点类型 —— 不放开成任意多跳，否则会顺着
            # usesObject 把别的模型对象串进来。
            type_of = {n.id: n.label for n in nodes}

            def _is_flow_edge(e: GraphEdge) -> bool:
                return (type_of.get(e.source) in _FLOW_ANCHOR_TYPES
                        or type_of.get(e.target) in _FLOW_ANCHOR_TYPES)

            flow_touched = {e.source for e in edges if _is_flow_edge(e)}
            flow_touched |= {e.target for e in edges if _is_flow_edge(e)}
            # 本模型自己的场景也入图（任务流的挂点）：只入节点、不按一跳扩邻居。
            # 仅补「确实带任务流」的场景 —— 既不引用本模型对象、又没有 flow 的场景单独
            # 入图只会变成孤点（看着像 bug），不如留在图外由 SPARQL 面板如实列出。
            scenario_seeds = {f"adh:scenario:{k}" for k in ontology_scenario_keys(model)}
            kept |= scenario_seeds & node_ids & flow_touched

            # 沿链路补齐到不动点（深度不固定：场景→任务流→步骤→动作/规则门/下一步）
            changed = True
            while changed:
                changed = False
                for e in edges:
                    if not _is_flow_edge(e):
                        continue
                    s, t = e.source, e.target
                    if s in kept and t not in kept and type_of.get(t) in _FLOW_EXPAND_TYPES:
                        kept.add(t)
                        changed = True
                    elif t in kept and s not in kept and type_of.get(s) in _FLOW_EXPAND_TYPES:
                        kept.add(s)
                        changed = True

            kept_nodes = [n for n in nodes if n.id in kept]
            kept_edges = [
                e for e in edges
                if e.source in kept and e.target in kept
                and (e.source in present or e.target in present or _is_flow_edge(e))
            ]
            return kept_nodes, kept_edges
        except Exception as e:  # noqa: BLE001 — 过滤失败退回全图，不因聚焦需求把整页弄挂
            logger.warning("filter graph to model %s failed: %s", model_id, e)
            return nodes, edges

    def _get_unified_graph(
        self, graph: str, ds_id: int, limit: int,
        include_properties: bool = False
    ) -> tuple[List[GraphNode], List[GraphEdge]]:
        """统一大图读侧: 分域组装 本体总览 + 业务知识 + 物理层, 去重/排序/属性剔除。

        - 业务/源域: 物理层只走血缘桥接(对象绑定的表), **不含**全量物理表关系视图
          (否则不相关表灌进预算、把列截没导致 hasColumn 边全悬空, 历史缺陷 "200 表/0 边");
        - 系统域(ds=-1): 表/列即主体, 保留表关系视图, **不含**血缘;
        - 节点/边按 id 去重; 排序 = (类型优先级升序, 连接度降序), 保证截断时高连接语义
          枢纽与桥接骨架不被剪掉（优先级见 _TYPE_PRIORITY：主语义 > 属性 > 物理叶子）;
        - include_properties=False(默认) 剔除 Property 明细节点(图面克制), 属性边随之悬空;
        - 悬空边剪枝统一由 get_graph_data 末尾处理(本方法只重组装/节点)。
        """
        from backend.semantics.graph_rag.oxigraph_store import is_system_scope

        overview = self._get_ontology_overview_graph(
            graph, ds_id, limit, include_properties=include_properties)
        business = self._get_business_knowledge_graph(graph, ds_id, limit)
        if is_system_scope(ds_id):
            physical = self._get_table_relation_graph(graph, ds_id, limit)
        else:
            physical = self._get_data_lineage_graph(graph, ds_id, limit)

        raw_nodes = [*(overview[0] or []), *(business[0] or []), *(physical[0] or [])]
        raw_edges = [*(overview[1] or []), *(business[1] or []), *(physical[1] or [])]

        # 节点/边按 id 去重(保序取首次出现)
        nodes: List[GraphNode] = []
        seen_ids = set()
        for n in raw_nodes:
            if n.id in seen_ids:
                continue
            seen_ids.add(n.id)
            nodes.append(n)
        edges: List[GraphEdge] = []
        seen_eids = set()
        for e in raw_edges:
            if e.id in seen_eids:
                continue
            seen_eids.add(e.id)
            edges.append(e)

        # 图面克制: 默认不平铺属性明细(超级 hub 图会挤成一团), 开关开时保留
        if not include_properties:
            nodes = [n for n in nodes if n.label != "Property"]

        # 连接度(端点命中即计), 用于同类型内 hub 优先
        degree: Dict[str, int] = {}
        for e in edges:
            degree[e.source] = degree.get(e.source, 0) + 1
            degree[e.target] = degree.get(e.target, 0) + 1

        # 排序 = (类型优先级升序, 连接度降序, id): 语义主干先于物理叶子, 高连接枢纽抗截断
        nodes.sort(key=lambda n: (
            _TYPE_PRIORITY.get(n.label, _TYPE_PRIORITY_DEFAULT),
            -degree.get(n.id, 0), n.id,
        ))
        return nodes, edges

    def _get_table_relation_graph(
        self, graph: str, ds_id: int, limit: int
    ) -> tuple[List[GraphNode], List[GraphEdge]]:
        """获取表关系图数据."""
        nodes = []
        edges = []

        # Get Table nodes
        sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?iri ?label ?comment WHERE {{
                GRAPH <{graph}> {{
                    ?iri a adh:Table ;
                        rdfs:label ?label .
                    OPTIONAL {{ ?iri adh:comment ?comment }}
                }}
            }}
            LIMIT {limit}
        """
        try:
            rows = self._client.query(sparql)
            for r in rows:
                iri = r.get("iri", "")
                nodes.append(self._to_graph_node(iri, "Table", r.get("label", ""), {
                    "label": r.get("label", ""),
                    "comment": r.get("comment", "") if r.get("comment") else "",
                }))
        except Exception as e:
            logger.warning("Table node query failed: %s", e)

        # Get Column nodes
        col_sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?iri ?label ?tableName ?dataType WHERE {{
                GRAPH <{graph}> {{
                    ?iri a adh:Column ;
                        rdfs:label ?label .
                    OPTIONAL {{ ?iri adh:tableName ?tableName }}
                    OPTIONAL {{ ?iri adh:dataType ?dataType }}
                }}
            }}
            LIMIT {limit}
        """
        try:
            rows = self._client.query(col_sparql)
            for r in rows:
                iri = r.get("iri", "")
                nodes.append(self._to_graph_node(iri, "Column", r.get("label", ""), {
                    "label": r.get("label", ""),
                    "table_name": r.get("tableName", "") if r.get("tableName") else "",
                    "data_type": r.get("dataType", "") if r.get("dataType") else "",
                }))
        except Exception as e:
            logger.warning("Column node query failed: %s", e)

        # Get hasColumn + join relations
        rel_sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?src ?tgt ?relType WHERE {{
                GRAPH <{graph}> {{
                    ?src ?relType ?tgt .
                    FILTER(?relType IN (adh:hasColumn, adh:join))
                }}
            }}
            LIMIT {limit * 2}
        """
        try:
            rows = self._client.query(rel_sparql)
            for r in rows:
                src = r.get("src", "")
                tgt = r.get("tgt", "")
                rel = r.get("relType", "").replace(ADH_NS, "")
                edges.append(self._to_graph_edge(src, tgt, rel))
        except Exception as e:
            logger.warning("Relation query failed: %s", e)

        return nodes, edges

    def _get_business_knowledge_graph(
        self, graph: str, ds_id: int, limit: int
    ) -> tuple[List[GraphNode], List[GraphEdge]]:
        """获取业务知识图数据."""
        nodes = []
        edges = []

        # Get Term, Metric nodes (+ binding badges from Phase 2b RDF predicates)
        sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?iri ?type ?label ?comment ?qm ?sc ?st ?cr WHERE {{
                GRAPH <{graph}> {{
                    ?iri a ?type ;
                        rdfs:label ?label .
                    FILTER(?type IN (adh:Term, adh:Metric, adh:Dimension))
                    OPTIONAL {{ ?iri adh:comment ?comment }}
                    OPTIONAL {{ ?iri adh:queryMode ?qm }}
                    OPTIONAL {{ ?iri adh:sizeClass ?sc }}
                    OPTIONAL {{ ?iri adh:syncState ?st }}
                    OPTIONAL {{ ?iri adh:catalogRef ?cr }}
                }}
            }}
            LIMIT {limit}
        """
        try:
            rows = self._client.query(sparql)
            for r in rows:
                iri = r.get("iri", "")
                ntype = r.get("type", "").replace(ADH_NS, "")
                props: Dict[str, Any] = {
                    "label": r.get("label", ""),
                    "comment": r.get("comment", "") if r.get("comment") else "",
                }
                # Phase 5: binding 徽标(仅当对象绑过物理表时才有)
                if r.get("qm") or r.get("sc") or r.get("st"):
                    props["binding"] = {
                        "query_mode": r.get("qm", "") or "",
                        "size_class": r.get("sc", "") or "",
                        "sync_state": r.get("st", "") or "",
                        "catalog_ref": r.get("cr", "") or "",
                    }
                nodes.append(self._to_graph_node(iri, ntype, r.get("label", ""), props))
        except Exception as e:
            logger.warning("Business knowledge query failed: %s", e)

        # Get mapsTo / defines relations
        rel_sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?src ?tgt ?relType WHERE {{
                GRAPH <{graph}> {{
                    ?src ?relType ?tgt .
                    FILTER(?relType IN (adh:mapsTo, adh:defines, adh:belongsTo))
                }}
            }}
            LIMIT {limit}
        """
        try:
            rows = self._client.query(rel_sparql)
            for r in rows:
                src = r.get("src", "")
                tgt = r.get("tgt", "")
                rel = r.get("relType", "").replace(ADH_NS, "")
                edges.append(self._to_graph_edge(src, tgt, rel))
        except Exception as e:
            logger.warning("Business relation query failed: %s", e)

        return nodes, edges

    def _get_ontology_overview_graph(
        self, graph: str, ds_id: int, limit: int, include_properties: bool = True
    ) -> tuple[List[GraphNode], List[GraphEdge]]:
        """本体总览: 业务对象=点, Link=带名字的边(Palantir 式主语视图)。

        契约要点(治理"孤立圆点/层次错乱"根因):
        - 边端点(对象 IRI/label)随边一起取回 → 边不会被悬空剪枝, 孤点对象也入图;
        - 只携 link 语义(label/type/cardinality); joinExpr 不出图(数据源黑盒护栏 §7);
        - 列/物理表/数据源不在此视图 —— 它们属"语义-物理桥接"层。
        """
        nodes: List[GraphNode] = []
        edges: List[GraphEdge] = []
        seen: set = set()
        # 图面显示名：图谱 rdfs:label 写的是 key/英文名（WorkOrder 等），画出来中英混排、
        # 用户读不出「这是哪个对象」；此处按模型已登记的中文业务名覆盖（不新造名字）。
        biz_names = self._object_business_names()

        def _add_obj(iri: str, label: str, props: Dict[str, Any] = None, raw_label: str = ""):
            if not iri:
                return
            nid = self._iri_to_node_id(iri)
            if nid in seen:
                return
            seen.add(nid)
            nodes.append(self._to_graph_node(iri, "Object", label or iri, {
                "label": label or "",
                "display_name": raw_label or label or "",
                "object_key": iri.replace(f"{ADH_NS}obj:", ""),
                **(props or {}),
            }))

        # 1) 全量对象(含无 Link 的孤点对象) + 绑定徽标
        cls_sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?iri ?label ?comment ?pt ?qm ?sc ?st WHERE {{
                GRAPH <{graph}> {{
                    ?iri a owl:Class ; rdfs:label ?label .
                    OPTIONAL {{ ?iri adh:comment ?comment }}
                    OPTIONAL {{ ?iri adh:primaryTable ?pt }}
                    OPTIONAL {{ ?iri adh:queryMode ?qm }}
                    OPTIONAL {{ ?iri adh:sizeClass ?sc }}
                    OPTIONAL {{ ?iri adh:syncState ?st }}
                }}
            }} LIMIT {limit}
        """
        try:
            for r in self._client.query(cls_sparql):
                props: Dict[str, Any] = {}
                if r.get("comment"):
                    props["comment"] = r["comment"]
                if r.get("pt"):
                    props["primary_table"] = r["pt"]
                if r.get("qm") or r.get("sc") or r.get("st"):
                    props["binding"] = {"query_mode": r.get("qm", "") or "",
                                        "size_class": r.get("sc", "") or "",
                                        "sync_state": r.get("st", "") or ""}
                _add_obj(r.get("iri", ""),
                         biz_names.get(str(r.get("iri", "")).replace(f"{ADH_NS}obj:", ""))
                         or r.get("label", ""),
                         props,
                         raw_label=r.get("label", ""))
        except Exception as e:
            logger.warning("Ontology overview: class query failed: %s", e)

        # 2) 别名(逐行归并到节点, 不用 GROUP_CONCAT — 保 Oxigraph 兼容)
        alt_sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?iri ?alt WHERE {{
                GRAPH <{graph}> {{ ?iri skos:altLabel ?alt . }}
            }} LIMIT {limit * 4}
        """
        try:
            alias_map: Dict[str, List[str]] = {}
            for r in self._client.query(alt_sparql):
                nid = self._iri_to_node_id(r.get("iri", ""))
                if r.get("alt"):
                    alias_map.setdefault(nid, []).append(str(r["alt"]))
            for n in nodes:
                als = alias_map.get(n.id)
                if als:
                    n.properties["aliases"] = ", ".join(als)
        except Exception as e:
            logger.warning("Ontology overview: alias query failed: %s", e)

        # 3) Link 名边: 端点 label 随边取回, 天然避免悬空剪枝; 不取 joinExpr
        link_sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?from ?fromL ?to ?toL ?lname ?ltype ?lcard WHERE {{
                GRAPH <{graph}> {{
                    ?l a adh:Link ; adh:linkFrom ?from ; adh:linkTo ?to .
                    OPTIONAL {{ ?l rdfs:label ?lname }}
                    OPTIONAL {{ ?l adh:linkType ?ltype }}
                    OPTIONAL {{ ?l adh:cardinality ?lcard }}
                    OPTIONAL {{ ?from rdfs:label ?fromL }}
                    OPTIONAL {{ ?to rdfs:label ?toL }}
                }}
            }} LIMIT {limit * 2}
        """
        try:
            for r in self._client.query(link_sparql):
                src, tgt = r.get("from", ""), r.get("to", "")
                if not src or not tgt or src == tgt:
                    continue
                _add_obj(src, r.get("fromL", ""))   # 端点兼底(正常已在步骤1入图)
                _add_obj(tgt, r.get("toL", ""))
                name = r.get("lname") or r.get("ltype") or "关联"
                props = {}
                if r.get("lcard"):
                    props["cardinality"] = r["lcard"]
                edges.append(self._to_graph_edge(src, tgt, str(name), props))
        except Exception as e:
            logger.warning("Ontology overview: link query failed: %s", e)

        # 4) 语义展开节点/边（M2 行为 / 属性维度 / 派生指标 / M3 规则 / M4 场景 ）：
        #    知识图谱化——单个对象周围的语义单元以节点+连线呈现，而非只有对象间 link。
        #    **按类型分别取（每类各给 limit 配额）**：单条 IN+LIMIT 的返回顺序由引擎决定，
        #    维度/属性体量远大于指标时会先吃满预算，把指标整体挤出图面
        #    （历史缺陷：业务全景图只剩维度 —— 181 维度占满 200 预算，120 指标全被截掉，
        #     端点丢失后 hasMetric 边又被悬空剪枝，图面只剩对象+维度）。
        sem_owner_exists = """
                    # 只画**有归属**的语义展开节点（被对象/场景经 has*/uses*/governs/controls
                    # 指向）。字典层孤点（adh:metric:*/adh:term:* 投影，绑定在别的模型对象上）
                    # 不属本体的语义展开，不入本体总览——与「指标/维度/行为」等 Tab 的
                    # 模型作用域口径一致（图里有、Tab 无的口径裂缝历史缺陷）。
                    # 后半段是新增的归属谓词：状态流转/长尾边界/口径说明（对象级动态语义）
                    # 与规则 trigger 形态（规则↔对象/动作/场景）——不登记则这些节点
                    # 因「无归属」整类不入图。
                    FILTER EXISTS {{
                        ?owner ?rel ?iri .
                        FILTER(?rel IN (adh:hasAction, adh:hasProperty, adh:hasMetric,
                                        adh:hasDimension,
                                        adh:governs, adh:controls,
                                        adh:usesObject, adh:usesAction, adh:usesRule,
                                        adh:flowOf, adh:stepOfFlow,
                                        adh:hasStateMachine, adh:hasState, adh:hasTransition,
                                        adh:hasEdgeCase, adh:hasNote,
                                        adh:hasRule, adh:hasFlowStep,
                                        adh:triggerOn, adh:triggerAction, adh:triggerScenario,
                                        adh:ruleObject, adh:governsState, adh:governsAction))
                    }}
        """
        # 属性节点是否入图由调用方声明：本体总览页默认把属性展开（对象直连的语义明细），
        # 统一大图则默认剔除（include_properties=False，图面克制）。
        sem_types = ["Action", "Metric", "Dimension", "Rule", "Scenario",
                     "TaskFlow", "FlowStep",
                     # 对象级动态语义：状态流转 / 长尾边界 / 口径说明
                     "StateMachine", "State", "Transition", "EdgeCase", "Note"]
        if include_properties:
            sem_types.append("Property")
        for ntype_local in sem_types:
            sem_nodes_sparql = f"""
                {SPARQL_PREFIXES}
                SELECT ?iri ?ntype ?label ?extra ?rk WHERE {{
                    GRAPH <{graph}> {{
                        ?iri a ?ntype ; rdfs:label ?label .
                        FILTER(?ntype = adh:{ntype_local})
                        {sem_owner_exists}
                        OPTIONAL {{ ?iri adh:effect ?extra }}
                        OPTIONAL {{ ?iri adh:risk ?rk }}
                    }}
                }} LIMIT {limit}
            """
            try:
                for r in self._client.query(sem_nodes_sparql):
                    iri = str(r.get("iri", ""))
                    ntype = str(r.get("ntype", "")).replace(ADH_NS, "")
                    nid = self._iri_to_node_id(iri)
                    if nid in seen:
                        continue
                    seen.add(nid)
                    props = {"label": str(r.get("label", ""))}
                    if r.get("extra"):
                        props["comment"] = str(r["extra"])
                    if r.get("rk"):
                        props["risk"] = str(r["rk"])
                    nodes.append(self._to_graph_node(iri, ntype, str(r.get("label", "")), props))
            except Exception as e:
                logger.warning("Ontology overview: semantic node query failed (%s): %s", ntype_local, e)

        # 4.5) 语义节点的字面量明细：步骤序号/产出/消耗/通道/权限码、规则类型与阶段、
        #      场景触发与结果、动作性质与前置条件……只取白名单谓词，让详情面板能显示
        #      「这个节点具体是什么」而不是只有一个标题。
        sem_detail_sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?iri ?p ?o WHERE {{
                GRAPH <{graph}> {{
                    ?iri a ?ntype ; ?p ?o .
                    FILTER(?ntype IN (adh:Action, adh:Rule, adh:Scenario, adh:TaskFlow,
                                      adh:FlowStep, adh:StateMachine, adh:State,
                                      adh:Transition, adh:EdgeCase, adh:Note))
                    FILTER(isLiteral(?o))
                }}
            }} LIMIT {limit * 8}
        """
        try:
            detail_map: Dict[str, Dict[str, str]] = {}
            for r in self._client.query(sem_detail_sparql):
                iri = str(r.get("iri", ""))
                prop_key = _SEM_DETAIL_PROPS.get(str(r.get("p", "")).replace(ADH_NS, ""))
                val = str(r.get("o", "")).strip()
                if not iri or not prop_key or not val:
                    continue
                bucket = detail_map.setdefault(self._iri_to_node_id(iri), {})
                # 多值谓词合并成一行，避免同名字段互相覆盖
                bucket[prop_key] = f"{bucket[prop_key]}、{val}" if bucket.get(prop_key) else val
            for n in nodes:
                extra = detail_map.get(n.id)
                if extra:
                    n.properties.update(extra)
        except Exception as e:
            logger.warning("Ontology overview: semantic detail query failed: %s", e)

        # 4.6) 流程步骤标题兜底：业务本体的 flow 步骤不写 action_label（ontology-modeling
        #      §10.1 禁止手写），旧投影只能回落到动作 key，图上就显示 user.a05 这类编号。
        #      沿 stepAction 边取动作业务名覆盖退化的标题，原 key 留在 action_key 供排查，
        #      不重建图也能显示可读名（ui-resource-display：不得拿内部标识当名称）。
        step_label_sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?step ?actLabel ?akey WHERE {{
                GRAPH <{graph}> {{
                    ?step adh:stepAction ?act .
                    ?act rdfs:label ?actLabel .
                    OPTIONAL {{ ?act adh:actionKey ?akey }}
                }}
            }} LIMIT {limit * 2}
        """
        try:
            step_fix: Dict[str, tuple] = {}
            for r in self._client.query(step_label_sparql):
                step_id = self._iri_to_node_id(str(r.get("step", "")))
                act_label = str(r.get("actLabel", "")).strip()
                akey = str(r.get("akey", "")).strip()
                if step_id and act_label and akey:
                    step_fix[step_id] = (act_label, akey)
            for n in nodes:
                fix = step_fix.get(n.id)
                if not fix or n.label != "FlowStep":
                    continue
                act_label, akey = fix
                # 只在「标题就是动作 key」时覆盖；系统本体已注入 action_label 的步骤保持原样
                if str(n.properties.get("label", "")) == akey:
                    n.properties["action_key"] = akey
                    n.properties["label"] = act_label
        except Exception as e:
            logger.warning("Ontology overview: flow step label fallback failed: %s", e)

        rel_names = {
            "hasAction": "行为", "hasProperty": "属性", "hasMetric": "指标",
            "hasDimension": "维度",
            "governs": "约束", "controls": "管控",
            "usesObject": "场景对象", "usesAction": "场景行为", "usesRule": "场景规则",
            # 任务流：场景→步骤→动作/规则门的串联链路（与 uses* 的区别是「有序」）
            "flowOf": "任务流", "stepOfFlow": "流程步骤",
            "stepAction": "步骤动作", "nextStep": "下一步",
            "stepGatedBy": "步骤规则门",
            # 状态流转 / 长尾边界 / 口径说明
            "hasStateMachine": "状态流转", "hasState": "状态", "hasTransition": "迁移",
            "nextState": "下一状态", "transitionFrom": "迁移起点", "transitionTo": "迁移终点",
            "transitionByAction": "推进动作",
            "hasEdgeCase": "长尾边界", "edgeCaseState": "相关状态", "edgeCaseRule": "相关规则",
            "hasNote": "口径说明",
            # 规则 = 触发条件（trigger 形态）：规则↔对象/动作/场景
            "hasRule": "规则", "hasFlowStep": "任务流步骤",
            "triggerOn": "触发对象", "triggerAction": "触发动作", "triggerScenario": "触发场景",
            "ruleObject": "规则对象", "governsState": "约束状态", "governsAction": "约束动作",
            # 行为 ↔ 对象/规则
            "actionObject": "涉及对象", "actionRule": "受规则约束",
        }
        # 与节点同理按关系类型分别取；顺序让业务主干（指标/维度/行为）先占边预算，
        # 属性明细放最后 —— 截断时先牺牲物理/明细边。
        sem_rels = ["hasMetric", "hasDimension", "hasAction", "governs", "controls",
                    "usesObject", "usesAction", "usesRule",
                    "flowOf", "stepOfFlow", "stepAction", "nextStep", "stepGatedBy"]
        if include_properties:
            sem_rels.append("hasProperty")
        # 新增语义关系一律放最后：边预算被截断时先牺牲它们，不挤掉业务主干。
        sem_rels += ["hasStateMachine", "hasState", "hasTransition", "nextState",
                     "transitionFrom", "transitionTo", "transitionByAction",
                     "hasEdgeCase", "edgeCaseState", "edgeCaseRule", "hasNote",
                     "hasRule", "hasFlowStep",
                     "triggerOn", "triggerAction", "triggerScenario",
                     "ruleObject", "governsState", "governsAction",
                     "actionObject", "actionRule"]
        for rel_local in sem_rels:
            sem_edges_sparql = f"""
                {SPARQL_PREFIXES}
                SELECT ?from ?to WHERE {{
                    GRAPH <{graph}> {{
                        ?from adh:{rel_local} ?to .
                    }}
                }} LIMIT {limit * 2}
            """
            try:
                for r in self._client.query(sem_edges_sparql):
                    src, tgt = str(r.get("from", "")), str(r.get("to", ""))
                    if not src or not tgt:
                        continue
                    edges.append(self._to_graph_edge(
                        src, tgt, rel_names.get(rel_local, rel_local), {}))
            except Exception as e:
                logger.warning("Ontology overview: semantic edge query failed (%s): %s", rel_local, e)

        # 组装顺序 ≠ 重要度：统一按（类型优先级↑, 连接度↓, id）排序，
        # 保证调用方按 limit 截断时砍的是属性/物理叶子，而不是指标这类业务主干。
        degree: Dict[str, int] = {}
        for e in edges:
            degree[e.source] = degree.get(e.source, 0) + 1
            degree[e.target] = degree.get(e.target, 0) + 1
        nodes.sort(key=lambda n: (
            _TYPE_PRIORITY.get(n.label, _TYPE_PRIORITY_DEFAULT),
            -degree.get(n.id, 0), n.id,
        ))

        return nodes, edges

    def _get_data_lineage_graph(
        self, graph: str, ds_id: int, limit: int
    ) -> tuple[List[GraphNode], List[GraphEdge]]:
        """获取数据血缘图数据 — 全链路语义->物理->源.

        Phase 5 (详设 E): ``Object -boundTo-> Table -hasColumn-> Column``,并派生
        ``Table -> DataSource(catalog)``。DataSource 边不落 RDF(源节点写在 graph 0),
        而是在视图层依 ``adh_table_info.datasource_id`` 关联,直观呈现
        "语义对象 -> 物理表 -> 数据源(含联邦 catalog)" 的可追溯链路。
        """
        nodes: List[GraphNode] = []
        edges: List[GraphEdge] = []
        seen_nodes: set[str] = set()
        seen_edges: set[str] = set()
        bound_tables: Dict[str, str] = {}  # table_iri -> table_name
        # 列先缓存, 最后才入图: 保证 Object->Table->DataSource 骨架不被
        # get_graph_data 的 nodes[:limit] 截断(列为叶子, 可安全省略)。
        pending_columns: List[tuple] = []
        cols_per_table: Dict[str, int] = {}
        MAX_COLS_PER_TABLE = 30

        def _add_node(iri: str, ntype: str, label: str, props: Dict[str, Any]):
            nid = self._iri_to_node_id(iri)
            if nid in seen_nodes:
                return
            seen_nodes.add(nid)
            nodes.append(self._to_graph_node(iri, ntype, label, props))

        def _add_edge(src: str, tgt: str, rel: str, props: Dict[str, Any] = None):
            eid = f"{self._iri_to_node_id(src)}-{rel}-{self._iri_to_node_id(tgt)}"
            if eid in seen_edges:
                return
            seen_edges.add(eid)
            edges.append(self._to_graph_edge(src, tgt, rel, props))

        # 1) Object -boundTo-> Table -hasColumn-> Column (单次图查询)
        sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?obj ?objLabel ?qm ?sc ?st ?cr ?table ?tableLabel ?col ?colLabel ?dataType WHERE {{
                GRAPH <{graph}> {{
                    ?obj adh:boundTo ?table .
                    OPTIONAL {{ ?obj rdfs:label ?objLabel }}
                    OPTIONAL {{ ?obj adh:queryMode ?qm }}
                    OPTIONAL {{ ?obj adh:sizeClass ?sc }}
                    OPTIONAL {{ ?obj adh:syncState ?st }}
                    OPTIONAL {{ ?obj adh:catalogRef ?cr }}
                    OPTIONAL {{ ?table rdfs:label ?tableLabel }}
                    OPTIONAL {{
                        ?table adh:hasColumn ?col .
                        ?col rdfs:label ?colLabel
                        OPTIONAL {{ ?col adh:dataType ?dataType }}
                    }}
                }}
            }}
            LIMIT {limit * 3}
        """
        try:
            rows = self._client.query(sparql)
            for r in rows:
                obj_iri = r.get("obj", "")
                table_iri = r.get("table", "")
                if not obj_iri or not table_iri:
                    continue
                obj_label = (r.get("objLabel") or "").strip() or obj_iri.replace(ADH_NS, "")
                obj_props: Dict[str, Any] = {"label": obj_label}
                binding: Dict[str, Any] = {}
                if r.get("qm"):
                    binding["query_mode"] = r["qm"]
                if r.get("sc"):
                    binding["size_class"] = r["sc"]
                if r.get("st"):
                    binding["sync_state"] = r["st"]
                if r.get("cr"):
                    binding["catalog_ref"] = r["cr"]
                if binding:
                    obj_props["binding"] = binding
                _add_node(obj_iri, NodeType.OBJECT.value, obj_label, obj_props)

                # Table 节点(承接 Object)
                tbl_name = table_iri.replace(ADH_NS + "table:", "")
                tlabel = (r.get("tableLabel") or "").strip() or tbl_name
                _add_node(table_iri, NodeType.TABLE.value, tlabel, {"label": tlabel})
                bound_tables[table_iri] = tbl_name
                _add_edge(obj_iri, table_iri, RelationType.BOUND_TO.value, binding)

                # Column 缓存 (Table -> Column), 每张表限量, 最后统一入图
                col_iri = r.get("col", "")
                if col_iri and cols_per_table.get(table_iri, 0) < MAX_COLS_PER_TABLE:
                    cols_per_table[table_iri] = cols_per_table.get(table_iri, 0) + 1
                    pending_columns.append(
                        (table_iri, col_iri,
                         (r.get("colLabel") or "").strip() or col_iri.replace(ADH_NS, ""),
                         r.get("dataType") or "")
                    )
        except Exception as e:
            logger.warning("Lineage object/table/column query failed: %s", e)

        # 2) 派生 Table -> DataSource(catalog):从元数据关联 datasource_id
        #    先于列入图, 确保血缘骨干链路优先保留。
        if bound_tables:
            try:
                ds_map = self._resolve_table_datasources(list(bound_tables.values()))
            except Exception as e:
                logger.warning("Lineage datasource resolution failed: %s", e)
                ds_map = {}
            for table_iri, tbl_name in bound_tables.items():
                info = ds_map.get(tbl_name)
                if not info:
                    continue
                ds_iri = f"{ADH_NS}datasource:{info['datasource_id']}"
                _add_node(ds_iri, NodeType.DATASOURCE.value, info.get("name", ""), {
                    "label": info.get("name", ""),
                    "db_type": info.get("db_type", ""),
                    "catalog_ref": info.get("catalog_ref", ""),
                })
                _add_edge(table_iri, ds_iri, RelationType.BELONGS_TO.value, {
                    "catalog_ref": info.get("catalog_ref", ""),
                })

        # 3) 按剩余预算入图列叶子节点: 保证本视图 nodes <= limit 且边不悬空
        #    (get_graph_data 会 nodes[:limit]/edges[:limit*2] 独立截断)
        budget = max(0, limit - len(nodes))
        col_seen: set[str] = set()
        kept_columns: List[tuple] = []
        for tiri, cir, clabel, dtype in pending_columns:
            if cir in col_seen:
                continue
            if len(kept_columns) >= budget:
                break
            col_seen.add(cir)
            kept_columns.append((tiri, cir, clabel, dtype))
        for table_iri, col_iri, clabel, dtype in kept_columns:
            cprops: Dict[str, Any] = {"label": clabel}
            if dtype:
                cprops["data_type"] = dtype
            _add_node(col_iri, NodeType.COLUMN.value, clabel, cprops)
            _add_edge(table_iri, col_iri, RelationType.HAS_COLUMN.value)

        return nodes, edges

    def _resolve_table_datasources(
        self, table_names: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        """按物理表名反查其数据源(含 catalog 引用),供血缘 Table->DataSource 边使用.

        返回 {table_name: {datasource_id, name, db_type, catalog_ref}}。
        best-effort:缺列/异常时降级为仅 datasource_id。
        """
        if not table_names:
            return {}
        from backend.common.db.metadata_db import get_metadata_conn
        conn = get_metadata_conn()
        result: Dict[str, Dict[str, Any]] = {}
        try:
            with conn.cursor() as cur:
                fmt = ",".join(["%s"] * len(table_names))
                cur.execute(
                    f"""
                    SELECT ti.table_name, ti.datasource_id, c.catalog_name,
                           ti.size_class, d.name AS ds_name, d.db_type
                    FROM adh_table_info ti
                    LEFT JOIN adh_datasources d ON d.id = ti.datasource_id
                    LEFT JOIN adh_catalogs c ON c.id = ti.catalog_id
                    WHERE ti.table_name IN ({fmt}) AND ti.is_active = 1
                    """,
                    table_names,
                )
                for row in cur.fetchall():
                    tname = row.get("table_name")
                    if not tname:
                        continue
                    result[tname] = {
                        "datasource_id": row.get("datasource_id") or 0,
                        "name": row.get("ds_name") or f"ds:{row.get('datasource_id')}",
                        "db_type": row.get("db_type") or "",
                        "catalog_ref": row.get("catalog_name") or "",
                    }
        except Exception as e:
            logger.warning("Failed to resolve table datasources: %s", e)
        finally:
            conn.close()
        return result

    def _get_stats(self, datasource_id: int = 0) -> GraphStats:
        """获取图谱统计."""
        try:
            graph = self._store.graph_uri(datasource_id)
            triple_count = self._client.count_triples(graph)

            sparql = f"""
                {SPARQL_PREFIXES}
                SELECT ?type (COUNT(?s) as ?cnt) WHERE {{
                    GRAPH <{graph}> {{
                        ?s a ?type .
                    }}
                }}
                GROUP BY ?type
            """
            type_counts = self._client.query(sparql)
            labels = []
            total_nodes = 0
            for r in type_counts:
                t = r.get("type", "").replace(ADH_NS, "")
                labels.append(t)
                total_nodes += int(r.get("cnt", 0))

            return GraphStats(
                node_count=total_nodes,
                relationship_count=triple_count - total_nodes,  # rough estimate
                labels=labels,
                connected=True,
            )
        except Exception as e:
            logger.error("Failed to get stats: %s", e)
            return GraphStats(connected=False)

    def get_node_detail(self, node_iri: str, datasource_id: int = 0) -> Optional[NodeDetailResponse]:
        """获取节点详情."""
        try:
            graph = self._store.graph_uri(datasource_id)

            sparql = f"""
                {SPARQL_PREFIXES}
                SELECT ?p ?o WHERE {{
                    <{node_iri}> ?p ?o .
                }}
                LIMIT 100
            """
            results = self._client.query(sparql)
            if not results:
                return None

            properties = {}
            node_type = "Unknown"
            label = ""
            for r in results:
                pred = r.get("p", "")
                obj = r.get("o", "")
                if pred == "http://www.w3.org/1999/02/22-rdf-syntax-ns#type":
                    node_type = obj.replace(ADH_NS, "")
                elif pred == "http://www.w3.org/2000/01/rdf-schema#label":
                    label = obj
                else:
                    properties[pred.replace(ADH_NS, "adh:")] = obj

            node = self._to_graph_node(node_iri, node_type, label, properties)

            # Get related nodes
            related_sparql = f"""
                {SPARQL_PREFIXES}
                SELECT ?rel ?other ?otherType ?otherLabel WHERE {{
                    {{ <{node_iri}> ?rel ?other . }}
                    UNION
                    {{ ?other ?rel <{node_iri}> . }}
                    ?other a ?otherType .
                    OPTIONAL {{ ?other rdfs:label ?otherLabel }}
                }}
                LIMIT 50
            """
            related = self._client.query(related_sparql)
            related_nodes = []
            relations = []
            seen = set()

            for r in related:
                other_iri = r.get("other", "")
                if other_iri not in seen:
                    seen.add(other_iri)
                    other_type = r.get("otherType", "").replace(ADH_NS, "")
                    other_label = r.get("otherLabel", "") if r.get("otherLabel") else ""
                    related_nodes.append(self._to_graph_node(other_iri, other_type, other_label, {
                        "label": other_label,
                    }))
                    rel_type = r.get("rel", "").replace(ADH_NS, "")
                    relations.append(self._to_graph_edge(node_iri, other_iri, rel_type))

            return NodeDetailResponse(
                node=node,
                related_nodes=related_nodes,
                relations=relations,
            )

        except Exception as e:
            logger.error("Failed to get node detail: %s", e)
            return None

    def create_node(
        self, node_type: NodeType, properties: Dict[str, Any],
        datasource_id: int = 0
    ) -> Optional[GraphNode]:
        """创建节点."""
        try:
            name = properties.get("name", properties.get("label", "unnamed"))
            comment = properties.get("comment", "")

            if node_type == NodeType.TABLE:
                self._store.create_table_node(name, comment=comment,
                                              business_desc=properties.get("business_desc", ""),
                                              datasource_id=datasource_id)
            elif node_type == NodeType.COLUMN:
                table = properties.get("table_name", "")
                self._store.create_column_node(table, name,
                                               data_type=properties.get("data_type", ""),
                                               comment=comment,
                                               datasource_id=datasource_id)
            elif node_type == NodeType.TERM:
                self._store.create_term_node(name_cn=name,
                                             description=properties.get("description", ""),
                                             datasource_id=datasource_id)
            elif node_type == NodeType.METRIC:
                self._store.create_metric_node(name, description=comment,
                                               datasource_id=datasource_id)
            else:
                logger.warning("Unsupported node type for creation: %s", node_type)
                return None

            return GraphNode(
                id=f"adh:{node_type.value.lower()}:{name}",
                label=node_type.value,
                properties=properties,
            )

        except Exception as e:
            logger.error("Failed to create node: %s", e)
            return None

    def update_node(
        self, node_iri: str, properties: Dict[str, Any],
        datasource_id: int = 0
    ) -> bool:
        """更新节点属性."""
        try:
            graph = self._store.graph_uri(datasource_id)

            # Delete old property values and insert new ones
            for key, value in properties.items():
                pred_iri = f"{ADH_NS}{key}" if not key.startswith("http") else key
                self._client.update(f"""
                    DELETE {{ GRAPH <{graph}> {{ <{node_iri}> <{pred_iri}> ?old }} }}
                    WHERE {{ GRAPH <{graph}> {{ <{node_iri}> <{pred_iri}> ?old }} }}
                """)
                self._client.update(f"""
                    INSERT DATA {{
                        GRAPH <{graph}> {{
                            <{node_iri}> <{pred_iri}> "{value}" .
                        }}
                    }}
                """)
            return True

        except Exception as e:
            logger.error("Failed to update node: %s", e)
            return False

    def delete_node(self, node_iri: str, datasource_id: int = 0) -> bool:
        """删除节点."""
        try:
            graph = self._store.graph_uri(datasource_id)
            self._client.update(f"""
                DELETE {{
                    GRAPH <{graph}> {{ <{node_iri}> ?p ?o }}
                }}
                WHERE {{
                    GRAPH <{graph}> {{ <{node_iri}> ?p ?o }}
                }}
            """)
            # Also delete triples where this node is the object
            self._client.update(f"""
                DELETE {{
                    GRAPH <{graph}> {{ ?s ?p <{node_iri}> }}
                }}
                WHERE {{
                    GRAPH <{graph}> {{ ?s ?p <{node_iri}> }}
                }}
            """)
            return True

        except Exception as e:
            logger.error("Failed to delete node: %s", e)
            return False

    def create_relation(
        self,
        source_iri: str,
        target_iri: str,
        relation_type: str,
        properties: Optional[Dict[str, Any]] = None,
        datasource_id: int = 0,
    ) -> Optional[GraphEdge]:
        """创建关系."""
        try:
            graph = self._store.graph_uri(datasource_id)
            pred_iri = f"{ADH_NS}{relation_type}" if not relation_type.startswith("http") else relation_type

            self._client.update(f"""
                INSERT DATA {{
                    GRAPH <{graph}> {{
                        <{source_iri}> <{pred_iri}> <{target_iri}> .
                    }}
                }}
            """)

            return GraphEdge(
                id=f"{self._iri_to_node_id(source_iri)}-{relation_type}-{self._iri_to_node_id(target_iri)}",
                source=self._iri_to_node_id(source_iri),
                target=self._iri_to_node_id(target_iri),
                type=relation_type,
                properties=properties or {},
            )

        except Exception as e:
            logger.error("Failed to create relation: %s", e)
            return None

    def delete_relation(
        self, source_iri: str, target_iri: str, relation_type: str,
        datasource_id: int = 0
    ) -> bool:
        """删除关系."""
        try:
            graph = self._store.graph_uri(datasource_id)
            pred_iri = f"{ADH_NS}{relation_type}" if not relation_type.startswith("http") else relation_type

            self._client.update(f"""
                DELETE {{
                    GRAPH <{graph}> {{ <{source_iri}> <{pred_iri}> <{target_iri}> }}
                }}
                WHERE {{
                    GRAPH <{graph}> {{ <{source_iri}> <{pred_iri}> <{target_iri}> }}
                }}
            """)
            return True

        except Exception as e:
            logger.error("Failed to delete relation: %s", e)
            return False

    def sync_from_metadata(self, datasource_id: int = 0, kind: str = "") -> SyncResponse:
        """从元数据同步到 Oxigraph. kind: source/business/system，决定本体对象图归属。"""
        try:
            result = self.builder.build_from_metadata(datasource_id, kind)

            if result.get("success"):
                return SyncResponse(
                    success=True,
                    tables=result.get("tables", 0),
                    columns=result.get("columns", 0),
                    terms=result.get("terms", 0),
                    metrics=result.get("metrics", 0),
                    dimensions=result.get("dimensions", 0),
                    datasets=result.get("datasets", 0),
                    relations=result.get("joins", 0),
                    message=(
                        f"图谱构建完成：{result.get('tables', 0)} 表、"
                        f"{result.get('columns', 0)} 字段、"
                        f"{result.get('terms', 0)} 术语、"
                        f"{result.get('metrics', 0)} 指标、"
                        f"{result.get('datasets', 0)} 数据集、"
                        f"{result.get('joins', 0)} 关系"
                    )
                )
            else:
                return SyncResponse(
                    success=False,
                    message=result.get("error", "同步失败")
                )

        except Exception as e:
            logger.error("Sync failed: %s", e)
            return SyncResponse(
                success=False,
                message=str(e)
            )

    def search_nodes(
        self,
        query: str,
        node_types: Optional[List[NodeType]] = None,
        limit: int = 20,
        datasource_id: int = 0,
    ) -> List[GraphNode]:
        """搜索节点."""
        try:
            graph = self._store.graph_uri(datasource_id)
            query_escaped = query.replace("\\", "\\\\").replace('"', '\\"')

            type_filter = ""
            if node_types:
                type_iris = " ".join([f"adh:{t.value}" for t in node_types])
                type_filter = f"FILTER(?type IN ({type_iris}))"

            sparql = f"""
                {SPARQL_PREFIXES}
                SELECT ?iri ?type ?label ?comment WHERE {{
                    GRAPH <{graph}> {{
                        ?iri a ?type ;
                            rdfs:label ?label .
                        {type_filter}
                        OPTIONAL {{ ?iri adh:comment ?comment }}
                        FILTER(CONTAINS(LCASE(?label), "{query_escaped.lower()}")
                               || CONTAINS(LCASE(STR(?iri)), "{query_escaped.lower()}"))
                    }}
                }}
                LIMIT {limit}
            """
            results = self._client.query(sparql)
            nodes = []
            for r in results:
                iri = r.get("iri", "")
                ntype = r.get("type", "").replace(ADH_NS, "")
                label = r.get("label", "")
                comment = r.get("comment", "") if r.get("comment") else ""
                nodes.append(self._to_graph_node(iri, ntype, label, {
                    "label": label,
                    "comment": comment,
                }))

            return nodes

        except Exception as e:
            logger.error("Search failed: %s", e)
            return []
