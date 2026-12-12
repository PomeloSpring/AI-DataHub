"""本体「发布前快照」回归：留底 / 幂等 / 保留 20 份 / 回滚只落草案 / 留底失败即发布失败。

为什么需要：发布（publish_draft）会把草案提升为生效版并级联（对象表/图谱/知识库），
此前**没有发布前留底** —— 发错了只能另起版本，救不回「同一个模型刚发坏的那一版」。
本文件锁四件事（对应 `docker/mysql/ontology_model_snapshots_migration.sql`）：

1. 快照内容 = **发布前生效版正文**（不是草案），且留底发生在 save_draft **之前**；
2. 同一份生效版重复发布**不插重复行**（二次发布幂等，不吃满保留额度）；每模型只留最近 20 份；
3. **回滚只落草案**（save_draft_only, strict=False），不直写生效内容、不级联；
   回滚相对当前生效版必然「丢东西」，所以不能用 strict 拒死，改为把风险随回执带出；
4. **留底失败 = 发布失败**（SnapshotError 向上抛，save_draft 不得被执行）——
   没有留底的发布等于把安全网拆了还报成功（no-silent-degradation）。
"""
from __future__ import annotations

import json
import re

import pytest

from backend.modules.catalog.services import ontology_service as svc
from backend.modules.catalog.services import ontology_snapshots as snap

MID = 1501
EFF = json.dumps({"domain": "口腔", "objects": [
    {"key": "user", "display_name": "用户", "primary_table": "t_user",
     "properties": [{"name": "用户ID", "column": "user_id"}]},
    {"key": "company", "display_name": "企业", "primary_table": "t_company"},
]}, ensure_ascii=False)


# ───────────────────────── 内存版快照表 ─────────────────────────
class _Cur:
    """只实现 snapshots 模块用到的那几条 SQL（按归一化文本分派）。"""

    def __init__(self, state):
        self.state = state
        self.rows: list = []
        self.lastrowid = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def _rows_of(self, model_id):
        return sorted((r for r in self.state["rows"] if r["model_id"] == model_id),
                      key=lambda r: r["id"], reverse=True)

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        p = params or ()
        if self.state.get("boom"):
            raise RuntimeError("快照表写入失败（模拟）")
        if s.startswith("SELECT id, base_fingerprint FROM"):
            rows = self._rows_of(p[0])[:1]
            self.rows = [{"id": r["id"], "base_fingerprint": r["base_fingerprint"]} for r in rows]
        elif s.startswith("INSERT INTO"):
            new_id = self.state["next_id"]
            self.state["next_id"] += 1
            self.state["rows"].append({
                "id": new_id, "model_id": p[0], "base_fingerprint": p[1],
                "object_count": p[2], "json_content": p[3], "created_by": p[4],
                "created_at": "2026-12-09 10:00:00",
            })
            self.lastrowid = new_id
            self.rows = []
        elif s.startswith("SELECT id FROM") and "OFFSET" in s:
            self.rows = [{"id": r["id"]} for r in self._rows_of(p[0])[int(p[1]):int(p[1]) + 1]]
        elif s.startswith("DELETE FROM"):
            edge = int(p[1])
            self.state["rows"] = [r for r in self.state["rows"]
                                  if not (r["model_id"] == p[0] and r["id"] <= edge)]
            self.rows = []
        elif "COUNT(*)" in s:
            self.rows = [{"c": len(self._rows_of(p[0]))}]
        elif "OCTET_LENGTH" in s:
            self.rows = [{
                "id": r["id"], "base_fingerprint": r["base_fingerprint"],
                "object_count": r["object_count"], "created_by": r["created_by"],
                "created_at": r["created_at"],
                "size_bytes": len(r["json_content"].encode("utf-8")),
            } for r in self._rows_of(p[0])[:int(p[1])]]
        elif s.startswith("SELECT id, model_id"):
            hit = [r for r in self.state["rows"] if r["id"] == p[0] and r["model_id"] == p[1]]
            self.rows = [dict(hit[0])] if hit else []
        else:  # pragma: no cover — 新增 SQL 必须在这里显式补分支，否则测试静默失真
            raise AssertionError(f"未实现的 SQL 分支: {s}")

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Conn:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _Cur(self.state)

    def commit(self):
        pass


def _store(monkeypatch):
    state = {"rows": [], "next_id": 1, "boom": False}
    monkeypatch.setattr(snap, "get_metadata_conn", lambda: _Conn(state))
    return state


# ───────────────────────── 留底 / 幂等 / 保留 ─────────────────────────
class TestSnapshotStore:
    def test_snapshot_keeps_pre_publish_effective_content(self, monkeypatch):
        _store(monkeypatch)
        out = snap.create_snapshot(MID, EFF, created_by="admin")
        assert out["deduped"] is False
        assert out["base_fingerprint"] == svc._doc_fingerprint(EFF)
        assert out["object_count"] == 2
        got = snap.get_snapshot(MID, out["snapshot_id"])
        assert got["json_content"] == EFF
        assert got["created_by"] == "admin"

    def test_list_never_returns_the_body(self, monkeypatch):
        """列表只给人判「该回哪一份」：正文可达百 KB，不得随列表下发。"""
        _store(monkeypatch)
        snap.create_snapshot(MID, EFF)
        items = snap.list_snapshots(MID)
        assert len(items) == 1
        assert "json_content" not in items[0]
        assert items[0]["object_count"] == 2
        assert items[0]["size_bytes"] > 0

    def test_same_effective_content_is_deduped(self, monkeypatch):
        """二次发布幂等：生效版没变就不插重复行（否则 20 份额度被同一份内容吃光）。"""
        state = _store(monkeypatch)
        first = snap.create_snapshot(MID, EFF)
        second = snap.create_snapshot(MID, EFF)
        assert second["deduped"] is True
        assert second["snapshot_id"] == first["snapshot_id"]
        assert len(state["rows"]) == 1

    def test_keeps_only_the_last_twenty(self, monkeypatch):
        state = _store(monkeypatch)
        for i in range(25):
            snap.create_snapshot(MID, json.dumps({"objects": [], "n": i}, ensure_ascii=False))
        assert snap.KEEP == 20
        assert len(state["rows"]) == 20
        kept = {json.loads(r["json_content"])["n"] for r in state["rows"]}
        assert kept == set(range(5, 25)), "保留的必须是最新的 20 份"

    def test_write_failure_raises_instead_of_silently_skipping(self, monkeypatch):
        state = _store(monkeypatch)
        state["boom"] = True
        with pytest.raises(snap.SnapshotError) as ei:
            snap.create_snapshot(MID, EFF)
        assert "发布已阻断" in str(ei.value)

    def test_fingerprint_algorithm_matches_ontology_service(self):
        """两份实现必须同算法（快照模块不 import ontology_service，避免循环依赖）。"""
        for text in ("", "{}", EFF, "中文正文"):
            assert snap._doc_fingerprint(text) == svc._doc_fingerprint(text)

    def test_foreign_snapshot_is_not_readable(self, monkeypatch):
        _store(monkeypatch)
        out = snap.create_snapshot(MID, EFF)
        with pytest.raises(ValueError):
            snap.get_snapshot(MID + 1, out["snapshot_id"])


# ───────────────────────── 回滚只落草案 ─────────────────────────
class TestRollback:
    def _env(self, monkeypatch, kind="business"):
        _store(monkeypatch)
        calls: dict = {"draft": [], "direct": []}
        monkeypatch.setattr(svc, "get_model", lambda mid: {
            "id": mid, "name": "联耀业务本体", "status": "active", "kind": kind,
            "datasource_id": 7, "json_content": EFF})
        monkeypatch.setattr(svc, "save_draft_only", lambda mid, content, created_by="", strict=True: (
            calls["draft"].append({"content": content, "strict": strict, "by": created_by})
            or {"validation_warnings": ["发布会被阻断：会移除对象 company"], "destructive": True}))
        # 任何直写/级联入口被调用即判红
        monkeypatch.setattr(svc, "save_draft", lambda *a, **k: calls["direct"].append("save_draft"))
        monkeypatch.setattr(svc, "activate", lambda *a, **k: calls["direct"].append("activate"))
        return calls

    def test_rollback_writes_draft_and_never_touches_effective(self, monkeypatch):
        calls = self._env(monkeypatch)
        sid = snap.create_snapshot(MID, EFF)["snapshot_id"]
        out = snap.rollback_to_draft(MID, sid, created_by="admin")
        assert calls["direct"] == [], "回滚不得直写生效内容或触发级联"
        assert len(calls["draft"]) == 1
        assert calls["draft"][0]["content"] == EFF
        assert calls["draft"][0]["strict"] is False, (
            "回滚必然相对当前生效版丢东西，用 strict=True 会把每次回滚都拒死")
        assert out["draft_pending"] is True
        assert out["destructive"] is True
        assert out["warnings"], "回滚的风险必须随回执带出，不能只回 success"

    def test_rollback_refuses_system_model(self, monkeypatch):
        """系统能力本体由声明目录维护，回滚草案会被下次刷新覆盖 —— 给了入口就是骗人。"""
        self._env(monkeypatch, kind="system")
        sid = snap.create_snapshot(MID, EFF)["snapshot_id"]
        with pytest.raises(ValueError) as ei:
            snap.rollback_to_draft(MID, sid)
        assert "系统能力本体" in str(ei.value)


# ───────────────────────── publish 前置钩子 ─────────────────────────
class TestPublishHook:
    def _env(self, monkeypatch, snapshot_impl=None):
        order: list = []
        monkeypatch.setattr(svc, "get_model", lambda mid: {
            "id": mid, "name": "联耀业务本体", "status": "active", "kind": "business",
            "datasource_id": 7, "json_content": EFF})

        class _DraftCur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                self.sql = sql

            def fetchone(self):
                if "draft_json_content, draft_base_stamp" in self.sql:
                    return {"draft_json_content": EFF, "draft_base_stamp": svc._doc_fingerprint(EFF)}
                return None

        class _DraftConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def cursor(self):
                return _DraftCur()

            def commit(self):
                pass

        monkeypatch.setattr(svc, "get_metadata_conn", lambda: _DraftConn())
        monkeypatch.setattr(svc, "save_draft", lambda mid, content, allow_full_regenerate=False: (
            order.append("save_draft") or {"id": mid, "object_count": 2, "validation_warnings": []}))

        def _default_snapshot(mid, content, *, created_by=""):
            order.append(f"snapshot:{content == EFF}")
            return {"snapshot_id": 9, "deduped": False, "base_fingerprint": "x",
                    "object_count": 2, "kept": 1}

        monkeypatch.setattr(snap, "create_snapshot", snapshot_impl or _default_snapshot)
        return order

    def test_snapshot_is_taken_before_effective_content_changes(self, monkeypatch):
        order = self._env(monkeypatch)
        result = svc.publish_draft(MID, published_by="admin")
        assert order == ["snapshot:True", "save_draft"], (
            "快照必须在 save_draft 之前留：save_draft 一跑完生效版就已被改写，"
            "再留底就留成了「发布后」的内容")
        assert result["snapshot"]["snapshot_id"] == 9

    def test_publish_is_blocked_when_snapshot_fails(self, monkeypatch):
        def _boom(mid, content, *, created_by=""):
            raise snap.SnapshotError("快照表写入失败，发布已阻断")

        order = self._env(monkeypatch, snapshot_impl=_boom)
        with pytest.raises(snap.SnapshotError):
            svc.publish_draft(MID, published_by="admin")
        assert "save_draft" not in order, "留底失败时生效内容不得被改写"

    def test_publish_without_draft_does_not_create_a_snapshot(self, monkeypatch):
        """前置校验失败的发布不该产生快照（否则清单里全是「从未发布过」的留底）。"""
        order: list = []

        def _should_not_run(mid, content, *, created_by=""):
            order.append("snapshot")
            return {}

        monkeypatch.setattr(svc, "get_model", lambda mid: {
            "id": mid, "name": "x", "status": "active", "kind": "business",
            "datasource_id": 7, "json_content": EFF})

        class _EmptyCur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                self.sql = sql

            def fetchone(self):
                return {"draft_json_content": "", "draft_base_stamp": ""}

        class _EmptyConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def cursor(self):
                return _EmptyCur()

            def commit(self):
                pass

        monkeypatch.setattr(svc, "get_metadata_conn", lambda: _EmptyConn())
        monkeypatch.setattr(snap, "create_snapshot", _should_not_run)
        with pytest.raises(ValueError):
            svc.publish_draft(MID)
        assert order == []


# ───────────────────────── 源码级接线 ─────────────────────────
def test_rollback_route_is_gated_by_ontology_save():
    """回滚端点必须过 require_write_perm('ontology:save')（中间件之外的第二道闸）。"""
    import ast
    import os

    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "backend/modules/catalog/api/ontology.py")
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "rollback_model_snapshot"), None)
    assert fn is not None, "回滚端点缺失"
    body = ast.get_source_segment(src, fn) or ""
    assert "require_write_perm" in body and "ontology:save" in body
    assert re.search(r"@router\.post\(\"/models/\{model_id\}/snapshots/\{snapshot_id\}/rollback\"\)",
                     src), "回滚必须是 POST + 字面量后缀锚定（权限条目按此形态登记）"
