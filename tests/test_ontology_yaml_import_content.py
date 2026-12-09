"""本体 YAML 导入（文本入口 / 预览 / 护栏 / 丢弃项显式化 / mode 语义）回归。

锁定的不变式：
1. 文本入口（files / content / 单文本多文档 / .yml）与目录入口同源；
2. 六类丢弃项 + 冲突 + 解析错误**必须结构化回显**，不静默丢（no-silent-degradation）；
3. dir 白名单：只允许仓库 `ontology/` 之下（宿主机任意目录读取是安全缺口）；
4. 输入护栏：单文件/总量大小、anchor 放大、凭据与内部标识硬拒；
5. mode 语义：draft 只落草案（不激活、不级联），new 回执必须列 `skipped_validations`；
6. 身份只信服务端（请求体 `created_by` 无效，守 security-guardrails §2）。

写库路径全部用 monkeypatch 桩，**不触碰真库**（草案/激活/绑定/图谱都不真跑）。
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from backend.modules.catalog.services import ontology_yaml_import as yi
from backend.modules.catalog.services import ontology_service

_YAML = """
domain: test
object_types:
  - name: 订单
    api_name: order
    source: {table: t_order}
    properties:
      - {name: order_id, type: integer, is_primary_key: true}
    link_types:
      - {name: belongs, target: 客户, join: "t_order.cid = t_cust.id", cardinality: many_to_one}
      - {name: ghost, target: 不存在的对象, join: "x = y"}
  - name: 客户
    api_name: customer
    source: {table: t_cust}
    properties:
      - {name: id, type: integer}
cross_domain_links:
  - {name: x, from: 幽灵, to: 订单, join: "a = b"}
metrics:
  - {name: 订单数, object_type: 订单, expression: "count(1)"}
  - {name: 幽灵指标, object_type: 幽灵, expression: "count(1)"}
"""

_MINIMAL = """
domain: test
object_types:
  - name: 订单
    api_name: order
    source: {table: t_order}
    properties:
      - {name: order_id, type: integer, is_primary_key: true}
"""

_BUCKETS = ("dropped_objects", "merged_objects", "unresolved_targets",
            "dropped_links", "dropped_metrics", "deduped_links")


class TestTextEntry:
    def test_content_single_doc(self):
        doc = yi.parse_palantir_content(content=_MINIMAL, datasource_id=0)
        assert [o["key"] for o in doc["objects"]] == ["order"]

    def test_files_accepts_yml_suffix(self):
        doc = yi.parse_palantir_content(
            files=[{"name": "01-order.yml", "content": _MINIMAL}], datasource_id=0)
        assert len(doc["objects"]) == 1

    def test_multi_doc_in_one_text(self):
        text = _MINIMAL + "\n---\ndomain: test2\nobject_types:\n" \
               "  - {name: 客户, api_name: customer, source: {table: t_cust}}\n"
        doc = yi.parse_palantir_content(content=text, datasource_id=0)
        assert {o["key"] for o in doc["objects"]} == {"order", "customer"}

    def test_empty_input_rejected(self):
        with pytest.raises(yi.OntologyImportError):
            yi.parse_palantir_content(datasource_id=0)

    def test_parse_failure_rejects_whole_import(self):
        """一个文件解不开 → 整体中止，不能「少一个域还报成功」。"""
        with pytest.raises(yi.OntologyImportError) as ei:
            yi.parse_palantir_content(
                files=[{"name": "bad.yaml", "content": "a: [1,\n"},
                       {"name": "good.yaml", "content": _MINIMAL}],
                datasource_id=0)
        assert ei.value.report["parse_errors"]
        assert "bad.yaml" in ei.value.report["parse_errors"][0]

    def test_non_dict_top_level_rejected(self):
        with pytest.raises(yi.OntologyImportError):
            yi.parse_palantir_content(content="- a\n- b\n", datasource_id=0)


class TestDroppedItems:
    def test_buckets_are_structured_not_silent(self):
        rep = yi._new_report()
        yi.parse_palantir_content(content=_YAML, datasource_id=0, report=rep)
        for bucket in _BUCKETS:
            assert bucket in rep, f"缺少丢弃项桶: {bucket}"
        assert rep["unresolved_targets"], "未解析的 link target 必须回显"
        assert rep["dropped_links"], "from 对象不存在的跨域关系必须回显"
        assert rep["dropped_metrics"], "object_type 不存在的指标必须回显"

    def test_dropped_object_without_key(self):
        rep = yi._new_report()
        yi.parse_palantir_content(
            content="domain: t\nobject_types:\n  - {properties: []}\n",
            datasource_id=0, report=rep)
        assert len(rep["dropped_objects"]) == 1

    def test_duplicate_object_merge_is_reported(self):
        rep = yi._new_report()
        text = _MINIMAL + "  - {name: 订单, api_name: order, source: {table: t_order}}\n"
        yi.parse_palantir_content(content=text, datasource_id=0, report=rep)
        assert rep["merged_objects"], "重复对象合并必须留痕"


class TestConflicts:
    def test_import_raises_on_same_key_different_table(self):
        text = _MINIMAL + "  - {name: 订单2, api_name: order, source: {table: t_other}}\n"
        with pytest.raises(ValueError, match="同名不同主表"):
            yi.parse_palantir_content(content=text, datasource_id=0)

    def test_preview_collects_conflict_instead_of_400(self):
        text = _MINIMAL + "  - {name: 订单2, api_name: order, source: {table: t_other}}\n"
        out = yi.preview_palantir_import(content=text, datasource_id=0)
        assert out["report"]["conflicts"]


class TestDirWhitelist:
    @pytest.mark.parametrize("bad", ["/etc", "/tmp", "../../etc", "ontology/../../etc"])
    def test_rejects_paths_outside_ontology_root(self, bad):
        with pytest.raises(yi.OntologyImportError, match="ontology/"):
            yi._resolve_ontology_dir(bad)

    def test_rejects_missing_dir(self):
        with pytest.raises(yi.OntologyImportError):
            yi._resolve_ontology_dir("ontology/__not_exist__")


class TestInputGuards:
    def test_oversize_single_file_rejected(self):
        big = "domain: x\nobject_types: []\n# " + "x" * (yi._MAX_FILE_BYTES + 16)
        with pytest.raises(yi.OntologyImportError):
            yi.parse_palantir_content(content=big, datasource_id=0)

    def test_alias_bomb_rejected(self):
        lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x, x]"]
        for i in range(1, 8):
            lines.append(f"a{i}: &a{i} [" + ", ".join([f"*a{i - 1}"] * 10) + "]")
        with pytest.raises(yi.OntologyImportError, match="anchor"):
            yi.parse_palantir_content(content="\n".join(lines), datasource_id=0)

    def test_credential_is_hard_rejected(self):
        with pytest.raises(yi.OntologyImportError, match="凭据|内部标识"):
            yi.parse_palantir_content(
                content="domain: x\npassword: 123\nobject_types: []\n", datasource_id=0)

    def test_scanner_unavailable_is_hard_reject(self, monkeypatch):
        """扫描器不可用 ≠ 内容安全：必须拒，不能当成已检查通过。"""
        def _boom(_text):
            raise RuntimeError("scanner down")
        monkeypatch.setattr(yi, "_leak_check", _boom)
        with pytest.raises(RuntimeError):
            yi.parse_palantir_content(content=_MINIMAL, datasource_id=0)


class TestPreview:
    def test_preview_without_model_is_readonly(self):
        out = yi.preview_palantir_import(content=_YAML, datasource_id=0)
        assert out["object_count"] == 2
        assert {o["key"] for o in out["objects"]} == {"order", "customer"}
        assert out["diff"] is None and out["required_declarations"] is None

    def test_preview_with_model_reports_diff_and_declarations(self, monkeypatch):
        base = {
            "objects": [
                {"key": "order", "display_name": "订单", "primary_table": "t_order",
                 "properties": [{"name": "order_id", "column": "t_order.order_id"},
                                {"name": "legacy_col", "column": "t_order.legacy_col"}],
                 "links": [{"target": "customer", "type": "belongs", "join": "a=b"}]},
                {"key": "gone", "display_name": "将消失", "primary_table": "t_gone",
                 "properties": [{"name": "id", "column": "t_gone.id"}], "links": []},
            ]
        }
        monkeypatch.setattr(ontology_service, "get_model",
                            lambda _id: {"id": _id, "json_content": json.dumps(base)})
        out = yi.preview_palantir_import(content=_MINIMAL, datasource_id=0, model_id=7)
        assert out["diff"]["added"] == []
        assert out["diff"]["removed"] == ["gone"]
        assert out["required_declarations"]["object_removals"] == ["gone"]
        assert out["required_declarations"]["property_removals"]["order"] == ["legacy_col"]
        assert out["required_declarations"]["link_removals"]["order"] == ["customer / belongs"]
        assert out["overwrite_risk"]["blocking"], "覆盖丢定义必须算阻断项"


def _stub_write_paths(monkeypatch, calls):
    """把写库路径全换成桩：只记录调用，**不触碰真库**。"""
    monkeypatch.setattr(ontology_service, "absorb_object_metric_specs",
                        lambda doc, ds=0, persist=True: doc)
    monkeypatch.setattr(yi, "_load_table_info_map", lambda _ds: {})

    def _bindings(doc, mid):
        calls["bindings"] = mid
        return {"written": 0, "drifted": 0}

    def _graph(ds, kind):
        calls["graph"] = kind
        return {"skipped": False}

    def _upsert(doc, by):
        calls["upsert"] = by
        return 424242

    def _activate(mid):
        calls["activate"] = mid
        return {"id": mid, "status": "active"}

    monkeypatch.setattr(yi, "_persist_bindings", _bindings)
    monkeypatch.setattr(yi, "_rebuild_graph", _graph)
    monkeypatch.setattr(yi, "_upsert_active_model", _upsert)
    monkeypatch.setattr(ontology_service, "activate", _activate)
    monkeypatch.setattr(yi, "_name_taken", lambda ds, name: False)


class TestModes:
    def test_draft_with_model_id_only_writes_draft(self, monkeypatch):
        calls = {}
        _stub_write_paths(monkeypatch, calls)

        def _save(mid, js, created_by=""):
            calls["draft"] = (mid, created_by)
            return {"validation_warnings": ["w1"], "destructive": True}

        monkeypatch.setattr(ontology_service, "save_draft_only", _save)
        out = yi.import_palantir_content(
            content=_MINIMAL, datasource_id=1, mode="draft", model_id=99, created_by="alice")
        assert calls["draft"] == (99, "alice")
        assert "activate" not in calls and "upsert" not in calls
        assert out["draft_pending"] is True and out["activated"] is False
        assert out["warnings"] == ["w1"] and out["destructive"] is True
        assert out["report"]["unresolved_targets"] == []

    def test_draft_new_model_is_not_activated(self, monkeypatch):
        calls = {}
        _stub_write_paths(monkeypatch, calls)
        out = yi.import_palantir_content(content=_MINIMAL, datasource_id=1, mode="draft")
        assert calls["upsert"] == "" and "activate" not in calls
        assert out["draft_pending"] is True and out["activated"] is False
        assert "未激活" in out["note"]

    def test_new_mode_reports_skipped_validations(self, monkeypatch):
        calls = {}
        _stub_write_paths(monkeypatch, calls)
        out = yi.import_palantir_content(
            content=_MINIMAL, datasource_id=1, mode="new", rebuild_graph=True)
        assert calls["activate"] == 424242
        assert out["activated"] is True
        assert out["skipped_validations"], "mode=new 必须显式列出未执行的校验"
        assert any("m234" in s.lower() for s in out["skipped_validations"])

    def test_replace_requires_model_id(self, monkeypatch):
        calls = {}
        _stub_write_paths(monkeypatch, calls)
        with pytest.raises(yi.OntologyImportError, match="model_id"):
            yi.import_palantir_content(content=_MINIMAL, datasource_id=1, mode="replace")

    def test_unknown_mode_rejected(self, monkeypatch):
        calls = {}
        _stub_write_paths(monkeypatch, calls)
        with pytest.raises(yi.OntologyImportError, match="mode"):
            yi.import_palantir_content(content=_MINIMAL, datasource_id=1, mode="merge")

    def test_empty_objects_rejected(self, monkeypatch):
        calls = {}
        _stub_write_paths(monkeypatch, calls)
        with pytest.raises(yi.OntologyImportError, match="object_types"):
            yi.import_palantir_content(
                content="domain: x\nobject_types: []\n", datasource_id=1, mode="draft")

    def test_legacy_entry_still_requires_datasource(self, monkeypatch):
        calls = {}
        _stub_write_paths(monkeypatch, calls)
        with pytest.raises(ValueError, match="datasource_id"):
            yi.import_palantir_yaml(dir_path=None, datasource_id=0)


class TestApiIdentity:
    def test_created_by_comes_from_server_not_body(self, monkeypatch):
        from backend.modules.catalog.api import ontology as api

        captured = {}

        def _fake(**kw):
            captured.update(kw)
            return {"model_id": 1}

        monkeypatch.setattr(yi, "import_palantir_content", _fake)
        api.import_yaml(
            {"datasource_id": 5, "content": _MINIMAL, "mode": "draft",
             "created_by": "hacker"},
            user={"user_id": 1, "username": "alice", "role": "admin"})
        assert captured["created_by"] == "alice"
        assert captured["mode"] == "draft"

    def test_import_yaml_defaults_to_draft_mode(self, monkeypatch):
        from backend.modules.catalog.api import ontology as api

        captured = {}
        monkeypatch.setattr(yi, "import_palantir_content",
                            lambda **kw: captured.update(kw) or {"model_id": 1})
        api.import_yaml({"datasource_id": 5, "content": _MINIMAL},
                        user={"user_id": 1, "username": "alice", "role": "admin"})
        assert captured["mode"] == "draft", "默认必须只落草案，不能一步生效"


class TestDomainNaming:
    """canonical domain 不得把非联耀 YAML 贴上联耀标签（历史缺陷：只认 platform）。

    优先级：`_index.yaml` 的 platform（整份本体的名字）> YAML 自带的 domain > 默认标签。
    """

    _OBJ = """
object_types:
  - name: 订单
    api_name: order
    source: {table: t_order}
    properties:
      - {name: order_id, type: integer, is_primary_key: true}
"""

    def test_yaml_domain_is_honored(self):
        doc = yi.parse_palantir_content(
            content="domain: 口腔诊所订单\n" + self._OBJ, datasource_id=0)
        assert doc["domain"] == "口腔诊所订单", (
            "YAML 自带 domain 必须生效，不得回退到联耀默认标签")

    def test_platform_wins_over_domain(self):
        doc = yi.parse_palantir_content(
            content="platform: 全量本体\ndomain: identity\n" + self._OBJ,
            datasource_id=0)
        assert doc["domain"] == "全量本体", "有 _index platform 时以整份本体名为准"

    def test_default_only_when_both_missing(self):
        doc = yi.parse_palantir_content(content=self._OBJ, datasource_id=0)
        assert doc["domain"] == "联耀医疗口扫云平台-全量本体"

    def test_first_non_empty_domain_wins_across_docs(self):
        doc = yi.parse_palantir_content(
            files=[{"name": "a.yaml", "content": self._OBJ},
                   {"name": "b.yaml", "content": "domain: 设备域\n" + self._OBJ}],
            datasource_id=0)
        assert doc["domain"] == "设备域", "多文档时取第一个非空 domain，不能被空值占位"
