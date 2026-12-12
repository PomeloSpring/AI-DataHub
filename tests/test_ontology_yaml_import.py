"""Palantir YAML 导入归一化 + 本体 RDF 入图（可遍历 link + join）。

为什么重写（2026-12-09）：本文件原先 `setup_class` 依赖**仓根 `ontology/` 样例目录**
（`parse_palantir_dir(_ONTOLOGY_DIR, datasource_id=1)`），而该目录不在仓库里 → 13 个用例
在 collect 后全部 error；同时 `test_property_enum_format` 断言 `"1=男" in enum`，但
`_enum_list` 现返回 `{code: label}` 字典（口径已漂移），即使夹具在也会红。

改法：夹具改为**测试内自包含的 YAML 文本**（单一事实源，canonical 与目录入口共用），
不依赖外部目录、不碰真库（`datasource_id=0` 即不预拉 table_info，与本文件「纯函数测试」
自述一致）。断言按当前实现口径重写，**覆盖内容不变**：

- 归一化：对象解析、属性列拼装与主键、枚举、link target 解析（业务名 → key）、join 原文保留、
  跨域 link 合并到 from 对象、doc 级 metrics 挂到 object_type 对象、无空 key；
- RDF：类节点、可遍历边、joinExpr 原文、link 具象（linkFrom/linkTo）、表/列映射、legacy schema；
- 目录入口 `parse_palantir_dir`：`.yaml`/`.yml` 都认；解析失败显式报错（不静默跳过）。
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
import yaml

from backend.modules.catalog.services import ontology_yaml_import as yi
from backend.modules.catalog.services.ontology_yaml_import import (
    palantir_to_canonical,
    _clean_table,
    _enum_list,
)
from backend.common.rdf.ontology_to_rdf import ontology_json_to_turtle

# ── 夹具（YAML 文本 = 单一事实源）────────────────────────────────
# 两个分域文件：identity（User/Company + 域内 link_types + doc 级 metrics）
# 与 case（Case/Order/OrderItem/Product + 跨域 cross_domain_links）。

_IDENTITY_YAML = """
domain: identity
object_types:
  - name: User
    api_name: user
    source: {table: stardb.t_user_customer}
    properties:
      - {name: user_code, type: string, is_primary_key: true}
      - {name: sex, type: integer, values: {1: 男, 2: 女}}
  - name: Company
    api_name: company
    source: {table: t_company}
    properties:
      - {name: company_code, type: string, is_primary_key: true}
    link_types:
      - name: owns
        target: Case
        join: "t_company.company_code = t_case.company_code"
        cardinality: one_to_many
metrics:
  - {name: active_users, object_type: User, expression: "count(1)"}
"""

_CASE_YAML = """
domain: case
object_types:
  - {name: Case, api_name: case, source: {table: t_case},
     properties: [{name: case_id, type: integer, is_primary_key: true}]}
  - {name: Order, api_name: order, source: {table: t_order},
     properties: [{name: order_id, type: integer, is_primary_key: true}]}
  - {name: OrderItem, api_name: orderitem, source: {table: t_order_item},
     properties: [{name: item_id, type: integer, is_primary_key: true}]}
  - {name: Product, api_name: product, source: {table: t_product},
     properties: [{name: product_id, type: integer, is_primary_key: true}]}
cross_domain_links:
  - {name: has_items, from: Order, to: OrderItem,
     join: "t_order.order_id = t_order_item.order_id"}
  - {name: of_product, from: OrderItem, to: Product,
     join: "t_order_item.product_id = t_product.product_id"}
"""


def _docs():
    return [yaml.safe_load(_IDENTITY_YAML), yaml.safe_load(_CASE_YAML)]


def _by_key(doc, key):
    return next((o for o in doc["objects"] if o["key"] == key), None)


# ── 辅助函数 ──────────────────────────────────────────────────────

class TestHelpers:
    def test_clean_table_strips_db_prefix(self):
        assert _clean_table("stardb.t_user_customer") == "t_user_customer"
        assert _clean_table("bigdata.alliedstar.dwd_observability_rum") == "dwd_observability_rum"

    def test_clean_table_drops_log_sources(self):
        assert _clean_table("sls://alliedstar-prd/logstash") == ""

    def test_clean_table_strips_paren_noise(self):
        assert _clean_table("stardb.t_case_files (分表 0~15)") == "t_case_files"

    def test_enum_list(self):
        # enum 与 value_labels 同构：{code: label} 对象（旧字符串列表格式已退役）
        assert _enum_list({0: "未知", 1: "男"}) == {"0": "未知", "1": "男"}
        assert _enum_list("not-a-dict") == {}


# ── YAML → canonical 归一化 ──────────────────────────────────────

class TestPalantirCanonical:
    def setup_class(self):
        self.doc = palantir_to_canonical(_docs(), 0, {})

    def test_objects_parsed(self):
        assert [o["key"] for o in self.doc["objects"]] == [
            "user", "company", "case", "order", "orderitem", "product"]

    def test_source_table_prefix_stripped(self):
        assert _by_key(self.doc, "user")["primary_table"] == "t_user_customer"

    def test_property_column_and_key(self):
        user = _by_key(self.doc, "user")
        codes = [p for p in user["properties"] if p["name"] == "user_code"]
        assert codes and codes[0]["column"] == "t_user_customer.user_code"
        assert codes[0]["is_key"] is True

    def test_property_enum_format(self):
        """enum 是 {code: label} 字典（与维度字典 value_labels 同构），不是 "1=男" 字符串。"""
        user = _by_key(self.doc, "user")
        sex = next(p for p in user["properties"] if p["name"] == "sex")
        assert sex["enum"] == {"1": "男", "2": "女"}

    def test_links_resolved_and_join_present(self):
        company = _by_key(self.doc, "company")
        assert company["links"], "company 应含 link"
        targets = {lk["target"] for lk in company["links"]}
        assert "case" in targets  # Palantir Name Case → key case
        assert any("company_code" in (lk["join"] or "") for lk in company["links"])

    def test_cross_domain_link_merged(self):
        # 跨域 link 按 from 挂到对象上：order→orderitem、orderitem→product
        order = _by_key(self.doc, "order")
        assert order and order["links"]
        assert {lk["target"] for lk in order["links"]} == {"orderitem"}
        assert _by_key(self.doc, "orderitem")["links"][0]["target"] == "product"

    def test_domain_metric_attached_to_object(self):
        user = _by_key(self.doc, "user")
        names = {m["name"] for m in user["metrics"]}
        assert "active_users" in names  # identity.yaml metrics: object_type User

    def test_no_empty_object_without_name(self):
        for o in self.doc["objects"]:
            assert o["key"]


# ── canonical → RDF（可遍历 link + join）────────────────────────

class TestOntologyToRdf:
    def setup_class(self):
        doc = palantir_to_canonical(_docs(), 0, {})
        self.turtle = ontology_json_to_turtle(doc, datasource_id=1)

    def test_class_node_emitted(self):
        assert "adh:obj:user a owl:Class" in self.turtle

    def test_traversable_edge_emitted(self):
        assert "adh:linkedTo" in self.turtle

    def test_join_expr_survives(self):
        assert "adh:joinExpr" in self.turtle
        assert "company_code" in self.turtle  # join 原文进入 RDF

    def test_link_reification(self):
        assert "a adh:Link" in self.turtle
        assert "adh:linkFrom" in self.turtle and "adh:linkTo" in self.turtle

    def test_primary_table_and_column_mapping(self):
        assert "adh:primaryTable" in self.turtle
        assert "adh:mapsColumn" in self.turtle

    def test_legacy_schema_still_parses(self):
        legacy = {
            "name": "Legacy",
            "objects": [{
                "class": "Shipment", "label": "货运单",
                "relations": [{"type": "ships_via", "target": "Port", "label": "途经"}],
            }],
        }
        turtle = ontology_json_to_turtle(legacy, datasource_id=0)
        assert "adh:obj:Shipment a owl:Class" in turtle
        assert "adh:linkedTo" in turtle


# ── 目录入口 parse_palantir_dir ─────────────────────────────────

class TestDirEntry:
    def test_reads_yaml_and_yml(self, tmp_path, monkeypatch):
        (tmp_path / "01-identity.yaml").write_text(_IDENTITY_YAML, encoding="utf-8")
        (tmp_path / "02-case.yml").write_text(_CASE_YAML, encoding="utf-8")
        # 白名单根换成 tmp_path，否则 tmp_path 会被判成「不在仓库 ontology/ 下」
        monkeypatch.setattr(yi, "_DEFAULT_ONTOLOGY_DIR", tmp_path)

        doc = yi.parse_palantir_dir(str(tmp_path), datasource_id=0)
        assert [o["key"] for o in doc["objects"]] == [
            "user", "company", "case", "order", "orderitem", "product"]

    def test_broken_yaml_is_not_silently_skipped(self, tmp_path, monkeypatch):
        """解析失败必须整体报错：少一个域若以「导入成功」溜过去，用户拿到的是残缺本体。"""
        (tmp_path / "01-identity.yaml").write_text(_IDENTITY_YAML, encoding="utf-8")
        (tmp_path / "02-broken.yaml").write_text("object_types: [\n  - name: X\n", encoding="utf-8")
        monkeypatch.setattr(yi, "_DEFAULT_ONTOLOGY_DIR", tmp_path)

        with pytest.raises(yi.OntologyImportError):
            yi.parse_palantir_dir(str(tmp_path), datasource_id=0)
