"""上云渲染的模型域分治：系统能力本体不得注入业务术语与业务字典口径。

锁三条不变量：

1. ``kind='system'`` 的模型渲染上云文档时**不得**调用业务字典/术语 loader ——
   这三个 loader 在 ``datasource_id=0`` 时 scope 为空 = 全表加载，而系统能力本体
   正是 ds=0，会把全库业务术语灌进「业务术语（口语与别名）」段，并把与系统对象
   key（user/role/datasource）撞名的业务指标/维度渲染进系统对象段（2026-12-10 实测缺陷）。
2. 系统域渲染结果不含业务术语段与字典指标/维度段，也不含业务词本身。
3. 业务本体仍按**模型触达源集合**（主源 ∪ deploy_sites 声明源 ∪ 全局桶）注入三份
   （防过度修复把业务域一起阉掉），且 scope 永不为空（空 scope = 全表 = 串味根因）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from backend.modules.catalog.services import ontology_kb_sync as kb


SYSTEM_DOC = {
    "domain": "AI-DataHub 平台自身能力与边界",
    "objects": [{
        "key": "user",
        "display_name": "用户",
        "properties": [{"column": "user_code", "type": "varchar", "name": "工号"}],
    }],
}

BIZ_DOC = {
    "domain": "订单",
    "objects": [{
        "key": "order",
        "display_name": "订单",
        "properties": [{"column": "status", "type": "int", "name": "订单状态"}],
    }],
}


def _model(kind, datasource_id, doc):
    return {
        "id": 1,
        "name": "m",
        "kind": kind,
        "datasource_id": datasource_id,
        "status": "active",
        "json_content": json.dumps(doc, ensure_ascii=False),
    }


@pytest.fixture
def loaders(monkeypatch):
    """替换三个业务 loader：记录调用并返回可辨识的业务内容。"""
    calls = []

    def _mk(name, ret):
        def _fn(source_ids=None):
            calls.append((name, tuple(source_ids or ())))
            return ret
        return _fn

    monkeypatch.setattr(kb, "_load_dict_metrics",
                        _mk("metrics", {"user": [{"name": "GMV", "name_en": "GMV"}]}))
    monkeypatch.setattr(kb, "_load_dict_dimensions",
                        _mk("dimensions", {"user": [{"name": "用户类型",
                                                     "value_labels": {"1": "内部用户"}}]}))
    monkeypatch.setattr(kb, "_load_business_terms",
                        _mk("terms", [{"term_cn": "待确认", "description": "枚举值: 订单状态=1"}]))
    return calls


class TestSystemDomainIsolation:
    def test_system_model_never_loads_business_assets(self, loaders):
        md = kb._render_cloud_doc(_model("system", 0, SYSTEM_DOC))
        assert loaders == [], f"系统域不得加载业务字典/术语，实际调用: {loaders}"
        assert md.strip(), "系统域文档仍须正常渲染"

    def test_system_doc_has_no_business_sections(self, loaders):
        md = kb._render_cloud_doc(_model("system", 0, SYSTEM_DOC))
        for seg in ("业务术语（口语与别名）", "指标（业务口径）", "维度（业务口径）"):
            assert seg not in md, f"系统域文档出现业务段: {seg}"
        for token in ("待确认", "GMV", "用户类型"):
            assert token not in md, f"系统域文档泄露业务内容: {token}"

    def test_legacy_row_without_kind_and_ds0_is_system(self, loaders):
        """存量无 kind 行按旧口径 ds<=0 判系统域（与 sync_targets_for_model 同源）。"""
        kb._render_cloud_doc(_model("", 0, SYSTEM_DOC))
        assert loaders == []

    def test_system_doc_keeps_own_semantics(self, loaders):
        """域隔离不得误伤系统域自身语义：对象与属性业务名仍要上云。"""
        md = kb._render_cloud_doc(_model("system", 0, SYSTEM_DOC))
        assert "用户" in md and "工号" in md


class TestBusinessDomainStillInjected:
    def test_business_model_loads_with_own_sources(self, loaders, monkeypatch):
        monkeypatch.setattr(kb, "_model_source_ids",
                            lambda m: [1780478236183, 1791608139571])
        md = kb._render_cloud_doc(_model("business", 1780478236183, BIZ_DOC))
        assert sorted(loaders) == [("dimensions", (1780478236183, 1791608139571)),
                                   ("metrics", (1780478236183, 1791608139571)),
                                   ("terms", (1780478236183, 1791608139571))]
        assert "业务术语（口语与别名）" in md
        assert "待确认" in md

    def test_legacy_row_without_kind_and_ds_positive_is_business(self, loaders, monkeypatch):
        monkeypatch.setattr(kb, "_model_source_ids", lambda m: [7])
        kb._render_cloud_doc(_model("", 7, BIZ_DOC))
        assert ("terms", (7,)) in loaders

    def test_source_less_business_model_does_not_full_scan(self, loaders, monkeypatch):
        """无触达源（主源 ds=0 且未声明 deploy_sites）仍只传空集，不得退回全表口径。"""
        monkeypatch.setattr(kb, "_model_source_ids", lambda m: [])
        kb._render_cloud_doc(_model("business", 0, BIZ_DOC))
        assert sorted(c for _, c in loaders) == [(), (), ()]


class TestSourceScope:
    """作用域不变量：永不空 scope（空 scope = 全表加载 = 跨源串味根因）。"""

    def test_scope_never_empty(self):
        for src in (None, [], [0], [0, -3]):
            scope, params = kb._ds_scope(src)
            assert scope.strip(), "scope 不得为空（全表加载）"
            assert params == (0,), f"无有效源时只能取全局桶，实际 {params}"

    def test_scope_lists_all_sources_plus_global(self):
        scope, params = kb._ds_scope([1791608139571, 1780478236183, 1780478236183])
        assert scope.count("%s") == 3, "去重后 2 源 + 全局桶 = 3 个占位符"
        assert params == (1780478236183, 1791608139571, 0)

    def test_model_source_ids_reuses_site_service(self, monkeypatch):
        """触达源集合必须复用可见性收口同一口径，不得另造第二套域判定。"""
        from backend.core import site_service

        seen = {}

        def _map():
            return {"prd-cn": 1, "prd-jp": 2}

        def _scope(model_id, datasource_id=0, name_id_map=None):
            seen["args"] = (model_id, datasource_id)
            return {1, 2}

        monkeypatch.setattr(site_service, "datasource_name_id_map", _map)
        monkeypatch.setattr(site_service, "model_source_scope_ids", _scope)
        ids = kb._model_source_ids({"id": 9, "datasource_id": 1,
                                    "deploy_sites": [{"site_code": "jp", "datasource": "prd-jp"},
                                                     {"site_code": "x", "datasource": "已删源"}]})
        assert ids == [1, 2]
        assert seen["args"] == (9, 1), "必须把 model_id 与主源传给 model_source_scope_ids"

    def test_model_source_ids_falls_back_to_main_source_on_error(self, monkeypatch):
        """解析失败时只认主源并告警，绝不静默退回全表口径。"""
        from backend.core import site_service

        def _boom():
            raise RuntimeError("元库不可用")

        monkeypatch.setattr(site_service, "datasource_name_id_map", _boom)
        assert kb._model_source_ids({"id": 9, "datasource_id": 5}) == [5]
        assert kb._model_source_ids({"id": 9, "datasource_id": 0}) == []


class TestModelKindSingleSource:
    @pytest.mark.parametrize("row,expected", [
        ({"kind": "system", "datasource_id": 0}, "system"),
        ({"kind": "business", "datasource_id": 0}, "business"),
        ({"kind": "", "datasource_id": 0}, "system"),
        ({"kind": "", "datasource_id": -1}, "system"),
        ({"kind": "", "datasource_id": 7}, "business"),
        (None, "system"),
    ])
    def test_kind_normalization(self, row, expected):
        assert kb._model_kind(row) == expected

    def test_sync_targets_reuses_same_verdict(self, monkeypatch):
        """目标库裁决与渲染分域必须同源，避免两套 kind 判断漂移。"""
        monkeypatch.setattr(kb, "sync_targets", lambda: [{"id": 1, "name": "kb"}])
        assert kb.sync_targets_for_model({"kind": "system", "datasource_id": 0})
        assert kb.sync_targets_for_model({"datasource_id": 7})
        assert kb.sync_targets_for_model({"kind": "source", "datasource_id": 7}) == []
