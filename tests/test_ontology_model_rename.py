"""本体模型重命名（save_draft 可选 name）回归：版本家族一致性。

锁住的行为（版本管理按 datasource_id+name 归组，见 list_versions）：

1. **整族同步改名**：rename 时同名归档历史版本行同步更新 name，否则改名后
   「版本管理」视图丢失历史版本；
2. **撞名 fail-loud**：另一版本家族已占用新名时拒绝保存（不静默合并家族）；
3. **空名拒绝**：name 为空白串时 ValueError，不落库；
4. **不传 name 不误伤**：普通保存（name=None）不触发任何家族改名 UPDATE。

纯 fake DB，不触碰数据库。
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.catalog.services import ontology_service


# ── 记录型 fake DB ──────────────────────────────────────────────

class _RecCursor:
    def __init__(self, log, collide):
        self._log = log
        self._collide = collide
        self._sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self._sql = " ".join(str(sql).split())
        self._log.append((self._sql, params))

    def fetchone(self):
        # 仅撞名检查 SELECT 需要回行；其余回 None
        if self._sql.startswith("SELECT id FROM adh_ontology_models"):
            return {"id": 999} if self._collide else None
        return None


class _RecConn:
    def __init__(self, log, collide=False):
        self._log = log
        self._collide = collide

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _RecCursor(self._log, self._collide)

    def commit(self):
        return None


def _run_save(monkeypatch, name_arg, collide=False):
    log = []
    doc = {"objects": [{"key": "case", "primary_table": "t_case_records"}]}
    monkeypatch.setattr(ontology_service, "get_model", lambda mid: {
        "id": 1, "status": "draft", "datasource_id": 7, "kind": "source",
        "name": "旧名字", "domain": "", "datasource_name": "test-alb",
    })
    for fn in ("find_duplicate_object_keys", "find_unregistered_tables",
               "find_orphan_dict_bindings", "find_m234_issues"):
        monkeypatch.setattr(ontology_service, fn, lambda d: [])
    monkeypatch.setattr(ontology_service, "get_metadata_conn",
                        lambda: _RecConn(log, collide))
    monkeypatch.setattr(ontology_service, "to_yaml", lambda d: "")
    monkeypatch.setattr(ontology_service, "to_md", lambda d: "")
    monkeypatch.setattr(ontology_service, "_now", lambda: "2026-01-01 00:00:00")
    ontology_service.save_draft(1, json.dumps(doc, ensure_ascii=False), name=name_arg)
    return log


def _family_updates(log):
    return [p for s, p in log
            if s.startswith("UPDATE adh_ontology_models SET name = %s WHERE COALESCE")]


def _main_update(log):
    hits = [p for s, p in log
            if s.startswith("UPDATE adh_ontology_models SET json_content = %s")]
    assert len(hits) == 1
    return hits[0]


class TestSaveDraftRename:
    def test_rename_rewrites_whole_version_family(self, monkeypatch):
        """当前行 + 同名归档历史版本一起改名（版本管理归组不丢历史）。"""
        log = _run_save(monkeypatch, "新名字")
        fam = _family_updates(log)
        assert len(fam) == 1
        # (新名, 家族 datasource_id, 旧名, 排除当前行 id)；不改 updated_at 保版本排序
        assert fam[0] == ("新名字", 7, "旧名字", 1)
        # 主 UPDATE 同批带上 name
        assert _main_update(log)[-2] == "新名字"

    def test_rename_collision_rejected(self, monkeypatch):
        """另一家族已占用新名 → fail-loud 拒绝，不静默合并版本家族。"""
        with pytest.raises(ValueError, match="已存在同名模型"):
            _run_save(monkeypatch, "被占用的名字", collide=True)

    def test_rename_blank_name_rejected(self, monkeypatch):
        with pytest.raises(ValueError, match="不能为空"):
            _run_save(monkeypatch, "   ")

    def test_save_without_name_touches_no_family(self, monkeypatch):
        """普通保存（name=None）不得触发任何家族改名 UPDATE。"""
        log = _run_save(monkeypatch, None)
        assert _family_updates(log) == []
        # 主 UPDATE 参数无 name 插值：[json, yaml, md, count, now, id]
        assert len(_main_update(log)) == 6


# ── 草案通道 / 改名通道 / 顶层变更点（P0-1：三通道同源校验）──────────

def _fake_model(**over):
    base = {"id": 1, "status": "draft", "datasource_id": 7, "kind": "business",
            "name": "旧名字", "domain": "", "json_content": "{}",
            "datasource_name": "test-alb"}
    base.update(over)
    return base


def _draft_updates(log):
    return [p for s, p in log
            if s.startswith("UPDATE adh_ontology_models SET draft_json_content")]


def _self_rename_updates(log):
    return [p for s, p in log
            if s.startswith("UPDATE adh_ontology_models SET name = %s WHERE id = %s")]


def _run_draft_only(monkeypatch, name_arg, collide=False):
    log = []
    monkeypatch.setattr(ontology_service, "get_model", lambda mid: _fake_model())
    monkeypatch.setattr(ontology_service, "get_metadata_conn", lambda: _RecConn(log, collide))
    monkeypatch.setattr(ontology_service, "_now", lambda: "2026-01-01 00:00:00")
    ontology_service.save_draft_only(1, json.dumps({"objects": []}), name=name_arg)
    return log


class TestDraftChannelRename:
    def test_draft_rename_collision_rejected(self, monkeypatch):
        """草案通道改名也必须撞名 fail-loud（历史缺陷：裸 UPDATE 绕过检查）。"""
        with pytest.raises(ValueError, match="已存在同名模型"):
            _run_draft_only(monkeypatch, "被占用的名字", collide=True)

    def test_draft_rename_rewrites_family_and_sets_name(self, monkeypatch):
        log = _run_draft_only(monkeypatch, "新名字")
        assert _family_updates(log) == [("新名字", 7, "旧名字", 1)]
        main = _draft_updates(log)
        assert len(main) == 1
        assert main[0][-2:] == ("新名字", 1)

    def test_draft_save_without_name_keeps_name(self, monkeypatch):
        log = _run_draft_only(monkeypatch, None)
        assert _family_updates(log) == []
        main = _draft_updates(log)
        assert len(main) == 1 and len(main[0]) == 5

    def test_draft_rename_blank_name_rejected(self, monkeypatch):
        with pytest.raises(ValueError, match="不能为空"):
            _run_draft_only(monkeypatch, "  ")


class TestRenameModel:
    def _run(self, monkeypatch, name_arg, **model_over):
        log = []
        monkeypatch.setattr(ontology_service, "get_model",
                            lambda mid: _fake_model(**model_over))
        monkeypatch.setattr(ontology_service, "get_metadata_conn", lambda: _RecConn(log))
        monkeypatch.setattr(ontology_service, "get_draft", lambda mid: {"has_draft": False})
        synced = []
        monkeypatch.setattr(ontology_service, "_trigger_kb_sync",
                            lambda mid: synced.append(mid))
        out = ontology_service.rename_model(1, name_arg, created_by="tester")
        return log, out, synced

    def test_rename_updates_self_and_family(self, monkeypatch):
        log, out, synced = self._run(monkeypatch, "新名字")
        assert out["mode"] == "updated" and out["changed_fields"] == ["name"]
        assert _family_updates(log) == [("新名字", 7, "旧名字", 1)]
        assert _self_rename_updates(log) == [("新名字", 1)]
        # 草案模型不动知识库，也不得写草案列（不凭空造待发布草案）
        assert synced == [] and _draft_updates(log) == []

    def test_rename_same_name_is_unchanged(self, monkeypatch):
        log, out, synced = self._run(monkeypatch, "旧名字")
        assert out["mode"] == "unchanged"
        assert [p for s, p in log if s.startswith("UPDATE")] == []
        assert synced == []

    def test_rename_active_triggers_kb_sync(self, monkeypatch):
        _, out, synced = self._run(monkeypatch, "新名字", status="active")
        assert out["mode"] == "updated" and synced == [1]

    def test_rename_system_or_archived_rejected(self, monkeypatch):
        with pytest.raises(ValueError, match="声明目录"):
            self._run(monkeypatch, "新名字", kind="system")
        with pytest.raises(ValueError, match="已归档"):
            self._run(monkeypatch, "新名字", status="archived")


class TestPatchModelScalarsRename:
    def test_name_only_delegates_to_rename_model(self, monkeypatch):
        seen = {}

        def fake_rename(model_id, name, *, created_by=""):
            seen["args"] = (model_id, name, created_by)
            return {"mode": "updated", "changed_fields": ["name"]}

        def _boom(*a, **k):
            raise AssertionError("仅改名不得写草案列")

        monkeypatch.setattr(ontology_service, "get_model", lambda mid: _fake_model())
        monkeypatch.setattr(ontology_service, "get_draft",
                            lambda mid: {"draft": "", "has_draft": False})
        monkeypatch.setattr(ontology_service, "rename_model", fake_rename)
        monkeypatch.setattr(ontology_service, "save_draft_only", _boom)
        out = ontology_service.patch_model_scalars(1, {"name": "新名字"}, created_by="u")
        assert seen["args"] == (1, "新名字", "u")
        assert out["changed_fields"] == ["name"]

    def test_name_with_doc_field_forwards_name_to_draft(self, monkeypatch):
        seen = {}

        def fake_draft(model_id, content, name=None, created_by="", strict=False):
            seen["name"] = name
            return {"validation_warnings": [], "destructive": False, "draft_pending": True}

        monkeypatch.setattr(ontology_service, "get_model", lambda mid: _fake_model())
        monkeypatch.setattr(ontology_service, "get_draft", lambda mid: {
            "draft": json.dumps({"domain": "", "description": "", "sources": []}),
            "has_draft": False,
        })
        monkeypatch.setattr(ontology_service, "save_draft_only", fake_draft)
        out = ontology_service.patch_model_scalars(
            1, {"name": "新名字", "domain": "零售"}, created_by="u")
        assert seen["name"] == "新名字"
        assert set(out["changed_fields"]) == {"name", "domain"}

    def test_same_name_is_noop(self, monkeypatch):
        monkeypatch.setattr(ontology_service, "get_model", lambda mid: _fake_model())
        monkeypatch.setattr(ontology_service, "get_draft",
                            lambda mid: {"draft": json.dumps({}), "has_draft": False})
        out = ontology_service.patch_model_scalars(1, {"name": "旧名字"})
        assert out["mode"] == "unchanged"
