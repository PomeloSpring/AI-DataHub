"""多语言管理（双入口共用 i18n 真源）定向回归：

- 深合并删除语义（"" / None / [] 删键并清空空壳，不冲掉兄弟译文，不改 base）；
- 白名单结构本地化（不动 xCol/yCol/paramKey/options[].value/filters.design/params[].default）；
- _localize_dashboard_row：zh 零变化，en 下发 label_map 与精确回落字段；
- 批量保存：上限/空表 400 语义、原域写权限逐条裁决、部分失败不回滚、单路径 patch；
- AI 起草：不落库、过滤幻觉 key 与中文回声、missing 显式报告、术语表失败显式中止；
- 路由状态码（400/404/502/503）与权限码 api_pattern 方法限定条目（读码绝无写路径）。
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.common import i18n
from backend.common.auth import get_current_user
from backend.modules.catalog.services import metrics_service
from backend.modules.viz.api import i18n_admin
import importlib

ds = importlib.import_module("backend.modules.viz.services.dashboard_service")
from backend.modules.viz.services import i18n_management_service as svc


# ── 1. merge_i18n_patch / parse_i18n_blob ────────────────────────────────────

def test_merge_i18n_patch_preserves_siblings_and_deletes_blank():
    base = {
        "name": {"en-US": "Old Name"},
        "config": {"en-US": {"description": "Keep desc", "title": "Old title"}},
        "params": {"en-US": [{"name": "site", "label": "Site"}]},
    }
    patch = {
        "name": {"en-US": "New Name"},
        "config": {"en-US": {"title": ""}},
    }
    merged = i18n.merge_i18n_patch(base, patch)
    assert merged == {
        "name": {"en-US": "New Name"},
        "config": {"en-US": {"description": "Keep desc"}},
        "params": {"en-US": [{"name": "site", "label": "Site"}]},
    }
    # base 不被改动（纯函数）
    assert base["config"]["en-US"]["title"] == "Old title"

    # 删除全部子键后清理空壳
    emptied = i18n.merge_i18n_patch(merged, {
        "name": {"en-US": None}, "config": {"en-US": {"description": "  "}}, "params": {"en-US": []},
    })
    assert emptied == {}


def test_merge_i18n_patch_rejects_bad_types():
    with pytest.raises(ValueError):
        i18n.merge_i18n_patch({}, ["not-dict"])
    with pytest.raises(ValueError):
        i18n.merge_i18n_patch({}, {"name": {"en-US": 123}})


def test_parse_i18n_blob_shapes():
    assert i18n.parse_i18n_blob('{"name": {"en-US": "A"}}') == {"name": {"en-US": "A"}}
    assert i18n.parse_i18n_blob(json.dumps('{"name": {"en-US": "B"}}')) == {"name": {"en-US": "B"}}
    assert i18n.parse_i18n_blob(None) == {}
    assert i18n.parse_i18n_blob("bad json") == {}


# ── 2. 白名单结构本地化 + _localize_dashboard_row ─────────────────────────────

def test_whitelist_overlays_never_touch_binding_keys():
    cfg = {"title": "标题", "xCol": "site_name", "yCol": "cnt", "xField": "site", "paramKey": "p1"}
    out, missing = i18n.localize_text_overlay(cfg, {"title": "Title", "xCol": "HACK"}, ("title",), missing_prefix="config")
    assert out["title"] == "Title"
    assert out["xCol"] == "site_name" and out["paramKey"] == "p1"
    assert missing == []

    params = [{"name": "start_time", "label": "开始日期", "default": "7d", "type": "string"}]
    out_p, mp = i18n.localize_named_list_overlay(
        params, [{"name": "start_time", "label": "Start Date", "default": "HACK"}], missing_prefix="params")
    assert out_p[0]["label"] == "Start Date"
    assert out_p[0]["default"] == "7d" and out_p[0]["name"] == "start_time"
    assert mp == []

    opts, mo = i18n.localize_option_labels(
        [{"value": "1", "label": "需处理"}, {"value": "0", "label": "正常"}],
        {"1": "Pending"})
    assert opts[0] == {"value": "1", "label": "Pending"}
    assert opts[1] == {"value": "0", "label": "正常"}
    assert mo == ["config.options"]


def test_localize_dashboard_row_zh_untouched_and_en_safe(monkeypatch):
    dash = {
        "name": "推送看板", "description": "描述", "i18n": {"name": {"en-US": "Push Board"}},
        "params": [{"name": "st", "label": "开始时间", "default": "1d"}],
        "filters": {"design": {"version": 1, "canvas": {"x": 1}}, "pageParams": [{"name": "st", "label": "开始时间"}]},
        "charts": [{
            "id": 11, "name": "趋势图", "config": {
                "title": "趋势", "xCol": "day", "yCol": "v",
                "options": [{"value": "1", "label": "开启"}],
                "columnLabels": {"cnt": "数量"},
            },
            "i18n": {"name": {"en-US": "Trend Chart"}, "config": {"en-US": {
                "title": "Trend", "xCol": "BAD", "columnLabels": {"cnt": "Count"},
                "optionLabels": {"1": "On"},
            }}},
        }],
    }
    zh_copy = json.loads(json.dumps(dash))
    tok = i18n.set_ui_locale("zh-CN")
    try:
        ds._localize_dashboard_row(zh_copy)
    finally:
        i18n.reset_ui_locale(tok)
    assert "label_map" not in zh_copy["charts"][0]
    assert "i18n_fallback_fields" not in zh_copy
    assert zh_copy["charts"][0]["config"]["title"] == "趋势"

    monkeypatch.setattr(ds, "_load_dictionary_label_maps",
                       lambda: {"columns": {"cnt": "CntFromDict"}, "values": {"开启": "Enabled", "1": "Enabled"}})
    tok = i18n.set_ui_locale("en-US")
    try:
        ds._localize_dashboard_row(dash)
    finally:
        i18n.reset_ui_locale(tok)

    assert dash["name"] == "Push Board" and dash["name_zh"] == "推送看板"
    assert dash["params"][0]["label"] == "开始时间"  # 未译保留中文
    assert dash["params"][0]["default"] == "1d"
    assert dash["filters"]["design"] == {"version": 1, "canvas": {"x": 1}}
    cfg = dash["charts"][0]["config"]
    assert dash["charts"][0]["name"] == "Trend Chart"
    assert cfg["title"] == "Trend" and cfg["xCol"] == "day"
    assert cfg["options"][0] == {"value": "1", "label": "On"}
    lm = dash["charts"][0]["label_map"]
    assert lm["columns"]["cnt"] == "Count"  # 图表级 columnLabels 覆盖字典级
    assert lm["values"]["开启"] == "Enabled"
    # 回落字段精确到具体未译项（标题已译不报，未译 param label 与 config.description 不存在的项不误报）
    assert "name" not in dash["charts"][0].get("i18n_fallback_fields", [])
    assert "config.title" not in dash["charts"][0].get("i18n_fallback_fields", [])
    assert any("params.st.label" in m for m in dash["i18n_fallback_fields"])


# ── 3. 批量保存（权限叠加 + 部分成功 + 单路径 patch）────────────────────────

def test_batch_save_validation_limits():
    with pytest.raises(ValueError):
        svc.batch_save_translations({"user_id": 1, "role": "admin"}, [])
    with pytest.raises(ValueError):
        svc.batch_save_translations({"user_id": 1, "role": "admin"},
                                    [{"key": f"metric:{i}:name", "en": "A"} for i in range(101)])


def test_batch_save_partial_success_and_sparse_patch(monkeypatch):
    db_blobs = {
        "adh_metrics": {7: {"name": {"en-US": "KeepOld"}}},
        "adh_dimensions": {8: {"value_labels": {"en-US": {"0": "Zero", "1": "One"}}}},
        "adh_dashboards": {5: {"params": {"en-US": [{"name": "other", "label": "Other En"}, {"name": "st", "label": "Old"}]}}},
    }
    captured = {}

    def fake_update_metric(mid, data, **kw):
        captured[f"metric:{mid}"] = data
        blob = i18n.merge_i18n_patch(db_blobs["adh_metrics"][mid], data["i18n"])
        db_blobs["adh_metrics"][mid] = blob
        return True

    def fake_update_dim(did, data, **kw):
        captured[f"dimension:{did}"] = data
        blob = i18n.merge_i18n_patch(db_blobs["adh_dimensions"][did], data["i18n"])
        db_blobs["adh_dimensions"][did] = blob
        return True

    def fake_update_dash(did, data, uid):
        captured[f"dashboard:{did}"] = data
        db_blobs["adh_dashboards"][did] = i18n.merge_i18n_patch(
            db_blobs["adh_dashboards"][did], data["i18n"])
        return True

    monkeypatch.setattr(svc.metrics_service, "update_metric", fake_update_metric)
    monkeypatch.setattr(svc.metrics_service, "update_dimension", fake_update_dim)
    monkeypatch.setattr(svc.dash_service, "update_dashboard", fake_update_dash)
    monkeypatch.setattr(svc, "execute_query", lambda sql, params=None: [{"i18n": json.dumps(db_blobs["adh_dashboards"][5])}] if "adh_dashboards" in sql else [])
    monkeypatch.setattr(svc, "check_dashboard_editable", lambda did, uid, role: did == 5)  # 5 可编，999 不可编
    monkeypatch.setattr(svc, "check_api_permission", lambda *a, **k: True)

    entries = [
        {"key": "metric:7:name", "en": "New En Name"},
        {"key": "dimension:8:valueLabel:0", "en": ""},  # 清空维度枚举英文
        {"key": "dashboard:5:param:st.label", "en": "Start Time"},
        {"key": "dashboard:999:name", "en": "Hacked"},  # 原域无权限
        {"key": "not:a:valid:key", "en": "x"},
    ]
    # dashboard:999 先放行 domain_perm 模拟 check_dashboard_editable False → 走 _domain_perm_for_spec
    res = svc.batch_save_translations({"user_id": 2, "role": "analyst"}, entries)
    assert res["total"] == 5 and res["succeeded"] == 3 and res["failed"] == 2
    by_key = {r["key"]: r for r in res["results"]}
    assert by_key["metric:7:name"]["ok"] is True
    assert by_key["dimension:8:valueLabel:0"]["ok"] is True
    assert by_key["dashboard:999:name"]["ok"] is False and "权限" in by_key["dashboard:999:name"]["error"]
    assert by_key["not:a:valid:key"]["ok"] is False

    # metric:7 name 改为 New En Name；dimension:8 valueLabel:0 删掉且不误伤 code=1
    assert db_blobs["adh_metrics"][7] == {"name": {"en-US": "New En Name"}}
    assert db_blobs["adh_dimensions"][8] == {"value_labels": {"en-US": {"1": "One"}}}
    # metric:7:name 单条 patch 只含 name 字段（不带前端整棵快照）
    assert set(captured["metric:7"].keys()) == {"i18n"}

    # dashboard:5 params：st 被改为 Start Time，other 保留
    plist = db_blobs["adh_dashboards"][5]["params"]["en-US"]
    assert {x["name"]: x["label"] for x in plist} == {"other": "Other En", "st": "Start Time"}


def test_metric_and_dimension_services_deep_merge_i18n(monkeypatch):
    captured = {}

    class FakeCursor:
        def __init__(self):
            self.rowcount = 1
            self._fetch = None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            if sql.startswith("SELECT"):
                self._fetch = {
                    "id": 7, "formula": "COUNT(*)", "datasource_id": 3,
                    "target_table": "", "target_column": "", "bound_object_key": "",
                    "i18n": json.dumps({"name": {"en-US": "Old"}, "value_labels": {"en-US": {"1": "One"}}}),
                }
            else:
                captured["sql"] = sql
                captured["params"] = params

        def fetchone(self):
            return self._fetch

    class FakeConn:
        def cursor(self):
            return FakeCursor()

    monkeypatch.setattr(metrics_service, "_write_connection", lambda connection=None: _fake_cm(FakeConn()))
    monkeypatch.setattr(metrics_service, "_sync_kb_after_dict_write", lambda ds_id=0, **k: None)
    monkeypatch.setattr(metrics_service, "_invalidate_b1_label_cache", lambda: None)

    assert metrics_service.update_metric(7, {"i18n": {"name": {"en-US": "New"}}}) is True
    i18n_json = [p for p in captured["params"] if isinstance(p, str) and '"value_labels"' in p][0]
    parsed = json.loads(i18n_json)
    assert parsed["name"]["en-US"] == "New" and parsed["value_labels"]["en-US"]["1"] == "One"
    assert captured["params"][-1] == 7 and "i18n = %s" in captured["sql"]


def _fake_cm(obj):
    from contextlib import contextmanager

    @contextmanager
    def _cm():
        yield obj
    return _cm()


# ── 4. AI 起草边界（不落库 / 术语失败中止 / 坏返回报错）────────────────────────

def test_ai_draft_never_persists_and_filters_output(monkeypatch):
    monkeypatch.setattr(svc, "list_glossary", lambda active_only=False: [{"zh_term": "看板", "en_term": "Dashboard"}])
    monkeypatch.setattr(svc, "_build_catalog", lambda user: ([
        {"key": "metric:1:name", "zh": "成功率"},
        {"key": "metric:2:name", "zh": "绑定率"},
        {"key": "metric:3:name", "zh": "覆盖率"},
    ], {}))
    monkeypatch.setattr(svc, "_call_llm_for_translations", lambda prompt, model_id=None: ({
        "metric:1:name": "Success Rate",
        "metric:2:name": "绑定率",          # 中文回声必须被剔除
        "evil:999:name": "Injected",       # 未请求的 key 必须忽略
    }, "test-model"))
    forbidden = lambda *a, **k: (_ for _ in ()).throw(AssertionError("AI 起草不得自动落库"))
    monkeypatch.setattr(svc.metrics_service, "update_metric", forbidden)
    monkeypatch.setattr(svc.dash_service, "update_dashboard", forbidden)
    monkeypatch.setattr(svc.metrics_service, "update_dimension", forbidden)

    res = svc.ai_draft({"user_id": 1, "role": "admin"}, ["metric:1:name", "metric:2:name", "metric:3:name", "bad:key"])
    assert res["drafts"] == {"metric:1:name": "Success Rate"}
    assert set(res["missing"]) == {"metric:2:name", "metric:3:name"}
    assert res["invalid"] == ["bad:key"]
    assert res["count"] == 1


def test_ai_draft_glossary_failure_aborts(monkeypatch):
    def boom(active_only=False):
        raise svc.GlossaryUnavailableError("术语表读取失败")
    monkeypatch.setattr(svc, "list_glossary", boom)
    called = []
    monkeypatch.setattr(svc, "_call_llm_for_translations", lambda *a, **k: called.append(1) or ({}, "m"))
    with pytest.raises(svc.GlossaryUnavailableError):
        svc.ai_draft({"user_id": 1, "role": "admin"}, ["metric:1:name"])
    assert called == []


def test_ai_draft_bad_llm_output_raises_runtime(monkeypatch):
    monkeypatch.setattr(svc, "list_glossary", lambda active_only=False: [])
    monkeypatch.setattr(svc, "_build_catalog", lambda user: ([{"key": "metric:1:name", "zh": "成功率"}], {}))
    monkeypatch.setattr(svc, "_call_llm_for_translations",
                       lambda *a, **k: (_ for _ in ()).throw(RuntimeError("AI 起草模型返回错误（HTTP 429）")))
    with pytest.raises(RuntimeError, match="429"):
        svc.ai_draft({"user_id": 1, "role": "admin"}, ["metric:1:name"])


# ── 5. CSV 导入导出 ──────────────────────────────────────────────────────────

def test_csv_export_import(monkeypatch):
    monkeypatch.setattr(svc, "_build_catalog", lambda user: ([
        {"key": "metric:1:name", "domain": "metric", "resource_name": "成功率", "parent_name": "指标字典",
         "field_label": "指标英文展示名", "zh": "成功率", "en": "Success, Rate"},
    ], {}))
    csv_text = svc.export_csv({"user_id": 1, "role": "admin"})
    assert csv_text.startswith("\ufeffkey,domain,")
    assert '"Success, Rate"' in csv_text

    seen = {}
    monkeypatch.setattr(svc, "batch_save_translations", lambda user, entries: seen.setdefault("e", entries) or {"ok": True})
    svc.import_csv({"user_id": 1, "role": "admin"}, csv_text)
    assert seen["e"] == [{"key": "metric:1:name", "en": "Success, Rate"}]

    with pytest.raises(ValueError):
        svc.import_csv({"user_id": 1}, "a,b\n1,2\n")
    with pytest.raises(ValueError):
        svc.import_csv({"user_id": 1}, "key,en\n" + "\n".join(f"k{i},v{i}" for i in range(101)))


# ── 6. 路由状态码与权限 pattern ───────────────────────────────────────────────

def _client(monkeypatch, svc_overrides=None):
    app = FastAPI()
    app.include_router(i18n_admin.router, prefix="/api/i18n-admin")
    app.dependency_overrides[get_current_user] = lambda: {"user_id": 1, "role": "admin"}
    for name, fn in (svc_overrides or {}).items():
        monkeypatch.setattr(svc, name, fn)
    return TestClient(app)


def test_route_error_codes(monkeypatch):
    client = _client(monkeypatch)
    assert client.put("/api/i18n-admin/batch-save", json={"items": []}).status_code == 400
    assert client.put("/api/i18n-admin/batch-save", json={"items": [{"key": "a"}] * 101}).status_code == 400
    assert client.get("/api/i18n-admin/items", params={"domain": "bogus"}).status_code == 400

    def raise_rt(*a, **k):
        raise RuntimeError("模型超时")
    monkeypatch.setattr(svc, "ai_draft", raise_rt)
    resp = client.post("/api/i18n-admin/ai-draft", json={"keys": ["metric:1:name"]})
    assert resp.status_code == 502 and "模型超时" in resp.json()["detail"]

    def raise_gloss(*a, **k):
        raise svc.GlossaryUnavailableError("术语表读取失败")
    monkeypatch.setattr(svc, "ai_draft", raise_gloss)
    assert client.post("/api/i18n-admin/ai-draft", json={"keys": ["metric:1:name"]}).status_code == 503

    monkeypatch.setattr(svc, "update_glossary", lambda gid, body: False)
    assert client.put("/api/i18n-admin/glossary/999", json={"en_term": "X"}).status_code == 404
    monkeypatch.setattr(svc, "delete_glossary", lambda gid: False)
    assert client.delete("/api/i18n-admin/glossary/999").status_code == 404


def test_migration_permission_rules_method_scoped(monkeypatch):
    """只持 i18n:read 的角色只能调 GET 只读口，任何写口一律拒。"""
    from backend.common import api_permission as ap

    registry_rows = [
        {"perm_code": "i18n:read", "api_pattern": (
            "GET /api/i18n-admin/overview,GET /api/i18n-admin/items,"
            "GET /api/i18n-admin/export,GET /api/i18n-admin/glossary"), "api_method": "GET"},
        {"perm_code": "i18n:manage", "api_pattern": (
            "PUT /api/i18n-admin/batch-save,POST /api/i18n-admin/ai-draft,"
            "POST /api/i18n-admin/import,POST /api/i18n-admin/glossary,"
            "PUT /api/i18n-admin/glossary/*,DELETE /api/i18n-admin/glossary/*"),
         "api_method": "POST,PUT,DELETE"},
    ]

    def fake_eq(sql, params=None):
        if "FROM adh_roles WHERE name" in sql:
            return [{"id": 99}]
        if "FROM adh_role_perms" in sql:
            return [{"perm_code": "i18n:read"}]
        if "FROM adh_perm_registry" in sql:
            return registry_rows
        return []

    monkeypatch.setattr("backend.common.db.execute_query", fake_eq)
    ap.invalidate_perm_cache()
    try:
        assert ap.check_api_permission("viewer", "GET", "/api/i18n-admin/items") is True
        assert ap.check_api_permission("viewer", "GET", "/api/i18n-admin/glossary") is True
        assert ap.check_api_permission("viewer", "PUT", "/api/i18n-admin/batch-save") is False
        assert ap.check_api_permission("viewer", "POST", "/api/i18n-admin/ai-draft") is False
        assert ap.check_api_permission("viewer", "POST", "/api/i18n-admin/glossary") is False
        assert ap.check_api_permission("viewer", "DELETE", "/api/i18n-admin/glossary/1") is False
    finally:
        ap.invalidate_perm_cache()


def test_main_mounts_i18n_admin_router():
    from pathlib import Path
    src = Path("backend/app/main.py").read_text(encoding="utf-8")
    assert 'mount("viz", i18n_admin_router, "/api/i18n-admin", ["i18n-admin"])' in src
    # 中间件精确 pattern 与路由声明路径一一对应
    paths = {("/api/i18n-admin" + r.path, m) for r in i18n_admin.router.routes for m in r.methods if m in ("GET", "PUT", "POST", "DELETE")}
    expected = {
        ("/api/i18n-admin/overview", "GET"), ("/api/i18n-admin/items", "GET"),
        ("/api/i18n-admin/export", "GET"), ("/api/i18n-admin/batch-save", "PUT"),
        ("/api/i18n-admin/import", "POST"), ("/api/i18n-admin/ai-draft", "POST"),
        ("/api/i18n-admin/glossary", "GET"), ("/api/i18n-admin/glossary", "POST"),
        ("/api/i18n-admin/glossary/{glossary_id}", "PUT"), ("/api/i18n-admin/glossary/{glossary_id}", "DELETE"),
    }
    assert expected.issubset(paths)
