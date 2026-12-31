"""Oxigraph 关系图读取（工作流 C 共用）：reified adh:Link 关系邻接 + label/altLabel 实体对齐。

图谱投影契约（backend/common/rdf/ontology_to_rdf._emit_link_instance）：
  adh:obj:{key}  adh:linkedTo  adh:obj:{key2}          ← 可遍历边（属性路径用）
  adh:link_{src}_{type}_{tgt}  a adh:Link ;
      adh:linkFrom / adh:linkTo / adh:joinExpr / adh:cardinality / adh:linkType
  类节点带 rdfs:label / skos:altLabel，供"客户 -> customer"实体对齐。

消费方：
  - planner._load_object_links（C1）：run_semantic_query 跨对象 join 链发现；
  - semantic_tools.get_metrics / knowledge_search（C2/C3）：关系上下文展开。

fail-loud：图不可达/查询失败一律抛 RuntimeError（或返回显式降级标注），
不静默回退其他关系源（no-silent-degradation）。
"""
from __future__ import annotations

import logging
import re
from collections import deque

logger = logging.getLogger(__name__)

_RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
_SKOS_ALT = "http://www.w3.org/2004/02/skos/core#altLabel"


def _iri_key(iri) -> str:
    """类 IRI → 对象 key（剥命名空间与 obj: 前缀）；非 obj: IRI 返回空。"""
    s = str(iri or "").strip()
    if not s:
        return ""
    s = s.rstrip(">") if s.startswith("<") else s
    for sep in ("#", "/"):
        if sep in s:
            s = s.rsplit(sep, 1)[-1]
    if ":" not in s:
        return ""          # 无前缀段（如 reified link_ 节点）不作为对象端点
    prefix, _, rest = s.partition(":")
    if prefix != "obj":
        return ""        # 只认对象类节点（table:/col: 等不参与对齐/邻接）
    return rest.strip()


def _ref_key(s: str) -> str:
    """限定名对象引用归一：去空白/分隔符，保留中文（与 planner._ref_key 同口径）。"""
    return re.sub(r"[\s_\-]+", "", str(s or "").strip().lower())


def _client():
    from backend.common.rdf.sparql_client import get_sparql_client
    client = get_sparql_client()
    if not client.health():
        raise RuntimeError("知识图谱(Oxigraph)不可达，关系无法解析（fail-loud，不回退其他关系源）")
    return client


def load_link_graph() -> dict:
    """全量关系图快照：{"edges": {obj_key: [(obj_key, joinExpr)]}, "names": {ref_key: obj_key}}。

    names 覆盖 key/display_name/aliases（label + altLabel 投影），供限定名实体对齐。
    """
    client = _client()
    try:
        # 教训（同 check_alias_drift 历史误报）：三元组在命名图 ds:<id> 里，
        # 必须 GRAPH ?g 全命名图扫描，查默认图必得 0 条。
        labels = client.query(
            f"SELECT ?s ?o WHERE {{ GRAPH ?g {{ ?s <{_RDFS_LABEL}> ?o }} }}") or []
        alts = client.query(
            f"SELECT ?s ?o WHERE {{ GRAPH ?g {{ ?s <{_SKOS_ALT}> ?o }} }}") or []
        # client 默认注入 SPARQL_PREFIXES(adh: <http://ai-datahub.org/ontology/>)
        links = client.query(
            "SELECT ?f ?t ?j WHERE { GRAPH ?g { "
            "?l a adh:Link ; adh:linkFrom ?f ; adh:linkTo ?t ; adh:joinExpr ?j } }") or []
    except Exception as e:  # noqa: BLE001 — 图查询失败必须显式暴露
        logger.error("[link_graph] load_link_graph 失败（fail-loud）: %s", e)
        raise RuntimeError(f"知识图谱查询失败，关系无法解析（fail-loud）: {e}") from e

    names: dict[str, str] = {}
    for row in labels + alts:
        key = _iri_key(row.get("s"))
        if not key:
            continue
        for ref in (key, row.get("o")):
            rk = _ref_key(ref)
            if rk:
                names.setdefault(rk, key)

    edges: dict[str, list[tuple[str, str]]] = {}
    for row in links:
        f_key, t_key = _iri_key(row.get("f")), _iri_key(row.get("t"))
        join = str(row.get("j") or "").strip()
        if f_key and t_key:
            # join 可空：语义关系（站点/产品类等路由索引层）无物理 join 表达式，
            # 仍属图关系（检索/关系上下文用）；planner 只把非空 join 当 SQL 链。
            edges.setdefault(f_key, []).append((t_key, join))
    logger.info("[link_graph] load_link_graph: 对齐名 %d 个, 关系边 %d 条(labels=%d alts=%d links=%d)",
                len(names), sum(len(v) for v in edges.values()),
                len(labels), len(alts), len(links))
    return {"edges": edges, "names": names}


def object_links(keys: list[str] | None = None) -> list[dict]:
    """对象关系上下文（C2/C3）：[{source, target, type, cardinality, join}]（业务名可读）。

    keys 为空 = 全部关系；失败抛 RuntimeError（调用方若容忍降级必须显式标注）。
    """
    client = _client()
    try:
        rows = client.query(
            "SELECT ?f ?t ?ty ?c ?j WHERE { GRAPH ?g { "
            "?l a adh:Link ; adh:linkFrom ?f ; adh:linkTo ?t ; adh:joinExpr ?j . "
            "OPTIONAL { ?l adh:linkType ?ty } "
            "OPTIONAL { ?l adh:cardinality ?c } } }") or []
    except Exception as e:  # noqa: BLE001
        logger.error("[link_graph] object_links 失败（fail-loud）: %s", e)
        raise RuntimeError(f"知识图谱查询失败，关系上下文不可用（fail-loud）: {e}") from e

    wanted = {str(k or "").strip() for k in (keys or []) if str(k or "").strip()}
    out: list[dict] = []
    for row in rows:
        f_key, t_key = _iri_key(row.get("f")), _iri_key(row.get("t"))
        if not f_key or not t_key:
            continue
        if wanted and f_key not in wanted and t_key not in wanted:
            continue
        out.append({
            "source": f_key, "target": t_key,
            "type": str(row.get("ty") or "linked").strip(),
            "cardinality": str(row.get("c") or "").strip(),
            "join": str(row.get("j") or "").strip(),   # 物理 join 表达式仅服务端内部使用
        })
    logger.info("[link_graph] object_links: keys=%s -> %d 条关系", sorted(wanted) or "*", len(out))
    return out


# ── 多跳业务网络（问答侧「结构理解」通道）───────────────────────────────
# 与 object_links 的差别：object_links 只回「与给定 key 相邻的关系」，多跳链路要靠
# 调用方自己拼；这里给一份**可按命名图限定域**的快照 + BFS 遍历/最短路径。
# 域限定是硬要求：业务本体在 ds:0，系统能力本体在 ds:-1（oxigraph_store.graph_target_for_model），
# 全命名图扫描会把系统本体的关系混进业务网络（as-bot-system-waker 域边界）。

def load_network(graph_uris: list[str] | None = None) -> dict:
    """关系网络快照（可按命名图限定域）。

    Args:
        graph_uris: 命名图 IRI 列表；空 = 全命名图（与 load_link_graph 同口径）。

    Returns:
        {"edges": {obj_key: [{target, type, cardinality, join_registered}]},
         "names": {ref_key: obj_key},      # key/业务名/别名 对齐表
         "labels": {obj_key: [业务名, 别名...]}}

    与 load_link_graph 的两点差异（都是本工具的必要能力，不是口径漂移）：
    1. `joinExpr` 改为 OPTIONAL —— 语义型关系（路由索引层）没有物理 join，仍属网络边；
    2. 只回 `join_registered` 布尔，**join 表达式本身留在服务端**（护栏 §7 黑盒）。
    图不可达/查询失败一律抛 RuntimeError（fail-loud，不回退其他关系源）。
    """
    client = _client()
    uris = [str(u).strip() for u in (graph_uris or []) if str(u or "").strip()]
    scope = ("VALUES ?g { " + " ".join(f"<{u}>" for u in uris) + " } ") if uris else ""
    try:
        labels = client.query(
            f"SELECT ?s ?o WHERE {{ {scope}GRAPH ?g {{ ?s <{_RDFS_LABEL}> ?o }} }}") or []
        alts = client.query(
            f"SELECT ?s ?o WHERE {{ {scope}GRAPH ?g {{ ?s <{_SKOS_ALT}> ?o }} }}") or []
        links = client.query(
            "SELECT ?f ?t ?ty ?c ?j ?km WHERE { " + scope + "GRAPH ?g { "
            "?l a adh:Link ; adh:linkFrom ?f ; adh:linkTo ?t . "
            "OPTIONAL { ?l adh:joinExpr ?j } "
            "OPTIONAL { ?l adh:linkType ?ty } "
            "OPTIONAL { ?l adh:cardinality ?c } "
            "OPTIONAL { ?l adh:keyMapSpec ?km } } }") or []
    except Exception as e:  # noqa: BLE001 — 图查询失败必须显式暴露
        logger.error("[link_graph] load_network 失败（fail-loud）: %s", e)
        raise RuntimeError(f"知识图谱查询失败，业务网络无法解析（fail-loud）: {e}") from e

    names: dict[str, str] = {}
    label_map: dict[str, list[str]] = {}
    for row in labels + alts:
        key = _iri_key(row.get("s"))
        if not key:
            continue
        value = str(row.get("o") or "").strip()
        for ref in (key, value):
            rk = _ref_key(ref)
            if rk:
                names.setdefault(rk, key)
        if value:
            bucket = label_map.setdefault(key, [])
            if value not in bucket:
                bucket.append(value)

    import json as _json
    edges: dict[str, list[dict]] = {}
    for row in links:
        f_key, t_key = _iri_key(row.get("f")), _iri_key(row.get("t"))
        if not f_key or not t_key:
            continue
        key_map: list[dict] = []
        raw_km = str(row.get("km") or "").strip()
        if raw_km:
            try:
                parsed = _json.loads(raw_km)
                if isinstance(parsed, list):
                    key_map = [
                        {"from_prop": str(p.get("from_prop") or "").strip(),
                         "to_prop": str(p.get("to_prop") or "").strip()}
                        for p in parsed if isinstance(p, dict)
                        and str(p.get("from_prop") or "").strip() and str(p.get("to_prop") or "").strip()
                    ]
            except (ValueError, TypeError):
                logger.warning("[link_graph] keyMapSpec JSON 解析失败（忽略键对映射，不降级成 SQL join）")
        join_registered = bool(str(row.get("j") or "").strip())
        relation_kind = "key_map" if key_map else ("sql_join" if join_registered else "semantic_only")
        edges.setdefault(f_key, []).append({
            "target": t_key,
            "type": str(row.get("ty") or "linked").strip(),
            "cardinality": str(row.get("c") or "").strip(),
            # 物理 join 表达式只留服务端；对外只说「这条关系登记了可编译的物理关联」
            "join_registered": False if key_map else join_registered,
            "relation_kind": relation_kind,
            **({"key_map": key_map} if key_map else {}),
        })
    logger.info("[link_graph] load_network: graphs=%s 对齐名 %d 个, 关系边 %d 条",
                uris or "*", len(names), sum(len(v) for v in edges.values()))
    return {"edges": edges, "names": names, "labels": label_map}


def traverse_network(starts, *, max_hops: int = 2, max_nodes: int = 60,
                     graph_uris: list[str] | None = None) -> dict:
    """从起点对象做多跳邻接展开 + 起点两两最短路径。

    Args:
        starts: 起点业务名/别名/object key；对齐不上**不改写、不猜**，进 `unresolved`
                并回抛图上真实存在的候选（ontology-modeling §7 宁缺勿错）。
        max_hops: 展开跳数上限（调用方按语义层取数能力封顶）。
        max_nodes: 节点预算；触顶即停并标 `nodes_truncated`（不静默截断）。
        graph_uris: 命名图限定（见 load_network）。

    Returns:
        {"resolved": [...], "unresolved": [...], "nodes": [...], "edges": [...],
         "paths": [...], "coverage": {...}}

    图不可达/查询失败抛 RuntimeError（调用方必须显式报错，不得把空网络说成「没关系」）。
    """
    snapshot = load_network(graph_uris)
    names, edges, labels = snapshot["names"], snapshot["edges"], snapshot["labels"]

    # 邻接按「声明方向 + 遍历方向」双份建：关系是业务事实，遍历需要双向可达
    adj: dict[str, list[dict]] = {}
    for src, rows in edges.items():
        for row in rows:
            tgt = row["target"]
            adj.setdefault(src, []).append({**row, "source": src, "target": tgt, "direction": "out"})
            adj.setdefault(tgt, []).append({**row, "source": tgt, "target": src, "direction": "in"})

    resolved: list[dict] = []
    unresolved: list[dict] = []
    for raw in starts or []:
        text = str(raw or "").strip()
        if not text:
            continue
        key = names.get(_ref_key(text))
        if key:
            resolved.append({"input": text, "object_key": key})
            continue
        needle = _ref_key(text)
        cands = sorted({names[ref] for ref in names if needle and (needle in ref or ref in needle)})
        unresolved.append({
            "input": text,
            "candidates": [{"object_key": k, "name": (labels.get(k) or [k])[0]} for k in cands[:5]],
        })

    node_hop: dict[str, int] = {}
    trees: list[tuple[str, dict, dict]] = []
    truncated = False
    for start in resolved:
        sk = start["object_key"]
        dist: dict[str, int] = {sk: 0}
        parent: dict[str, tuple[str, dict]] = {}
        queue = deque([sk])
        while queue:
            cur = queue.popleft()
            if dist[cur] >= max_hops:
                continue
            for edge in adj.get(cur, []):
                nxt = edge["target"]
                if nxt in dist:
                    continue
                if len(dist) >= max_nodes:
                    truncated = True
                    queue.clear()
                    break
                dist[nxt] = dist[cur] + 1
                parent[nxt] = (cur, edge)
                queue.append(nxt)
        trees.append((sk, dist, parent))
        for key, d in dist.items():
            if key not in node_hop or d < node_hop[key]:
                node_hop[key] = d

    paths: list[dict] = []
    for i in range(len(resolved)):
        for j in range(i + 1, len(resolved)):
            sk, dist, parent = trees[i]
            ok = resolved[j]["object_key"]
            if ok not in dist:
                continue
            hops: list[dict] = []
            cur = ok
            while cur != sk:
                prev, edge = parent[cur]
                hops.append({
                    "from": prev, "to": cur,
                    "type": edge["type"], "cardinality": edge["cardinality"],
                    "join_registered": edge["join_registered"],
                    "relation_kind": edge.get("relation_kind") or (
                        "sql_join" if edge["join_registered"] else "semantic_only"),
                    "direction": edge["direction"],
                })
                cur = prev
            hops.reverse()
            paths.append({"from": sk, "to": ok, "hop_count": len(hops), "hops": hops})

    nodes = [{
        "object_key": key,
        "name": (labels.get(key) or [key])[0],
        "aliases": list((labels.get(key) or [])[1:6]),
        "hop": node_hop[key],
    } for key in sorted(node_hop, key=lambda k: (node_hop[k], k))]

    node_set = set(node_hop)
    _rel_rank = {"sql_join": 0, "key_map": 1, "semantic_only": 2}
    out_edges = []
    for src in sorted(edges):
        if src not in node_set:
            continue
        for row in edges[src]:
            if row["target"] not in node_set:
                continue
            rk = row.get("relation_kind") or ("sql_join" if row["join_registered"] else "semantic_only")
            e = {
                "source": src, "target": row["target"], "type": row["type"],
                "cardinality": row["cardinality"], "join_registered": row["join_registered"],
                "relation_kind": rk,
                "hop": min(node_hop.get(src, 0), node_hop.get(row["target"], 0)),
            }
            if row.get("key_map"):
                e["key_map"] = row["key_map"]
            out_edges.append(e)
    out_edges.sort(key=lambda e: (int(e.get("hop") or 0),
                                  _rel_rank.get(e.get("relation_kind"), 3),
                                  e["source"], e["target"]))

    return {
        "resolved": resolved,
        "unresolved": unresolved,
        "nodes": nodes,
        "edges": out_edges,
        "paths": paths,
        "coverage": {
            "edges_scanned": sum(len(v) for v in edges.values()),
            "objects_scanned": len(set(names.values())),
            "max_hops": max_hops,
            "nodes_returned": len(nodes),
            "nodes_truncated": truncated,
        },
    }
