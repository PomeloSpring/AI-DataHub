"""模型级「同步目标知识库多选」回归（P5）。

锁住的缺陷与行为：
1. 模型级 kb_ids 显式绑定 → 只推这些库（不挑全局 sync_ontology 库），逐条校验可用性；
   未配置（NULL/空数组）→ 沿用默认路由，存量模型行为不变；
2. 显式绑定的目标库不可用（已删/停用/非 qmind/无 notebook）→ 显式报错回库名与原因，
   不静默换库、不静默丢库（no-silent-degradation）；
3. 多库中部分不可用：可用库照常同步，不可用项随结果/徽章显式回报；
4. 徽章 model_sync_status 逐目标聚合时把不可用目标纳入 failed（state=unavailable）；
5. has_semantic_kb 纳入模型级绑定（库没开 sync_ontology 但被 active 模型绑为目标也算）；
6. set_model_kb_targets 严格校验 + 写库 + 名称回显 + 被移除旧库清单；
   set_model_kb 保持退役显式拒绝；
7. PUT /models/{id}/kb 按请求体分发 kb_ids → set_model_kb_targets / 否则旧退役入口；
8. 迁移 SQL 存在且幂等、不写 USE。
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.catalog.services import ontology_kb_sync as ks  # noqa: E402
from backend.modules.catalog.services import ontology_service as osvc  # noqa: E402


# ── 解析模型级 kb_ids ────────────────────────────────────────────────

class TestModelKbIds:
    def test_parses_json_string_list_and_drops_bad_items(self, monkeypatch):
        assert ks._model_kb_ids({"kb_ids": "[11, 12]"}) == [11, 12]
        assert ks._model_kb_ids({"kb_ids": [11, "12", 11, 0, -3, "x", None]}) == [11, 12]
        assert ks._model_kb_ids({"kb_ids": None}) == []
        assert ks._model_kb_ids({"kb_ids": "   "}) == []
        assert ks._model_kb_ids({}) == []

    def test_invalid_json_falls_back_to_empty_with_warning(self):
        """坏值（只可能来自手改库）按未配置处理并告警，不静默当有效配置。"""
        assert ks._model_kb_ids({"id": 7, "kb_ids": "{bad"}) == []

    def test_service_row_to_model_exposes_kb_ids(self):
        assert osvc._parse_kb_ids("[3, 4]") == [3, 4]
        assert osvc._parse_kb_ids(None) == []
        row = {
            "id": 1, "datasource_id": 7, "name": "订单本体", "kind": "business",
            "status": "active", "object_count": 0, "kb_id": None,
            "kb_ids": "[11, 12]",
            "created_at": "2026-12-24 10:00:00", "updated_at": "2026-12-24 10:00:00",
        }
        m = osvc._row_to_model(row, include_content=False)
        assert m["kb_ids"] == [11, 12]


# ── 目标解析：显式 kb_ids vs 默认路由 ────────────────────────────────

class TestSyncTargetsResolution:
    def test_explicit_kb_ids_resolves_only_configured_targets(self, monkeypatch):
        monkeypatch.setattr(ks, "resolve_kb_target",
                            lambda kid: {"id": kid, "name": f"库{kid}", "notebook_id": f"nb-{kid}"})
        monkeypatch.setattr(ks, "sync_targets",
                            lambda: pytest.fail("显式绑定不得回退全局默认路由"))
        t = ks.sync_targets_for_model({"kind": "business", "kb_ids": "[11, 12]"})
        assert [x["id"] for x in t] == [11, 12]

    def test_empty_kb_ids_keeps_default_route(self, monkeypatch):
        monkeypatch.setattr(ks, "sync_targets",
                            lambda: [{"id": 5, "name": "默认库", "notebook_id": "nb-5"}])
        assert [x["id"] for x in ks.sync_targets_for_model(
            {"kind": "business", "kb_ids": None})] == [5]
        assert [x["id"] for x in ks.sync_targets_for_model(
            {"kind": "business", "kb_ids": "[]"})] == [5]

    def test_unavailable_explicit_targets_reported_with_name_and_reason(self, monkeypatch):
        monkeypatch.setattr(ks, "resolve_kb_target",
                            lambda kid: {"id": 11, "name": "库11", "notebook_id": "nb-11"}
                            if kid == 11 else None)
        monkeypatch.setattr(ks, "_kb_unavailable_reason",
                            lambda kid: ("坏库", "知识库未启用"))
        model = {"kind": "business", "kb_ids": [11, 22]}
        assert [x["id"] for x in ks.sync_targets_for_model(model)] == [11]
        unavail = ks.unavailable_kb_targets_for_model(model)
        assert unavail == [{"id": 22, "name": "坏库", "reason": "知识库未启用"}]

    def test_unavailable_reason_readable_for_missing_and_inactive(self, monkeypatch):
        monkeypatch.setattr("backend.common.db.execute_query",
                            lambda sql, params=(): [])
        name, reason = ks._kb_unavailable_reason(99)
        assert name == "知识库已删除" and "99" in reason

        monkeypatch.setattr("backend.common.db.execute_query", lambda sql, params=(): [{
            "id": 7, "name": "停用库", "kb_type": "qmind", "status": "disabled",
            "source_config": json.dumps({"notebook_id": "nb"}),
        }])
        assert ks._kb_unavailable_reason(7) == ("停用库", "知识库未启用")


# ── 同步：不可用目标显式报错 / 部分可用不丢库 ────────────────────────

BASE_MODEL = {
    "id": 101, "name": "联耀业务本体", "status": "active", "kind": "business",
    "datasource_id": 7, "updated_at": "2026-12-24T10:00:00",
}


class TestSyncWithUnavailableTargets:
    def test_all_configured_targets_unavailable_fails_loud(self, monkeypatch):
        model = dict(BASE_MODEL, kb_ids=[22, 23])
        monkeypatch.setattr("backend.modules.catalog.services.ontology_service.get_model",
                            lambda mid: dict(model))
        monkeypatch.setattr(ks, "resolve_kb_target", lambda kid: None)
        monkeypatch.setattr(ks, "_kb_unavailable_reason",
                            lambda kid: ("停用库A" if kid == 22 else "已删库B",
                                         "知识库未启用" if kid == 22 else "id=%s 的目标库不存在" % kid))
        monkeypatch.setattr(ks, "_render_cloud_sections",
                            lambda m: pytest.fail("全不可用时不应渲染/上传"))
        monkeypatch.setattr(ks, "_upload_markdown",
                            lambda nb, title, md: pytest.fail("全不可用时不应上传"))

        res = ks.sync_model_to_qmind(101)
        assert res["synced"] == 0 and res["targets"] == []
        assert res["skipped"] == "configured_kb_unavailable"
        assert [u["name"] for u in res["unavailable_targets"]] == ["停用库A", "已删库B"]
        assert "停用库A" in res["error"] and "知识库未启用" in res["error"]
        assert "已删库B" in res["error"]

    def test_partial_unavailable_syncs_available_and_reports_missing(self, monkeypatch):
        model = dict(BASE_MODEL, kb_ids=[21, 22])
        monkeypatch.setattr("backend.modules.catalog.services.ontology_service.get_model",
                            lambda mid: dict(model))
        monkeypatch.setattr(ks, "resolve_kb_target",
                            lambda kid: {"id": 21, "name": "可用库", "notebook_id": "nb-21"}
                            if kid == 21 else None)
        monkeypatch.setattr(ks, "_kb_unavailable_reason",
                            lambda kid: ("坏库", "未配置可用的 notebook"))
        monkeypatch.setattr(ks, "_render_cloud_sections",
                            lambda m: [{"section_key": "overview", "source_title": "本体模型[m101]-doc-soverview.md", "markdown": "# doc\n正文"}])
        monkeypatch.setattr(ks, "ensure_notebook", lambda kb: (kb["notebook_id"], ""))
        monkeypatch.setattr(ks, "_list_notebook_sources", lambda nb: [])
        monkeypatch.setattr(ks, "_delete_old_sources", lambda nb, title: 0)
        monkeypatch.setattr(ks, "_read_synced_titles", lambda mid, kid: [])
        monkeypatch.setattr(ks, "_upload_markdown", lambda nb, title, md: (True, ""))
        written = []
        monkeypatch.setattr(
            ks, "_write_state",
            lambda model_id, ds_id, nb, version, status, error="", kb_id=0, synced_titles=None:
                written.append({"kb_id": kb_id, "status": status}))

        res = ks.sync_model_to_qmind(101)
        assert res["synced"] == 1 and res["targets"] == ["可用库"]
        assert res["unavailable_targets"] == [
            {"id": 22, "name": "坏库", "reason": "未配置可用的 notebook"}]
        assert "坏库" in res["error"] and "未配置可用的 notebook" in res["error"]
        assert written == [{"kb_id": 21, "status": "success"}]


# ── 徽章聚合：不可用目标不能掩盖成已同步 ─────────────────────────────

class TestSyncStatusUnavailable:
    def _status(self, monkeypatch, state_rows):
        model = dict(BASE_MODEL, status="draft", kb_ids=[21, 22])
        monkeypatch.setattr("backend.modules.catalog.services.ontology_service.get_model",
                            lambda mid: dict(model))
        monkeypatch.setattr(ks, "resolve_kb_target",
                            lambda kid: {"id": 21, "name": "可用库", "notebook_id": "nb-21"}
                            if kid == 21 else None)
        monkeypatch.setattr(ks, "_kb_unavailable_reason",
                            lambda kid: ("坏库", "知识库未启用"))

        def fake_exec(sql, params=None):
            assert "adh_ontology_kb_sync_state" in sql
            return state_rows

        monkeypatch.setattr("backend.common.db.execute_query", fake_exec)
        return ks.model_sync_status(101)["kb"]

    def test_partial_with_unavailable_target_is_visible(self, monkeypatch):
        kb = self._status(monkeypatch, [
            {"kb_id": 21, "status": "success", "synced_version": "v",
             "synced_at": "2026-12-24 10:00:00", "error": ""},
        ])
        assert kb["state"] == "partial"
        assert kb["target_names"] == ["可用库"]
        d = {x["kb_id"]: x for x in kb["details"]}
        assert d[22]["state"] == "unavailable"
        assert d[22]["name"] == "坏库" and d[22]["error"] == "知识库未启用"
        assert kb["unavailable"] == [{"id": 22, "name": "坏库", "reason": "知识库未启用"}]
        assert "坏库" in kb["error"]

    def test_all_unavailable_is_failed_not_no_kb(self, monkeypatch):
        kb = self._status(monkeypatch, [])
        # 21 已可用但未同步 → pending，22 不可用 → failed 优先
        assert kb["state"] == "failed"
        assert "坏库" in kb["error"]


# ── has_semantic_kb 纳入模型级绑定 ───────────────────────────────────

class TestHasSemanticKbModelBinding:
    def _patch(self, monkeypatch, model_rows):
        def fake_exec(sql, params=()):
            if "adh_knowledge_bases" in sql:
                return [{"id": 11, "source_config": json.dumps({"notebook_id": "nb-11"})}]
            if "adh_ontology_models" in sql:
                assert "status='active'" in sql
                return model_rows
            return []

        monkeypatch.setattr("backend.common.db.execute_query", fake_exec)

    def test_kb_without_sync_ontology_counts_when_bound_by_active_model(self, monkeypatch):
        self._patch(monkeypatch, [{"kb_ids": json.dumps([11])}])
        assert ks.has_semantic_kb([11]) is True

    def test_kb_bound_by_other_id_does_not_count(self, monkeypatch):
        self._patch(monkeypatch, [{"kb_ids": json.dumps([12])}])
        assert ks.has_semantic_kb([11]) is False


# ── set_model_kb_targets：校验 / 写库 / 回显 / 保留退役入口 ────────────

class _FakeCursor:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))

    def fetchall(self):
        return []

    def fetchone(self):
        return None


class _FakeConn:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _FakeCursor(self.log)

    def commit(self):
        pass


class TestSetModelKbTargets:
    def _wire(self, monkeypatch, model, log):
        state = {"model": dict(model)}

        class _Cur(_FakeCursor):
            def execute(self, sql, params=None):
                log.append((sql, params))
                if sql.strip().startswith("UPDATE adh_ontology_models"):
                    state["model"]["kb_ids"] = params[0]

        class _Conn(_FakeConn):
            def cursor(self):
                return _Cur(self.log)

        monkeypatch.setattr(osvc, "get_model", lambda mid: dict(state["model"]))
        monkeypatch.setattr(osvc, "get_metadata_conn", lambda: _Conn(log))
        monkeypatch.setattr(ks, "resolve_kb_target",
                            lambda kid: {"id": kid, "name": f"库{kid}", "notebook_id": f"nb-{kid}"}
                            if kid in (11, 12) else None)
        monkeypatch.setattr(ks, "_kb_unavailable_reason",
                            lambda kid: ("停用库", "知识库未启用"))
        return state

    def test_sets_targets_and_returns_names(self, monkeypatch):
        log = []
        state = self._wire(monkeypatch, {
            "id": 7, "name": "订单本体", "status": "draft", "kind": "business",
            "datasource_id": 7, "kb_ids": None}, log)
        res = osvc.set_model_kb_targets(7, [11, 12, 11])
        assert res == {
            "success": True, "model_id": 7, "kb_ids": [11, 12], "mode": "explicit",
            "target_names": ["库11", "库12"], "removed_kb_ids": [],
        }
        assert state["model"]["kb_ids"] == "[11, 12]"

    def test_clearing_restores_default_route_and_reports_removed(self, monkeypatch):
        log = []
        state = self._wire(monkeypatch, {
            "id": 7, "name": "订单本体", "status": "draft", "kind": "business",
            "datasource_id": 7, "kb_ids": "[11, 12]"}, log)
        res = osvc.set_model_kb_targets(7, [])
        assert res["mode"] == "default" and res["kb_ids"] == []
        assert res["removed_kb_ids"] == [11, 12] and res["target_names"] == []
        assert state["model"]["kb_ids"] is None

    def test_rejects_non_list_and_invalid_ids_with_reason(self, monkeypatch):
        self._wire(monkeypatch, {
            "id": 7, "name": "订单本体", "status": "draft", "kind": "business",
            "datasource_id": 7, "kb_ids": None}, [])
        with pytest.raises(ValueError, match="kb_ids 需为数组"):
            osvc.set_model_kb_targets(7, "11")
        with pytest.raises(ValueError, match="非法项"):
            osvc.set_model_kb_targets(7, ["abc"])
        with pytest.raises(ValueError, match="非法项"):
            osvc.set_model_kb_targets(7, [0])
        with pytest.raises(ValueError) as ei:
            osvc.set_model_kb_targets(7, [99])
        assert "停用库" in str(ei.value) and "知识库未启用" in str(ei.value)

    def test_retired_single_entry_still_rejects(self):
        with pytest.raises(ValueError, match="单值选库入口已退役"):
            osvc.set_model_kb(7, 11)


# ── API 路由分发 ────────────────────────────────────────────────────

class TestApiKbRoute:
    def test_dispatches_kb_ids_and_legacy_shape(self, monkeypatch):
        from backend.modules.catalog.api import ontology as api

        monkeypatch.setattr("backend.common.api_permission.role_has_perm_code",
                            lambda role, code: True)
        calls = {}

        def fake_targets(mid, kb_ids):
            calls["targets"] = (mid, kb_ids)
            return {"success": True, "kb_ids": kb_ids}

        def fake_legacy(mid, kb_id):
            calls["legacy"] = (mid, kb_id)
            raise ValueError("单值选库入口已退役")

        monkeypatch.setattr(api.ontology_service, "set_model_kb_targets", fake_targets)
        monkeypatch.setattr(api.ontology_service, "set_model_kb", fake_legacy)

        assert api.set_model_kb(7, {"kb_ids": [11, 12]}, user={"role": "admin"}) == {
            "success": True, "kb_ids": [11, 12]}
        assert calls["targets"] == (7, [11, 12])

        from fastapi import HTTPException

        with pytest.raises(HTTPException) as ei:
            api.set_model_kb(7, {"kb_id": 11}, user={"role": "admin"})
        assert ei.value.status_code == 400
        assert calls["legacy"] == (7, 11)


# ── 迁移文件 ────────────────────────────────────────────────────────

def test_migration_adds_kb_ids_and_backfills_idempotently():
    path = os.path.join(os.path.dirname(__file__), "..", "docker", "mysql",
                        "ontology_kb_targets_migration.sql")
    src = open(path, encoding="utf-8").read()
    assert "ADD COLUMN kb_ids JSON" in src
    assert "information_schema.COLUMNS" in src
    assert "JSON_ARRAY(kb_id)" in src
    assert not any(line.strip().upper().startswith("USE ") for line in src.splitlines())
