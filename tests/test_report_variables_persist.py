"""可变量确认后的口径写回 + 存量换算入口的回归。

锁四件事（都是容易悄悄回退的方向）：
1. 确认过的口径（问题原文 / 既定执行过程 / 变更说明）写回 origin，并留下原句 ——
   口径变过必须看得见（no-silent-degradation），不写回就会「任务按新窗口、报告重跑又弹回旧区间」；
2. 无变更不写库（幂等：存量换算二次执行 0 处变更）；
3. 存量换算只动**起止齐全**的区间，只有一端的（「截至某天」）不动、仍留在 must_confirm 里问人；
4. 换算与写回都走服务层入口（运维脚本只编排调用，不自己拼 SQL），dry-run 不写库。
"""
import inspect
import json

import pytest

from backend.core import analysis_process
from backend.modules.viz.services import report_service as reports


OWNER = {"user_id": 7, "role": "analyst"}
QUESTION = "统计 2026-01-01 至 2026-11-17 的案例数量"


def _proc(**intent_over):
    intent = {"object": "案例", "metrics": ["案例数"], "site": "SH", "limit": 50,
              "time_start": "2026-01-01", "time_end": "2026-11-17"}
    intent.update(intent_over)
    return {"version": 1, "skills": [],
            "steps": [{"tool": "run_semantic_query", "intent": intent}],
            "sql_steps": [], "incomplete": False, "steps_omitted": 0}


def _row(origin: dict, **over):
    row = {"id": 843, "owner_id": 7, "workspace_id": 3, "title": "2026 年案例数量分析报告",
           "source_type": "conversation",
           "analysis_source": json.dumps({"origin": origin}, ensure_ascii=False)}
    row.update(over)
    return row


@pytest.fixture
def writes(monkeypatch):
    """截住写库：既不碰真库，也能断言「到底写没写」。"""
    calls: list = []
    import backend.common.db as db

    def _fake_write(sql, params=()):
        calls.append((sql, params))
        return 1

    monkeypatch.setattr(db, "execute_write", _fake_write)
    return calls


@pytest.fixture
def owned(monkeypatch):
    """按 id 返回同一行对象（写回会更新 row["analysis_source"]，二次执行要看得见）。"""
    holder: dict = {}

    def _load(report_id):
        return holder.get(int(report_id))

    monkeypatch.setattr(reports, "load_report", _load)
    return holder


def test_sanitize_keeps_the_fields_variable_detection_relies_on():
    """清洗不得把判据依赖的字段剥掉 —— 剥了清单就空了，闸门形同虚设。"""
    detected = analysis_process.detect_variables(
        analysis_process.sanitize_process(_proc()), QUESTION)
    ids = [v["id"] for v in detected["variables"]]
    assert "time:step1" in ids and "time:question:1" in ids
    assert "time:step1" in detected["must_confirm"]


def test_confirmed_caliber_is_written_back_with_the_original_question(writes):
    origin = {"channel": "chat", "question": QUESTION, "process": _proc()}
    row = _row(origin)
    process, question, notes = analysis_process.require_variables_confirmed(
        analysis_process.sanitize_process(origin["process"]), QUESTION,
        {"time:step1": {"mode": "relative", "value": "3M"},
         "time:question:1": {"mode": "relative", "value": "3M"}})

    assert reports._persist_report_caliber(row, origin, question=question,
                                          process=process, notes=notes) is True

    written = json.loads(writes[0][1][0])["origin"]
    assert "近 3 个月" in written["question"]
    # 原句留档：只剩新口径就没法追溯
    assert written["question_original"] == QUESTION
    assert written["question_edited"] is True
    assert written["process"]["steps"][0]["intent"]["time_window"] == "3M"
    assert "time_start" not in written["process"]["steps"][0]["intent"]
    assert "3M" in written["variables_note"]


def test_nothing_is_written_when_nothing_changed(writes):
    origin = {"channel": "chat", "question": QUESTION, "process": _proc()}
    row = _row(origin)
    assert reports._persist_report_caliber(row, origin, question=QUESTION,
                                          process=origin["process"], notes=[]) is False
    assert writes == []


def test_normalize_reports_without_writing_by_default(owned, writes):
    owned[843] = _row({"channel": "chat", "question": QUESTION, "process": _proc()})

    result = reports.normalize_report_variables(843, OWNER)

    assert result["changed"] is True
    assert result["applied"] is False
    assert writes == []
    assert any("相对窗口" in note for note in result["notes"])


def test_normalize_applies_once_and_is_idempotent(owned, writes):
    owned[843] = _row({"channel": "chat", "question": QUESTION, "process": _proc()})

    first = reports.normalize_report_variables(843, OWNER, apply=True)
    assert first["applied"] is True
    assert len(writes) == 1
    written = json.loads(writes[0][1][0])["origin"]
    # 换成的是「与原区间等长」的相对窗口（形如 321d），不是随手挑的常用档
    assert written["process"]["steps"][0]["intent"]["time_window"].endswith("d")
    assert "time_start" not in written["process"]["steps"][0]["intent"]
    assert written["question_original"] == QUESTION

    second = reports.normalize_report_variables(843, OWNER, apply=True)
    assert second["changed"] is False and second["applied"] is False
    assert len(writes) == 1          # 二次执行 0 处变更


def test_open_ended_range_is_left_for_the_owner(owned, writes):
    """只有一端（「截至某天」）算不出长度：不猜，留给确认环节问人。"""
    proc = _proc()
    proc["steps"][0]["intent"].pop("time_start")
    owned[843] = _row({"channel": "chat", "question": "截至 2026-11-17 的案例数量",
                       "process": proc})

    result = reports.normalize_report_variables(843, OWNER, apply=True)

    assert result["changed"] is False and result["applied"] is False
    assert writes == []
    assert result["still_must_confirm"]


def test_owner_check_still_applies(owned, writes):
    owned[843] = _row({"channel": "chat", "question": QUESTION, "process": _proc()},
                      owner_id=8)
    with pytest.raises(PermissionError):
        reports.normalize_report_variables(843, OWNER)
    assert writes == []


def test_both_entrypoints_write_the_confirmed_caliber_back():
    """两入口都必须写回：漏一个就会出现「任务按新窗口、报告重跑又弹回旧区间」。"""
    for func in (reports.prepare_report_refresh, reports.create_task_from_report):
        src = inspect.getsource(func)
        assert "require_variables_confirmed(" in src
        assert "_persist_report_caliber(" in src
