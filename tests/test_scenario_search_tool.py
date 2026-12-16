"""分析场景按需检索（`search_analysis_scenarios`）契约用例。

覆盖四件容易做错的事：
1. **门控与每轮自动注入同源** —— 空正文不参与检索、无权场景隐去且**可诊断计数**
   （只过滤不计数 = 用户以为"平台没配场景"）；
2. **域解析宁缺勿错** —— 域名对不上唯一值时显式报错回候选，不静默降级成全域检索；
3. **物理信息不外泄**（护栏 §7）—— `related_tables` 存的是物理表名，不得进工具返回；
4. **注册三处同源** —— 授权面 / TOOL_SPECS / AS-BOT 中文标签，漏一处就是
   "模型看不见"或"角色页显示裸英文名"。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from backend.modules.mind.execution import quick_paths
from backend.modules.mind.execution.sdk_tools import semantic_tools as stl


def _row(id_, title, content, triggers, *, subjects=(), scenario="", related_tables="",
         priority=0, datasource_id=0, workspace_id=0, visibility="public", owner_id=0):
    """造 `_normalize` 形状的行（subjects 在顶层，与 quick_paths 内部结构一致）。"""
    return {
        "id": id_, "title": title, "content": content, "scenario": scenario,
        "report_template": "", "triggers": list(triggers), "subjects": list(subjects),
        "subject_all": not subjects, "related_tables": related_tables,
        "priority": priority, "workspace_id": workspace_id, "datasource_id": datasource_id,
        "visibility": visibility, "owner_id": owner_id,
    }


def _patch_rows(monkeypatch, rows):
    monkeypatch.setattr(quick_paths, "_load_rows", lambda: rows)


def _payload(envelope):
    return json.loads(envelope["content"][0]["text"])


# ── 1. 检索面与门控 ────────────────────────────────────────────────────────

def test_hits_only_content_terms_not_registered_as_triggers(monkeypatch):
    """正文里的用词也能检到（触发词只覆盖"字面撞上"的那批，场景一多必然漏）。"""
    _patch_rows(monkeypatch, [
        _row(1, "桌面端用户活跃分层", "先按活跃频次分层，再看沉默用户的最后活跃日期分布", ["活跃"]),
        _row(2, "无关场景", "官网渠道投放 ROI 口径", ["投放"]),
    ])
    result = quick_paths.search_scenarios("同期群留存和沉默分层怎么做", allowed_subjects=None)
    titles = [h["title"] for h in result["hits"]]
    assert "桌面端用户活跃分层" in titles, titles


def test_empty_content_excluded_but_counted(monkeypatch):
    """空正文不参与检索（与 match_quick_paths 同口径），但必须在拒因里可见，不能静默少返。"""
    _patch_rows(monkeypatch, [
        _row(1, "空场景", "", ["漏斗"]),
        _row(2, "扫描关键路径漏斗", "13 步窗口漏斗，逐步骤转化率", ["漏斗"]),
    ])
    result = quick_paths.search_scenarios("漏斗转化率", allowed_subjects=None)
    assert [h["title"] for h in result["hits"]] == ["扫描关键路径漏斗"]
    assert result["scanned"] == 1
    assert "empty=1" in result["hidden_reasons"], result["hidden_reasons"]


def test_unauthorized_subject_hidden_and_counted(monkeypatch):
    """所绑主体无权限 → 隐去并计入 hidden：正文含对象/指标编排，过滤展示层是假的。"""
    _patch_rows(monkeypatch, [
        _row(1, "案例流转分析", "按门店与渠道拆解案例量", ["案例"], subjects=["case"]),
        _row(2, "扫描质量分析", "按扫描头与站点拆解耗时", ["扫描"], subjects=["scan_session"]),
    ])
    result = quick_paths.search_scenarios("案例 分析", allowed_subjects={"case"}, viewer=None)
    assert [h["title"] for h in result["hits"]] == ["案例流转分析"]
    assert result["scanned"] == 1 and result["hidden"] == 1, result


def test_search_does_not_bump_usage_count(monkeypatch):
    """检索 ≠ 注入：usage_count 的语义是"已注入提示词"，检索命中就 +1 会让管理页命中列失真。"""
    _patch_rows(monkeypatch, [_row(7, "留存分层", "同期群留存", ["留存"])])
    called = []
    monkeypatch.setattr(quick_paths, "_bump_usage", lambda ids: called.append(list(ids)))
    quick_paths.search_scenarios("留存分层怎么看", allowed_subjects=None)
    assert called == []


# ── 2. 域收窄 ──────────────────────────────────────────────────────────────

def test_domain_narrows_candidates(monkeypatch):
    """同一个词在两个域都有场景时，domain 必须把它们分开（不然“扫全部再排”越域）。"""
    _patch_rows(monkeypatch, [
        _row(1, "扫描作业耗时分析", "作业耗时与扫描头质量", ["耗时"], subjects=["scan"]),
        _row(2, "接口调用耗时分析", "平台请求日志的接口耗时", ["耗时"], subjects=["api"]),
    ])
    monkeypatch.setattr("backend.core.scenario_access.domains_for_keys",
                        lambda keys: ["设备与扫描"] if keys == ["scan"] else ["平台请求日志"])
    result = quick_paths.search_scenarios("耗时分析", allowed_subjects=None, domain="设备与扫描")
    assert [h["title"] for h in result["hits"]] == ["扫描作业耗时分析"], result["hits"]
    assert result["scanned"] == 2, "扫描量是全部可见场景，不受域收窄影响"


def test_unresolved_domain_is_explicit_error_with_candidates(monkeypatch):
    """域名对不上唯一值必须报错回候选：降级成全域检索会把"筛错了"伪装成"这个域没配场景"。"""
    _patch_rows(monkeypatch, [
        _row(1, "甲场景", "内容甲", ["甲"]),
        _row(2, "乙场景", "内容乙", ["乙"]),
    ])
    monkeypatch.setattr("backend.core.scenario_access.domains_for_keys",
                        lambda keys: ["设备与扫描"])
    result = quick_paths.search_scenarios("分析", allowed_subjects=None, domain="不存在的域")
    assert result["empty_reason"] == "domain_unresolved"
    assert result["hits"] == []
    assert "设备与扫描" in result["domain_candidates"], result


# ── 3. 工具面（handler）────────────────────────────────────────────────────

def _tool_ctx(monkeypatch, *, allowed=("case",)):
    from backend.modules.mind.execution.sdk_tools import context as sdk_context

    monkeypatch.setattr(sdk_context, "get_execution_context", lambda: SimpleNamespace(
        user_id=1, username="u", user_role="analyst", workspace_id=9, datasource_id=0, extra={}))
    monkeypatch.setattr("backend.core.scenario_access.visible_subject_keys",
                        lambda *a, **k: set(allowed))
    monkeypatch.setattr("backend.core.scenario_access.viewer_from_user",
                        lambda *a, **k: None)


def test_tool_requires_question(monkeypatch):
    _tool_ctx(monkeypatch)
    envelope = asyncio.run(stl.search_analysis_scenarios({"domain": "设备与扫描"}))
    assert envelope["isError"] is True
    assert _payload(envelope)["code"] == "QUESTION_REQUIRED"


def test_tool_strips_physical_tables_and_notes_reference_only(monkeypatch):
    """护栏 §7 + 用户拍板"只是参考"：物理表名不得下发，参考性必须随结果一起说清。"""
    _tool_ctx(monkeypatch)
    _patch_rows(monkeypatch, [_row(1, "案例流失分析", "按渠道与门店拆解流失率",
                                   ["流失", "案例"], related_tables="t_order_records",
                                   subjects=["case"])])
    envelope = asyncio.run(stl.search_analysis_scenarios({"question": "案例流失怎么分析"}))
    assert not envelope.get("isError")
    payload = _payload(envelope)
    assert "t_order_records" not in envelope["content"][0]["text"]
    assert payload["scenarios"][0]["title"] == "案例流失分析"
    assert "参考" in payload["note"] and "不是强制" in payload["note"]


def test_tool_reports_empty_without_faking_absence(monkeypatch):
    """空结果要给可诊断事实（扫了几个、隐去几个），不得让模型据此说"平台没这个口径"。"""
    _tool_ctx(monkeypatch)
    _patch_rows(monkeypatch, [_row(1, "官网渠道分析", "渠道投放 ROI", ["投放"], subjects=["website"])])
    envelope = asyncio.run(stl.search_analysis_scenarios({"question": "扫描头耗时异常"}))
    payload = _payload(envelope)
    assert payload["scenarios"] == []
    assert payload["search"]["hidden"] == 1
    assert "不等于平台没有" in payload["note"]


def test_tool_surfaces_search_failure(monkeypatch):
    """检索通道坏了必须显式报错：回空列表会被模型读成"没有相关场景"（no-silent-degradation）。"""
    _tool_ctx(monkeypatch)
    monkeypatch.setattr(quick_paths, "search_scenarios",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    envelope = asyncio.run(stl.search_analysis_scenarios({"question": "任意问题"}))
    assert envelope["isError"] is True
    assert _payload(envelope)["code"] == "SCENARIO_SEARCH_UNAVAILABLE"


# ── 4. 注册三处同源 ────────────────────────────────────────────────────────

def test_tool_is_registered_and_authorized():
    from backend.modules.mind.execution import tool_policy
    from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS

    server, names = TOOL_SERVER_TOOLS["semantic"]
    assert server == "datahub_semantic"
    assert "search_analysis_scenarios" in names, \
        "未登记时 normalize_tools 抛「存在未知业务工具」，任何 AS-BOT 都授权不到"
    normalized = tool_policy.normalize_tools(
        {"mcp": {"semantic": ["search_analysis_scenarios"]}})
    assert normalized["mcp"]["semantic"] == ["search_analysis_scenarios"]

    specs = {s["name"]: s for s in stl.TOOL_SPECS}
    assert specs["search_analysis_scenarios"]["handler"] is stl.search_analysis_scenarios
    # 纪律写进描述：模型看不到注释
    desc = specs["search_analysis_scenarios"]["description"]
    for must in ("参考不是强制", "什么时候不调", "available_domains", "不传 id"):
        assert must in desc, f"工具描述缺少纪律: {must}"


def test_tool_has_business_label_for_as_bot_editor():
    """没有中文标签会在 AS-BOT 工具面板显示成裸英文，像不可选项（ui-resource-display）。"""
    from backend.modules.platform.api import as_bots

    assert as_bots._TOOL_LABELS.get("search_analysis_scenarios") == "分析场景检索"
