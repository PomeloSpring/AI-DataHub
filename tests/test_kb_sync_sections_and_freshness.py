"""批次三契约：KB 分对象源同步/幂等/trailing 节流、per-model 锁、doc_stale 新鲜度与标签/术语治理。

全部离线桩测试（不触发真实 qmind CLI / 不写库）。
"""
import json
import threading
import time
from datetime import datetime

import pytest

from backend.modules.catalog.services import ontology_kb_sync as ks
from backend.modules.catalog.services import ontology_service as osvc
from backend.modules.catalog.services import metrics_service as ms
from backend.modules.catalog.services.term_service import TermService
from backend.modules.mind.rag import qmind_retriever as qr


def _payload(res):
    assert isinstance(res, dict) and res.get("content"), res
    return json.loads(res["content"][0]["text"])


# ── 1. to_cloud_sections 分对象渲染契约 ──────────────────────────────


class TestCloudSections:
    def _doc(self):
        return {
            "domain": "旧域名字段",
            "description": "业务简介",
            "objects": [
                {"key": "user", "display_name": "用户", "properties": [{"name": "账号"}]},
                {"key": "order", "display_name": "订单"},
            ],
        }

    def test_each_section_has_single_object_title_and_visible_stamp(self):
        model = {"id": 42, "name": "联耀最新模型", "updated_at": datetime(2026, 12, 31, 10, 0, 0)}
        secs = osvc.to_cloud_sections(self._doc(), model=model)
        assert [s["section_key"] for s in secs] == ["overview", "user", "order"]
        for s in secs:
            md = s["markdown"]
            assert md.startswith("<!-- model-version-stamp model_id=42 ")
            assert "本体版本 model_id=42 model_version=2026-12-31T10:00:00" in md
            h1 = next(l for l in md.splitlines() if l.startswith("# "))
            assert h1.startswith("# 联耀最新模型｜")
            assert "旧域名字段" not in h1
        assert secs[0]["markdown"].count("## 业务对象:") == 0
        for idx, key in ((1, "user"), (2, "order")):
            md = secs[idx]["markdown"]
            assert md.count("## 业务对象:") == 1
            assert f"({key})" in md
            keys = qr.extract_object_keys([{"content": md}])
            assert keys == [key]

    def test_source_title_stable_contains_model_id_and_section_key(self):
        t = ks._section_source_title(42, '联耀/模型 "A" 测试', "user")
        assert t.startswith("本体模型[m42]-") and t.endswith("-suser.md")
        assert " " not in t and "/" not in t

    def test_to_cloud_md_keeps_legacy_extract_contract(self):
        md = osvc.to_cloud_md(self._doc(), model_name="联耀最新模型")
        assert qr.extract_object_keys([{"content": md}]) == ["user", "order"]


# ── 2. per-model 锁 + 先删后传 + synced_titles 幂等与改名/失败语义 ─────


def _stub_sync_env(monkeypatch, sections=None, sources_by_nb=None, state_write=None,
                   titles_by_pair=None):
    model_holder = {
        "model": {"id": 101, "name": "模型A", "status": "active", "kind": "business",
                  "datasource_id": 7, "updated_at": "2026-12-24T10:00:00", "json_content": "{}"}
    }
    monkeypatch.setattr("backend.modules.catalog.services.ontology_service.get_model",
                        lambda mid: dict(model_holder["model"]))
    monkeypatch.setattr(ks, "sync_targets_for_model",
                        lambda m: [{"id": 1, "name": "库A", "notebook_id": "nb-a", "datasource_id": 7}])
    monkeypatch.setattr(ks, "ensure_notebook", lambda kb: (kb["notebook_id"], ""))
    sec_list = sections or [
        {"section_key": "overview", "source_title": ks._section_source_title(101, model_holder["model"]["name"], "overview"), "markdown": "# ov\n"},
        {"section_key": "user", "source_title": ks._section_source_title(101, model_holder["model"]["name"], "user"), "markdown": "# user\n"},
    ]
    # 默认根据当前模型名动态生成标题（模拟改名后 source_title 随之变化）
    def _secs(m):
        if sections is not None:
            return sections
        name = m["name"]
        return [
            {"section_key": "overview", "source_title": ks._section_source_title(m["id"], name, "overview"), "markdown": "# ov\n"},
            {"section_key": "user", "source_title": ks._section_source_title(m["id"], name, "user"), "markdown": "# u\n"},
        ]
    monkeypatch.setattr(ks, "_render_cloud_sections", _secs)
    nb_sources = sources_by_nb if sources_by_nb is not None else {"nb-a": []}
    monkeypatch.setattr(ks, "_list_notebook_sources", lambda nb: [dict(s) for s in nb_sources.get(nb, [])])
    tmap = titles_by_pair if titles_by_pair is not None else {}
    monkeypatch.setattr(ks, "_read_synced_titles", lambda mid, kid: list(tmap.get((mid, kid), [])))
    deleted = []
    uploaded = []

    def _fake_cli(args):
        if args[:2] == ["source", "delete"]:
            sid = args[-1]
            deleted.append((args[3], sid))
            for nb_list in nb_sources.values():
                for s in list(nb_list):
                    if str(s.get("id")) == sid:
                        nb_list.remove(s)
            return {"deleted": True}
        return {"ok": True}

    monkeypatch.setattr(ks, "_run_cli", _fake_cli)
    def _up(nb, title, md):
        uploaded.append((nb, title))
        return True, ""
    monkeypatch.setattr(ks, "_upload_markdown", _up)
    writes = []
    def _ws(model_id, ds, nb, ver, status, error="", kb_id=0, synced_titles=None):
        writes.append({"model_id": model_id, "status": status, "error": error,
                       "kb_id": kb_id, "synced_titles": synced_titles, "version": ver})
        if state_write is not None:
            state_write(**writes[-1])
    monkeypatch.setattr(ks, "_write_state", _ws)
    return model_holder, nb_sources, deleted, uploaded, writes


class TestSyncSectionsLifecycle:
    def test_rename_deletes_synced_titles_marker_and_legacy_not_external(self, monkeypatch):
        # notebook 现有：上次 overview 旧标题、孤儿旧名 [m101] 标题、legacy 标题、外部手工文档
        nb = [
            {"id": "s1", "title": "本体模型[m101]-旧模型名-sorder.md"},
            {"id": "s2", "title": "本体模型-模型B.md"},
            {"id": "s3", "title": "外部手工口径文档.md"},
        ]
        m_holder, nb_sources, deleted, uploaded, writes = _stub_sync_env(
            monkeypatch, sources_by_nb={"nb-a": nb},
            titles_by_pair={(101, 1): ["本体模型[m101]-旧模型名-soverview.md", "外部别名不应删.md"]})
        m_holder["model"]["name"] = "模型B"
        res = ks.sync_model_to_qmind(101)
        assert res["synced"] == 1 and res["targets"] == ["库A"]
        assert set(uploaded) == {
            ("nb-a", "本体模型[m101]-模型B-soverview.md"),
            ("nb-a", "本体模型[m101]-模型B-suser.md"),
        }
        remaining_titles = [s["title"] for s in nb_sources["nb-a"]]
        # 外部手工文档绝不动；synced_titles 里非本平台前缀的伪造标题也不删
        assert "外部手工口径文档.md" in remaining_titles
        # s1（同 model_id 旧 section）、s2（legacy 同名）均已删
        assert "本体模型[m101]-旧模型名-sorder.md" not in remaining_titles
        assert "本体模型-模型B.md" not in remaining_titles
        assert writes[-1]["status"] == "success"
        st = json.loads(writes[-1]["synced_titles"])
        assert st == sorted(set(st)) or len(st) == 2
        assert all(t.startswith("本体模型[m101]-模型B-") for t in st)

    def test_single_section_failure_marks_failed_without_updating_synced_titles(self, monkeypatch):
        _, _, _, _, writes = _stub_sync_env(monkeypatch)
        monkeypatch.setattr(ks, "_upload_markdown",
                            lambda nb, title, md: (False, "boom") if title.endswith("-suser.md") else (True, ""))
        res = ks.sync_model_to_qmind(101)
        assert res["synced"] == 0 and res["failed_targets"] == ["库A"]
        assert "boom" in res["error"]
        assert len(writes) == 1 and writes[0]["status"] == "failed"
        assert writes[0]["synced_titles"] is None

    def test_inactive_model_removes_all_model_sections(self, monkeypatch):
        nb = [
            {"id": "s1", "title": "本体模型[m101]-模型A-soverview.md"},
            {"id": "s2", "title": "本体模型[m101]-模型A-suser.md"},
            {"id": "s3", "title": "外部手工.md"},
        ]
        m_holder, nb_sources, deleted, uploaded, writes = _stub_sync_env(
            monkeypatch, sources_by_nb={"nb-a": nb})
        m_holder["model"]["status"] = "draft"
        monkeypatch.setattr(ks, "_has_active_version_with_name", lambda *a, **k: True)
        res = ks.sync_model_to_qmind(101)
        assert res.get("removed") == 2
        assert uploaded == []
        assert [s["title"] for s in nb_sources["nb-a"]] == ["外部手工.md"]
        assert writes[-1]["status"] == "removed" and writes[-1]["synced_titles"] == "[]"

    def test_per_model_lock_serializes_concurrent_syncs(self, monkeypatch):
        active_in_crit = 0
        max_active = 0
        lock = threading.Lock()

        def _slow_list(nb):
            nonlocal active_in_crit, max_active
            with lock:
                active_in_crit += 1
                max_active = max(max_active, active_in_crit)
            time.sleep(0.03)
            with lock:
                active_in_crit -= 1
            return []

        _stub_sync_env(monkeypatch)
        monkeypatch.setattr(ks, "_list_notebook_sources", _slow_list)
        threads = [threading.Thread(target=ks.sync_model_to_qmind, args=(101,)) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert max_active == 1, "同一 model_id 的删旧-上传临界区必须串行不交错"
        assert ks._model_lock(101) is ks._model_lock(101)
        assert ks._model_lock(101) is not ks._model_lock(102)

    def test_write_state_synced_titles_and_fallback(self, monkeypatch):
        calls = []

        def _exec(sql, params=None):
            calls.append((sql, params))
            if "synced_titles" in sql:
                raise RuntimeError("Unknown column 'synced_titles'")
            return None

        monkeypatch.setattr("backend.common.db.execute_query", _exec)
        ks._write_state(1, 2, "nb", "v1", "success", "", kb_id=3, synced_titles='["t1"]')
        assert len(calls) == 2 and "synced_titles" in calls[0][0] and "synced_titles" not in calls[1][0]

        calls.clear()
        monkeypatch.setattr("backend.common.db.execute_query", lambda sql, params=None: calls.append((sql, params)))
        ks._write_state(1, 2, "nb", "v1", "failed", "err", kb_id=3)
        assert len(calls) == 1 and "synced_titles" not in calls[0][0]

    def test_migration_sql_idempotent_shape(self):
        import pathlib
        p = pathlib.Path("docker/mysql/ontology_kb_sync_titles_migration.sql")
        txt = p.read_text(encoding="utf-8")
        assert "information_schema.COLUMNS" in txt
        assert "COLUMN_NAME = 'synced_titles'" in txt
        assert "ADD COLUMN synced_titles" in txt
        assert "\nUSE " not in txt.upper()


# ── 3. trailing 字典节流不丢尾部变更 + 精确 dirty 模型集 ─────────────


class TestDictTrailingSync:
    def _reset(self, monkeypatch):
        monkeypatch.setattr(ks, "_DICT_SYNC_PENDING", set())
        monkeypatch.setattr(ks, "_DICT_SYNC_LAST", {})
        monkeypatch.setattr(ks, "_DICT_SYNC_TIMER", None)

    def test_window_changes_merged_not_dropped_and_only_dirty_models(self, monkeypatch):
        self._reset(monkeypatch)
        monkeypatch.setattr(ks, "_DICT_SYNC_GAP_SEC", 60)
        scheduled = []

        def _fake_sched(delay):
            ks._DICT_SYNC_TIMER = object()
            scheduled.append(round(float(delay), 1))

        monkeypatch.setattr(ks, "_schedule_dict_sync_timer_locked", _fake_sched)
        pushed = []
        dirty_map = {"user": {11}, "company": {22}}

        def _fake_resolve(ds=0, model_ids=None, bound_object_key=None):
            return set(dirty_map.get(bound_object_key, set()))

        monkeypatch.setattr(ks, "_resolve_dict_dirty_models", _fake_resolve)
        monkeypatch.setattr(ks, "sync_model_to_qmind",
                            lambda mid: pushed.append(mid) or {"synced": 1})

        ks.trigger_sync_for_dict_change(bound_object_key="user")
        assert scheduled == [0.0] and ks._DICT_SYNC_PENDING == {11}
        # 窗口内第二次变更：不得直接 return 丢弃，而是进入 pending 合并
        ks.trigger_sync_for_dict_change(bound_object_key="company")
        assert ks._DICT_SYNC_PENDING == {11, 22} and scheduled == [0.0]

        ks._flush_dict_sync()
        assert pushed == [11, 22] and ks._DICT_SYNC_PENDING == set()
        assert ks._DICT_SYNC_TIMER is None and scheduled == [0.0]

        # 推送过程中又到达新变更 → 下一轮 trailing 定时补推，不丢
        def _push_with_new(mid):
            pushed.append(mid)
            if mid == 33:
                ks.trigger_sync_for_dict_change(bound_object_key="company")
            return {"synced": 1}

        monkeypatch.setattr(ks, "sync_model_to_qmind", _push_with_new)
        monkeypatch.setattr(ks, "_resolve_dict_dirty_models",
                            lambda ds=0, model_ids=None, bound_object_key=None: {33} if bound_object_key == "other" else {22})
        ks.trigger_sync_for_dict_change(bound_object_key="other")
        ks._flush_dict_sync()
        # 33 推送内触发 company(22) → 进入下一轮 pending 并补排了 60s timer
        assert pushed == [11, 22, 33] and ks._DICT_SYNC_PENDING == {22}
        assert scheduled[-1] == 60.0
        # trailing timer 到期冲刷补推 22，不丢尾部变更
        monkeypatch.setattr(ks, "sync_model_to_qmind", lambda mid: pushed.append(mid) or {"synced": 1})
        ks._flush_dict_sync()
        assert pushed == [11, 22, 33, 22] and ks._DICT_SYNC_PENDING == set()

    def test_bound_object_key_maps_only_affected_models_in_sql(self, monkeypatch):
        calls = []

        def _exec(sql, params=None):
            calls.append(sql)
            return [{"model_id": 7}]

        monkeypatch.setattr("backend.common.db.execute_query", _exec)
        got = ks._resolve_dict_dirty_models(0, bound_object_key="user_company_membership")
        assert got == {7}
        assert len(calls) == 1 and "adh_ontology_objects" in calls[0]
        assert "m.status = 'active'" in calls[0]

    def test_metrics_service_passes_bound_object_key(self, monkeypatch):
        seen = []
        monkeypatch.setattr(
            "backend.modules.catalog.services.ontology_kb_sync.trigger_sync_for_dict_change",
            lambda ds=0, model_ids=None, bound_object_key=None: seen.append((ds, bound_object_key)))
        ms._sync_kb_after_dict_write(0, bound_object_key="user")
        assert seen == [(0, "user")]


# ── 4. doc_stale 新鲜度（按 model_id + 可见戳 + ds=0） ────────────────


class TestDocFreshnessByModel:
    def test_visible_text_stamp_and_aggregate_ds0(self, monkeypatch):
        monkeypatch.setattr(ks, "active_version_by_model", lambda mids: {"42": "v2026"})
        chunks = [{"content": "# 标题\n本体版本 model_id=42 model_version=v2026\n正文"}]
        out = qr._evaluate_doc_freshness(0, chunks)
        assert out["doc_stale"] is False
        stamps = qr._extract_doc_stamps(chunks)
        assert len(stamps) == 1 and stamps[0]["model_id"] == "42"

    def test_html_stripped_only_visible_stamp_survives(self, monkeypatch):
        monkeypatch.setattr(ks, "active_version_by_model", lambda mids: {"1": "v2"})
        md = ks._version_header({"id": 1, "updated_at": "v2"}) + "本体版本 model_id=1 model_version=v2\n"
        # 模拟 QMind 分块剥掉 HTML 注释
        stripped = "\n".join(l for l in md.splitlines() if "model-version-stamp" not in l)
        assert qr._evaluate_doc_freshness(0, [{"content": stripped}])["doc_stale"] is False

    def test_multi_model_one_lagging_or_inactive_is_stale(self, monkeypatch):
        monkeypatch.setattr(ks, "active_version_by_model", lambda mids: {"1": "v2", "2": "v9"})
        chunks = [{"content": "本体版本 model_id=1 model_version=v2"},
                  {"content": "本体版本 model_id=2 model_version=v8"},
                  {"content": "外部 FAQ 无戳内容"}]
        out = qr._evaluate_doc_freshness(0, chunks)
        assert out["doc_stale"] is True and out["stale_model_ids"] == ["2"]

        monkeypatch.setattr(ks, "active_version_by_model", lambda mids: {"1": "v2"})
        out2 = qr._evaluate_doc_freshness(0, [
            {"content": "本体版本 model_id=1 model_version=v2"},
            {"content": "本体版本 model_id=3 model_version=v3"},
        ])
        assert out2["doc_stale"] is True and "3" in out2["stale_model_ids"]

    def test_external_faq_without_stamp_is_none_not_overwritten(self, monkeypatch):
        monkeypatch.setattr(ks, "active_version_by_model", lambda mids: {"1": "v2"})
        assert qr._evaluate_doc_freshness(0, [{"content": "外部 FAQ"}])["doc_stale"] is None


# ── 5. 标签 / NONE / derived_metrics 去重 / 术语 is_active 与白名单 ────


class TestLabelsDerivedAndGlossary:
    def test_labels_none_and_derived_dedup_in_cloud_sections(self):
        doc = {"domain": "D", "objects": [{
            "key": "user", "display_name": "用户",
            "metrics": ["注册用户数", "活跃度打分"],
        }]}
        dm = {"user": [
            {"name": "注册用户数", "certified": True, "unit": "人", "agg_type": "NONE", "description": "口径A"},
            {"name": "未认证口径", "certified": False, "unit": "条", "agg_type": "COUNT", "description": "口径B"},
        ]}
        secs = osvc.to_cloud_sections(doc, model={"id": 5, "name": "M", "updated_at": "v1"}, dict_metrics=dm)
        user_md = next(s["markdown"] for s in secs if s["section_key"] == "user")
        assert "[已生效·已认证]" in user_md and "[已生效·未认证]" in user_md and "[草稿]" not in user_md
        assert "已生效" in user_md  # 图例说明
        assert "/NONE" not in user_md
        assert "单位/聚合：人\n" in user_md
        assert "对象级计算字段（未登记为指标字典口径）" in user_md
        assert "- 活跃度打分" in user_md
        # 已注册指标只出现一次（不在计算字段段重复）
        calc_part = user_md.split("### 对象级计算字段", 1)[1]
        assert "注册用户数" not in calc_part

    def test_object_extra_view_derived_dedup(self):
        from backend.modules.mind.execution.sdk_tools import ontology_view as ov
        obj = {"key": "user", "metrics": ["注册用户数", "内部打分"]}
        out = ov.object_dynamic_view(obj, dict_metric_names={"注册用户数"})
        dm = out.get("derived_metrics") or []
        names = [x.get("name") if isinstance(x, dict) else x for x in dm]
        assert "注册用户数" not in names and "内部打分" in names

    def test_term_service_filters_inactive_by_default(self, monkeypatch):
        import backend.modules.catalog.services.term_service as ts_mod
        sqls = []

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                sqls.append(sql)

            def fetchone(self):
                return {"total": 0}

            def fetchall(self):
                return []

        class Conn:
            def cursor(self):
                return Cur()

            def close(self):
                pass

        monkeypatch.setattr(ts_mod, "get_metadata_conn", lambda: Conn())
        TermService.list_terms(1, 10)
        TermService.search_terms(["活跃用户"])
        assert all("is_active = 1" in s for s in sqls)
        sqls.clear()
        TermService.list_terms(1, 10, include_inactive=True)
        TermService.search_terms(["活跃用户"], include_inactive=True)
        assert all("is_active = 1" not in s for s in sqls)

    def test_get_glossary_whitelist_strips_physical_fields(self, monkeypatch):
        import asyncio
        from backend.modules.mind.execution.sdk_tools.semantic_tools import get_glossary

        raw_row = {
            "id": 1, "term_cn": "企业用户类型", "term_en": "company_user_type",
            "term_aliases": "用户类型", "term_type": "enum", "description": "业务说明",
            "target_table": "t_user_company", "target_column": "user_type",
            "calculation": "CASE WHEN user_type=2 THEN 1 END", "is_active": 1,
            "matched_keywords": ["企业用户类型"],
        }
        monkeypatch.setattr(TermService, "search_terms", staticmethod(lambda words: {"items": [dict(raw_row)], "total": 1}))
        monkeypatch.setattr(TermService, "list_terms", staticmethod(lambda *a, **k: {"items": [dict(raw_row)], "total": 1}))

        r1 = _payload(asyncio.run(get_glossary({"keywords": "企业用户类型"})))
        r2 = _payload(asyncio.run(get_glossary({})))
        for r in (r1, r2):
            assert r["items"]
            for it in r["items"]:
                for forbidden in ("target_table", "target_column", "calculation", "is_active"):
                    assert forbidden not in it
                assert it["term_cn"] == "企业用户类型"
