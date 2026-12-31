"""save_metric / save_dimension 局部更新安全合并与 is_active 保持契约（§6.A-1）。

回归历史地雷：只传 id + description 更新会把 aliases 清成 []、value_labels 写成 NULL、
is_active 置 0（停用生效行）、name_en 被空 name 覆盖；schema 非 Optional 导致局部更新被入参拦截。
"""
from __future__ import annotations

import asyncio
import json

from backend.modules.catalog.services import metrics_service as ms
from backend.modules.mind.execution.sdk_tools import ontology_tools as ot


class _Ctx:
    username = "alice"
    user_id = 7
    workspace_id = 1
    extra = {}


def _run(coro):
    return asyncio.run(coro)


def _payload(res):
    text = "".join(b.get("text", "") for b in (res.get("content") or []))
    return json.loads(text), bool(res.get("isError"))


def _setup_common(monkeypatch, existing: dict):
    monkeypatch.setattr(
        "backend.modules.mind.execution.sdk_tools.context.get_execution_context", lambda: _Ctx())
    perms: list[str] = []

    def _perm(code, label):
        perms.append(code)
        if code == "ontology:publish":
            raise PermissionError(f"角色未授予「{code}」权限")

    monkeypatch.setattr(ot, "_require_write_perm", _perm)
    monkeypatch.setattr(ot, "_reject_datasource_arg", lambda *a, **k: None)
    monkeypatch.setattr(ot, "_dict_full_row", lambda table, row_id: dict(existing))
    monkeypatch.setattr(ot, "_dict_row", lambda table, row_id: {
        "name": existing.get("name") or existing.get("display_name") or "测试行",
        "target_table": existing.get("target_table") or "t_case",
        "target_column": existing.get("target_column") or "c_col",
    })
    return perms


def _metric_row():
    return {
        "id": 11, "name": "案例数量", "name_en": "case_count",
        "display_name": "案例数量", "formula": "COUNT(t.id)", "agg_type": "count",
        "unit": "例", "category": "客户", "tags": '["基础"]', "description": "原说明",
        "aliases": '["案例总数", "案件量"]', "bound_object_key": "case",
        "target_table": "t_case", "is_active": 1,
    }


def _dim_row():
    return {
        "id": 22, "name": "用户类型", "name_en": "user_type",
        "category": "属性", "description": "原维度说明", "aliases": '["类型"]',
        "value_labels": '{"1": "医院", "2": "技工所"}', "bound_object_key": "user",
        "target_table": "t_user", "target_column": "user_type", "is_active": 1,
    }


def test_save_metric_partial_update_preserves_fields_and_is_active(monkeypatch):
    perms = _setup_common(monkeypatch, _metric_row())
    captured = {}
    monkeypatch.setattr(ms, "update_metric",
                        lambda mid, data: captured.update(id=mid, data=dict(data)) or True)
    monkeypatch.setattr(ms, "create_metric",
                        lambda data: (_ for _ in ()).throw(AssertionError("不应走新建")))

    res = _run(ot.save_metric({"id": 11, "description": "新口径说明"}))
    body, is_err = _payload(res)
    assert not is_err, body
    assert captured["id"] == 11
    data = captured["data"]
    assert data["description"] == "新口径说明"
    assert data["is_active"] == 1, "更新省略 publish/is_active 必须保留原 is_active=1"
    assert "aliases" not in data and "tags" not in data and "formula" not in data
    assert "agg_type" not in data and "unit" not in data and "category" not in data
    assert "name" not in data and "value_labels" not in data
    assert "ontology:publish" not in perms, "未改变状态不应要求 ontology:publish"
    assert "adh_ontology_kb_sync_state" in body["note"]
    assert "建模页" not in body["note"]


def test_save_metric_explicit_empty_list_clears_and_name_not_overwritten(monkeypatch):
    _setup_common(monkeypatch, _metric_row())
    captured = {}
    monkeypatch.setattr(ms, "update_metric",
                        lambda mid, data: captured.update(data=dict(data)) or True)
    res = _run(ot.save_metric({"id": 11, "aliases": [], "tags": []}))
    body, is_err = _payload(res)
    assert not is_err and body["success"]
    assert captured["data"]["aliases"] == [] and captured["data"]["tags"] == []
    assert "name" not in captured["data"] and "display_name" not in captured["data"]


def test_save_metric_is_active_false_requires_publish_perm(monkeypatch):
    _setup_common(monkeypatch, _metric_row())
    called = []
    monkeypatch.setattr(ms, "update_metric", lambda *a, **k: called.append(1))
    body, is_err = _payload(_run(ot.save_metric({"id": 11, "is_active": False})))
    assert is_err and "ontology:publish" in body["error"] and not called

    # 授予 ontology:publish 后停用成功
    monkeypatch.setattr(ot, "_require_write_perm", lambda *a, **k: None)
    captured = {}
    monkeypatch.setattr(ms, "update_metric",
                        lambda mid, data: captured.update(data=dict(data)) or True)
    body, is_err = _payload(_run(ot.save_metric({"id": 11, "is_active": False})))
    assert not is_err and captured["data"]["is_active"] == 0
    assert "已停用" in body["note"]


def test_save_dimension_partial_update_keeps_value_labels_and_column(monkeypatch):
    _setup_common(monkeypatch, _dim_row())
    captured = {}
    monkeypatch.setattr(ms, "update_dimension",
                        lambda did, data: captured.update(id=did, data=dict(data)) or True)
    resolved = []
    monkeypatch.setattr(ms, "resolve_object_property",
                        lambda *a: resolved.append(a) or {"matched": True, "table": "t", "column": "c"})

    body, is_err = _payload(_run(ot.save_dimension({"id": 22, "description": "改描述"})))
    assert not is_err, body
    data = captured["data"]
    assert data["description"] == "改描述" and data["is_active"] == 1
    assert "value_labels" not in data and "aliases" not in data and "name_en" not in data
    assert "target_column" not in data and "target_table" not in data
    assert resolved == [], "沿用原物理绑定时不得重解析/改动 target_column"
    assert "adh_ontology_kb_sync_state" in body["note"] and "建模页" not in body["note"]


def test_save_dimension_explicit_value_labels_and_property_name(monkeypatch):
    _setup_common(monkeypatch, _dim_row())
    captured = {}
    monkeypatch.setattr(ms, "update_dimension",
                        lambda did, data: captured.update(data=dict(data)) or True)
    monkeypatch.setattr(ms, "resolve_object_property",
                        lambda k, p: {"matched": True, "table": "t_user", "column": "user_type",
                                      "verified": True})
    body, is_err = _payload(_run(ot.save_dimension({
        "id": 22, "property_name": "用户类型", "value_labels": {"1": "主表用户类型"},
    })))
    assert not is_err, body
    assert captured["data"]["value_labels"] == {"1": "主表用户类型"}
    assert captured["data"]["target_column"] == "user_type"
    assert captured["data"]["is_active"] == 1


def test_save_metric_create_still_defaults_inactive_and_validates_required(monkeypatch):
    _setup_common(monkeypatch, _metric_row())
    created = {}
    monkeypatch.setattr(ms, "create_metric",
                        lambda data: created.update(data=dict(data)) or {"id": 99})
    body, is_err = _payload(_run(ot.save_metric({
        "display_name": "新指标", "bound_object_key": "case",
        "formula": "COUNT(t.id)", "agg_type": "count",
    })))
    assert not is_err, body
    assert created["data"]["is_active"] == 0 and "未发布" in body["note"]

    body2, is_err2 = _payload(_run(ot.save_metric({"id": 11, "formula": ""})))
    assert is_err2 and "formula" in body2["error"]


def test_schema_required_fields_allow_partial_update():
    from typing import get_args, get_origin

    specs = {s["name"]: s for s in ot.TOOL_SPECS if s["name"] in ("save_metric", "save_dimension")}
    for name, spec in specs.items():
        for field, ann in spec["schema"].items():
            inner = get_args(ann)[0] if get_origin(ann).__name__ == "Annotated" else ann
            args = get_args(inner)
            assert type(None) in args, f"{name}.{field} 必须是 Optional 以支持局部更新"
