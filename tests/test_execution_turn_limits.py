"""回合上限口径（Phase D）：撞线要交代清楚、轮次上限必须是真的、耗时只有一套数字。

背景（会话 1783069459151 取证，复核脚本 logs/probe_max_turns_semantics.py）：
- 三个回合各跑满 300.2s 被墙钟中止，落库消息里写的却是 277.6s（浏览器 Date.now()）
  —— 同一个回合两套耗时，"到底跑满没跑满"各说各话，22.7s 偏差无法归因；
- 执行层配置里写着 max_turns=20，实测交互 resume 链路上 CLI 自报 num_turns=6 时
  已经发了 17 次工具调用 / 27 次模型请求，三个撞墙回合也从没回过 error_max_turns
  → `--max-turns` 不按工具轮次生效，配置承诺的上限是空的；
- 中止路径的 done 事件不带任何计数，用户只能反问"是单次查询慢还是轮次多"。

锁定：
① 撞线的 done 带 elapsed_ms / tool_call_count / query_count / timed_out / turn_limit_seconds；
② 中止文案只给人一句可读的原因（含上限值），明细留在 meta；非超时中止不编造数字；
③ 工具轮次上限在本仓侧是真约束：达上限拒第 N+1 次并回收尾指令，blocked 计数进 meta；
④ 墙钟上限取 task.timeout（由执行层配置注入），服务端天花板 900s；
⑤ elapsed_ms 对外口径 = 服务端单调钟（观测开启取与 trace 同源的值）；
⑥ 上限的配置面闭环：Harness 表单有它（不留“代码读、界面配不了”的空承诺），
   且值域在入口把关（0/负数会被消费点的 `or` 静默回落成 20，属配了没用）；
⑦ AS-BOT 级覆盖：唯一解析口 resolve_turn_limits（AS-BOT > Harness > 系统默认 300s/20 次），
   写入口把关 + 显式 null = 清空 + 上限来源随中止文案与 done meta 可诊断；
   无人值守只取 AS-BOT 这一级（不把 Harness 的 max_turns 带进来放大存量定时任务）。
"""
import asyncio
import inspect
import pathlib
import time
from types import SimpleNamespace

import anyio
import pytest
from fastapi import HTTPException

from backend.modules.mind.execution import secure_sdk
from backend.modules.mind.execution.models import ExecutionContext, ExecutionResult, ExecutionTask


# ── ① / ④ 撞线的 done 带已执行次数 ────────────────────────────────

async def _hang_stream(adapter, task, backend):
    """两条工具调用后彻底卡住：等价于会话里那个跑到 300s 被中止的回合。"""
    yield {"type": "tool_start", "tool": "mcp__datahub_query__execute_sql", "tool_call_id": "a"}
    yield {"type": "tool_start", "tool": "mcp__datahub_catalog__search_metadata", "tool_call_id": "b"}
    await anyio.sleep(30)
    yield {"type": "done", "result": ExecutionResult(success=True, output="不会到达")}


def _drain_execute_stream(monkeypatch, task):
    monkeypatch.setattr(secure_sdk, "_execute_stream", _hang_stream)
    events = []

    async def scenario():
        async for ev in secure_sdk.execute_stream(SimpleNamespace(config={}), task, "qoder"):
            events.append(ev)

    asyncio.run(scenario())
    return events


def test_timeout_done_event_carries_executed_counts(monkeypatch):
    """撞线不得只丢一句"超时"：已跑时长/已发出的工具与取数次数必须随 done 回来。"""
    task = ExecutionTask(task_id="t1", question="q", context=ExecutionContext(), timeout=1)
    events = _drain_execute_stream(monkeypatch, task)

    dones = [e for e in events if e.get("type") == "done"]
    assert len(dones) == 1, "done 必须恰好一条（中止路径也一样要收尾）"
    result = dones[0]["result"]
    assert result.success is False
    meta = result.meta
    assert meta["timed_out"] is True
    assert meta["tool_call_count"] == 2, meta
    assert meta["query_count"] == 1, "只有取数类工具计入 queries"
    assert meta["turn_limit_seconds"] == 1, "上限取 task.timeout（执行层配置注入）"
    assert meta["elapsed_ms"] >= 800, meta


def test_non_timeout_abort_reason_does_not_fabricate_numbers():
    """不是撞线（消费者断开/异常）就不要在文案里编"跑满 N 秒"。"""
    text = secure_sdk._abort_reason(300, False)
    assert text.startswith("执行超时或中断")
    assert "300s" not in text and "工具调用" not in text


# ── ② 中止文案：一句人话 + 明细留在 meta ───────────────────────────

def test_abort_reason_states_limit_and_keeps_details_in_meta(monkeypatch):
    """可见文案只回答「为什么停了」（含上限值），计数与下一步不得堆进气泡。

    上限值与明细都要保住：前者让人判断问题是不是问大了，后者（done.meta）是归因依据。
    """
    text = secure_sdk._abort_reason(300, True)
    assert "时长上限" in text and "300s" in text, text
    assert len(text) <= 30, f"中止文案必须是一句可读短话，实际 {len(text)} 字：{text}"
    for noise in ("工具调用", "取数", "sites", "上限来源", "已输出的正文"):
        assert noise not in text, (noise, text)

    task = ExecutionTask(task_id="t-abort", question="q", context=ExecutionContext(), timeout=1)
    task.context.extra["_turn_limits"] = {"timeout_s": 1, "max_tool_rounds": 20,
                                         "timeout_source": "as_bot", "rounds_source": "as_bot"}
    meta = [e for e in _drain_execute_stream(monkeypatch, task)
            if e.get("type") == "done"][0]["result"].meta
    for key in ("tool_call_count", "query_count", "elapsed_ms", "timed_out",
                "turn_limit_seconds", "turn_limit_source"):
        assert key in meta, (key, meta)


# ── ③ 工具轮次上限：本仓侧是真约束 ────────────────────────────────

def test_tool_round_gate_blocks_over_limit_with_wrapup_instruction():
    rounds = {"limit": 3, "count": 0, "blocked": 0}
    allowed = [secure_sdk.enforce_tool_round_limit(rounds, "execute_sql")[0] for _ in range(5)]
    assert allowed == [True, True, True, False, False], allowed
    assert rounds["count"] == 5 and rounds["blocked"] == 2, rounds

    ok, reason = secure_sdk.enforce_tool_round_limit({"limit": 1, "count": 1, "blocked": 1}, "execute_sql")
    assert ok is False
    assert "已达上限 1 次" in reason and "不要再发起新的工具调用" in reason, reason
    # 收尾指令要给出出口（继续追问），不是把模型堵死
    assert "继续追问" in reason, reason


def test_round_limit_warning_only_when_blocked():
    assert secure_sdk._round_limit_warning({"limit": 20, "count": 5, "blocked": 0}) == ""
    text = secure_sdk._round_limit_warning({"limit": 20, "count": 23, "blocked": 3})
    assert "上限 20 次" in text, text
    assert "20 次查询" in text, text          # 已完成次数 = count - blocked
    assert "sites" in text and "追问" in text, text


def test_round_gate_is_wired_into_pre_tooluse_hook_and_meta():
    """计数函数若无接线点就等于没做（配置面/代码面必须同源）。"""
    options_src = inspect.getsource(secure_sdk.build_options)
    assert "enforce_tool_round_limit(rounds, name)" in options_src
    assert 'ctx.extra["_tool_rounds"] = rounds' in options_src
    assert "resolve_turn_limits(" in options_src, "上限值必须走唯一解析口（AS-BOT > Harness > 默认）"
    assert 'max_turns=limits["max_tool_rounds"]' in options_src

    stream_src = inspect.getsource(secure_sdk._execute_stream)
    assert 'meta["tool_rounds"]' in stream_src and "_round_limit_warning(rounds)" in stream_src


def test_wall_ceiling_is_declared_and_applied():
    src = inspect.getsource(secure_sdk.execute_stream)
    assert "_TURN_WALL_CEILING_S" in src
    assert secure_sdk._TURN_WALL_CEILING_S == 900
    assert secure_sdk.DEFAULT_MAX_TOOL_ROUNDS == 20, "与执行层 max_turns 缺省值同源"


# ── ⑤ elapsed_ms 单一口径（服务端单调钟）─────────────────────────

def test_server_elapsed_prefers_trace_recorder(monkeypatch):
    from backend import observability
    from backend.modules.mind.services import chat_service as cs

    monkeypatch.setattr(observability, "turn_elapsed_ms", lambda: 300_283)
    assert cs._server_elapsed_ms(SimpleNamespace(meta={"elapsed_ms": 999})) == 300_283

    # 观测未开启：退回执行层自己的单调钟（仍是服务端时间），绝不回落浏览器计时
    monkeypatch.setattr(observability, "turn_elapsed_ms", lambda: None)
    assert cs._server_elapsed_ms(SimpleNamespace(meta={"elapsed_ms": 277_600})) == 277_600
    assert cs._server_elapsed_ms(SimpleNamespace(meta={})) == 0


def test_recorder_elapsed_ms_shares_trace_clock():
    from backend.observability.recorder import TraceRecorder

    rec = TraceRecorder({"trace_id": "t"})
    time.sleep(0.02)
    assert rec.elapsed_ms() >= 15


def test_done_event_passes_warnings_and_elapsed_to_frontend():
    """done 的 warnings 不得硬编码空列表：执行层给出的"本轮触顶收尾"必须看得见。"""
    src = inspect.getsource(chat_service_dispatch())
    assert '"warnings": list(result.meta.get("warnings") or [])' in src, "成功与中止两条路都要透传告警"
    assert '"elapsed_ms": _server_elapsed_ms(result)' in src
    assert 'task.timeout = limits["timeout_s"]' in src, "墙钟上限必须由解析口注入（AS-BOT 覆盖 > Harness > 默认）"
    assert "resolve_turn_limits(" in src


def chat_service_dispatch():
    from backend.modules.mind.services.chat_service import ChatService
    return ChatService._try_dispatch_via_execution_layer


# ── ⑥ 上限的配置面：有入口 + 值域有把关 ────────────────────

def test_harness_form_exposes_round_limit_field():
    """消费点读 config.max_turns，配置面就必须有它：否则界面改不到、只能改库（与“角色页
    配了没用”同一类空承诺）。锁源码接线，避免只删不改地把字段弄丢。"""
    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "frontend/src/pages/admin/ExecutionLayers.tsx").read_text(encoding="utf-8")
    assert "config.max_turns = rounds" in src, "表单必须把上限写回 config"
    assert "max_turns: l.config?.max_turns ?? ''" in src, "编辑态必须回填已配值"
    assert "单轮工具调用上限" in src


def test_api_rejects_out_of_range_round_limit():
    from backend.modules.platform.api.execution_layers import _validate_layer_config

    # 不传 / 传 null = 清空该键（浅合并删键 → 回默认），合法
    for ok in (None, {}, {"max_turns": None}, {"max_turns": 1}, {"max_turns": 200}):
        _validate_layer_config(ok)

    for bad in (0, -1, 201, 2.5, "30", True):
        with pytest.raises(HTTPException) as exc:
            _validate_layer_config({"max_turns": bad})
        assert exc.value.status_code == 400
        assert "1~200" in str(exc.value.detail), "拒因要说清合法区间与留空含义"


def test_round_limit_default_is_single_sourced():
    """缺省 20 不得在多个消费点各写一份字面量（改一处漏一处 = 双口径）。"""
    root = pathlib.Path(__file__).resolve().parents[1]
    usage = (root / "backend/modules/mind/execution/context_usage.py").read_text(encoding="utf-8")
    assert 'or DEFAULT_MAX_TOOL_ROUNDS)' in usage, "压缩链路的上限必须引同一常量"
    options_src = inspect.getsource(secure_sdk.build_options)
    assert 'or 20)"' not in options_src and "or 20)," not in options_src


# ── ⑦ AS-BOT 级覆盖：唯一解析口 + 写入口把关 + 来源可诊断 ────────────────

def test_resolve_turn_limits_priority_as_bot_over_layer_over_default():
    """优先级：AS-BOT 覆盖 > Harness > 系统默认（300s / 20 次）。"""
    assert secure_sdk.resolve_turn_limits({}, {}) == {
        "timeout_s": 300, "max_tool_rounds": 20,
        "timeout_source": "default", "rounds_source": "default"}

    d = secure_sdk.resolve_turn_limits({}, {"timeout": 600, "max_turns": 50})
    assert (d["timeout_s"], d["timeout_source"]) == (600, "layer")
    assert (d["max_tool_rounds"], d["rounds_source"]) == (50, "layer")

    d = secure_sdk.resolve_turn_limits({"turn_timeout_s": 900, "max_tool_rounds": 120},
                                       {"timeout": 600, "max_turns": 50})
    assert (d["timeout_s"], d["timeout_source"]) == (900, "as_bot")
    assert (d["max_tool_rounds"], d["rounds_source"]) == (120, "as_bot")

    # 只覆盖一个 → 另一个仍走 Harness（两个上限互相独立，不得互相顶掉）
    d = secure_sdk.resolve_turn_limits({"turn_timeout_s": 600}, {"timeout": 120, "max_turns": 50})
    assert (d["timeout_source"], d["rounds_source"]) == ("as_bot", "layer")
    assert (d["timeout_s"], d["max_tool_rounds"]) == (600, 50)


def test_resolve_turn_limits_rejects_invalid_instead_of_silent_fallback():
    """显式 None 才算“没配”；0/负数/越界/非整数/bool 一律显式拒（不许 `or 默认` 静默回落）。"""
    d = secure_sdk.resolve_turn_limits({"turn_timeout_s": None, "max_tool_rounds": None},
                                       {"timeout": 120, "max_turns": 50})
    assert (d["timeout_s"], d["max_tool_rounds"]) == (120, 50)

    for bad in (0, -1, 901, 2.5, "300", True):
        with pytest.raises(ValueError):
            secure_sdk.resolve_turn_limits({"turn_timeout_s": bad}, {})
    for bad in (0, -1, 201, 2.5, "30", True):
        with pytest.raises(ValueError):
            secure_sdk.resolve_turn_limits({"max_tool_rounds": bad}, {})

    # Harness 侧旧配置可能把数字存成字符串（cli_adapter 一直用 int() 兜着），语义等价
    d = secure_sdk.resolve_turn_limits({}, {"timeout": "600", "max_turns": "50"})
    assert (d["timeout_s"], d["max_tool_rounds"]) == (600, 50)
    # Harness 的 timeout 不设上界：900s 天花板由 execute_stream 按既有口径夹取
    assert secure_sdk.resolve_turn_limits({}, {"timeout": 1200})["timeout_s"] == 1200


def test_done_event_carries_limit_source(monkeypatch):
    """上限是谁定的必须随 done 回来（AS-BOT 配了覆盖值时改 Harness 没用）。

    来源只进 meta/stats，不写进中止文案 —— 那是管理侧诊断，不该占用户气泡。
    """
    task = ExecutionTask(task_id="t1", question="q", context=ExecutionContext(), timeout=1)
    task.context.extra["_turn_limits"] = {"timeout_s": 1, "max_tool_rounds": 20,
                                          "timeout_source": "as_bot", "rounds_source": "as_bot"}
    result = [e for e in _drain_execute_stream(monkeypatch, task) if e.get("type") == "done"][0]["result"]
    assert result.meta["turn_limit_source"] == "as_bot"
    assert "上限来源" not in result.error

    # 没解析过就不编造来源
    plain = ExecutionTask(task_id="t2", question="q", context=ExecutionContext(), timeout=1)
    result = [e for e in _drain_execute_stream(monkeypatch, plain) if e.get("type") == "done"][0]["result"]
    assert result.meta["turn_limit_source"] == ""
    assert "上限来源" not in result.error


def test_abort_and_wrapup_state_limit_source():
    text = secure_sdk._abort_reason(600, True)
    assert "600s" in text, text
    ok, reason = secure_sdk.enforce_tool_round_limit(
        {"limit": 1, "count": 1, "blocked": 0, "source": "as_bot"}, "execute_sql")
    assert ok is False and "AS-BOT 配置" in reason, reason
    warn = secure_sdk._round_limit_warning({"limit": 20, "count": 23, "blocked": 3, "source": "layer"})
    assert "Harness 配置" in warn, warn


def test_as_bot_api_validates_turn_limits_and_keeps_explicit_null():
    """写入口把关 + “显式 null（清空）”与“没传（没改）”必须可区分。"""
    from backend.modules.platform.api.as_bots import AsBotUpdate, _validate_turn_limits

    for ok in ((None, None), (1, 1), (900, 200)):
        _validate_turn_limits(*ok)
    for bad in (0, -1, 901, 2.5, "300", True):
        with pytest.raises(HTTPException) as exc:
            _validate_turn_limits(bad, None)
        assert exc.value.status_code == 422
        assert "1~900" in str(exc.value.detail)
    for bad in (0, -1, 201, 2.5, "30", True):
        with pytest.raises(HTTPException) as exc:
            _validate_turn_limits(None, bad)
        assert exc.value.status_code == 422
        assert "1~200" in str(exc.value.detail)

    assert AsBotUpdate().model_fields_set == set()
    assert AsBotUpdate(turn_timeout_s=None).model_fields_set == {"turn_timeout_s"}
    # 历史缺陷：更新模型原先缺 execution_layer_id，前端整行回传被 pydantic 静默丢弃
    # → 「AS-BOT 配置」页改 Harness 绑定永远保存不生效。
    assert "execution_layer_id" in AsBotUpdate.model_fields


def test_update_as_bot_writes_explicit_null_to_clear_limits(monkeypatch):
    """清空必须真写 NULL（回“沿用 Harness”），而不是被 exclude_none 吞掉存不进去。"""
    from backend.modules.platform.api import as_bots as api

    captured = {}
    monkeypatch.setattr(api, "execute_query", lambda sql, params=None, fetchone=False: (
        {"id": 5, "is_builtin": 0} if fetchone else []))
    monkeypatch.setattr(api, "execute_write",
                        lambda sql, params: captured.update(sql=sql, params=list(params)))
    monkeypatch.setattr(api, "_invalidate_config_cache", lambda reason: None)

    api.update_as_bot(5, api.AsBotUpdate(turn_timeout_s=None, max_tool_rounds=60),
                      user={"role": "admin"})
    assert "turn_timeout_s = %s" in captured["sql"] and "max_tool_rounds = %s" in captured["sql"]
    assert captured["params"][:2] == [None, 60], captured["params"]

    # 什么都没传 = 没改：不得凭空写库
    captured.clear()
    assert api.update_as_bot(5, api.AsBotUpdate(), user={"role": "admin"})["message"] == "No changes"
    assert captured == {}


def test_update_as_bot_still_validates_tool_authorization_shape(monkeypatch):
    """工具授权形状校验不能被静默移除：外部工具引用未绑定的 MCP 服务必须当场 422。"""
    from backend.modules.platform.api import as_bots as api

    monkeypatch.setattr(api, "execute_query", lambda sql, params=None, fetchone=False: (
        {"id": 5, "is_builtin": 0, "tools": {}, "mcp_server_ids": []} if fetchone else []))
    monkeypatch.setattr(api, "execute_write",
                        lambda sql, params: pytest.fail("校验失败时不得写库"))
    monkeypatch.setattr(api, "_invalidate_config_cache", lambda reason: None)

    with pytest.raises(HTTPException) as exc:
        api.update_as_bot(5, api.AsBotUpdate(tools={"external": {"9": ["x"]}}, mcp_server_ids=[]),
                          user={"role": "admin"})
    assert exc.value.status_code == 422
    assert "MCP" in str(exc.value.detail)


def test_as_bot_normalize_exposes_turn_limits():
    """解析口读的是 policy.as_bot：_normalize 不透出这两个键，配置面就等于白做。"""
    from backend.modules.mind.execution.as_bots import _normalize

    row = {"as_bot_key": "studio", "name": "studio", "turn_timeout_s": 600, "max_tool_rounds": 60}
    out = _normalize(row)
    assert (out["turn_timeout_s"], out["max_tool_rounds"]) == (600, 60)
    # NULL = 未配（沿用 Harness）；0 不许被吞成 None（必须让消费点显式拒）
    assert _normalize({**row, "turn_timeout_s": None, "max_tool_rounds": None})["turn_timeout_s"] is None
    assert _normalize({**row, "turn_timeout_s": 0})["turn_timeout_s"] == 0


def test_unattended_follows_as_bot_override_without_amplifying_legacy_tasks():
    """无人值守：任务显式 > AS-BOT 覆盖 > 存量缺省；AS-BOT 没覆盖时不得被 Harness 放大。"""
    from backend.modules.mind.execution import scheduled_analysis as sa

    src = inspect.getsource(sa.load_profile)
    assert 'profile["as_bot_turn_limits"]' in src, "profile 必须带上 AS-BOT 级解析结果"
    assert "TURN_LIMIT_INVALID" in src, "非法配置要显式失败，不静默回落"

    def run(config, limits, layer_timeout=300):
        profile = {"context": ExecutionContext(user_id=1, workspace_id=2, user_role="analyst",
                                               username="u"),
                   "policy": SimpleNamespace(as_bot={}), "tools": [], "backend": "qoder",
                   "layer_timeout": layer_timeout, "as_bot_turn_limits": limits}
        return sa._ScheduledRun("q", config, {}, None, profile)

    # 任务没钉值 + AS-BOT 覆盖 → 跟 AS-BOT
    r = run({}, {"timeout_s": 600, "max_tool_rounds": 60,
                 "timeout_source": "as_bot", "rounds_source": "as_bot"})
    assert (r.max_turns, r.timeout, r.rounds["source"]) == (60, 600, "as_bot")
    # 任务显式优先
    r = run({"max_iterations": 3, "timeout_seconds": 120},
            {"timeout_s": 600, "max_tool_rounds": 60,
             "timeout_source": "as_bot", "rounds_source": "as_bot"})
    assert (r.max_turns, r.timeout, r.rounds["source"]) == (3, 120, "task")
    # AS-BOT 没覆盖 → 存量缺省 8 次 / 层 timeout（层的 max_turns 不进来）
    r = run({}, {"timeout_s": 300, "max_tool_rounds": 20,
                 "timeout_source": "default", "rounds_source": "default"}, layer_timeout=300)
    assert (r.max_turns, r.timeout, r.rounds["source"]) == (8, 300, "default")


def test_as_bot_form_and_locales_expose_turn_limits():
    """配置面闭环：AS-BOT 页能配、两套语言包都有键（加了中文忘了英文 = 护栏要红）。"""
    import json

    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "frontend/src/pages/admin/AsBotManager.tsx").read_text(encoding="utf-8")
    assert "turn_timeout_s: form.turn_timeout_s ?? null" in src, "留空必须显式传 null（清空回沿用 Harness）"
    assert "max_tool_rounds: form.max_tool_rounds ?? null" in src

    zh = json.loads((root / "frontend/src/i18n/locales/zh-CN/ui.json").read_text(encoding="utf-8"))
    en = json.loads((root / "frontend/src/i18n/locales/en-US/ui.json").read_text(encoding="utf-8"))
    for key in ("k_3835729f82", "k_2ee26f8c44", "k_c6d347bbb7", "k_a26764d389", "k_4c7935caac"):
        assert key in zh and key in en, key


def test_migration_is_idempotent_and_presets_nothing():
    """迁移只加列、不刷数（取值由管理员在产品写入口配），且可重复执行。"""
    root = pathlib.Path(__file__).resolve().parents[1]
    sql = (root / "docker/mysql/as_bot_turn_limits_migration.sql").read_text(encoding="utf-8")
    assert "information_schema.COLUMNS" in sql
    assert "ADD COLUMN turn_timeout_s" in sql and "ADD COLUMN max_tool_rounds" in sql
    assert "UPDATE adh_as_bots" not in sql, "迁移不得预置任何 AS-BOT 的值"
    assert "USE " not in sql, "不写库名（库由连接配置决定）"
