"""字典写入的一致性护栏（fail-loud）.

历史缺陷：
1. 指标口径与归属对象的物理表不符也能落库 → 取数恒为 0（错数比无答案危害大）
2. save_dimension 不传 property_name 落成无物理列的空维度 → 取数永远解析不出
两者都必须显式拒绝，不得静默落库。
"""

import pytest

from backend.modules.catalog.services.metrics_service import (
    _formula_columns,
    _require_formula_matches_object,
)


def test_formula_columns_extracts_refs_and_skips_sql_words():
    cols = _formula_columns("COUNT(DISTINCT t_case_records.id)")
    assert "id" in cols
    assert "count" not in cols and "distinct" not in cols
    # 裸列名也要抓到
    assert "source_type" in _formula_columns("SUM(source_type)")
    # 字符串字面量里的词不算列
    assert "abc" not in _formula_columns("SUM(x) WHERE name = 'abc'")


def test_dotted_column_identity_for_es_objects(monkeypatch):
    """ES/SLS 对象的列名本体含点：必须按**完整名**参与公式校验。

    历史缺陷：`_formula_columns` 先把双引号串当字符串字面量剔掉，而 ES 公式的列名
    恰好带双引号标识符（`COUNT(DISTINCT "serialNumber.keyword")`）→ 表达式里一个列
    都抓不到，校验静默空转；`_object_property_columns` 又只取尾段 `split('.')[-1]`，
    对象列集退化成单个 `keyword`。两处都按完整名收集后，ES 口径才可校验，跨引擎
    写法（拿 MySQL 的 serial_number 去挂 ES 对象）也才会被拒。
    """
    cols = _formula_columns('COUNT(DISTINCT "serialNumber.keyword")')
    assert "serialnumber.keyword" in cols      # 完整名（对齐 ES 对象属性列）
    assert "keyword" in cols                   # 尾段（兼容表限定写法）
    # 单引号字符串字面量里的词仍不算列
    assert "crash" not in _formula_columns(
        'SUM(CASE WHEN "level.keyword" = \'crash\' THEN 1 ELSE 0 END)')

    monkeypatch.setattr(
        "backend.modules.catalog.services.metrics_service._object_property_columns",
        lambda key: (key, ["serialNumber.keyword", "keyword", "operationTime.keyword"]),
    )
    _require_formula_matches_object(
        "cloud_es_equipment_operation_log", 'COUNT(DISTINCT "serialNumber.keyword")')
    # MySQL 写法在 ES 对象上不存在该列 → 必须拒（错口径宁缺勿错）
    with pytest.raises(ValueError) as e:
        _require_formula_matches_object(
            "cloud_es_equipment_operation_log", "COUNT(DISTINCT serial_number)")
    assert "serial_number" in str(e.value)


def test_metric_formula_must_match_bound_object_columns(monkeypatch):
    """口径引用了归属对象没有的列 → 必须拒绝，不得落库。"""
    monkeypatch.setattr(
        "backend.modules.catalog.services.metrics_service._object_property_columns",
        lambda key: (key, ["id", "created_at", "app_code"]),
    )
    # 合法：列都在对象上
    _require_formula_matches_object("case", "COUNT(id)")
    # 非法：source_type 不在案例对象上（这正是“集成记录数挂在 case 上”的实际翻车点）
    with pytest.raises(ValueError) as e:
        _require_formula_matches_object("case", "COUNT(id) WHERE source_type = 0")
    assert "source_type" in str(e.value)
    assert "口径" in str(e.value) or "不符" in str(e.value)


def test_ratio_metric_with_nullif_is_accepted(monkeypatch):
    """合法比率口径（NULLIF 防除零）不得被当成不存在的列拒登。

    历史缺陷：_SQL_NON_COLUMN 漏了 nullif，`x * 1.0 / NULLIF(y, 0)` 的人均/占比类
    口径全部被「列不在对象物理列里」拦下 → 建模时只能不登记比率指标（目录缺口径）。
    修白名单的同时把“真错列仍拒”的门禁卡住（不得拿修白名单当放宽口径的幌子）。
    """
    monkeypatch.setattr(
        "backend.modules.catalog.services.metrics_service._object_property_columns",
        lambda key: (key, ["usercode", "target"]),
    )
    _require_formula_matches_object(
        "app_usage_event", "COUNT(*) * 1.0 / NULLIF(COUNT(DISTINCT userCode), 0)")
    _require_formula_matches_object(
        "app_usage_event", "COUNT(DISTINCT CASE WHEN target = 'apps' THEN userCode END)")
    # NULLIF 里的列不存在仍必须拒（白名单只排函数名，不放宽列校验）
    with pytest.raises(ValueError) as e:
        _require_formula_matches_object(
            "app_usage_event", "COUNT(DISTINCT CASE WHEN target = 'apps' THEN session_id END)")
    assert "session_id" in str(e.value)


def test_time_function_metric_is_accepted(monkeypatch):
    """时长类口径（TIMESTAMPDIFF/DATEDIFF 等）不得被当成不存在的列拒登。

    历史缺陷：_SQL_NON_COLUMN 只排了 SQL 关键字与 NULLIF，没排日期/时长函数，
    `AVG(TIMESTAMPDIFF(HOUR, create_time, update_time))` 这类「平均处理时长」
    口径一律登记不上，审计还会把它们误报成错口径（实际算子合法）。
    白名单只排函数名，真错列仍必须拒。
    """
    monkeypatch.setattr(
        "backend.modules.catalog.services.metrics_service._object_property_columns",
        lambda key: (key, ["create_time", "update_time", "case_status"]),
    )
    _require_formula_matches_object(
        "case",
        "AVG(CASE WHEN case_status = 5 THEN TIMESTAMPDIFF(HOUR, create_time, update_time) END)")
    _require_formula_matches_object("case", "AVG(DATEDIFF(update_time, create_time))")
    _require_formula_matches_object("case", "COUNT(DISTINCT DATE_FORMAT(create_time, '%Y-%m'))")
    # 函数白名单不放宽列校验：close_time 不在对象上，照旧拒
    with pytest.raises(ValueError) as e:
        _require_formula_matches_object("case", "AVG(TIMESTAMPDIFF(HOUR, create_time, close_time))")
    assert "close_time" in str(e.value)


def test_percentile_metric_is_accepted(monkeypatch):
    """分位/离散度口径（approx_percentile/percentile/stddev）不得被当成不存在的列拒登。

    历史缺陷：_SQL_NON_COLUMN 只排了 SQL 关键字与聚合/日期函数，SLS 的
    `approx_percentile(costTime, 0.95)` 这类「接口 P95 耗时」口径一律登记不上
    （慢接口阈值整类指标缺失），审计还会把它误报成错口径。
    白名单只排函数名，真错列仍必须拒。
    """
    monkeypatch.setattr(
        "backend.modules.catalog.services.metrics_service._object_property_columns",
        lambda key: (key, ["costtime", "businesstype", "responsparam"]),
    )
    _require_formula_matches_object(
        "platform_request_log",
        "approx_percentile(CASE WHEN businessType = 'SERVER' THEN costTime END, 0.95)")
    _require_formula_matches_object("platform_request_log", "percentile(costTime, 0.99)")
    _require_formula_matches_object("platform_request_log", "stddev(costTime)")
    # 分位函数白名单不放宽列校验：latency 不在对象上，照旧拒
    with pytest.raises(ValueError) as e:
        _require_formula_matches_object("platform_request_log", "percentile(latency, 0.95)")
    assert "latency" in str(e.value)


def test_metric_bound_object_without_columns_is_rejected(monkeypatch):
    """归属对象无已登记物理列时不能静默放行（否则校验形同虚设）。"""
    monkeypatch.setattr(
        "backend.modules.catalog.services.metrics_service._object_property_columns",
        lambda key: (key, []),
    )
    with pytest.raises(ValueError) as e:
        _require_formula_matches_object("ghost", "COUNT(id)")
    assert "物理列" in str(e.value)


def test_empty_formula_skips_check():
    """formula 为空由必填校验另管，这里不重复报错。"""
    _require_formula_matches_object("case", "")
    _require_formula_matches_object("case", None)


def test_create_dimension_goes_through_physical_binding_guard(monkeypatch):
    """新建维度必须与 update_dimension 同走物理锚点实存裁决（不得只修写入一半）。

    历史缺陷：裁决只挂在更新分支，create_dimension 原样写入 payload → 不传 target_table
    就落成空值，planner 按物理表加载字典永远命中 0 行（列名对了却取不到数，
    一次性修复脚本清理的正是这批空表行）。
    裁决必须发生在开库/查重之前：不合法的映射不该消耗一次写窗口。
    """
    from backend.modules.catalog.services import metrics_service as ms

    seen = []

    def _spy(row, payload):
        seen.append({"row": dict(row), "payload": dict(payload)})
        raise ValueError("物理列「ghost_col」在表「t_case」的实存列中不存在")

    monkeypatch.setattr(ms, "_normalize_dim_physical_binding", _spy)
    with pytest.raises(ValueError, match="实存列"):
        ms.create_dimension({"display_name": "一个探针维度", "target_column": "ghost_col",
                             "bound_object_key": "case"})
    assert len(seen) == 1, "未调用裁决→列错配会直接落库"
    assert seen[0]["payload"]["target_column"] == "ghost_col"


def test_save_dimension_requires_property_name(monkeypatch):
    """save_dimension 缺 property_name 必须显式拒绝（不得落成空物理列）。"""
    import asyncio
    from backend.modules.mind.execution.sdk_tools import ontology_tools as ot

    class _Ctx:
        username = "tester"
        extra = {}

    # 只测参数校验：授权把关另由 test_as_bot_execution 锁定，这里绕开以免混入权限错因
    monkeypatch.setattr(ot, "_require_write_perm", lambda *a, **k: None)
    monkeypatch.setattr(ot, "_reject_datasource_arg", lambda *a, **k: None)
    monkeypatch.setattr(
        "backend.modules.mind.execution.sdk_tools.context.get_execution_context",
        lambda: _Ctx())

    result = asyncio.run(ot.save_dimension({
        "display_name": "测试维度", "bound_object_key": "case",
        # 故意不传 property_name
    }))
    text = "".join(b.get("text", "") for b in result.get("content", []))
    assert result.get("isError") is True
    assert "property_name" in text


def test_destructive_overwrite_is_blocked():
    """整份覆盖不得抹掉已有对象的属性/关系（读接口只回摘要，凭摘要重建会毁数据）。"""
    import json
    from backend.modules.catalog.services.ontology_service import _reject_destructive_overwrite

    current = json.dumps({"objects": [
        {"key": "case", "display_name": "案例", "properties": [{"name": "a"}, {"name": "b"}, {"name": "c"}],
         "links": [{"to": "order"}]},
        {"key": "order", "display_name": "订单", "properties": [{"name": "x"}]},
    ]}, ensure_ascii=False)
    model = {"json_content": current}

    # 凭摘要重建：properties 全空 → 必须阻断
    rebuilt = json.dumps({"objects": [
        {"key": "case", "display_name": "案例", "properties": []},
        {"key": "order", "display_name": "订单", "properties": []},
    ]}, ensure_ascii=False)
    with pytest.raises(ValueError) as e:
        _reject_destructive_overwrite(model, rebuilt)
    assert "case" in str(e.value)

    # 整个对象被删掉 → 阻断
    dropped = json.dumps({"objects": [{"key": "order", "properties": [{"name": "x"}]}]}, ensure_ascii=False)
    with pytest.raises(ValueError):
        _reject_destructive_overwrite(model, dropped)

    # 增量追加（保留原属性、多一个对象）→ 放行
    appended = json.dumps({"objects": [
        {"key": "case", "properties": [{"name": "a"}, {"name": "b"}, {"name": "c"}], "links": [{"to": "order"}]},
        {"key": "order", "properties": [{"name": "x"}]},
        {"key": "isv", "properties": []},
    ]}, ensure_ascii=False)
    _reject_destructive_overwrite(model, appended)


def test_destructive_overwrite_allows_moving_measures_into_metrics_refs():
    """指标条目从 properties 归并进 metrics[] 名字引用不算丢失（建模字段错配修复的前提）。

    口径唯一登记在指标字典（ontology-modeling §3），对象 properties 只该放属性；
    把指标当属性登记会写出指向不存在列的幽灵 column（实测 RUM 本体 47 条属性
    全带 rum.* 前缀）。守卫不得因为这一归位而把修正锁死（否则只能绕过级联直接改库）。
    """
    import json
    from backend.modules.catalog.services.ontology_service import _reject_destructive_overwrite

    model = {"json_content": json.dumps({"objects": [{
        "key": "rum_event", "properties": [
            {"name": "页面URL", "column": "rum.view_url"},
            {"name": "页面浏览量", "column": "rum.m_pv"},
            {"name": "会话数", "column": "rum.m_sessions"},
        ]}]}, ensure_ascii=False)}
    fixed = json.dumps({"objects": [{
        "key": "rum_event",
        "properties": [{"name": "页面URL", "column": "view.url"}],
        "metrics": ["页面浏览量", "会话数"],
    }]}, ensure_ascii=False)
    _reject_destructive_overwrite(model, fixed)   # 属性 3→1，被移项均在 metrics[] → 放行

    # 真丢失（被删属性未出现在 metrics[] 里）仍须阻断
    lost = json.dumps({"objects": [{
        "key": "rum_event",
        "properties": [{"name": "页面URL", "column": "view.url"}],
        "metrics": ["页面浏览量"],
    }]}, ensure_ascii=False)
    with pytest.raises(ValueError) as e:
        _reject_destructive_overwrite(model, lost)
    assert "会话数" in str(e.value)


def test_declared_removal_allows_only_pointed_deletions():
    """建模页「删除属性」的显式声明：只放行被点名的属性，其余消失照旧阻断。

    历史缺口：护栏按“属性名消失”硬阻断，而建模页没有删属性的入口——
    报错文案却让用户“去建模页操作”（假引导），用户只能改库。声明机制把
    “人明确点名要删”与“整份覆盖顺手抹掉”区分开，宁阻断勿损毁不打折。
    """
    import json
    from backend.modules.catalog.services.ontology_service import (
        _reject_destructive_overwrite, pop_declared_removals)

    current = json.dumps({"objects": [{
        "key": "equipment",
        "properties": [{"name": "设备序列号"}, {"name": "设备型号"}, {"name": "出厂日期"}],
        "links": [{"to": "company"}],
    }]}, ensure_ascii=False)
    model = {"json_content": current}
    one_less = {"objects": [{
        "key": "equipment",
        "properties": [{"name": "设备序列号"}, {"name": "设备型号"}],
        "links": [{"to": "company"}],
    }]}

    # 未声明 → 照旧阻断（原有护栏不打折）
    with pytest.raises(ValueError) as e:
        _reject_destructive_overwrite(model, json.dumps(one_less, ensure_ascii=False))
    assert "出厂日期" in str(e.value)

    # 声明只点了“设备型号”：实际消失的是“出厂日期” → 仍须阻断（声明不能当批量豁免）
    with pytest.raises(ValueError) as e:
        _reject_destructive_overwrite(
            model, json.dumps(one_less, ensure_ascii=False),
            {"equipment": {"设备型号"}})
    assert "出厂日期" in str(e.value)

    # 点名“出厂日期” → 放行，且声明键不会留在 canonical 正文里
    declared_doc = json.loads(json.dumps(one_less, ensure_ascii=False))
    declared_doc["_declared_removals"] = {"equipment": ["出厂日期"]}
    names = pop_declared_removals(declared_doc)
    assert names == {"equipment": {"出厂日期"}}
    assert "_declared_removals" not in declared_doc
    _reject_destructive_overwrite(model, json.dumps(declared_doc, ensure_ascii=False), names)

    # 关系收缩仍一律阻断（页面没有删关系入口，声明也不得开后门）
    no_links = {"objects": [{
        "key": "equipment",
        "properties": [{"name": "设备序列号"}, {"name": "设备型号"}, {"name": "出厂日期"}],
    }]}
    with pytest.raises(ValueError) as e:
        _reject_destructive_overwrite(model, json.dumps(no_links, ensure_ascii=False),
                                      {"equipment": {"设备序列号"}})
    assert "关系" in str(e.value)


def test_declared_object_removal_allows_only_pointed_objects():
    """整对象删除的显式声明：只放行被点名的对象，其余整对象消失照旧阻断。

    历史缺口：删对象没有任何声明通道 —— `_overwrite_risk` 一律按“整对象丢失”硬阻断，
    只能靠 `allow_full_regenerate`（语义是“资产清单全量重算”）或直接改库，两者都不对。
    声明把“人点名要下线这个对象”与“整份覆盖顺手抹掉”区分开，且只给提醒不给豁免，
    未点名的对象照样阻断（宁阻断勿损毁不打折）。
    """
    import json
    from backend.modules.catalog.services.ontology_service import (
        _overwrite_risk, _reject_destructive_overwrite, pop_declared_object_removals)

    current = json.dumps({"objects": [
        {"key": "equipment", "properties": [{"name": "设备序列号"}],
         "links": [{"to": "company"}]},
        {"key": "operation_event", "properties": [{"name": "操作类型"}, {"name": "站点"}],
         "links": [{"to": "equipment"}]},
    ]}, ensure_ascii=False)
    model = {"json_content": current}
    keep_equipment = {"objects": [
        {"key": "equipment", "properties": [{"name": "设备序列号"}],
         "links": [{"to": "company"}]},
    ]}

    # 未声明 → 整对象丢失照旧阻断
    with pytest.raises(ValueError) as e:
        _reject_destructive_overwrite(model, json.dumps(keep_equipment, ensure_ascii=False))
    assert "operation_event" in str(e.value)

    # 点名 operation_event → 放行，且只在提醒项留痕（不是豁免遮罩）
    declared = json.loads(json.dumps(keep_equipment, ensure_ascii=False))
    declared["_declared_object_removals"] = ["operation_event"]
    payload = json.dumps(declared, ensure_ascii=False)
    blocking, advisory = _overwrite_risk(model, payload)
    assert not blocking
    # 文案必须用**原始 object_key**（`object_identity_key` 会吞掉分隔符，
    # 显示 operationevent 会让人对不上建模页里的对象名，可诊断性缺陷）
    assert any("按声明删除整对象" in a and "operation_event" in a for a in advisory)

    # 声明键在写入前被剥离，绝不进 canonical 正文
    removed = pop_declared_object_removals(declared)
    assert removed == {"operationevent"}
    assert "_declared_object_removals" not in declared
    # 剥除后正文本身不再带豁免 → 再提交必然阻断（声明只活在当次入参里，不随正文长期生效）
    with pytest.raises(ValueError):
        _reject_destructive_overwrite(model, json.dumps(declared, ensure_ascii=False))

    # 声明只点了 operation_event，但 equipment 也消失了 → 仍须阻断
    declared_both = {"objects": [], "_declared_object_removals": ["operation_event"]}
    with pytest.raises(ValueError) as e:
        _reject_destructive_overwrite(
            model, json.dumps(declared_both, ensure_ascii=False))
    assert "equipment" in str(e.value)


# ── 本体写权限化 + 草案/发布两段式（2026-10-26 拍板）──────────────

def _tool_ctx(monkeypatch, username="tester"):
    """绕开权限层只测业务逻辑时用；授权把关另由 test_as_bot_execution 锁定。"""
    class _Ctx:
        extra = {}
    c = _Ctx(); c.username = username
    monkeypatch.setattr(
        "backend.modules.mind.execution.sdk_tools.context.get_execution_context",
        lambda: c)
    return c


def test_add_objects_is_append_only(monkeypatch):
    """add_ontology_objects 只增不删：同 key 已存在时不得覆盖。"""
    import asyncio, json
    from backend.modules.mind.execution.sdk_tools import ontology_tools as ot
    from backend.modules.catalog.services import ontology_service as osvc

    _tool_ctx(monkeypatch)
    monkeypatch.setattr(ot, "_require_write_perm", lambda *a, **k: None)
    monkeypatch.setattr(ot, "_reject_datasource_arg", lambda *a, **k: None)
    # kind 域约束单独由 test_ontology_domain_boundary 覆盖；本用例只验“只增不删”，
    # 不桩它会让工具层去查元库（模型 id=1 不存在 → 报“本体模型不存在”而假失败）
    monkeypatch.setattr(ot, "_assert_model_editable", lambda mid: None)

    calls = {}
    monkeypatch.setattr(osvc, "get_model", lambda mid: {
        "id": mid, "status": "active",
        "json_content": json.dumps({"objects": [
            {"key": "case", "display_name": "案例", "properties": [{"name": "a"}, {"name": "b"}]}]},
            ensure_ascii=False)})
    # add_ontology_objects 与 update 同口径：基于「已有草案」合并，会先读草案。
    # 本用例无待发布草案，桩 get_draft 返回空 draft → 回退到生效版（否则查元库 id=1 不存在而假失败）。
    monkeypatch.setattr(osvc, "get_draft", lambda mid: {"draft": None})
    def _fake_draft(mid, jc, name=None, created_by="", **kw):
        calls["doc"] = json.loads(jc)
        calls["strict"] = kw.get("strict")
        return {"id": mid}
    monkeypatch.setattr(osvc, "save_draft_only", _fake_draft)

    result = asyncio.run(ot.add_ontology_objects({"model_id": 1, "objects": [
        {"key": "case", "display_name": "被覆盖者"},   # 已存在 → 必须跳过
        {"key": "isv", "display_name": "集成记录",     # 新增（必须能取数：主表 + 物理列）
         "primary_table": "t_isv", "properties": [{"name": "来源", "column": "source"}]},
    ]}))
    text = "".join(b.get("text", "") for b in result.get("content", []))
    assert result.get("isError") is not True
    # 已存在的 case 属性没被抹掉（只增不删）
    case = next(o for o in calls["doc"]["objects"] if o["key"] == "case")
    assert len(case["properties"]) == 2
    assert case["display_name"] == "案例"
    assert any(o["key"] == "isv" for o in calls["doc"]["objects"])
    assert "isv" in text and "case" in text
    # 追加也要 strict：已有定义会丢时当场拒写（不重演“存好了却发布不了”）
    assert calls["strict"] is True


def test_publish_requires_user_confirmation(monkeypatch):
    """publish 未带 confirmed 必须不发布，只回 ask_user 确认提示。"""
    import asyncio
    from backend.modules.mind.execution.sdk_tools import ontology_tools as ot

    _tool_ctx(monkeypatch)
    called = []
    monkeypatch.setattr(ot, "_require_write_perm", lambda *a, **k: called.append("perm"))
    result = asyncio.run(ot.publish_ontology_model({"model_id": 1}))
    text = "".join(b.get("text", "") for b in result.get("content", []))
    assert "needs_user_confirmation" in text
    assert "ask_user" in text
    assert called == [], "未确认时不得进入授权/发布流程"


def test_save_ontology_model_lands_draft_not_active(monkeypatch):
    """save_ontology_model 必须走 save_draft_only（不碰生效内容、不级联）。"""
    import asyncio, json
    from backend.modules.mind.execution.sdk_tools import ontology_tools as ot
    from backend.modules.catalog.services import ontology_service as osvc

    _tool_ctx(monkeypatch)
    monkeypatch.setattr(ot, "_require_write_perm", lambda *a, **k: None)
    monkeypatch.setattr(ot, "_reject_datasource_arg", lambda *a, **k: None)
    monkeypatch.setattr(ot, "_assert_model_editable", lambda mid: None)   # 同上：kind 判定另有用例
    used = {}
    def _fake_draft_only(*a, **k):
        used["fn"] = "draft_only"; return {"id": 1}
    def _fake_save_draft(*a, **k):
        used["fn"] = "save_draft"; return {"id": 1}
    monkeypatch.setattr(osvc, "save_draft_only", _fake_draft_only)
    monkeypatch.setattr(osvc, "save_draft", _fake_save_draft)

    asyncio.run(ot.save_ontology_model({"model_id": 1, "json_content": "{}"}))
    assert used["fn"] == "draft_only", "AS-BOT 保存必须落草案，不得直接改生效版"


def test_unpublished_dict_row_is_invisible_to_semantic_filter():
    """未发布（is_active=0）的字典行必须被语义路径过滤掉 —— 这是"不影响现有功能"的硬保证。

    planner / binding_resolver / facets 全部按 `is_active = 1` 取数，
    所以 create_metric/create_dimension 必须尊重入参的 is_active，不得硬编码 1。
    """
    import inspect
    from backend.modules.catalog.services import metrics_service as ms

    for fn in (ms.create_metric, ms.create_dimension):
        src = inspect.getsource(fn)
        # INSERT 的 is_active 位必须是占位符而非字面量 1（曾硬编码导致新建即生效）
        assert "%s, %s, %s, 0, %s, %s, %s, %s, %s, %s" in src or "data.get(\"is_active\"" in src, fn.__name__
        assert 'data.get("is_active"' in src, f"{fn.__name__} 未按入参取 is_active"


def test_save_dict_defaults_to_unpublished(monkeypatch):
    """save_metric / save_dimension 默认 publish=false → 落库必须是 is_active=0。"""
    import asyncio, json
    from backend.modules.mind.execution.sdk_tools import ontology_tools as ot
    from backend.modules.catalog.services import metrics_service as ms

    class _Ctx:
        extra = {}
        username = "tester"
    monkeypatch.setattr(
        "backend.modules.mind.execution.sdk_tools.context.get_execution_context", lambda: _Ctx())
    monkeypatch.setattr(ot, "_require_write_perm", lambda *a, **k: None)
    monkeypatch.setattr(ot, "_reject_datasource_arg", lambda *a, **k: None)

    captured = {}
    def _fake_create_dim(data):
        captured["data"] = data
        return {"id": 999}
    monkeypatch.setattr(ms, "create_dimension", _fake_create_dim)
    monkeypatch.setattr(ms, "resolve_object_property",
                        lambda k, p: {"matched": True, "table": "t", "column": "c"})

    result = asyncio.run(ot.save_dimension({
        "display_name": "测试维度", "bound_object_key": "case", "property_name": "创建时间"}))
    text = "".join(b.get("text", "") for b in result.get("content", []))
    assert captured["data"]["is_active"] == 0, "未发布必须是 is_active=0"
    assert "未发布" in text and "不影响现有取数" in text

    # 显式发布但没有 ontology:publish 权限 → 必须拒（入口的 ontology:save 放行，只拦发布）
    def _deny_publish_only(code, label):
        if code == "ontology:publish":
            raise PermissionError(f"角色未授予「{code}」权限")
    monkeypatch.setattr(ot, "_require_write_perm", _deny_publish_only)
    denied = asyncio.run(ot.save_dimension({
        "display_name": "测试维度2", "bound_object_key": "case",
        "property_name": "创建时间", "publish": True}))
    dtxt = "".join(b.get("text", "") for b in denied.get("content", []))
    assert denied.get("isError") is True and "ontology:publish" in dtxt
