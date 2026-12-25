"""`/` 点名子智能体（pinned 语义）的入口复验（计划 §6）。

要锁的行为是「不静默忽略」：用户点了一个协调不上的智能体时，若入口放行、运行时再
默默丢掉，用户看到的只是"答案跟它毫不相干"——那是把配置缺口伪装成模型行为，最难排查。
所以这里在**开流之前**就 403，并把可协调候选的业务名回给人看（ui-resource-display：
拒绝文案说人话，不甩一串内部 key 让用户去猜哪个能选）。

生效集与运行时同源：`tools.delegates` ∩ 角色可达（`resolve_delegatable_as_bots`），
本文件不新建第二套判据。
"""

import pytest
from fastapi import HTTPException

from backend.modules.mind.api import chat as chat_api
from backend.modules.mind.execution import agent_skills_compat as asc
from backend.modules.mind.execution import as_bots as as_bot_service

USER = {"user_id": 7, "role": "analyst", "username": "u7"}


class _Policy:
    def __init__(self, delegates=("ops-agent",), key="analyst"):
        self.delegates = tuple(delegates)
        self.as_bot = {"as_bot_key": key}


@pytest.fixture
def effective(monkeypatch):
    """生效集 = 运维分析助手（可达）；`fin-agent` 不在里面（未授权/未注册）。"""
    rows = [{"as_bot_key": "ops-agent", "display_name": "运维分析助手", "name": "ops-agent"}]
    monkeypatch.setattr(asc, "delegation_enabled", lambda: True)
    monkeypatch.setattr(as_bot_service, "resolve_delegatable_as_bots",
                        lambda *a, **k: list(rows))
    return rows


def _slash_deps(monkeypatch, *, delegation_on):
    """离线跑通 `/chat/slash_options` 的候选装配：只留「智能体候选」这条链为真。"""
    from backend.modules.mind.execution import as_bots as as_bot_service
    from test_as_bot_extra_grant import _stub_slash_options_deps

    _stub_slash_options_deps(monkeypatch)
    monkeypatch.setattr(asc, "delegation_enabled", lambda: delegation_on)
    monkeypatch.setattr(as_bot_service, "resolve_as_bots", lambda *a, **k: [
        {"as_bot_key": "chatbi", "display_name": "问数助手",
         "tools": {"delegates": ["ops-agent", "ghost-agent"]}}])
    monkeypatch.setattr(as_bot_service, "resolve_delegatable_as_bots", lambda *a, **k: [
        {"as_bot_key": "ops-agent", "display_name": "运维分析助手", "name": "ops",
         "description": "运维口径与故障定位", "i18n": {}}])


def test_slash_options_lists_only_effective_agents(monkeypatch):
    """候选与运行时同一份判据：`tools.delegates` 声明 ∩ 角色可达，声明但够不到的不候选。

    列少了 = 用户选不到真能用的；列多了 = 假选项（选了必被入口 403）。两者都算缺陷，
    所以这里同时断"该在的在、不该在的不在"。
    """
    from backend.modules.mind.api import chat as chat_api

    _slash_deps(monkeypatch, delegation_on=True)
    out = chat_api.list_chat_slash_options(
        workspace_id=5, datasource_id=0, site_code="", as_bot_key="",
        user={"user_id": 7, "username": "u7", "role": "analyst"})
    assert out["delegation_enabled"] is True
    assert [a["key"] for a in out["agents"]] == ["ops-agent"], "ghost-agent 不在可达集，不得候选"
    assert out["agents"][0]["display_name"] == "运维分析助手"
    assert out["agents"][0]["description"] == "运维口径与故障定位"


def test_slash_options_hides_agents_when_switch_off(monkeypatch):
    """开关关掉 → 候选空 + `delegation_enabled=False`：候选与"选了会不会真生效"同源。"""
    from backend.modules.mind.api import chat as chat_api

    _slash_deps(monkeypatch, delegation_on=False)
    out = chat_api.list_chat_slash_options(
        workspace_id=5, datasource_id=0, site_code="", as_bot_key="",
        user={"user_id": 7, "username": "u7", "role": "analyst"})
    assert out["agents"] == [] and out["delegation_enabled"] is False


def test_empty_pick_never_touches_the_resolver(monkeypatch):
    """没点名就零开销：不得为"空清单"多打一次可达性查询（每轮都省的量）。"""
    called = []
    monkeypatch.setattr(as_bot_service, "resolve_delegatable_as_bots",
                        lambda *a, **k: called.append(1) or [])
    chat_api._assert_agents_allowed([], _Policy(), USER, 3)
    chat_api._assert_agents_allowed(None, _Policy(), USER, 3)
    chat_api._assert_agents_allowed(["   "], _Policy(), USER, 3)
    assert called == []


def test_switch_off_rejects_instead_of_looking_effective(monkeypatch):
    """开关未开时点名一定不生效 → 当场拒，不给"选了但什么也没发生"的假状态。"""
    monkeypatch.setattr(asc, "delegation_enabled", lambda: False)
    with pytest.raises(HTTPException) as exc:
        chat_api._assert_agents_allowed(["ops-agent"], _Policy(), USER, 3)
    assert exc.value.status_code == 403
    assert "未开启智能体委派" in exc.value.detail


def test_out_of_reach_key_is_rejected_with_candidate_business_names(effective):
    """拒因要说清"能协调谁"：给业务名而不是让用户去猜内部 key。"""
    with pytest.raises(HTTPException) as exc:
        chat_api._assert_agents_allowed(["fin-agent"], _Policy(), USER, 3)
    assert exc.value.status_code == 403
    assert "运维分析助手" in exc.value.detail          # 候选用业务名
    assert "fin-agent" in exc.value.detail              # 点名的那个要回显，否则用户不知道是哪一项被拒


def test_effective_key_passes(effective):
    chat_api._assert_agents_allowed(["ops-agent"], _Policy(), USER, 3)


def test_partial_hit_still_rejects_the_miss(effective):
    """部分命中不静默放行：一条都没落地的点名必须让人知道（否则"半个生效"最难查）。"""
    with pytest.raises(HTTPException) as exc:
        chat_api._assert_agents_allowed(["ops-agent", "ghost"], _Policy(), USER, 3)
    assert exc.value.status_code == 403 and "ghost" in exc.value.detail


def test_no_candidate_at_all_says_so(effective, monkeypatch):
    """本轮一个可协调对象都没有时，文案要写"无可协调智能体"，不留一句"可协调："的空承诺。"""
    monkeypatch.setattr(as_bot_service, "resolve_delegatable_as_bots", lambda *a, **k: [])
    with pytest.raises(HTTPException) as exc:
        chat_api._assert_agents_allowed(["ops-agent"], _Policy(), USER, 3)
    assert "本轮无可协调智能体" in exc.value.detail
