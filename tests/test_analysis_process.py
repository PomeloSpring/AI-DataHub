"""个人 AI 分析过程固化（既定执行过程）的口径回归。

真值源唯一在 `backend/core/analysis_process.py`：白名单字段、禁键、派生、渲染、校验都在那里，
本文件锁四件事：
1. 固化内容只有业务名（护栏 §7）——SQL / datasource_id / 物理结构出现即整步拒收，不做
   "删掉那个键继续用"；
2. 采集必须在**原始入参**上做（`cap_arguments` 会把 intent_json 截成半截 JSON）；
3. 消费侧真的按渐进披露走（无人值守不得再 `force_all_skill_bodies=True`），固化技能必达；
4. 失效显式失败（`PROCESS_INVALID` / `SKILL_NOT_BOUND`），不静默按通用口径出报告。
"""
import json

import pytest

from backend.core import analysis_process as ap


# ── 意图摘要：白名单 + 禁键 ────────────────────────────────────────────


def test_intent_summary_keeps_business_fields_only():
    out = ap.summarize_intent({
        "object": "订单", "metrics": ["订单数"], "dimensions": ["站点"],
        "filters": [{"dim": "状态", "op": "eq", "value": "已完成"}],
        "order": [{"by": "订单数", "desc": True}], "limit": 100,
        "time_window": "7d", "site": "中国", "datasource": "prd-cn",
        # 一次性开关与内部标识都不该被固化
        "dry_run": True, "datasource_id": 8, "workspace_id": 3, "user_id": 7,
    })
    assert out["object"] == "订单" and out["metrics"] == ["订单数"]
    assert out["time_window"] == "7d" and out["site"] == "中国"
    assert "dry_run" not in out and "datasource_id" not in out
    assert "workspace_id" not in out and "user_id" not in out


def test_internal_ids_are_dropped_without_losing_the_step():
    """内部标识（datasource_id/user_id…）只剥不拒。

    历史缺陷：它们被列进整步拒收清单，于是模型只要多传一个 `datasource_id`（猜值），
    唯一步就被拒 → `build_process` 回 `{}` → 任务**静默**退回通用口径。拒收一个已由白名单
    排除的键是过度惩罚，不固化已经由 `INTENT_FIELDS` 保证。
    """
    out = ap.summarize_intent({"object": "订单", "metrics": ["订单数"], "datasource_id": 8})
    assert out == {"object": "订单", "metrics": ["订单数"]}
    # 写入侧校验仍零容忍：已成型的 process 里出现它说明内容被污染
    with pytest.raises(ValueError) as exc:
        ap.sanitize_process({"skills": ["A"], "datasource_id": 8})
    assert "datasource_id" in str(exc.value)


@pytest.mark.parametrize("bad", [
    {"object": "订单", "sql": "SELECT 1"},
    {"object": "订单", "raw_sql": "SELECT 1"},
    {"object": "订单", "filters": [{"dim": "x", "physical_table": "t_order"}]},
    {"object": "订单", "params": {"catalog_ref": "db.t_order"}},
    {"object": "订单", "metrics": [{"name": "m", "provenance": "x"}]},
])
def test_forbidden_field_rejects_the_whole_step(bad):
    """禁固化字段（SQL / 物理结构 / 溯源）出现即整步拒收：
    悄悄删掉那个键会让含 SQL 的内容看起来通过了校验。"""
    assert ap.summarize_intent(bad) is None


def test_intent_without_object_is_not_reproducible():
    assert ap.summarize_intent({"metrics": ["订单数"]}) is None
    assert ap.summarize_intent({"object": "  "}) is None
    assert ap.summarize_intent("intent_json 残片") is None
    assert ap.summarize_intent(None) is None


def test_summary_clips_long_values_instead_of_guessing():
    out = ap.summarize_intent({"object": "订单", "metrics": ["m" * 500],
                               "dimensions": [f"d{i}" for i in range(50)]})
    assert len(out["metrics"][0]) == ap.MAX_VALUE_CHARS
    assert len(out["dimensions"]) == ap.MAX_LIST_ITEMS


# ── 采集：必须在原始入参上做 ───────────────────────────────────────────


def test_tool_input_summary_reads_untruncated_raw_input():
    """intent_json 超过 300 字符时，落库 arguments 已是半截 JSON —— 原始入参仍可解析。"""
    intent = {"object": "订单", "metrics": ["订单数"], "dimensions": ["站点"],
              "filters": [{"dim": "备注", "op": "like", "value": "x" * 400}]}
    raw = json.dumps(intent, ensure_ascii=False)
    assert len(raw) > 300
    out = ap.summarize_tool_input("mcp__datahub_semantic__run_semantic_query",
                                  {"intent_json": raw})
    assert out and out[0]["object"] == "订单"


def test_tool_input_summary_follows_batch_priority():
    out = ap.summarize_tool_input("run_semantic_query", {
        "intents_json": json.dumps([{"object": "A"}, {"object": "B"}], ensure_ascii=False),
        "intent_json": json.dumps({"object": "C"}, ensure_ascii=False),
    })
    assert [x["object"] for x in out] == ["A", "B"]


def test_tool_input_summary_ignores_other_tools():
    assert ap.summarize_tool_input("execute_sql", {"sql": "SELECT 1"}) == []
    assert ap.summarize_tool_input("run_semantic_query", None) == []


def test_tracker_records_intent_summary_beyond_argument_cap():
    """tracker 先派生摘要再做展示限长：摘要不受 300 字符截断影响。"""
    from types import SimpleNamespace
    from backend.modules.mind.execution.stream_utils import ToolEventTracker

    intent = {"object": "订单", "metrics": ["订单数"],
              "filters": [{"dim": "备注", "op": "like", "value": "x" * 400}]}
    block = SimpleNamespace(id="tc1", name="mcp__datahub_semantic__run_semantic_query",
                            input={"intent_json": json.dumps(intent, ensure_ascii=False)})
    tracker = ToolEventTracker()
    tracker.on_tool_use(block)
    record = tracker.calls[0]
    assert record["arguments"]["intent_json"].endswith("...")   # 展示口径被截断
    assert record["intent_summary"][0]["object"] == "订单"      # 固化口径完整


def test_tool_call_prefers_collected_summary_and_marks_fallback():
    collected = {"tool": "run_semantic_query", "arguments": {"intent_json": "{"},
                 "intent_summary": [{"object": "订单"}], "error": None}
    step = ap.summarize_tool_call(collected)
    assert step["intents"][0]["object"] == "订单" and step["incomplete"] is False

    legacy = {"tool": "run_semantic_query", "error": None,
              "arguments": {"intent_json": json.dumps({"object": "订单"}, ensure_ascii=False)}}
    step = ap.summarize_tool_call(legacy)
    # 历史回合没有 intent_summary：解析被截断的 arguments 也必须标 incomplete，不得冒充完整口径
    assert step["intents"][0]["object"] == "订单" and step["incomplete"] is True


def test_failed_or_sql_calls_are_not_fixed_steps():
    assert ap.summarize_tool_call({"tool": "run_semantic_query", "error": "boom",
                                   "intent_summary": [{"object": "订单"}]}) is None
    assert ap.summarize_tool_call({"tool": "execute_sql", "arguments": {"sql": "SELECT 1"}}) is None


# ── 派生：一个回合 → 既定过程 ──────────────────────────────────────────


def _turn(**kw):
    base = {"role": "assistant", "content": "分析完成",
            "skills_loaded": [], "skills_attached": [], "skills_fetched": [],
            "tool_calls": []}
    base.update(kw)
    return base


def test_build_process_collects_skills_steps_and_sql_steps():
    turn = _turn(
        skills_attached=["数据分析"], skills_fetched=["知识问答"],
        tool_calls=[
            {"tool": "mcp__datahub_semantic__run_semantic_query", "error": None,
             "intent_summary": [{"object": "订单", "metrics": ["订单数"]}]},
            {"tool": "execute_sql", "error": None, "arguments": {"sql": "SELECT 1"}},
            {"tool": "run_semantic_query", "error": "被护栏拒",
             "intent_summary": [{"object": "客户"}]},
        ])
    out = ap.build_process(turn)
    assert out["version"] == ap.PROCESS_VERSION
    assert out["skills"] == ["数据分析", "知识问答"]
    assert [s["intent"]["object"] for s in out["steps"]] == ["订单"]   # 失败的一步不固化
    assert out["sql_steps"] == 1 and out["incomplete"] is False


def test_build_process_returns_empty_when_nothing_to_fix():
    assert ap.build_process(_turn()) == {}
    assert ap.build_process(_turn(tool_calls=[{"tool": "write_file", "error": None}])) == {}
    assert ap.build_process("not a dict") == {}


def test_build_process_caps_steps_and_reports_omitted():
    turn = _turn(tool_calls=[
        {"tool": "run_semantic_query", "error": None,
         "intent_summary": [{"object": f"对象{i}"}]} for i in range(ap.MAX_STEPS + 3)])
    out = ap.build_process(turn)
    assert len(out["steps"]) == ap.MAX_STEPS and out["steps_omitted"] == 3


# ── 校验：写入侧 / 消费侧共用 ──────────────────────────────────────────


def test_sanitize_process_normalizes_and_drops_empty():
    assert ap.sanitize_process(None) == {}
    assert ap.sanitize_process({}) == {}
    assert ap.sanitize_process({"version": ap.PROCESS_VERSION}) == {}
    out = ap.sanitize_process({"skills": ["A", "A", " B "],
                               "steps": [{"tool": "run_semantic_query",
                                          "intent": {"object": "订单", "dry_run": True}}],
                               "sql_steps": "2", "incomplete": 1})
    assert out["skills"] == ["A", "B"] and out["sql_steps"] == 2 and out["incomplete"] is True
    assert "dry_run" not in out["steps"][0]["intent"]


@pytest.mark.parametrize("bad,msg", [
    ({"steps": [{"tool": "x", "intent": {"object": "订单", "sql": "SELECT 1"}}]}, "sql"),
    ({"skills": ["A"], "physical_table": "t_order"}, "physical_table"),
    ("字符串", "对象"),
    ([], "对象"),
    ({"version": 99, "steps": [{"tool": "x", "intent": {"object": "订单"}}]}, "版本"),
    ({"steps": [{"tool": "x", "intent": {"metrics": ["m"]}}]}, "intent"),
    ({"steps": ["不是对象"]}, "对象"),
    ({"skills": ["A"], "sql_steps": "很多"}, "sql_steps"),
])
def test_sanitize_process_fails_loud(bad, msg):
    with pytest.raises(ValueError) as exc:
        ap.sanitize_process(bad)
    assert msg in str(exc.value)


# ── 渲染：无人值守提示词段 ─────────────────────────────────────────────


def test_render_block_states_steps_skills_and_caveats():
    block = ap.render_process_block({
        "version": ap.PROCESS_VERSION, "skills": ["数据分析"],
        "steps": [{"tool": "run_semantic_query",
                   "intent": {"object": "订单", "metrics": ["订单数"], "dimensions": ["站点"],
                              "time_window": "7d", "limit": 100}}],
        "sql_steps": 2, "incomplete": True, "steps_omitted": 1,
    })
    assert "本任务既定执行过程" in block
    assert "数据分析" in block and "对象「订单」" in block
    assert "指标 订单数" in block and "维度 站点" in block and "时间窗 7d" in block
    assert "execute_sql" in block and "2 步" in block
    assert "截断" in block and "1 步超出固化上限" in block
    # 不得出现任何物理/内部标识
    assert "datasource_id" not in block and "SELECT" not in block


def test_render_block_is_empty_for_empty_process():
    assert ap.render_process_block({}) == ""
    assert ap.render_process_block(None) == ""


def test_describe_intent_never_leaks_forbidden_fields():
    text = ap.describe_intent({"object": "订单", "metrics": ["订单数"]})
    assert "订单" in text and "订单数" in text
    assert ap.describe_intent({}) == "（空意图）"


# ── 写入侧：任务配置校验 ───────────────────────────────────────────────


def test_task_config_validates_process_and_drops_empty():
    from backend.modules.flow.services.scheduled_task_service import sanitize_task_config

    out = sanitize_task_config({"questions": [{"question": "统计"}], "process": {}})
    assert "process" not in out                       # 空过程不带，不往提示词塞空标题

    out = sanitize_task_config({"questions": [{"question": "统计"}],
                                "process": {"skills": ["数据分析"],
                                            "steps": [{"tool": "run_semantic_query",
                                                       "intent": {"object": "订单"}}]}})
    assert out["process"]["skills"] == ["数据分析"]

    with pytest.raises(ValueError) as exc:
        sanitize_task_config({"questions": [{"question": "统计"}],
                              "process": {"steps": [{"tool": "x",
                                                     "intent": {"object": "订单",
                                                                "sql": "SELECT 1"}}]}})
    assert "执行过程不可用" in str(exc.value)


# ── 消费侧：固化技能必达（绕作用域闸）──────────────────────────────────


def test_pinned_skill_bypasses_attach_scope_gate(monkeypatch):
    """作用域闸是防“问错域”的；固化任务点名的是属主真跑通过的域，口径必须送达。"""
    from types import SimpleNamespace
    from backend.modules.mind.execution.sdk_tools import skill_tools

    skill = {"name": "arms-observability", "display_name": "ARMS 可观测",
             "system_prompt": "观测作业细则", "attach_scope": ["页面性能"],
             "requires_any": ["run_semantic_query"]}
    monkeypatch.setattr(skill_tools, "_bound_skill_names", lambda ctx: ["arms-observability"])
    monkeypatch.setattr("backend.modules.mind.execution.as_bots.load_skills",
                        lambda names: [skill])

    ctx = SimpleNamespace(extra={"question": "订单有多少"})
    assert skill_tools.guide_block_for_tool(ctx, "run_semantic_query") == ""   # 作用域外不带

    ctx = SimpleNamespace(extra={"question": "订单有多少",
                                 skill_tools.PINNED_KEY: ["arms-observability"]})
    block = skill_tools.guide_block_for_tool(ctx, "run_semantic_query")
    assert "观测作业细则" in block


# ── 消费侧：无人值守不得再全量常驻技能正文 ─────────────────────────────


def test_unattended_never_forces_all_skill_bodies():
    """源码级护栏：`force_all_skill_bodies=True` 曾把全部正文堆进提示词（180,943 字节）
    撞 argv 单参数上限 → execve E2BIG、CLI 起不来。治本后不得回潮。

    按 AST 判真实调用参数（注释里提到这个名字不算），避免以后写了说明文字就把护栏弄红。
    """
    import ast
    from pathlib import Path
    from backend.modules.mind.execution import scheduled_analysis as sa

    tree = ast.parse(Path(sa.__file__).read_text(encoding="utf-8"))
    offenders = [
        f"line {node.lineno}" for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for kw in node.keywords
        if kw.arg == "force_all_skill_bodies"
        and isinstance(kw.value, ast.Constant) and kw.value.value is True
    ]
    assert offenders == [], f"无人值守链路不得再全量常驻技能正文：{offenders}"


def test_report_error_codes_are_visible_and_non_retryable():
    from backend.modules.viz.services import report_service as rs

    for code in ("PROCESS_INVALID", "SKILL_NOT_BOUND"):
        assert code in rs._STAGE_ERROR_HINTS
        assert code in rs._NON_RETRYABLE_CODES
    reason = rs.generation_failure_reason({"stage_error_code": "SKILL_NOT_BOUND"})
    assert "重试不会改变结果" in reason


# ── 写入侧：AI 建任务时由服务端从会话事实派生（不收模型传值）──────────────


def _patch_conversation(monkeypatch, messages, cid=42):
    from types import SimpleNamespace
    from backend.core import conversation_store
    from backend.modules.mind.execution.sdk_tools import context as ctx_mod

    monkeypatch.setattr(ctx_mod, "get_execution_context",
                        lambda: SimpleNamespace(extra={"conversation_id": cid}))
    monkeypatch.setattr(conversation_store, "load_messages", lambda c, **k: messages)


def test_ai_task_process_comes_from_the_last_data_turn(monkeypatch):
    """任务是在本轮里建的（本轮 tool_calls 还没落库），所以事实源是上一条取数回合。"""
    from backend.modules.mind.execution import function_tools as ft

    older = _turn(tool_calls=[{"tool": "run_semantic_query", "error": None,
                               "intent_summary": [{"object": "旧对象"}]}])
    latest = _turn(skills_attached=["数据分析"],
                   tool_calls=[{"tool": "run_semantic_query", "error": None,
                                "intent_summary": [{"object": "订单", "metrics": ["订单数"]}]}])
    _patch_conversation(monkeypatch, [older, latest])

    process, note = ft._derive_process_from_conversation()
    assert note == ""
    assert process["skills"] == ["数据分析"]
    assert process["steps"][0]["intent"]["object"] == "订单"


def test_ai_task_process_is_empty_with_a_reason_when_no_data_turn(monkeypatch):
    from backend.modules.mind.execution import function_tools as ft

    _patch_conversation(monkeypatch, [{"role": "user", "content": "你好"},
                                      _turn(tool_calls=[{"tool": "write_file"}])])
    process, note = ft._derive_process_from_conversation()
    assert process == {} and "没有已落库的取数回合" in note


def test_ai_task_process_without_conversation_says_so(monkeypatch):
    from backend.modules.mind.execution import function_tools as ft

    _patch_conversation(monkeypatch, [], cid=0)
    process, note = ft._derive_process_from_conversation()
    assert process == {} and "没有会话上下文" in note


def test_ai_task_process_does_not_hide_a_history_read_failure(monkeypatch):
    """读不到会话不等于“没有过程”：必须带原因告知用户，不得静默按通用口径跑。"""
    from types import SimpleNamespace
    from backend.core import conversation_store
    from backend.modules.mind.execution import function_tools as ft
    from backend.modules.mind.execution.sdk_tools import context as ctx_mod

    monkeypatch.setattr(ctx_mod, "get_execution_context",
                        lambda: SimpleNamespace(extra={"conversation_id": 42}))

    def boom(*a, **k):
        raise RuntimeError("会话表读不到")

    monkeypatch.setattr(conversation_store, "load_messages", boom)
    process, note = ft._derive_process_from_conversation()
    assert process == {} and "RuntimeError" in note


# ── 可变量闸：固化前必须与人对齐参数 ──────────────────────────────────
# 真机缺陷：报告「2026 年案例数量分析报告（截至 11 月 17 日）」连续两版都停在同一天 ——
# 写死的绝对区间被原样固化，重跑/定时任务就永远只看那一段。
# 判据：**所有**绝对区间一律要人确认（起止齐全也只是给推荐项，不替属主做决定）。


def _proc_with_range():
    return {"version": 1, "skills": [], "steps": [
        {"tool": "run_semantic_query", "intent": {
            "object": "案例", "metrics": ["案例数"],
            "time_start": "2026-01-01", "time_end": "2026-11-17", "site": "SH", "limit": 50}}],
        "sql_steps": [], "incomplete": False, "steps_omitted": 0}


def test_absolute_range_always_requires_confirmation():
    """起止齐全也要问：真机那份报告的区间正是起止齐全的，旧判据对它放行 =
    用户抱怨的「时间区间没法选择」原样存在。"""
    det = ap.detect_variables(_proc_with_range(), "统计 2026-01-01 至 2026-11-17 的案例数")
    by_id = {v["id"]: v for v in det["variables"]}
    assert by_id["time:step1"]["must_confirm"] is True
    assert by_id["time:question:1"]["must_confirm"] is True
    assert set(det["must_confirm"]) == {"time:step1", "time:question:1"}
    # 等长窗口只作推荐项；沿用原区间也是合法答复，所以必须把原值交出去供回填
    assert by_id["time:step1"]["auto"] == "321d"
    assert by_id["time:step1"]["current_start"] == "2026-01-01"
    assert by_id["time:step1"]["current_end"] == "2026-11-17"
    assert by_id["time:step1"]["options"]


def test_open_ended_range_gets_no_recommendation():
    """只有一端（「截至某天」）长度未知：不得猜，也给不出推荐项。"""
    det = ap.detect_variables({}, "统计截至 2026-11-17 的案例数")
    v = det["variables"][0]
    assert v["must_confirm"] is True
    assert v["auto"] == "" and v["auto_label"] == ""
    assert "算不出" in v["why"]


def test_rolling_window_needs_no_confirmation():
    """已经是滚动口径的不必问：它本来就会随执行时刻走。"""
    det = ap.detect_variables(
        {"steps": [{"intent": {"object": "案例", "time_window": "30d"}}]}, "近 30 天的案例数")
    assert det["must_confirm"] == []
    assert det["variables"][0]["must_confirm"] is False


def test_site_and_limit_are_listed_but_not_blocking():
    """站点/条数上限列出来供人看，但猜不出它该不该跟着时间滚动 → 不阻断。"""
    det = ap.detect_variables(_proc_with_range(), "")
    by_id = {v["id"]: v for v in det["variables"]}
    assert by_id["site:step1"]["must_confirm"] is False
    assert by_id["limit:step1"]["must_confirm"] is False
    assert "site:step1" not in det["must_confirm"]


def test_unconfirmed_freeze_is_rejected():
    with pytest.raises(ap.VariablesUnconfirmed) as exc:
        ap.require_variables_confirmed(_proc_with_range(),
                                       "统计 2026-01-01 至 2026-11-17 的案例数")
    assert [v["id"] for v in exc.value.variables] == ["time:step1", "time:question:1"]


def test_confirmed_choices_are_applied_and_traced():
    process, question, notes = ap.require_variables_confirmed(
        _proc_with_range(), "统计 2026-01-01 至 2026-11-17 的案例数",
        {"time:step1": {"mode": "relative", "value": "3M"},
         "time:question:1": {"mode": "relative", "value": "3M"}})
    intent = process["steps"][0]["intent"]
    assert intent.get("time_window") == "3M"
    assert "time_start" not in intent and "time_end" not in intent
    assert "近 3 个月" in question and "2026-11-17" not in question
    # 口径变过不能静默：说明进 variables_note（由 render_process_block / 报告口径行渲染）
    assert process["variables_note"] and notes
    assert ap.detect_variables(process, question)["must_confirm"] == []


def test_keeping_the_original_range_is_a_valid_answer():
    """用户就是要看那段时间：沿用原区间是合法答复，不得被当成未确认反复拦。"""
    process, question, _ = ap.require_variables_confirmed(
        _proc_with_range(), "统计 2026-01-01 至 2026-11-17 的案例数",
        {"time:step1": {"mode": "absolute", "start": "2026-01-01", "end": "2026-11-17"},
         "time:question:1": {"mode": "absolute", "start": "2026-01-01", "end": "2026-11-17"}})
    intent = process["steps"][0]["intent"]
    assert intent["time_start"] == "2026-01-01" and intent["time_end"] == "2026-11-17"
    assert "2026-11-17" in question


def test_multi_question_ids_do_not_cross_talk():
    """两个问题各有一个 `time:question:1`：不隔离就会把第一个问题的选择落到第二句上。"""
    questions = ["统计 2026-01-01 至 2026-06-30 的案例数",
                 "统计 2026-07-01 至 2026-11-17 的案例数"]
    with pytest.raises(ap.VariablesUnconfirmed) as exc:
        ap.require_variables_confirmed_for_questions({}, questions)
    assert [v["id"] for v in exc.value.variables] == ["q1:time:question:1", "q2:time:question:1"]

    _, out, _ = ap.require_variables_confirmed_for_questions(
        {}, questions,
        {"q1:time:question:1": {"mode": "relative", "value": "30d"},
         "q2:time:question:1": {"mode": "relative", "value": "3M"}})
    assert "近 30 天" in out[0] and "2026-06-30" not in out[0]
    assert "近 3 个月" in out[1] and "2026-11-17" not in out[1]


def test_legacy_auto_normalize_only_touches_complete_ranges():
    """存量回填用的自动换算：只有起止齐全才换成等长窗口；只有一端的必须留给人。"""
    _, q_open, _ = ap.auto_normalize(_proc_with_range(), "统计截至 2026-11-17 的案例数")
    assert "截至 2026-11-17" in q_open
    p_full, q_full, notes = ap.auto_normalize(
        _proc_with_range(), "统计 2026-01-01 至 2026-11-17 的案例数")
    assert p_full["steps"][0]["intent"].get("time_window") == "321d"
    assert "近 321 天" in q_full and notes


def test_create_scheduled_task_is_blocked_until_confirmed(monkeypatch):
    """chat 侧 AI 固化入口：闸拦下时**不创建任务**，并把确认清单与作业细则一起回给模型。

    不创建任务这点必须锁死：否则模型会拿到一个“已排期”的假事实，
    而写死区间原样进了任务（就是用户看到「继续生成截至 11 月 17 日」的原因）。
    """
    from backend.modules.mind.execution import function_tools as ft
    from backend.modules.flow.services import scheduled_task_service as sts

    monkeypatch.setattr(ft, "_identity", lambda: {"user_id": 1, "workspace_id": 2})
    monkeypatch.setattr(ft, "_derive_process_from_conversation",
                        lambda: (_proc_with_range(), ""))

    def _must_not_create(*a, **k):
        raise AssertionError("未确认可变量时不得创建任务")

    monkeypatch.setattr(sts.ScheduledTaskService, "create_task", _must_not_create)

    out = ft._create_scheduled_task({
        "name": "每日案例分析", "cron_expression": "0 8 * * *",
        "task_config": {"questions": [{"title": "案例数",
                                       "question": "统计 2026-01-01 至 2026-11-17 的案例数"}]},
    })
    assert out.get("isError") is True
    payload = json.loads(out["content"][0]["text"])
    assert payload["need_confirm"]
    assert "本次未创建任何任务" in payload["error"]
    # 作业细则要么送达（guide），要么如实说明没送达（guide_note）；不得静默消失
    assert payload.get("guide") or payload.get("guide_note")


def test_create_scheduled_task_applies_confirmed_variables(monkeypatch):
    """带 variables 重调：任务真建，口径按属主确认落地，且变更留痕。"""
    from backend.modules.mind.execution import function_tools as ft
    from backend.modules.flow.services import scheduled_task_service as sts

    monkeypatch.setattr(ft, "_identity", lambda: {"user_id": 1, "workspace_id": 2})
    monkeypatch.setattr(ft, "_derive_process_from_conversation",
                        lambda: (_proc_with_range(), ""))
    captured = {}

    def _capture(self, data, owner_id=0, workspace_id=0):
        captured.update(data)
        return 123

    monkeypatch.setattr(sts.ScheduledTaskService, "create_task", _capture)

    out = ft._create_scheduled_task({
        "name": "每日案例分析", "cron_expression": "0 8 * * *",
        "task_config": {"questions": [{"title": "案例数",
                                       "question": "统计 2026-01-01 至 2026-11-17 的案例数"}]},
        # 多问题入口的 id 带 `q{n}:` 前缀（拒收清单里给的就是这个），原样回传
        "variables": {"time:step1": {"mode": "relative", "value": "3M"},
                      "q1:time:question:1": {"mode": "relative", "value": "3M"}},
    })
    assert not out.get("isError")
    body = json.loads(out["content"][0]["text"])
    assert body["created"] is True and body["task_id"] == 123
    assert body["variables_note"]
    cfg = captured["task_config"]
    assert cfg["process"]["steps"][0]["intent"].get("time_window") == "3M"
    assert "近 3 个月" in cfg["questions"][0]["question"]


def test_freeze_ids_are_not_interchangeable():
    """两套 id 不互通：多问题入口只认 `q{n}:` 前缀，缺前缀会被**再次拒收**（fail-loud）。

    为什么不兼容：把无前缀 id 当别名收下，多问题场景下会把第一个问题的选择
    落到第二个问题的日期上（静默错口径）。宁可多一轮确认。
    """
    process, question, _ = ap.require_variables_confirmed(
        _proc_with_range(), "统计 2026-01-01 至 2026-11-17 的案例数",
        {"time:step1": {"mode": "relative", "value": "3M"},
         "time:question:1": {"mode": "relative", "value": "3M"}})
    assert ap.detect_variables(process, question)["must_confirm"] == []
    # 同一份选择交给多问题入口：过程级已生效，问题级因缺前缀仍要确认
    with pytest.raises(ap.VariablesUnconfirmed) as exc:
        ap.require_variables_confirmed_for_questions(
            _proc_with_range(), ["统计 2026-01-01 至 2026-11-17 的案例数"],
            {"time:step1": {"mode": "relative", "value": "3M"},
             "time:question:1": {"mode": "relative", "value": "3M"}})
    assert [v["id"] for v in exc.value.variables] == ["q1:time:question:1"]


def test_freeze_skill_body_is_delivered_and_clean():
    """「报告固化任务」技能：正文非空、在册、且不泄露任何物理/连接信息（护栏 §7）。"""
    from backend.modules.mind.config.skill_loader import load_skill
    from backend.modules.mind.execution import outbound_guard

    skill = load_skill("process-freeze")
    assert skill
    cfg = skill["skill_config"]
    assert set(cfg.get("requires_any") or []) == {"list_platform_functions", "run_platform_function"}
    body = str(skill.get("system_prompt") or "")
    assert len(body) > 500
    assert outbound_guard.find_sensitive_hits(body) == []
    # 必须教到“不猜窗口 / 未确认不创建任务”这两条硬约束
    assert "不猜" in body and "未确认" in body
