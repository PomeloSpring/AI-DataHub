"""任务调度页「查看 / 修改既定执行过程」的回归。

锁四件事（都是容易悄悄回退的方向）：
1. 技能候选与执行时的 ``SKILL_NOT_BOUND`` 判定**同源**（同一个 ``collect_skill_names``）——
   候选比绑定集窄是安全的（少给选项），宽了就是"界面上能选、保存后执行必中止"；
2. 没有候选时回 ``reason``，不静默回空清单（否则界面只会显示一个空选择框）；
3. 编辑后的过程仍过唯一真值源校验：SQL / 内部标识即拒；全空 = 取消固化（不写 process 键）；
4. 端点走任务壳回调表，不新增 flow → mind 的 L2 横向 import（分层契约 §0）。
"""
from types import SimpleNamespace

import pytest


def _policy(skills):
    return SimpleNamespace(as_bot={"as_bot_key": "sales", "skills": skills})


def test_skill_options_lists_bound_skills_with_readable_names(monkeypatch):
    from backend.modules.mind.execution import as_bots, scheduled_analysis as sa, tool_policy

    monkeypatch.setattr(tool_policy, "resolve_policy",
                        lambda ctx, ceiling, inputs=None: _policy(["data-analysis", "ghost"]))
    monkeypatch.setattr(as_bots, "collect_skill_names", lambda bots: ["data-analysis", "ghost"])
    # 「绑了但没有作业正文」的技能不会进候选（load_skills 只回有正文的），但仍留在 bound 里
    monkeypatch.setattr(as_bots, "load_skills", lambda names: [
        {"name": "data-analysis", "display_name": "数据分析", "description": "查数口径"}])

    out = sa.skill_options({"user_id": 7, "workspace_id": 3})

    assert out["items"] == [{"name": "data-analysis", "display_name": "数据分析",
                             "description": "查数口径"}]
    assert out["bound"] == ["data-analysis", "ghost"]
    assert out["reason"] == ""


def test_skill_options_says_why_when_role_has_no_as_bot(monkeypatch):
    from backend.modules.mind.execution import scheduled_analysis as sa, tool_policy

    def deny(ctx, ceiling, inputs=None):
        raise PermissionError("角色未绑定 AS-BOT")

    monkeypatch.setattr(tool_policy, "resolve_policy", deny)

    out = sa.skill_options({"user_id": 7, "workspace_id": 3})

    assert out["items"] == [] and out["bound"] == []
    assert "AS-BOT" in out["reason"]


def test_skill_options_says_why_when_nothing_is_bound(monkeypatch):
    from backend.modules.mind.execution import as_bots, scheduled_analysis as sa, tool_policy

    monkeypatch.setattr(tool_policy, "resolve_policy",
                        lambda ctx, ceiling, inputs=None: _policy([]))
    monkeypatch.setattr(as_bots, "collect_skill_names", lambda bots: [])
    monkeypatch.setattr(as_bots, "load_skills", lambda names: [])

    out = sa.skill_options({"user_id": 7, "workspace_id": 3})

    assert out["items"] == []
    assert out["reason"]  # 空清单必须有原因，不能让界面显示一个空选择框


def test_skill_options_requires_a_trusted_owner():
    from backend.modules.mind.execution import scheduled_analysis as sa

    out = sa.skill_options({"user_id": 0, "workspace_id": 3})

    assert out["items"] == [] and "身份" in out["reason"]


def test_endpoint_is_registered_and_goes_through_the_callback_table():
    from backend.core.task_runtime import _CALLBACKS
    from backend.modules.flow.api import scheduled as api

    assert "/skill-options" in {getattr(route, "path", "") for route in api.router.routes}
    assert _CALLBACKS["mind.skill_options"].endswith("scheduled_analysis:skill_options")


def test_edited_process_survives_task_config_sanitize():
    from backend.modules.flow.services.scheduled_task_service import sanitize_task_config

    process = {"version": 1, "skills": ["数据分析"],
               "steps": [{"tool": "run_semantic_query",
                          "intent": {"object": "订单", "metrics": ["订单数"], "time_window": "30d"}}],
               "sql_steps": 0, "incomplete": False, "steps_omitted": 0}

    clean = sanitize_task_config({"questions": [{"title": "t", "question": "q"}],
                                  "site_code": "cn", "process": process})

    assert clean["process"]["steps"][0]["intent"] == {
        "object": "订单", "metrics": ["订单数"], "time_window": "30d"}
    assert clean["site_code"] == "cn"


def test_sql_in_edited_process_is_rejected():
    from backend.modules.flow.services.scheduled_task_service import sanitize_task_config

    with pytest.raises(ValueError) as exc:
        sanitize_task_config({"questions": [{"title": "t", "question": "q"}],
                              "process": {"version": 1, "skills": [],
                                          "steps": [{"tool": "run_semantic_query",
                                                     "intent": {"object": "订单", "sql": "SELECT 1"}}]}})
    assert "不得固化" in str(exc.value)


def test_cleared_process_is_dropped_from_task_config():
    """全空 = 取消固化：不写 process 键，与「从未固化」同形（消费侧走通用口径）。"""
    from backend.modules.flow.services.scheduled_task_service import sanitize_task_config

    clean = sanitize_task_config({"questions": [{"title": "t", "question": "q"}],
                                  "process": {"version": 1, "skills": [], "steps": [], "sql_steps": 0}})

    assert "process" not in clean
