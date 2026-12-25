"""归属分桶（计划 §5）：主线程与子线程的技能送达互不遮蔽。

要修的静默失效：`RESIDENT/FETCHED/ATTACHED` 三个键过去按裸 `name` 记账，而正文到达是
按线程隔离的 —— 主助手常驻过的那份，子 agent **没看到**，于是子 agent 调
`load_skill_guide` 会被判成"已在上下文"、只回一句说明，口径在它那里整轮丢失且全程无报错。
手法沿用 `backend_sessions` 的「按维度分槽」：主线程保持原键（meta.skills_* 与侧栏消费的是
纯名单），子线程写 `<键>_by_agent` 分槽；身份构造口只有 `agent_skills_compat.scope_key`。
"""

import asyncio
import json

import time

import pytest

from backend.modules.mind.execution import agent_skills_compat as asc
from backend.modules.mind.execution.sdk_tools import skill_tools as skt
from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools.context import (
    get_agent_scope, set_agent_scope, set_execution_context)

SEM = "mcp__datahub_semantic__run_semantic_query"


def _ctx(skills=("data-analysis",)):
    runtime = type("R", (), {"policy": type("P", (), {
        "as_bot": {"skills": list(skills)}, "allowed": {SEM}})()})()
    ctx = ExecutionContext(user_id=7, workspace_id=3, user_role="analyst",
                           extra={"conversation_id": 42, "secure_runtime": runtime,
                                  "question": "本月订单量", "as_bot_key": "analyst"})
    # handler 经 contextvar 取回合上下文（与真链路一致），不设就只会拿到空上下文。
    set_execution_context(ctx)
    return ctx


@pytest.fixture(autouse=True)
def _reset_agent_scope():
    """每个用例从主线程桶开始：contextvar 在同一测试进程里会隔用例泄漏。"""
    set_agent_scope(asc.MAIN_AGENT_BUCKET)
    yield
    set_agent_scope(asc.MAIN_AGENT_BUCKET)


@pytest.fixture(autouse=True)
def _fake_skill_files(monkeypatch):
    """把技能事实源换成可控字典（本文件测的是分桶，不是技能文件内容）。"""
    table = {
        "data-analysis": {"name": "data-analysis", "display_name": "数据分析",
                          "description": "契约", "system_prompt": "细则正文",
                          "requires_any": ["run_semantic_query"]},
    }
    from backend.modules.mind.execution import as_bots
    monkeypatch.setattr(as_bots, "load_skills",
                        lambda names: [table[n] for n in names if n in table])


# ── 1. 常量对齐：contextvar 默认值必须与归属桶名逐字一致 ────────────────
def test_contextvar_default_matches_the_main_bucket():
    """不一致会让主线程的调用被记进一个不存在的桶，`_delivered_*` 永远查不到 → 重复下发。"""
    assert get_agent_scope() == asc.MAIN_AGENT_BUCKET == "__main__"
    assert skt.BY_AGENT_SUFFIX == "_by_agent"


def test_scope_key_is_the_single_identity_constructor():
    assert asc.scope_key("", "data-analysis") == (asc.MAIN_AGENT_BUCKET, "data-analysis")
    assert asc.scope_key("chatbi", "data-analysis") == ("chatbi", "data-analysis")


# ── 2. 归属随参数进出：handler 侧只剩干净入参 ──────────────────────────
def test_inject_and_extract_roundtrip():
    data = {"tool_name": "x", "tool_input": {"name": "data-analysis"}}
    assert asc.inject_agent_scope(data, "") is False         # 主线程不注入（多数回合）
    assert asc.inject_agent_scope(data, "chatbi") is True
    assert data["tool_input"][asc.AGENT_SCOPE_ARG] == "chatbi"
    assert asc.inject_agent_scope(data, "chatbi") is False   # 已带就不算变更
    assert asc.extract_agent_scope(data["tool_input"]) == "chatbi"
    assert asc.AGENT_SCOPE_ARG not in data["tool_input"]     # 绝不能留在 handler 入参里
    assert asc.extract_agent_scope(None) == asc.MAIN_AGENT_BUCKET


# ── 3. 工具边界附带：主线程付过一次，子线程仍要付 ──────────────────────
def test_tool_boundary_attachment_is_not_shadowed_across_agents():
    ctx = _ctx()
    main_token = set_agent_scope(asc.MAIN_AGENT_BUCKET)
    first = skt.guide_block_for_tool(ctx, "run_semantic_query")
    second = skt.guide_block_for_tool(ctx, "run_semantic_query")
    set_agent_scope("chatbi")
    sub = skt.guide_block_for_tool(ctx, "run_semantic_query")
    set_agent_scope(asc.MAIN_AGENT_BUCKET)
    third = skt.guide_block_for_tool(ctx, "run_semantic_query")
    assert "细则正文" in first and second == "" and third == ""
    assert "细则正文" in sub, "子 agent 被主线程的记账遮蔽（正是要修的静默失效）"
    from backend.modules.mind.execution.sdk_tools.context import reset_agent_scope
    reset_agent_scope(main_token)
    attached = ctx.extra[skt.ATTACHED_KEY]
    assert attached == ["data-analysis"] or attached.get("loaded") == ["data-analysis"]
    assert ctx.extra[skt.ATTACHED_KEY + skt.BY_AGENT_SUFFIX]["chatbi"] == ["data-analysis"]


def test_named_guide_block_respects_buckets():
    ctx = _ctx()
    set_agent_scope(asc.MAIN_AGENT_BUCKET)
    assert "细则正文" in skt.named_guide_block(ctx, "data-analysis")
    assert skt.named_guide_block(ctx, "data-analysis") == ""
    set_agent_scope("chatbi")
    assert "细则正文" in skt.named_guide_block(ctx, "data-analysis")


def test_load_skill_guide_body_reaches_the_subagent():
    """子 agent 主动取回不能被"已在上下文"挡掉 —— 那是把口径换成一句说明。"""
    ctx = _ctx()
    set_agent_scope(asc.MAIN_AGENT_BUCKET)
    asyncio.run(skt.load_skill_guide({"name": "data-analysis"}))          # 主线程取过
    set_agent_scope("chatbi")
    payload = json.loads(asyncio.run(
        skt.load_skill_guide({"name": "data-analysis"}))["content"][0]["text"])
    assert payload.get("guide") == "细则正文" and payload.get("already_in_prompt") is not True
    assert payload["name"] == "data-analysis"
    # 主线程的常驻名单不进子线程桶（跨桶不合并）
    set_agent_scope(asc.MAIN_AGENT_BUCKET)
    again = json.loads(asyncio.run(
        skt.load_skill_guide({"name": "data-analysis"}))["content"][0]["text"])
    assert again.get("already_in_prompt") is True


def test_fetched_bucket_lands_in_the_by_agent_slot_only():
    ctx = _ctx()
    set_agent_scope("data-agent")
    asyncio.run(skt.load_skill_guide({"name": "data-analysis"}))
    assert not (ctx.extra.get(skt.FETCHED_KEY) or [])
    assert ctx.extra[skt.FETCHED_KEY + skt.BY_AGENT_SUFFIX]["data-agent"] == ["data-analysis"]


# ── 4. 审计父子链：委派事实进回合 meta（主 as_bot_key + 子 agent + 结局）──
def test_delegation_log_records_parent_and_child():
    from backend.modules.mind.execution.models import ExecutionContext as EC
    ctx = EC(user_id=7, workspace_id=3, extra={"as_bot_key": "as-bot-quest"})
    import time as _t

    started = _t.time()
    asc.record_delegation(ctx, agent_key="chatbi", display="ChatBI 问数", status="started",
                          started_at=started, task_text="近 7 天销售额")
    asc.record_delegation(ctx, agent_key="chatbi", display="ChatBI 问数", status="completed",
                          started_at=_t.time(), result_text="结论摘要")
    rows = asc.delegations_of(ctx)
    assert len(rows) == 1, '开始与完成必须收成一条（两条会让「委派了几次」数错）'
    row = rows[0]
    assert row["agent_key"] == "chatbi" and row["status"] == "completed"
    assert row["duration_ms"] >= 0 and "started_at" not in row
    # 耗时按**开始时刻**算：拿完成时刻减自己永远得 0，会把委派显得免费
    assert row["task_text"] == "近 7 天销售额"


def test_native_load_channel_is_recorded_per_agent():
    """`Skill` 是 CLI 侧工具，旧三通道看不到它 —— 第四通道不记就等于没有装载率数据。"""
    ctx = ExecutionContext(user_id=7, workspace_id=3, extra={})
    asc.mark_native_loaded(ctx, "data-analysis", "chatbi")
    asc.mark_native_loaded(ctx, "data-analysis", "chatbi")
    asc.mark_native_loaded(ctx, "data-analysis")
    rows = asc.native_loaded_of(ctx)
    assert len(rows) == 2, "同一份技能在不同线程各算一次（同线程去重）"
    assert {r["agent"] for r in rows} == {"chatbi", asc.MAIN_AGENT_BUCKET}


# ── 6. 委派的前端呈现（计划 §6）：生命周期消息映射进**既有** progress 事件 ──────

class _Task:
    def __init__(self, ctx):
        self.context = ctx


class _Msg:
    """SDK 生命周期消息的最小替身（只带被读到的那几个属性）。"""

    def __init__(self, **kw):
        self.__dict__.update(kw)


def _ctx_with_delegates():
    ctx = _ctx()
    ctx.extra["_delegates"] = {"ops-agent": {"as_bot_key": "ops-agent",
                                             "display_name": "运维分析助手"}}
    return ctx


def test_task_lifecycle_maps_onto_existing_progress_event():
    """不新造 SSE 事件类型：前端 chatStream 的 progress 分支已经会渲染 stage/message。"""
    from backend.modules.mind.execution import secure_sdk as ss
    event = ss._delegation_progress(_Task(_ctx_with_delegates()), "TaskStartedMessage",
                                    _Msg(task_type="ops-agent", description="运维域排查"))
    assert event["type"] == "progress" and event["stage"] == "delegation"
    # 业务名进文案，裸 key 不外泄（ui-resource-display）
    assert "运维分析助手" in event["message"] and "ops-agent" not in event["message"]
    assert set(event) <= {"type", "stage", "message", "elapsed"}


def test_task_progress_and_notification_have_distinct_wording():
    from backend.modules.mind.execution import secure_sdk as ss
    task = _Task(_ctx_with_delegates())
    assert "仍在处理" in ss._delegation_progress(task, "TaskProgressMessage",
                                              _Msg(task_type="ops-agent"))["message"]
    done = ss._delegation_progress(task, "TaskNotificationMessage",
                                   _Msg(task_type="ops-agent", status="completed",
                                        summary="已核对三个服务"))
    assert "已完成协助" in done["message"]


def test_notification_writes_back_the_delegation_ledger():
    """终态必须回写回合记账（审计要能看到结局与耗时），而不是只发一条前端文案。"""
    import time
    from backend.modules.mind.execution import secure_sdk as ss
    ctx = _ctx_with_delegates()
    started = time.time() - 2
    asc.record_delegation(ctx, agent_key="ops-agent", display="运维分析助手",
                          status="started", started_at=started, task_text="看流量")
    ss._delegation_progress(_Task(ctx), "TaskNotificationMessage",
                            _Msg(task_type="ops-agent", status="failed", summary="超时"))
    rows = asc.delegations_of(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "failed"
    assert rows[0]["duration_ms"] >= 1500 and "started_at" not in rows[0]
    assert rows[0]["parent_as_bot_key"] == "analyst" or rows[0].get("result_text") == "超时"


def test_notification_without_task_type_still_closes_the_right_entry():
    """真机实测形状：`TaskNotificationMessage` 不带 task_type（也无 description）。

    不回填就会开新一笔匿名账：span 名退化成 `delegate:`、`duration_ms` 恒 0（委派看起来免费），
    而 started 那笔永远不收口 —— 阶段门 D 要的“审计能区分主/子 + 耗时数字”就全丢了。
    """
    import time
    from backend.modules.mind.execution import secure_sdk as ss

    ctx = _ctx_with_delegates()
    started = time.time() - 3
    asc.record_delegation(ctx, agent_key="ops-agent", display="运维分析助手",
                          status="started", started_at=started, task_text="看流量")
    assert asc.open_delegation(ctx)["agent_key"] == "ops-agent"

    ss._delegation_progress(_Task(ctx), "TaskNotificationMessage",
                            _Msg(task_type="", status="completed", summary="已核完"))
    rows = asc.delegations_of(ctx)
    assert len(rows) == 1, "匿名收口不得另开一笔，否则父子链断在审计里"
    assert rows[0]["agent_key"] == "ops-agent" and rows[0]["display_name"] == "运维分析助手"
    assert rows[0]["status"] == "completed" and rows[0]["duration_ms"] >= 2500

    # SDK 自报 duration_ms 时参与取锚：记账耗时 = max(开账以来的墙钟, SDK 报的占用)，
    # 两个锚点谁都不比对方假，取小的那个就是低估委派成本。
    ctx2 = _ctx_with_delegates()
    asc.record_delegation(ctx2, agent_key="ops-agent", display="运维分析助手",
                          status="started", started_at=time.time(), task_text="")
    ss._delegation_progress(_Task(ctx2), "TaskNotificationMessage",
                            _Msg(status="completed", summary="ok", usage={"duration_ms": 9000}))
    row = asc.delegations_of(ctx2)[0]
    assert row["status"] == "completed" and row["duration_ms"] >= 9000


def test_failed_delegation_keeps_a_diagnosable_reason():
    """真机实测：子线程 295ms 就 `failed`，而审计行 `error_text` 为空。

    “失败了”与“为什么失败”被一并丢掉，只剩后人翻日志猜（no-silent-degradation §1）。
    两道都要修：记账带错因、用户可见文案也带错因；SDK 真没给时也要写显式标注，
    不得留空串（空串会被读成“没报错”）。
    """
    import time
    from backend.modules.mind.execution import secure_sdk as ss

    ctx = _ctx_with_delegates()
    asc.record_delegation(ctx, agent_key="ops-agent", display="运维分析助手",
                          status="started", started_at=time.time() - 1, task_text="看流量")
    event = ss._delegation_progress(_Task(ctx), "TaskNotificationMessage",
                                    _Msg(status="failed",
                                         data={"error": "unrecognized_model: deepseek-v4.1-flash"}))
    row = asc.delegations_of(ctx)[0]
    assert row["status"] == "failed"
    assert "unrecognized_model" in row["error_text"], "错因必须落账"
    assert "unrecognized_model" in event["message"], "用户看到的进度文案必须带上原因"
    assert "协助失败" in event["message"]

    # SDK 什也没给：不能留空串，要明写“未回报”并指出去哪读
    ctx2 = _ctx_with_delegates()
    asc.record_delegation(ctx2, agent_key="ops-agent", display="运维分析助手",
                          status="started", started_at=time.time(), task_text="")
    ss._delegation_progress(_Task(ctx2), "TaskNotificationMessage",
                            _Msg(status="failed", data={"output_file": "/tmp/t.jsonl"}))
    reason = asc.delegations_of(ctx2)[0]["error_text"]
    assert "未回报错因" in reason and "/tmp/t.jsonl" in reason

    # 完成态不折错因（把结论当错误记会污染审计）
    assert asc.delegations_of(ctx2)[0]["status"] == "failed"
    ctx3 = _ctx_with_delegates()
    asc.record_delegation(ctx3, agent_key="ops-agent", display="运维分析助手",
                          status="started", started_at=time.time(), task_text="")
    ss._delegation_progress(_Task(ctx3), "TaskNotificationMessage",
                            _Msg(status="completed", summary="已核完"))
    done = asc.delegations_of(ctx3)[0]
    assert done["status"] == "completed" and not done.get("error_text")


def test_open_delegations_get_closed_at_turn_end():
    """回合结束但没收到终态通知：不得留一条永远“进行中”的悬空账。

    不猜成败（写 success/failed 都是编），只标 `aborted` 并写明“未收到终态通知”。
    """
    import time

    ctx = _ctx()
    asc.record_delegation(ctx, agent_key="ops-agent", display="运维分析助手",
                          status="started", started_at=time.time() - 5, task_text="看流量")
    # 另一笔已正常收口（同 key 会被合并成同一笔，那就测不到“只收悬空那一条”了）
    asc.record_delegation(ctx, agent_key="sales2", display="销售",
                          status="completed", started_at=time.time() - 1, result_text="ok")

    assert asc.close_open_delegations(ctx) == 1
    rows = asc.delegations_of(ctx)
    assert rows[0]["status"] == "aborted" and rows[0]["duration_ms"] >= 4000
    assert "未收到委派终态通知" in rows[0]["error_text"]
    assert rows[1]["status"] == "completed", "已收口的那笔不得被收尾覆写"
    # 幂等：再收一次不应重复计数
    assert asc.close_open_delegations(ctx) == 0


def test_produced_by_label_only_covers_delegated_calls():
    from backend.modules.mind.execution import secure_sdk as ss
    task = _Task(_ctx_with_delegates())
    assert ss._delegation_label(task, asc.AGENT_TOOL_NAME, {"subagent_type": "ops-agent"}) \
        == "运维分析助手"
    # 主线程自己的动作不该多一个无关徽标
    assert ss._delegation_label(task, "Read", {}) == ""
    assert ss._delegation_label(task, asc.SKILL_TOOL_NAME, {"skill": "x"}) == ""
    # 没开委派（生效集为空）时整条打标链沉默，不给旧链路凭空长出徽标
    plain = _Task(_ctx())
    assert ss._delegation_label(plain, asc.AGENT_TOOL_NAME, {"subagent_type": "ops-agent"}) == ""


def test_tag_produced_by_lands_on_the_tracker_record():
    """徽标要落进 tracker（历史回放与落库读的是它），未知 tool_call_id 静默跳过不炸流。"""
    from backend.modules.mind.execution import secure_sdk as ss
    records = {"t1": {"step": 1, "tool": "mcp__datahub_query__execute_sql"}}
    tracker = type("T", (), {"_records": records})()
    ss._tag_produced_by(tracker, "t1", "运维分析助手")
    ss._tag_produced_by(tracker, "missing", "运维分析助手")
    assert records["t1"]["produced_by"] == "运维分析助手"
    assert list(records) == ["t1"]


def test_delegation_summary_passes_the_outbound_guard():
    """摘要同样要过出站守卫（计划 §5）：子线程带出物理标识时不得原样落库/下发。"""
    ctx = _ctx_with_delegates()
    leaky = "取数时回显了 physical_table=dwd_order_detail，另有 datasource_id: 8"
    asc.record_delegation(ctx, agent_key="ops-agent", display="运维分析助手",
                          status="completed", started_at=__import__("time").time() - 1,
                          result_text=leaky)
    rows = asc.delegations_of(ctx)
    assert rows[0]["result_text"] != leaky
    assert "已省略" in rows[0]["result_text"]
    # 干净摘要原样保留（脱敏不是"一律不发"）
    asc.record_delegation(ctx, agent_key="ops-agent", display="运维分析助手", status="started",
                          started_at=__import__("time").time())
    asc.record_delegation(ctx, agent_key="ops-agent", display="运维分析助手", status="completed",
                          started_at=__import__("time").time(), result_text="错误率集中在网关超时")
    assert asc.delegations_of(ctx)[-1]["result_text"] == "错误率集中在网关超时"


# ── 7. Harness 自报清单的差集观测（阶段 A ① 实测：claude 侧自带 15 项技能）──────


def _face_extra(visible=("我们的细则",), delegates=("ops-agent",)):
    return {"_native_skills": {"visible": list(visible)},
            "_delegates": {k: {"display_name": k} for k in delegates}}


def test_harness_face_records_only_the_difference():
    extra = _face_extra()
    asc.record_harness_face(extra, {
        "skills": [{"name": "我们的细则"}, {"name": "deep-research"}, "dataviz"],
        "agents": [{"name": "ops-agent"}, {"name": "general-purpose"}]}, "claude")
    face = extra["_native_skills"]["harness"]
    assert face["backend"] == "claude"
    assert face["foreign_skills"] == ["deep-research", "dataviz"]
    assert face["foreign_agents"] == ["general-purpose"]
    assert face["listed_skills"] == 3 and face["listed_agents"] == 2


def test_harness_face_on_qoder_shows_no_difference():
    """qoder 侧实测只列我们物化的那一份 —— 差集为空就是这条事实的留档。"""
    extra = _face_extra()
    asc.record_harness_face(extra, {"skills": ["我们的细则"], "agents": ["ops-agent"]}, "qoder")
    face = extra["_native_skills"]["harness"]
    assert face["foreign_skills"] == [] and face["foreign_agents"] == []


def test_foreign_entries_never_change_the_authorization():
    """观测不改裁决：CLI 把自带技能列进上下文，`Skill` 仍只接受平台算出的那份。"""
    extra = _face_extra()
    asc.record_harness_face(extra, {"skills": [{"name": "deep-research"}], "agents": []}, "claude")
    ctx = ExecutionContext(user_id=7, workspace_id=3, extra=extra)
    allowed, reason = asc.authorize_builtin(ctx, "Skill", {"skill": "deep-research"})
    assert allowed is False and "deep-research" in reason


def test_harness_face_tolerates_malformed_init_payload():
    """观测点不得成为新的故障源：形态不对就安静跳过（真机 init 字段两侧本就不完全同形）。"""
    for data in (None, {}, {"skills": None}, {"skills": [{"nope": 1}], "agents": [None]}):
        extra = _face_extra()
        asc.record_harness_face(extra, data, "claude")
        if isinstance(data, dict) and data.get("skills"):
            assert extra["_native_skills"]["harness"]["foreign_skills"] == [], data
    extra = {"_native_skills": None}
    asc.record_harness_face(extra, {"skills": ["x"]}, "claude")


def test_harness_face_observation_is_wired_into_the_stream():
    """源码级护栏：观测必须接在消息循环与回合 meta 上（只写函数 = 永远收不到数据）。"""
    import inspect

    from backend.modules.mind.execution import secure_sdk as ss
    src = inspect.getsource(ss)
    assert "asc.record_harness_face(task.context.extra," in src
    assert '"harness": dict(_native.get("harness") or {})' in src


# ── 8. 子转录「按需取」：账上留定位三元组，明细不自己存第二份 ──────────────


def _log_started():
    ctx = ExecutionContext(user_id=7, workspace_id=3, extra={})
    asc.record_delegation(ctx, agent_key="ops-agent", display="运维分析助手",
                          status="started", started_at=time.time() - 1,
                          task_text="查错误率")
    return ctx


def test_child_agent_id_is_backfilled_from_subthread_hook():
    """`Agent` 那次 hook 在主线程（无 agent_id），子线程首次调用才带 → 回填到同一条账上。"""
    ctx = _log_started()
    assert asc.delegations_of(ctx)[0]["child_agent_id"] == ""
    assert asc.attach_child_agent_id(ctx, "ops-agent", "azz-probe-agent-1234") is True
    assert asc.delegations_of(ctx)[0]["child_agent_id"] == "azz-probe-agent-1234"
    # 重复观测不产生第二条账，也不改写已有值
    assert asc.attach_child_agent_id(ctx, "ops-agent", "azz-probe-agent-1234") is False
    # 别的子智能体的 id 不得串到这条上（并行委派时这是唯一防串号的判定）
    assert asc.attach_child_agent_id(ctx, "other-agent", "aother-9") is False
    assert asc.delegations_of(ctx)[0]["child_agent_id"] == "azz-probe-agent-1234"


def test_locators_survive_the_start_complete_merge():
    ctx = _log_started()
    asc.attach_child_agent_id(ctx, "ops-agent", "az9")
    asc.attach_transcript_locators(asc._raw_delegations(ctx),
                                   session_id="sess-1", directory="/tmp/session-home")
    asc.record_delegation(ctx, agent_key="ops-agent", display="运维分析助手", status="completed",
                          started_at=time.time() - 2, result_text="错误率集中在网关超时")
    rows = asc.delegations_of(ctx)
    assert len(rows) == 1, "完成事件必须收口到同一条，而不是多记一次委派"
    assert rows[0]["child_agent_id"] == "az9"
    assert rows[0]["sdk_session_id"] == "sess-1" and rows[0]["transcript_dir"] == "/tmp/session-home"


def test_subagent_transcript_degrades_explicitly():
    from types import SimpleNamespace

    assert asc.subagent_transcript(SimpleNamespace(), "", "az9")["ok"] is False
    assert asc.subagent_transcript(SimpleNamespace(), "sess-1", "")["ok"] is False
    assert "不提供" in asc.subagent_transcript(SimpleNamespace(), "sess-1", "az9")["reason"]

    def _boom(*a, **k):
        raise RuntimeError("transcript store unavailable")

    assert asc.subagent_transcript(SimpleNamespace(get_subagent_messages=_boom),
                                   "sess-1", "az9") == {
        "ok": False, "reason": "读取子转录失败：RuntimeError"}
    ok = SimpleNamespace(get_subagent_messages=lambda *a, **k: ["m1", "m2"])
    assert asc.subagent_transcript(ok, "sess-1", "az9") == {"ok": True, "messages": ["m1", "m2"]}


@pytest.mark.parametrize("backend", ["qoder", "claude"])
def test_both_harnesses_expose_the_transcript_helpers(backend):
    """「明细按需取」成立的前提是两侧都有同一个取道；缺了就要在这里露头，而不是运行时静默。"""
    if backend == "qoder":
        pytest.importorskip("qodercn_agent_sdk")
        import qodercn_agent_sdk as sdk
    else:
        pytest.importorskip("claude_agent_sdk")
        import claude_agent_sdk as sdk
    assert callable(getattr(sdk, "list_subagents", None))
    assert callable(getattr(sdk, "get_subagent_messages", None))


def test_transcript_wiring_is_on_the_real_paths():
    """源码级护栏：回填与补齐必须接在 hook / 回合收尾上，否则三元组永远是空的。"""
    import inspect

    from backend.modules.mind.execution import secure_sdk as ss
    src = inspect.getsource(ss)
    assert 'asc.attach_child_agent_id(ctx, agent_type, str(data["agent_id"]))' in src
    assert "asc.attach_transcript_locators(asc._raw_delegations(task.context)," in src
