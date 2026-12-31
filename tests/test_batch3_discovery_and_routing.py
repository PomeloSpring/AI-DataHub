"""批次三契约：key_map 全链、站点 model_id 隔离、遍历图域/how_to/预算、发现契约与术语/metadata。"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.common.rdf import ontology_to_rdf as o2r
from backend.common.rdf.namespaces import ADH_NS
from backend.core import site_service
from backend.modules.catalog.services import catalog_service
from backend.modules.catalog.services import ontology_service as osvc
from backend.modules.mind.execution import resource_guard as rg
from backend.modules.mind.execution.sdk_tools import catalog_tools as ct
from backend.modules.mind.execution.sdk_tools import ontology_tools as ot
from backend.modules.mind.execution.sdk_tools import semantic_tools as st
from backend.modules.mind.rag import qmind_retriever as qr
from backend.semantics import planner as planner_mod
from backend.semantics.graph_rag import link_graph as lg


def _payload(res):
    assert isinstance(res, dict) and res.get("content"), res
    return json.loads(res["content"][0]["text"])


def _make_ctx(allowed=(), standard=(), extra=None):
    pol = SimpleNamespace(allowed=set(allowed), standard=set(standard), selection={})
    rt = SimpleNamespace(policy=pol)
    ex = {"secure_runtime": rt}
    ex.update(extra or {})
    return SimpleNamespace(datasource_id=7, user_id=1, username="u", user_role="analyst",
                           workspace_id=1, extra=ex)


# ── 1. key_map 校验 / RDF / planner 不进 SQL JOIN ─────────────────────


class TestKeyMapContract:
    def _doc(self, link):
        return {
            "domain": "测试",
            "objects": [
                {"key": "app_usage_event", "properties": [{"name": "应用用户账号"}, {"name": "应用编码"}],
                 "links": [link]},
                {"key": "user", "properties": [{"name": "工号"}, {"name": "账户编码"}]},
            ],
        }

    def test_validate_key_map_ok_and_mutual_exclusion(self):
        ok_link = {"target": "user", "type": "maps_to", "join": "",
                   "key_map": [{"from_prop": "应用用户账号", "to_prop": "工号"},
                               {"from_prop": "应用用户账号", "to_prop": "账户编码"}]}
        assert osvc.validate_doc_formats(self._doc(ok_link)) == []

        bad_join = dict(ok_link, join="a.user_code = b.user_code")
        errs = osvc.validate_doc_formats(self._doc(bad_join))
        assert any("key_map" in e and "join" in e for e in errs)

        bad_from = dict(ok_link, key_map=[{"from_prop": "不存在属性", "to_prop": "工号"}])
        assert any("key_map" in e for e in osvc.validate_doc_formats(self._doc(bad_from)))

        bad_to = dict(ok_link, key_map=[{"from_prop": "应用用户账号", "to_prop": "不存在目标"}])
        assert any("key_map" in e for e in osvc.validate_doc_formats(self._doc(bad_to)))

        # 跨模型 target 不在本 doc：只校验 from_prop，不硬阻断跨模型 to_prop
        cross = dict(ok_link, target="external_user")
        assert osvc.validate_doc_formats(self._doc(cross)) == []

    def test_time_mode_validate(self):
        doc = self._doc({})
        doc["objects"][0]["time_mode"] = "snapshot"
        assert osvc.validate_doc_formats(doc) == []
        doc["objects"][0]["time_mode"] = "wrong"
        assert any("time_mode" in e for e in osvc.validate_doc_formats(doc))

    def test_rdf_emit_keymap_spec_and_join_empty(self):
        lines = []
        o2r._emit_link_instance(lines, o2r._class_iri("app_usage_event"), "app_usage_event", {
            "target": "user", "type": "belongs_to",
            "join": "a.user_code = b.user_code",
            "key_map": [{"from_prop": "应用用户账号", "to_prop": "工号"}],
        })
        text = "\n".join(lines)
        assert "adh:keyMapSpec" in text and "应用用户账号" in text
        assert 'adh:joinExpr ""^^xsd:string' in text

    def test_load_network_reads_keymap_and_load_link_graph_join_empty(self, monkeypatch):
        class FakeSparql:
            def query(self, sparql):
                if "keyMapSpec" in sparql:
                    return [{
                        "f": f"{ADH_NS}obj:app_usage_event", "t": f"{ADH_NS}obj:user",
                        "ty": "belongs_to", "c": "N:1", "j": "",
                        "km": json.dumps([{"from_prop": "应用用户账号", "to_prop": "工号"}]),
                    }, {
                        "f": f"{ADH_NS}obj:app_usage_event", "t": f"{ADH_NS}obj:company",
                        "ty": "references", "c": "N:1", "j": "a.company_id = b.id", "km": "",
                    }]
                if "rdfs:label" in sparql or "?s <http://www.w3.org/2000/01/rdf-schema#label>" in sparql:
                    return [{"s": f"{ADH_NS}obj:app_usage_event", "o": "应用使用事件"},
                            {"s": f"{ADH_NS}obj:user", "o": "用户"}]
                return []

        monkeypatch.setattr(lg, "_client", lambda: FakeSparql())
        net = lg.load_network([f"{ADH_NS}ds:0"])
        km_edges = net["edges"]["app_usage_event"]
        km_edge = next(e for e in km_edges if e["target"] == "user")
        assert km_edge["relation_kind"] == "key_map" and km_edge["join_registered"] is False
        assert km_edge["key_map"][0]["to_prop"] == "工号"
        sql_edge = next(e for e in km_edges if e["target"] == "company")
        assert sql_edge["relation_kind"] == "sql_join"

        # load_link_graph 只读 adh:joinExpr（key_map 边 joinExpr=""）→ planner 不可编译
        class FakeSparql2:
            def query(self, sparql):
                if "adh:Link" in sparql:
                    return [{"f": f"{ADH_NS}obj:app_usage_event", "t": f"{ADH_NS}obj:user", "j": ""}]
                return []

        monkeypatch.setattr(lg, "_client", lambda: FakeSparql2())
        lg_graph = lg.load_link_graph()
        assert planner_mod._join_is_usable("") is False
        for tgt, j in lg_graph.get("edges", {}).get("app_usage_event", []):
            assert not planner_mod._join_is_usable(j)


# ── 2. traverse_business_network 图域隔离、三态 how_to、预算排序 ──────


class TestTraverseNetworkContract:
    def test_business_uris_never_include_system_unless_explicit(self):
        from backend.semantics.graph_rag.oxigraph_store import SYSTEM_DATASOURCE_ID
        sys_uri = f"{ADH_NS}ds:{SYSTEM_DATASOURCE_ID}"
        assert sys_uri not in st._business_graph_uris(True, False)
        assert sys_uri not in st._business_graph_uris(True)  # 默认 include_system=False
        assert sys_uri in st._business_graph_uris(True, True)

    def test_traverse_default_excludes_system_and_how_to_by_permission(self, monkeypatch):
        captured_uris = []
        fake_net = {
            "resolved": [{"object_key": "app_usage_event", "display_name": "使用事件"}],
            "unresolved": [],
            "nodes": [{"object_key": "app_usage_event", "hop": 0}, {"object_key": "user", "hop": 1}],
            "edges": [
                {"source": "app_usage_event", "target": "user", "relation_kind": "semantic_only", "join_registered": False},
                {"source": "app_usage_event", "target": "user", "relation_kind": "key_map", "join_registered": False,
                 "key_map": [{"from_prop": "应用用户账号", "to_prop": "工号"}]},
                {"source": "app_usage_event", "target": "order", "relation_kind": "sql_join", "join_registered": True},
            ],
            "paths": [], "coverage": {},
        }

        def _fake_traverse(objects, *, max_hops=2, graph_uris=None, **kw):
            captured_uris.append(list(graph_uris or []))
            return json.loads(json.dumps(fake_net))

        def _real_traverse_wrapper(objects, max_hops, ss, inc=False):
            out = _fake_traverse(objects, max_hops=max_hops,
                                 graph_uris=st._business_graph_uris(ss, inc))
            out["network_resolution"] = "ok"
            return out

        monkeypatch.setattr(st, "_resolve_network", _real_traverse_wrapper)

        from backend.modules.mind.execution.sdk_tools import context as ctx_mod

        # 1) system_scope 会话 + 未授权 export_query_file + 无 bash：默认不含系统图，how_to 不承诺未授权通道
        ctx1 = _make_ctx(allowed={"mcp__datahub_semantic__run_semantic_query"},
                         standard={"mcp__datahub_semantic__run_semantic_query"},
                         extra={"chat_mode": "rigorous"})
        tok = ctx_mod.set_execution_context(ctx1)
        try:
            r1 = _payload(asyncio.run(st.traverse_business_network({"object": "app_usage_event"})))
        finally:
            ctx_mod._context_var.reset(tok)
        assert captured_uris and all(f"{ADH_NS}ds:-1" not in u for u in captured_uris[0])
        assert r1.get("scope") == "business" and r1.get("edges_total") == 3
        kinds = [e["relation_kind"] for e in r1["edges"]]
        assert kinds == sorted(kinds, key=lambda k: {"sql_join": 0, "key_map": 1, "semantic_only": 2}[k])
        km_how = next(e["how_to"] for e in r1["edges"] if e["relation_kind"] == "key_map")
        assert "export_query_file" not in km_how and "adh_semantic" not in km_how

        # 2) 授权 bash + run_semantic_query + export_query_file → how_to 给沙箱脚本与落盘；include_system=True 并 ds:-1
        ctx2 = _make_ctx(allowed={"mcp__datahub_semantic__run_semantic_query", "mcp__datahub_query__export_query_file"},
                         standard={"bash"},
                         extra={"chat_mode": "explore"})
        tok = ctx_mod.set_execution_context(ctx2)
        try:
            r2 = _payload(asyncio.run(st.traverse_business_network({"object": "app_usage_event", "include_system": True})))
        finally:
            ctx_mod._context_var.reset(tok)
        assert r2.get("scope") == "business+system"
        assert any(f"{ADH_NS}ds:-1" in u for u in captured_uris[-1])
        km_how2 = next(e["how_to"] for e in r2["edges"] if e["relation_kind"] == "key_map")
        assert "adh_semantic" in km_how2 and "export_query_file" in km_how2
        assert "execute_sql" not in km_how2

    def test_fit_network_result_edges_budget_marks_truncated(self, monkeypatch):
        monkeypatch.setattr(st, "_MAX_NETWORK_FLOW_ITEMS", 6)
        edges = [{"source": "a", "target": f"b{i}", "how_to": "x" * 400, "relation_kind": "key_map"} for i in range(40)]
        res = {"edges": edges, "nodes": [{"object_key": "a"}], "edges_total": 40}
        fitted = st.fit_network_result(res, budget=3000)
        assert fitted["edges_total"] == 40 and fitted["edges_returned"] < 40
        assert fitted["truncated"] is True and fitted["edges_truncated"] is True


# ── 3. 站点对象路由 model_id 隔离与撞 key fail-loud ────────────────────


class TestSiteModelIsolation:
    def _fake_conn(self, binding_rows, obj_rows=None, deploy_rows=None):
        class Cur:
            def __init__(self):
                self.last_sql = ""

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                self.last_sql = sql
                self._last_params = params

            def fetchall(self):
                if "adh_ontology_objects o" in self.last_sql and "DISTINCT o.model_id" in self.last_sql:
                    return obj_rows or []
                if "FROM adh_ontology_bindings" in self.last_sql:
                    return binding_rows
                if "adh_ontology_models" in self.last_sql:
                    return deploy_rows or []
                return []

        class Conn:
            def cursor(self):
                return Cur()

            def close(self):
                pass

        return lambda: Conn()

    def test_object_site_target_ids_filters_by_model_id(self, monkeypatch):
        rows = [
            {"model_id": 10, "object_key": "user", "datasource_id": 101},
            {"model_id": 20, "object_key": "user", "datasource_id": 202},
        ]
        monkeypatch.setattr(site_service, "get_metadata_conn", self._fake_conn(rows))
        monkeypatch.setattr(site_service, "datasource_name_id_map", lambda: {})
        monkeypatch.setattr(site_service, "site_of_model_target", lambda mid, code: "")
        assert site_service.object_site_target_ids("user", "cn", [101, 202]) == {101, 202}
        assert site_service.object_site_target_ids("user", "cn", [101, 202], model_id=10) == {101}
        assert site_service.object_site_target_ids("user", "cn", [101, 202], model_id=20) == {202}

    def test_object_site_target_ids_model_without_binding_still_uses_deploy_sites(self, monkeypatch):
        monkeypatch.setattr(site_service, "get_metadata_conn", self._fake_conn([]))
        monkeypatch.setattr(site_service, "datasource_name_id_map", lambda: {"prd-cn": 101})
        monkeypatch.setattr(site_service, "site_of_model_target", lambda mid, code: "prd-cn" if mid == 10 else "")
        assert site_service.object_site_target_ids("user", "cn", [101], model_id=10) == {101}

    def test_resolve_site_collision_fail_loud_lists_models_or_single_model_unique(self, monkeypatch):
        monkeypatch.setattr(site_service, "normalize_site_ref", lambda s: "cn")
        monkeypatch.setattr(site_service, "get_site", lambda code: {"display_name": "中国", "site_code": "cn", "is_aggregate": 0})
        monkeypatch.setattr(site_service, "datasources_of_site",
                            lambda code, ids: [{"id": 101, "name": "prd-cn"}, {"id": 202, "name": "crm-mysql"}])
        by_model = {
            10: {"model_id": 10, "model_name": "联耀业务本体", "target_ids": {101}},
            20: {"model_id": 20, "model_name": "CRM草稿本体", "target_ids": {202}},
        }
        monkeypatch.setattr(site_service, "_object_active_targets_by_model", lambda o, c, cands: by_model)
        with pytest.raises(site_service.SiteError) as ei:
            site_service.resolve_site_to_source("中国", [101, 202], object_key="user")
        msg = str(ei.value)
        assert "联耀业务本体" in msg and "CRM草稿本体" in msg and "prd-cn" in msg and "crm-mysql" in msg

        # 两个模型虽然都 active 且都有 user，但在该站目标源相同 → 唯一源可直接返回
        by_model_same = {
            10: {"model_id": 10, "model_name": "联耀业务本体", "target_ids": {101}},
            20: {"model_id": 20, "model_name": "另一本体", "target_ids": {101}},
        }
        monkeypatch.setattr(site_service, "_object_active_targets_by_model", lambda o, c, cands: by_model_same)
        monkeypatch.setattr(site_service, "site_of_model_target", lambda mid, code: "prd-cn")
        assert site_service.resolve_site_to_source("中国", [101, 202], object_key="user") == 101

    def test_resource_guard_passes_object_key_to_site_resolution(self, monkeypatch):
        seen = {}

        def _fake_resolve(site_ref, available, model_id=0, object_key=""):
            seen.update(site_ref=site_ref, model_id=model_id, object_key=object_key)
            return 101

        monkeypatch.setattr(site_service, "resolve_site_to_source", _fake_resolve)
        rg._resolve_site_arg("中国", [101], model_id=10, object_key="user")
        assert seen == {"site_ref": "中国", "model_id": 10, "object_key": "user"}


# ── 4. knowledge_search scope/include_details/包络 + get_metrics 文案 ──


class TestKnowledgeSearchContract:
    def test_scope_semantic_filters_external_and_zero_hit_no_fallback(self, monkeypatch):
        raw_result = {
            "rag_source": "qmind_hit", "count": 2, "chunks_total": 2,
            "chunks": [
                {"title": "本体A", "knowledge_base": "语义库", "content": "平台同步", "corpus_origin": "platform_synced"},
                {"title": "FAQ", "knowledge_base": "产品FAQ", "content": "外部问答", "corpus_origin": "external_faq"},
            ],
            "citations": [{"title": "本体A", "knowledge_base": "语义库"}, {"title": "FAQ", "knowledge_base": "产品FAQ"}],
        }
        import backend.modules.mind.rag.knowledge_retriever as kr_mod
        monkeypatch.setattr(kr_mod, "knowledge_retrieve", lambda *a, **k: json.loads(json.dumps(raw_result)))
        # 避免真实增强链查 DB/图：把增强链函数替换为透传并附状态机样例
        monkeypatch.setattr(st, "_attach_routes", lambda r: {**r, "routes": [{"object_key": "user", "steps": ["长"]}]})
        monkeypatch.setattr(st, "_attach_dict_candidates", lambda r, q, ds: r)
        monkeypatch.setattr(st, "_attach_graph_relations", lambda r: r)
        monkeypatch.setattr(st, "_attach_paths", lambda r, keywords=None: r)
        monkeypatch.setattr(st, "_attach_state_machines",
                           lambda r, keywords=None: {**r, "state_machines": [{"object_key": "user", "property": "状态", "states": [1, 2], "transitions": [{"from": 1, "to": 2}]}]})
        monkeypatch.setattr(st, "_attach_edge_cases",
                           lambda r, keywords=None: {**r, "edge_cases": [{"object_key": "user", "name": "边界1", "situation": "长文本"}]})

        out = st._retrieve_and_enrich("用户", 0, [1], False, scope="semantic")
        assert out["count"] == 1 and out["filtered_external_count"] == 1
        assert all(c["corpus_origin"] == "platform_synced" for c in out["chunks"])
        assert out["scope_applied"] == "semantic"

        shaped = st._shape_knowledge_details(out, include_details=False)
        assert set(shaped["details_omitted"]) == {"state_machines", "routes", "edge_cases"}
        assert "transitions" not in shaped["state_machines"][0]
        assert "steps" not in shaped["routes"][0]
        assert "situation" not in shaped["edge_cases"][0]

        full = st._shape_knowledge_details(out, include_details=True)
        assert full["details_omitted"] == [] and "transitions" in full["state_machines"][0]

        # 平台同步零命中：不回退外部 FAQ
        monkeypatch.setattr(kr_mod, "knowledge_retrieve",
                            lambda *a, **k: {**raw_result, "chunks": [raw_result["chunks"][1]], "count": 1})
        out0 = st._retrieve_and_enrich("用户", 0, [1], False, scope="semantic")
        assert out0["count"] == 0 and out0["chunks"] == [] and out0["filtered_external_count"] == 1

    def test_knowledge_search_envelope_single_and_multi(self, monkeypatch):
        ctx = _make_ctx(extra={"bound_knowledge_base_ids": [1]})
        import backend.modules.mind.execution.sdk_tools.context as ctx_mod
        monkeypatch.setattr(ctx_mod, "get_execution_context", lambda: ctx)
        monkeypatch.setattr(rg, "validate_knowledge_binding", lambda ids: None)
        monkeypatch.setattr("backend.observability.record_span", lambda **k: None)

        def _fake_enrich(q, ds_id, bound, ss, scope="all"):
            return {"chunks": [{"title": f"T-{q}", "content": q, "corpus_origin": "platform_synced"}],
                    "count": 1, "chunks_total": 1, "retrieval_ms": 1, "retrieval_source": "qmind_hit",
                    "rag_source": "qmind_hit", "state_machines": [],
                    "scope_applied": scope, "filtered_external_count": 0}

        monkeypatch.setattr(st, "_retrieve_and_enrich", _fake_enrich)
        r_single = _payload(asyncio.run(st.knowledge_search({"question": "用户数口径", "scope": "semantic"})))
        assert "chunks" in r_single and len(r_single["chunks"]) == 1
        assert r_single["scope_applied"] == "semantic"

        r_multi = _payload(asyncio.run(st.knowledge_search({"questions": ["问题一", "问题二"]})))
        assert "chunks" in r_multi and len(r_multi["chunks"]) == 2
        assert len(r_multi["by_question"]) == 2 and len(r_multi["results"]) == 2

        bad = asyncio.run(st.knowledge_search({"question": "q", "scope": "wrong"}))
        assert bad.get("isError") is True

    def test_get_metrics_description_no_keyword_required_contradiction(self):
        spec = next(s for s in st.TOOL_SPECS if s["name"] == "get_metrics")
        desc = spec["description"]
        assert "keyword 必填" not in desc
        ks_spec = next(s for s in st.TOOL_SPECS if s["name"] == "knowledge_search")
        assert "scope" in ks_spec["schema"] and "include_details" in ks_spec["schema"]


# ── 5. search_metadata 驼峰等价与 available_datasources / search_ontology ──


class TestMetadataAndOntologySearch:
    def test_keyword_match_variants_camel_snake(self):
        v1, c1 = catalog_service.keyword_match_variants("userCode")
        assert "user_code" in v1 and c1 == "usercode"
        v2, c2 = catalog_service.keyword_match_variants("user_code")
        assert "userCode" in v2 and c2 == "usercode"

    def test_global_search_uses_multifield_and_compact_sql(self, monkeypatch):
        sqls, params_list = [], []

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                sqls.append(sql)
                params_list.append(list(params or []))

            def fetchall(self):
                return []

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def cursor(self):
                return Cur()

        monkeypatch.setattr(catalog_service, "DBConnection", lambda: Conn())
        catalog_service.global_search("userCode", search_type="table")
        assert sqls
        sql = sqls[0]
        assert "table_business_desc LIKE %s" in sql and "domain_tag LIKE %s" in sql
        assert "REPLACE(table_name, '_', '') LIKE %s" in sql
        assert sql.count("%s") == len(params_list[0])

    def test_search_metadata_aggregates_available_datasources_authorized_only(self, monkeypatch):
        ctx = _make_ctx(extra={"available_datasource_ids": [1, 2]})
        import backend.modules.mind.execution.sdk_tools.context as ctx_mod
        monkeypatch.setattr(ctx_mod, "get_execution_context", lambda: ctx)
        monkeypatch.setattr(ct, "_global_search_with_global",
                           lambda *a: {"tables": [
                               {"table_name": "t_user", "table_comment": "用户表", "datasource_id": 1},
                               {"table_name": "t_user", "table_comment": "用户表", "datasource_id": 2},
                               {"table_name": "t_user", "table_comment": "用户表", "datasource_id": 3},
                           ]})
        monkeypatch.setattr(ct, "_ds_name_map", lambda: {1: "prd-cn", 2: "prd-jp", 3: "secret-ds"})
        monkeypatch.setattr(ct, "_strip_physical_ids", lambda obj, ds_names=None: obj)
        out = _payload(asyncio.run(ct.search_metadata({"query": "userCode"})))
        assert len(out["tables"]) == 1
        row = out["tables"][0]
        assert row["available_datasources"] == ["prd-cn", "prd-jp"]
        assert "datasource_id" not in row and "secret-ds" not in json.dumps(out)

    def test_search_ontology_allows_object_key_without_keyword(self, monkeypatch):
        from backend.modules.catalog.services import ontology_service as osvc_real
        monkeypatch.setattr(osvc_real, "search_objects",
                            lambda kw, datasource_id=0, limit=10: [{
                                "object_key": "user", "display_name": "用户", "model_id": 7,
                                "object": {"key": "user", "properties": []},
                            }])
        monkeypatch.setattr(osvc_real, "get_model", lambda mid: {"id": mid, "json_content": "{}"})
        monkeypatch.setattr(ot, "_dict_metric_names_map", lambda keys: {})
        spec = next(s for s in ot.TOOL_SPECS if s["name"] == "search_ontology")
        # schema 校验不强制 keyword（Optional）
        assert "keyword" not in (spec["schema"].get("required") or [])
        res = _payload(asyncio.run(ot.search_ontology({"object_key": "user"})))
        assert not res.get("error")
        assert any(o.get("object_key") == "user" for o in (res.get("objects") or res.get("results") or res.get("items") or []))
