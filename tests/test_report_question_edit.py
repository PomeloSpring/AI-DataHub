"""报告「任务描述」（可复跑问题）查看与编辑的回归。

锁五件事（都是容易悄悄回退的方向）：
1. 属主改了描述必须写回 origin，并留下最早那句（只剩新口径就没法追溯）；
2. 无变更不写库（幂等）；
3. 定时任务产出的报告不在此改 —— 它下次重跑走的是所属任务，改这里的登记值不生效，
   必须指路而不是让人以为改好了（no-silent-degradation）；
4. 描述会进 LLM 提示词：命中生成 SQL / 凭据即拒写（护栏 §7），不静默截删；
5. 对外投影要放行「口径变过」的事实（question_edited / question_original / variables_note），
   但绝不下发既定执行过程（护栏 §7）。
"""
import json

import pytest

from backend.modules.viz.services import report_access as access
from backend.modules.viz.services import report_service as reports


OWNER = {"user_id": 7, "role": "analyst"}
REGISTERED = "再帮我生成一个html版式的报告吧"
ASKED = "统计近 3 个月的案例数量"


def _proc():
    return {"version": 1, "skills": [], "sql_steps": [], "incomplete": False, "steps_omitted": 0,
            "steps": [{"tool": "run_semantic_query",
                       "intent": {"object": "案例", "metrics": ["案例数"], "time_window": "3M"}}]}


def _row(origin: dict, **over):
    row = {"id": 843, "owner_id": 7, "workspace_id": 3, "task_id": None,
           "title": "2026 年案例数量分析报告", "source_type": "conversation",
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
    monkeypatch.setattr(reports, "load_report", lambda rid: holder.get(int(rid)))
    return holder


def test_owner_edit_is_written_back_with_the_original_question(writes, owned):
    owned[843] = _row({"channel": "chat", "question": REGISTERED})

    result = reports.update_report_question(843, OWNER, question=ASKED)

    assert result["updated"] is True and result["question"] == ASKED
    written = json.loads(writes[0][1][0])["origin"]
    assert written["question"] == ASKED
    assert written["question_edited"] is True
    # 最早那句登记值不反复覆盖：改过几次仍能回到最初的口径
    assert written["question_original"] == REGISTERED


def test_process_is_reported_as_kept_not_silently_dropped(writes, owned):
    """过程按原描述固化：既不清空（会让重跑从零猜口径）也不假装跟着变，交给界面如实告知。"""
    owned[843] = _row({"channel": "chat", "question": REGISTERED, "process": _proc()})

    result = reports.update_report_question(843, OWNER, question=ASKED)

    assert result["process_kept"] is True
    written = json.loads(writes[0][1][0])["origin"]
    assert written["process"]["steps"][0]["intent"]["object"] == "案例"


def test_no_process_means_nothing_to_keep(writes, owned):
    owned[843] = _row({"channel": "chat", "question": REGISTERED})

    assert reports.update_report_question(843, OWNER, question=ASKED)["process_kept"] is False


def test_same_question_writes_nothing(writes, owned):
    owned[843] = _row({"channel": "chat", "question": REGISTERED})

    result = reports.update_report_question(843, OWNER, question=REGISTERED)

    assert result["updated"] is False
    assert writes == []


def test_blank_question_is_rejected(writes, owned):
    owned[843] = _row({"channel": "chat", "question": REGISTERED})

    with pytest.raises(ValueError):
        reports.update_report_question(843, OWNER, question="   ")
    assert writes == []


def test_scheduled_report_is_pointed_to_the_task(writes, owned):
    owned[843] = _row({"channel": "report_refresh", "question": REGISTERED}, task_id=11)

    with pytest.raises(ValueError) as exc:
        reports.update_report_question(843, OWNER, question=ASKED)

    assert "任务调度" in str(exc.value)
    assert writes == []


def test_non_owner_cannot_edit(writes, owned):
    owned[843] = _row({"channel": "chat", "question": REGISTERED}, owner_id=8)

    with pytest.raises(PermissionError):
        reports.update_report_question(843, OWNER, question=ASKED)
    assert writes == []


@pytest.mark.parametrize("bad", ["select * from adh_cases where id=1",
                                 "host=db.internal 账号 admin 密码 x"])
def test_infrastructure_info_in_the_description_is_rejected(writes, owned, bad):
    """描述会进 LLM 提示词：物理标识/凭据不得写进去（护栏 §7），拒写而不是静默截删。"""
    owned[843] = _row({"channel": "chat", "question": REGISTERED})

    with pytest.raises(ValueError) as exc:
        reports.update_report_question(843, OWNER, question=bad)

    assert "基础设施" in str(exc.value)
    assert writes == []


def test_projection_exposes_caliber_change_but_never_the_process():
    """口径变过必须看得见；但既定执行过程属内部事实，不下发（护栏 §7）。"""
    row = _row({"channel": "chat", "question": ASKED, "question_edited": True,
                "question_original": REGISTERED, "variables_note": "时间区间：近 3 个月",
                "process": _proc()})

    origin = access.public_report(row)["origin"]

    assert origin["question_original"] == REGISTERED
    assert origin["variables_note"].startswith("时间区间")
    assert origin["question_edited"] is True
    assert "process" not in origin
