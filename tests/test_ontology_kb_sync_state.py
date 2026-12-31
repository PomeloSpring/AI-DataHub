"""本体知识库同步水位线按目标库重键（P0-3）回归。

锁住的缺陷与行为：
1. 一失败三库不全绿：`sync_model_to_qmind` 扇出多目标库时，水位线必须逐 (model_id, kb_id)
   各落一行；某库失败只影响该库那一行，并显式进 result.failed_targets / error，不得被
   另一库的成功覆盖成整行 success。
2. 徽章逐目标聚合：`model_sync_status().kb` 返回 state=partial（部分失败）+ details 明细，
   失败库名/错因对用户可见；全部成功才是 success，全失败是 failed。
3. `reconcile()` 逐 (model, kb) 判漂移：已收敛的库不重复打云，只重推失败/滞后/缺行的目标。
4. `_write_state` 的 INSERT 带 kb_id 且以 (model_id, kb_id) 冲突键 upsert；
   迁移 SQL `docker/mysql/kb_sync_state_per_target_migration.sql` 存在且含复合主键。
"""

import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.catalog.services import ontology_kb_sync as ks  # noqa: E402

MODEL = {
    "id": 101,
    "name": "联耀业务本体",
    "status": "active",
    "kind": "business",
    "datasource_id": 7,
    "updated_at": "2026-12-24T10:00:00",
}

TARGETS = [
    {"id": 1, "name": "库A", "notebook_id": "nb-a"},
    {"id": 2, "name": "库B", "notebook_id": "nb-b"},
    {"id": 3, "name": "库C", "notebook_id": "nb-c"},
]


class TestPerTargetStateWrite:
    def test_one_failed_target_not_masked_as_success(self, monkeypatch):
        """3 库中 1 库失败：逐目标各落一行，失败库显式可诊断，不被整行 success 覆盖。"""
        monkeypatch.setattr(
            "backend.modules.catalog.services.ontology_service.get_model",
            lambda mid: dict(MODEL))
        monkeypatch.setattr(ks, "sync_targets_for_model", lambda m: [dict(t) for t in TARGETS])
        monkeypatch.setattr(ks, "_render_cloud_sections",
                            lambda m: [{"section_key": "overview", "source_title": "本体模型[m101]-doc-soverview.md", "markdown": "# doc\n正文"}])
        monkeypatch.setattr(ks, "ensure_notebook", lambda kb: (kb["notebook_id"], ""))
        monkeypatch.setattr(ks, "_list_notebook_sources", lambda nb: [])
        monkeypatch.setattr(ks, "_delete_old_sources", lambda nb, title: 0)
        monkeypatch.setattr(ks, "_read_synced_titles", lambda mid, kid: [])

        def fake_upload(nb, title, md):
            if nb == "nb-b":
                return False, "upload boom"
            return True, ""

        monkeypatch.setattr(ks, "_upload_markdown", fake_upload)
        written = []

        def fake_write(model_id, datasource_id, notebook_id, version, status,
                       error="", kb_id=0, synced_titles=None):
            written.append({
                "model_id": model_id, "kb_id": kb_id, "notebook_id": notebook_id,
                "version": version, "status": status, "error": error,
            })

        monkeypatch.setattr(ks, "_write_state", fake_write)

        res = ks.sync_model_to_qmind(101)

        assert res["synced"] == 2
        assert res["failed_targets"] == ["库B"]
        assert "upload boom" in res["error"]
        by_kb = {w["kb_id"]: w for w in written}
        assert set(by_kb) == {1, 2, 3}
        assert by_kb[1]["status"] == "success" and by_kb[3]["status"] == "success"
        assert by_kb[2]["status"] == "failed" and "upload boom" in by_kb[2]["error"]
        assert all(w["model_id"] == 101 and w["version"] == MODEL["updated_at"]
                   for w in written)

    def test_write_state_upserts_on_model_and_kb_pair(self, monkeypatch):
        captured = {}

        def fake_exec(sql, params=None):
            captured["sql"] = sql
            captured["params"] = params

        monkeypatch.setattr("backend.common.db.execute_query", fake_exec)
        ks._write_state(5, 7, "nb", "v1", "success", "", kb_id=9)
        assert "(model_id, kb_id" in captured["sql"]
        assert "ON DUPLICATE KEY UPDATE" in captured["sql"]
        assert captured["params"][0] == 5 and captured["params"][1] == 9

    def test_migration_declares_composite_pk(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "docker", "mysql",
            "kb_sync_state_per_target_migration.sql")
        src = open(path, encoding="utf-8").read()
        assert "ADD COLUMN kb_id" in src
        assert "PRIMARY KEY (model_id, kb_id)" in src
        assert "qmind" in src


class TestSyncStatusAggregation:
    def _run(self, monkeypatch, state_rows):
        draft_model = dict(MODEL, status="draft")
        monkeypatch.setattr(
            "backend.modules.catalog.services.ontology_service.get_model",
            lambda mid: dict(draft_model))
        monkeypatch.setattr(ks, "sync_targets_for_model", lambda m: [dict(t) for t in TARGETS])

        def fake_exec(sql, params=None):
            assert "adh_ontology_kb_sync_state" in sql
            return state_rows

        monkeypatch.setattr("backend.common.db.execute_query", fake_exec)
        return ks.model_sync_status(101)["kb"]

    def test_partial_failure_is_visible_with_details(self, monkeypatch):
        kb = self._run(monkeypatch, [
            {"kb_id": 1, "status": "success", "synced_version": "v",
             "synced_at": "2026-12-24 10:00:00", "error": ""},
            {"kb_id": 2, "status": "failed", "synced_version": "",
             "synced_at": "2026-12-24 10:00:05", "error": "upload boom"},
        ])
        assert kb["state"] == "partial"
        assert "库B" in kb["error"] and "upload boom" in kb["error"]
        details = {d["kb_id"]: d for d in kb["details"]}
        assert details[1]["state"] == "success"
        assert details[2]["state"] == "failed" and details[2]["error"] == "upload boom"
        assert details[3]["state"] == "pending"
        assert kb["target_names"] == ["库A", "库B", "库C"]

    def test_all_success_is_green_and_all_failed_is_failed(self, monkeypatch):
        ok_rows = [{"kb_id": t["id"], "status": "success", "synced_version": "v",
                    "synced_at": "2026-12-24 10:00:00", "error": ""} for t in TARGETS]
        assert self._run(monkeypatch, ok_rows)["state"] == "success"

        bad_rows = [{"kb_id": t["id"], "status": "failed", "synced_version": "",
                     "synced_at": "2026-12-24 10:00:00", "error": "boom"} for t in TARGETS]
        assert self._run(monkeypatch, bad_rows)["state"] == "failed"


class TestReconcilePerTarget:
    def _wire(self, monkeypatch, models, states):
        def fake_exec(sql, params=None, fetchone=False):
            if "adh_ontology_models" in sql:
                return models
            if "adh_ontology_kb_sync_state" in sql:
                return states
            return []

        monkeypatch.setattr("backend.common.db.execute_query", fake_exec)
        monkeypatch.setattr(ks, "sync_targets_for_model",
                            lambda m: [dict(t) for t in TARGETS])

    def test_only_failed_or_stale_targets_are_repushed(self, monkeypatch):
        ver = datetime.fromisoformat("2026-12-24T10:00:00")
        models = [{"id": 101, "updated_at": ver, "kind": "business", "datasource_id": 7}]
        states = [
            {"model_id": 101, "kb_id": 1, "synced_version": "2026-12-24T10:00:00",
             "status": "success"},   # 已收敛 → 不重推
            {"model_id": 101, "kb_id": 2, "synced_version": "2026-12-23T10:00:00",
             "status": "failed"},    # 上次失败 → 只重推它
            {"model_id": 101, "kb_id": 3, "synced_version": "2026-12-23T10:00:00",
             "status": "success"},   # 版本滞后 → 重推
        ]
        self._wire(monkeypatch, models, states)
        pushed = []
        monkeypatch.setattr(
            ks, "sync_model_to_qmind",
            lambda mid, kb_id=None: pushed.append((mid, kb_id)) or {"synced": 1, "targets": []})

        rep = ks.reconcile()
        assert rep == {"checked": 1, "resynced": 1}
        assert pushed == [(101, 2), (101, 3)]

    def test_converged_pairs_do_not_hit_cloud(self, monkeypatch):
        ver = datetime.fromisoformat("2026-12-24T10:00:00")
        models = [{"id": 101, "updated_at": ver, "kind": "business", "datasource_id": 7}]
        states = [{"model_id": 101, "kb_id": t["id"], "synced_version": "2026-12-24T10:00:00",
                   "status": "success"} for t in TARGETS]
        self._wire(monkeypatch, models, states)
        pushed = []
        monkeypatch.setattr(
            ks, "sync_model_to_qmind",
            lambda mid, kb_id=None: pushed.append((mid, kb_id)) or {"synced": 1, "targets": []})

        rep = ks.reconcile()
        assert rep == {"checked": 1, "resynced": 0}
        assert pushed == []
