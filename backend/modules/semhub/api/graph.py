"""Knowledge Graph API — Oxigraph SPARQL query interface."""

import logging
import re
import redis
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from typing import Optional, List

from backend.common.rdf.sparql_client import get_sparql_client
from backend.common.rdf.namespaces import ADH_NS, SPARQL_PREFIXES
from backend.common.config import REDIS_URL
from backend.semantics.graph_rag.oxigraph_store import SYSTEM_DATASOURCE_ID

logger = logging.getLogger(__name__)
router = APIRouter()

# 图谱重建 = clear_graph + 批量写入, 非原子; 租约需覆盖最坏耗时, 避免锁提前过期后并发互踩。
_GRAPH_SYNC_LOCK_TTL = 900


def _acquire_sync_lock(ds: int):
    """取该数据源的图谱重建互斥锁。返回 (client, lock) 或 (None, None) 表示已被占。"""
    client = redis.from_url(REDIS_URL, socket_connect_timeout=2, socket_timeout=2)
    lock = client.lock(f"adh_graph_sync:ds:{ds}", timeout=_GRAPH_SYNC_LOCK_TTL,
                       blocking=False, thread_local=False)
    if not lock.acquire(blocking=False):
        return None, None
    return client, lock


def _effective_ds(datasource_id: int, system_scope: bool) -> int:
    """system_scope=True → 路由到系统域图 ds:-1(AS-BOT), 否则按传入数据源。"""
    return SYSTEM_DATASOURCE_ID if system_scope else datasource_id


class SparqlQuery(BaseModel):
    query: str
    format: Optional[str] = "json"


_QUERY_FORMS = ("SELECT", "ASK")
_GRAPH_FORMS = ("CONSTRUCT", "DESCRIBE")


def _sparql_form(query: str) -> str:
    """判断 SPARQL 语句形态：query(SELECT/ASK) | graph(CONSTRUCT/DESCRIBE) | update(其余)。

    **必须先跳过注释与 PREFIX/BASE 声明**再看首个关键字：
    按 `query.strip().startswith("SELECT")` 判，所有带 PREFIX 的查询都会被误当成 UPDATE，
    被发到 Oxigraph 的 /update 而后直接 400——历史缺陷：控制台自带示例全部以 PREFIX 开头，点了必失败。
    """
    body = "\n".join(
        ln for ln in query.splitlines()
        if not re.match(r"^\s*(#|PREFIX\b|BASE\b)", ln, re.IGNORECASE)
    ).strip()
    if not body:
        raise HTTPException(status_code=400, detail="SPARQL 语句为空（只有注释/PREFIX 声明）")
    kw = body.split(None, 1)[0].upper()
    if kw in _QUERY_FORMS:
        return "query"
    if kw in _GRAPH_FORMS:
        return "graph"
    return "update"


class NodeCreate(BaseModel):
    node_type: str  # e.g. "Table", "Column", "Term"
    properties: dict
    datasource_id: int = 0


class RelationCreate(BaseModel):
    source_iri: str
    target_iri: str
    relation_type: str  # e.g. "join", "mapsTo", "defines"
    datasource_id: int = 0


@router.post("/query")
async def execute_sparql(req: SparqlQuery):
    """执行 SPARQL 查询."""
    try:
        form = _sparql_form(req.query)
        client = get_sparql_client()
        if form == "query":
            results = client.query(req.query)
            return {"records": results, "count": len(results)}
        if form == "graph":
            triples = client.construct(req.query)
            return {"triples": [{"s": str(t[0]), "p": str(t[1]), "o": str(t[2])} for t in triples],
                    "count": len(triples)}
        # UPDATE 语句
        client.update(req.query)
        return {"success": True, "message": "Update executed"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("SPARQL query failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/query")
async def get_graph_visualization(
    graph_type: str = Query("table-relation", description="table-relation | business-knowledge | data-lineage | ontology-overview | unified"),
    datasource_id: int = Query(0, ge=0),
    system_scope: bool = Query(False, description="系统域(AS-BOT): 仅查系统图 ds:-1, 隔离业务本体(test-alb 等)"),
    node_types: Optional[List[str]] = Query(None),
    max_depth: int = Query(2, ge=1, le=5),
    center_node: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    # le 必须 ≥ 前端取图预算：模型聚焦视图传 2000（本模型全图可达 1640 节点）、
    # 「看全业务合并图」传 2600（实测联耀业务合并图全量 2402 节点）。沿用旧上限 1500/2000
    # 会直接 422（图整张空），不是「被截断」而是「拿不到数据」。
    # 上限仍保留，防前端传超大值把 Oxigraph 逐类型 LIMIT 打爆。
    limit: int = Query(200, ge=1, le=3000, description="节点预算上限；模型聚焦视图前端传 2000，全业务合并图传 2600（预算不足时排在 _TYPE_PRIORITY 默认档的行为/规则/场景/任务流会被整类砍掉，图例随之缺项）"),
    include_properties: bool = Query(False, description="统一大图是否平铺属性(Property)明细; 默认否"),
    model_id: Optional[int] = Query(None, ge=1, description="按选中本体模型聚焦: 只回该模型对象+一跳邻居; 留空=全图"),
):
    """获取图谱可视化数据（节点 + 边 + 统计），供前端 React Flow 渲染。"""
    try:
        from backend.modules.semhub.graph.graph_service import GraphService
        from backend.models.graph import GraphType, NodeType

        try:
            gt = GraphType(graph_type)
        except ValueError:
            gt = GraphType.TABLE_RELATION

        nts: Optional[List[NodeType]] = None
        if node_types:
            parsed = []
            for nt in node_types:
                try:
                    parsed.append(NodeType(nt))
                except ValueError:
                    continue
            nts = parsed or None

        service = GraphService()
        return service.get_graph_data(
            graph_type=gt,
            datasource_id=_effective_ds(datasource_id, system_scope),
            node_types=nts,
            max_depth=max_depth,
            center_node=center_node,
            search=search,
            limit=limit,
            include_properties=include_properties,
            model_id=model_id,
        )
    except Exception as e:
        logger.error("Graph visualization query failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/search")
async def search_graph_nodes(
    query: str = Query(..., description="搜索关键词"),
    node_types: Optional[List[str]] = Query(None),
    datasource_id: int = Query(0, ge=0),
    system_scope: bool = Query(False, description="系统域(AS-BOT): 仅搜系统图 ds:-1"),
    limit: int = Query(20, ge=1, le=500),
):
    """按标签搜索图谱节点，返回 GraphNode 列表。"""
    try:
        from backend.modules.semhub.graph.graph_service import GraphService
        from backend.models.graph import NodeType

        nts: Optional[List[NodeType]] = None
        if node_types:
            parsed = []
            for nt in node_types:
                try:
                    parsed.append(NodeType(nt))
                except ValueError:
                    continue
            nts = parsed or None

        service = GraphService()
        return service.search_nodes(
            query=query,
            node_types=nts,
            limit=limit,
            datasource_id=_effective_ds(datasource_id, system_scope),
        )
    except Exception as e:
        logger.error("Graph node search failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/nodes")
async def list_nodes(
    node_type: Optional[str] = None,
    datasource_id: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
):
    """列出节点."""
    try:
        client = get_sparql_client()
        graph = f"{ADH_NS}ds:{datasource_id}"

        if node_type:
            type_iri = f"{ADH_NS}{node_type}"
            sparql = f"""
                {SPARQL_PREFIXES}
                SELECT ?iri ?label ?comment WHERE {{
                    GRAPH <{graph}> {{
                        ?iri a <{type_iri}> ;
                            rdfs:label ?label .
                        OPTIONAL {{ ?iri adh:comment ?comment }}
                    }}
                }}
                LIMIT {limit}
            """
        else:
            sparql = f"""
                {SPARQL_PREFIXES}
                SELECT ?iri ?type ?label ?comment WHERE {{
                    GRAPH <{graph}> {{
                        ?iri a ?type ;
                            rdfs:label ?label .
                        OPTIONAL {{ ?iri adh:comment ?comment }}
                    }}
                }}
                LIMIT {limit}
            """

        results = client.query(sparql)
        nodes = []
        for r in results:
            nodes.append({
                "iri": r.get("iri", ""),
                "type": r.get("type", "").replace(ADH_NS, "") if r.get("type") else (node_type or "Unknown"),
                "label": r.get("label", ""),
                "comment": r.get("comment", "") if r.get("comment") else "",
            })
        return {"nodes": nodes, "count": len(nodes)}
    except Exception as e:
        logger.error("List nodes failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/nodes/{node_iri:path}")
async def get_node(node_iri: str):
    """获取节点详情 (IRI as path param)."""
    try:
        client = get_sparql_client()
        sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?p ?o WHERE {{
                <{node_iri}> ?p ?o .
            }}
            LIMIT 100
        """
        results = client.query(sparql)
        if not results:
            raise HTTPException(status_code=404, detail="Node not found")

        properties = {}
        node_type = "Unknown"
        label = ""
        for r in results:
            pred = r.get("p", "")
            obj = r.get("o", "")
            short_pred = pred.replace(ADH_NS, "adh:")
            if pred == "http://www.w3.org/1999/02/22-rdf-syntax-ns#type":
                node_type = obj.replace(ADH_NS, "")
            elif pred == "http://www.w3.org/2000/01/rdf-schema#label":
                label = obj
            else:
                properties[short_pred] = obj

        return {
            "iri": node_iri,
            "type": node_type,
            "label": label,
            "properties": properties,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Get node failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/nodes/{node_iri:path}/neighbors")
async def get_neighbors(node_iri: str, depth: int = Query(1, ge=1, le=3),
                        datasource_id: int = Query(0, ge=0)):
    """获取邻居节点."""
    try:
        client = get_sparql_client()
        graph = f"{ADH_NS}ds:{datasource_id}"

        # Build property path for depth
        path_expr = f"<{ADH_NS}join>"
        if depth > 1:
            path_expr = f"(<{ADH_NS}join>){{1,{depth}}}"

        sparql = f"""
            {SPARQL_PREFIXES}
            SELECT DISTINCT ?iri ?type ?label ?comment WHERE {{
                GRAPH <{graph}> {{
                    <{node_iri}> {path_expr} ?iri .
                    ?iri a ?type ;
                        rdfs:label ?label .
                    OPTIONAL {{ ?iri adh:comment ?comment }}
                }}
            }}
            LIMIT 50
        """
        results = client.query(sparql)
        neighbors = []
        for r in results:
            neighbors.append({
                "iri": r.get("iri", ""),
                "type": r.get("type", "").replace(ADH_NS, ""),
                "label": r.get("label", ""),
                "comment": r.get("comment", "") if r.get("comment") else "",
            })
        return {"center_iri": node_iri, "depth": depth, "neighbors": neighbors}
    except Exception as e:
        logger.error("Get neighbors failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/nodes")
async def create_node(req: NodeCreate):
    """创建节点."""
    try:
        from backend.semantics.graph_rag.oxigraph_store import OxigraphStore
        store = OxigraphStore()

        name = req.properties.get("name", req.properties.get("label", "unnamed"))
        comment = req.properties.get("comment", "")

        type_lower = req.node_type.lower()
        if type_lower == "table":
            store.create_table_node(name, comment=comment,
                                    business_desc=req.properties.get("business_desc", ""),
                                    datasource_id=req.datasource_id)
        elif type_lower == "column":
            table = req.properties.get("table_name", "")
            store.create_column_node(table, name,
                                     data_type=req.properties.get("data_type", ""),
                                     comment=comment,
                                     datasource_id=req.datasource_id)
        elif type_lower == "term":
            store.create_term_node(name_cn=name,
                                   description=req.properties.get("description", ""),
                                   datasource_id=req.datasource_id)
        elif type_lower == "metric":
            store.create_metric_node(name, description=comment,
                                     datasource_id=req.datasource_id)
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported node type: {req.node_type}")

        return {"success": True, "iri": f"{ADH_NS}{type_lower}:{name}"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Create node failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/relations")
async def create_relation(req: RelationCreate):
    """创建关系."""
    try:
        from backend.semantics.graph_rag.oxigraph_store import OxigraphStore
        store = OxigraphStore()

        rel_lower = req.relation_type.lower()
        if rel_lower == "join":
            # Extract table names from IRIs
            src_table = req.source_iri.split("table:")[-1] if "table:" in req.source_iri else req.source_iri
            tgt_table = req.target_iri.split("table:")[-1] if "table:" in req.target_iri else req.target_iri
            store.create_join_relation(src_table, tgt_table, datasource_id=req.datasource_id)
        elif rel_lower == "maps_to":
            term_name = req.source_iri.split("term:")[-1] if "term:" in req.source_iri else req.source_iri
            col_part = req.target_iri.split("col:")[-1] if "col:" in req.target_iri else req.target_iri
            parts = col_part.split(".", 1)
            table = parts[0] if len(parts) > 1 else ""
            column = parts[1] if len(parts) > 1 else col_part
            store.create_term_mapping(term_name, table, column, datasource_id=req.datasource_id)
        else:
            # Generic triple insertion
            client = get_sparql_client()
            graph = f"{ADH_NS}ds:{req.datasource_id}"
            pred_iri = f"{ADH_NS}{req.relation_type}"
            client.update(f"""
                INSERT DATA {{
                    GRAPH <{graph}> {{
                        <{req.source_iri}> <{pred_iri}> <{req.target_iri}> .
                    }}
                }}
            """)

        return {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Create relation failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/stats")
async def graph_stats(datasource_id: int = Query(0, ge=0)):
    """图统计信息."""
    try:
        client = get_sparql_client()
        graph = f"{ADH_NS}ds:{datasource_id}"

        triple_count = client.count_triples(graph)

        # Count by type
        sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?type (COUNT(?s) as ?cnt) WHERE {{
                GRAPH <{graph}> {{
                    ?s a ?type .
                }}
            }}
            GROUP BY ?type
        """
        type_counts = client.query(sparql)
        labels = []
        for r in type_counts:
            type_val = r.get("type", "").replace(ADH_NS, "")
            labels.append(type_val)

        return {
            "triple_count": triple_count,
            "node_types": labels,
            "connected": client.health(),
        }
    except Exception as e:
        logger.error("Graph stats failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/shortest-path")
async def shortest_path(source_iri: str, target_iri: str,
                        max_depth: int = Query(10),
                        datasource_id: int = Query(0, ge=0)):
    """最短路径 (SPARQL property path)."""
    try:
        client = get_sparql_client()
        graph = f"{ADH_NS}ds:{datasource_id}"

        sparql = f"""
            {SPARQL_PREFIXES}
            SELECT ?iri ?type ?label WHERE {{
                GRAPH <{graph}> {{
                    <{source_iri}> (<{ADH_NS}join>)/(<{ADH_NS}join>)* ?mid .
                    ?mid (<{ADH_NS}join>)/(<{ADH_NS}join>)* ?iri .
                    ?iri a ?type ;
                        rdfs:label ?label .
                }}
            }}
            LIMIT 50
        """
        results = client.query(sparql)
        if not results:
            return {"path": None, "message": "No path found"}

        nodes = []
        seen = set()
        for r in results:
            iri = r.get("iri", "")
            if iri not in seen:
                seen.add(iri)
                nodes.append({
                    "iri": iri,
                    "type": r.get("type", "").replace(ADH_NS, ""),
                    "label": r.get("label", ""),
                })

        return {"path": {"nodes": nodes, "count": len(nodes)}}
    except Exception as e:
        logger.error("Shortest path failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/sync")
async def sync_graph(
    datasource_id: int = Query(0, ge=0),
    system_scope: bool = Query(False, description="系统域(AS-BOT): 重建系统图 ds:-1(仅系统元数据与系统本体模型)"),
    kind: str = Query("", description="本体域 business/system；决定合并哪一类 active 模型入图（源本体已退役）"),
):
    """从元数据重建知识图谱（clear + rebuild）。

    一次性把表/字段/业务术语/指标/JOIN 关系/SQL 模板 materialize 到 Oxigraph，
    供 GraphRAG 检索路线通过 SPARQL 接地。返回构建统计。

    kind 必须显式传：`_merge_ontology_models` 在 kind 为空时按 datasource_id 推断，
    而 ds=0 推不出任何 kind → 会把**全部 active 模型**（业务+系统）塑进 ds:0，
    污染业务聚合图（徽章会变成“滞后 33/17”）。调用方（关系图谱页）按当前模型的
    kind 传值，与写入侧 graph_target_for_model 同一口径。

    并发保护：重建按数据源命名图 clear+write，两个重建同时跑会互相擦除。
    锁不可用(Redis 故障)时**直接报错而不裸跑** —— 宁可不成图，不可把已有图清坏。
    """
    ds = _effective_ds(datasource_id, system_scope)
    kind = (kind or "").strip()
    if kind not in ("", "business", "system"):
        raise HTTPException(status_code=422, detail="kind 只能是 business / system 或留空")
    if system_scope and not kind:
        kind = "system"          # 旧调用只传 system_scope：补上域，不再走“全部模型”分支
    try:
        _client, lock = _acquire_sync_lock(ds)
    except redis.exceptions.RedisError as e:
        logger.error("Graph sync lock unavailable (Redis): %s", e)
        raise HTTPException(
            status_code=503,
            detail=f"图谱生成的互斥锁不可用（Redis 未就绪: {e}），已中止本次重建；请恢复 Redis 后重试。",
        )
    if lock is None:
        raise HTTPException(
            status_code=409,
            detail=f"数据源 {ds} 的图谱正在生成中，请等当前任务完成后再试。",
        )
    try:
        from backend.modules.semhub.graph.graph_service import GraphService
        service = GraphService()
        # sync_from_metadata 是同步阻塞 IO，下放到线程池，避免长时间占住事件循环使整个图服务卡死
        return await run_in_threadpool(service.sync_from_metadata, ds, kind)
    except Exception as e:
        logger.error("Graph sync failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        try:
            lock.release()
        except redis.exceptions.RedisError as e:
            logger.warning("Graph sync lock release failed (will expire in %ss): %s",
                           _GRAPH_SYNC_LOCK_TTL, e)
