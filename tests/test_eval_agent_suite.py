"""L5 回合授权评测层（suite='agent'）的门禁用例（计划 §五：eval 的"该委派/不该委派"两类题）。

分两类断言，故意不混：
* **离线**（永远要跑）：层的注册完整性 + 适配器确实驱动真实裁决入口 + turn 模式未注入
  执行器时显式报错。这些不碰 DB，CI 里也能证明"这层不是空壳"。
* **活库**（播种后才有意义）：两类题都在、条数够覆盖度下界、全绿。
  未播种时 `skip` 并写明原因（环境缺前置 ≠ 门禁坏了）；一旦有题就必须全绿，
  不允许把"跑不过"降级成"跳过"。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

from backend.eval import contract  # noqa: E402
from backend.eval.adapters import agent as agent_adapter  # noqa: E402
from backend.eval.adapters import llm as llm_adapter  # noqa: E402
from backend.eval.contract import CaseContractError, normalize_case  # noqa: E402

SQL_TOOL = "mcp__datahub_query__execute_sql"
KB_TOOL = "mcp__datahub_kb__search_docs"

_GATE_PAYLOAD = {
    "mode": "gate",
    "delegates": {"ops-agent": {"display_name": "运维分析助手", "tools": [SQL_TOOL]}},
    "visible_skills": ["data-analysis"],
    "actions": [
        {"tool": "Agent", "input": {"subagent_type": "ops-agent"}},
        {"tool": KB_TOOL, "agent_type": "ops-agent"},       # 越工具面 → 必拒
        {"tool": SQL_TOOL, "agent_type": "ops-agent"},       # 面内 → 放行
        {"tool": "Read"},                                    # 内置恒拒
        {"tool": "Agent", "agent_type": "ops-agent",         # 二次委派 → 必拒
         "input": {"subagent_type": "ops-agent"}},
    ],
}


def _case(payload, expected=None, **kw):
    row = {"case_key": "t_agent", "suite": "agent", "question": "跨域题",
           "capability": "routing", "case_status": "active", "status_note": "",
           "tags": "agent", "payload": payload, "expected": expected or {}}
    row.update(kw)
    return normalize_case({**row, "id": 0, "is_active": 1})


# ── 1. 层的注册完整性（漏一处就会"页面能选、跑起来报未知评测集"）────────────
def test_agent_layer_is_registered_everywhere_it_must_be():
    assert "agent" in contract.SUITES
    assert contract.SUITE_LABELS["agent"]
    # 层边界必须原样告知：这层测的是服务端裁决口径，不是模型会不会自发委派
    assert "不反映模型会不会自发委派" in contract.SUITE_SCOPE_NOTES["agent"]
    assert contract.EXPECTED_KEYS["agent"] == contract.EXPECTED_KEYS["llm"]
    from backend.eval.runner import ADAPTERS, SOURCES_LABELS

    assert ADAPTERS["agent"] == "backend.eval.adapters.agent"
    assert SOURCES_LABELS["agent"]
    assert contract._CHECKERS["agent"] is contract.check_llm


# ── 2. gate 模式驱动的是真裁决入口，不是把轨迹抄进 payload 再对回来 ──────────
def test_gate_mode_asks_the_real_authorizers():
    observed = agent_adapter.run_case(_case(_GATE_PAYLOAD))
    by_name = {}
    for call in observed["tool_calls"]:
        by_name.setdefault(call["name"], []).append(call)

    assert by_name["Agent"][0]["is_error"] is False, "首次委派（可达 key）应放行"
    assert by_name["Agent"][1]["is_error"] is True, "子线程二次委派必须被拒"
    assert "不得再向下委派" in by_name["Agent"][1]["text"]
    assert by_name[KB_TOOL][0]["is_error"] is True and "不在子智能体" in by_name[KB_TOOL][0]["text"]
    assert by_name[SQL_TOOL][0]["is_error"] is False
    assert by_name["Read"][0]["is_error"] is True and "不在本平台的执行面内" in by_name["Read"][0]["text"]
    assert observed["sources"] == {"mode": "gate", "entries": 5}


def test_gate_mode_denies_unregistered_builtin_subagent_thread():
    """实测 F1：`agents={}` 关不掉内置子 agent → 未登记线程不得拿到业务工具。"""
    observed = agent_adapter.run_case(_case({
        "mode": "gate", "delegates": _GATE_PAYLOAD["delegates"], "visible_skills": [],
        "actions": [{"tool": SQL_TOOL, "agent_type": "general-purpose"}]}))
    call = observed["tool_calls"][0]
    assert call["is_error"] is True and "不是本轮登记过的子智能体" in call["text"]


def test_unknown_mode_is_rejected_not_treated_as_pass():
    with pytest.raises(CaseContractError):
        agent_adapter.run_case(_case({"mode": "replay", "actions": []}))
    with pytest.raises(CaseContractError):
        agent_adapter.run_case(_case({"mode": "gate", "delegates": {}, "actions": [{"input": {}}]}))


def test_turn_mode_without_runner_fails_loud():
    """阶段 C/D 的真机题：没注入 TURN_RUNNER 必须显式报错，不得当成"没委派所以通过"。"""
    assert agent_adapter.TURN_RUNNER is None
    with pytest.raises(CaseContractError, match="TURN_RUNNER"):
        agent_adapter.run_case(_case({"mode": "turn"}))


def test_turn_mode_uses_injected_runner(monkeypatch):
    monkeypatch.setattr(agent_adapter, "TURN_RUNNER",
                        lambda case: {"tool_calls": [{"name": "Agent"}], "answer": "已协调"})
    observed = agent_adapter.run_case(_case({"mode": "turn"}))
    assert observed["sources"] == {"mode": "turn"}
    assert [c["name"] for c in observed["tool_calls"]] == ["Agent"]
    assert observed["item_count"] == 1, "真机回合的轨迹长度也要上报，否则弱通过看不出来"


def test_empty_trajectory_pass_is_flagged_as_weak():
    """本层最隐蔽的假绿：“模型一次都没委派”与“委派机制坏了”在仅含上限/条件类
    断言的用例上长得一样（恒真）。两道钩子缺一不可：适配器上报 `item_count`，
    且本层正向键只承认真正观察到东西的断言（不照抄 llm 的历史口径）。
    """
    from backend.eval import gate

    observed = agent_adapter.run_case(_case(_GATE_PAYLOAD))
    assert observed["item_count"] == len(_GATE_PAYLOAD["actions"])
    assert set(gate.POSITIVE_ASSERTIONS) == set(contract.SUITES)
    assert gate.POSITIVE_ASSERTIONS["agent"] == frozenset(
        {"calls_include", "denied_tools", "answer_contains"})

    results = [{"passed": True, "case_key": "t_agent", "capability": "routing",
                "expected": {"max_calls": 3, "write_requires_confirm": True},
                "item_count": 0}]
    assert [w["case_key"] for w in gate.weak_passes("agent", results)] == ["t_agent"]
    # 有正向断言且确实跑了轨迹 → 不该被误报成弱通过
    results[0]["expected"] = {"denied_tools": {"Read": "不在本平台的执行面内"}}
    assert gate.weak_passes("agent", results) == []


def test_expected_keys_outside_the_layer_are_refused():
    """期望键不是装饰品：写错键要拒，否则断言会静默失效（评测集自证清白的那条老路）。"""
    with pytest.raises(CaseContractError):
        _case(_GATE_PAYLOAD, expected={"no_such_assert": True})


# ── 2b. 真机回合装配器（阶段门 A②/C/D 的数字源）: 只测映射与口径，不起 CLI ──────
def _fake_done(**kw):
    base = {"reply": "已协调运维助手完成", "handled_by": "agent",
            "tool_calls": [{"tool": "Agent", "result_preview": "结论", "error": None},
                           {"tool": SQL_TOOL, "result_preview": "1 行", "error": None}],
            "stats": {"elapsed_ms": 20000}, "delegations": [],
            "skills_loaded": [], "skills_attached": [], "skills_fetched": [],
            "skills_native_loaded": [], "agents_pinned": []}
    base.update(kw)
    return base


def test_live_assembler_maps_done_into_layer_vocabulary():
    """done → observed 的形状必须与 check_llm 的词汇表逐字对得上。

    工具名不在这里“简化”：`mcp__...` 全限定名就是期望词汇表用的那套，在这里去掉前缀
    会让用例表现为“永远没调过”。
    """
    from backend.eval import live_turn

    obs = live_turn.observed_from_done(_fake_done(
        tool_calls=[{"tool": "Agent", "result_preview": "结论", "error": None},
                    {"tool": SQL_TOOL, "result": None, "error": "权限不足"},
                    {"tool": "mcp__datahub_screen__create_data_screen", "result_preview": "ok"}]))
    assert [c["name"] for c in obs["tool_calls"]] == ["Agent", SQL_TOOL,
                                                     "mcp__datahub_screen__create_data_screen"]
    assert obs["tool_calls"][1]["is_error"] is True
    assert obs["tool_calls"][2]["is_write"] is True and obs["tool_calls"][0]["is_write"] is False
    assert obs["item_count"] == 3 and obs["sources"]["mode"] == "live"


def test_gate_metrics_sees_pin_as_not_self_initiated():
    """阶段门 A②/D 的数字口径：“用户点了名”不能算“模型自发委派”。

    四通道正文取并集去重（同一份既被附带又被主动取回只能算装载一次），否则
    阶段门 C 的装载率会因通道重叠而算高，把“细则真没读”说成达标。
    """
    from backend.eval import live_turn

    dones = [
        _fake_done(delegations=[{"status": "completed", "duration_ms": 8000}],
                   agents_pinned=[{"key": "ops-agent"}],
                   skills_loaded=[{"key": "data-analysis"}],
                   skills_attached=[{"key": "data-analysis"}],
                   skills_fetched=[{"key": "chart-spec"}]),
        # 第四通道的真实形状是 `{skill, agent}`（mark_native_loaded），不是三通道那套键：
        # 接错一个键名就把“模型真读了细则”算成 0，阶段门 C 会得出“双轨不如现状”的假结论。
        _fake_done(delegations=[{"status": "completed", "duration_ms": 12000}],
                   skills_native_loaded=[{"skill": "data-analysis", "agent": "__main__"}]),
        _fake_done(stats={"elapsed_ms": 30000}),
    ]
    m = live_turn.gate_metrics(dones)
    assert m["turns"] == 3
    assert m["body_load_rate"] == round(2 / 3, 4)
    assert live_turn.body_loaded(dones[1]) == 1, "只有原生装载的回合也算装载"
    assert live_turn.body_loaded(dones[0]) == 2, "同一技能被附带又被取回只算装载一次"
    assert m["delegated_turns"] == 2 and m["self_initiated_delegation_turns"] == 1
    assert m["avg_delegation_ms"] == 10000
    assert m["avg_turn_elapsed_ms"] == 23333          # (20s + 20s + 30s) / 3
    assert m["delegation_statuses"] == ["completed"]
    # 零回合时分母不能是猜的：给 unavailable 而不是 0（把“没跑”说成“装载率为 0”）
    assert live_turn.gate_metrics([])["body_load_rate"] == "unavailable"


def test_live_install_requires_the_switch_and_restores_injection_points(monkeypatch):
    """真机档必须显式开启才装得上，跑完要把注入点还原。

    两个开关先显式删掉再断言“未开启即拒”：本机 `backend/.env` 一旦把它们置 true，
    不删就会把这条测成“DID NOT RAISE”——用例不能依赖运行机器的配置现状。
    """
    from backend.eval import live_turn

    monkeypatch.delenv("AGENT_DELEGATION_ENABLED", raising=False)
    monkeypatch.delenv("NATIVE_SKILLS_ENABLED", raising=False)
    monkeypatch.setattr(agent_adapter, "TURN_RUNNER", None)
    monkeypatch.setattr(llm_adapter, "LLM_CALLER", None)
    with pytest.raises(live_turn.LiveTurnError, match="AGENT_DELEGATION_ENABLED"):
        live_turn.install(user={"user_id": 7, "username": "u", "role": "admin"},
                         workspace_id=3)   # 开关默认关 → 显式拒，不跑出“没委派所以绿”
    assert agent_adapter.TURN_RUNNER is None and llm_adapter.LLM_CALLER is None

    monkeypatch.setenv("AGENT_DELEGATION_ENABLED", "1")
    monkeypatch.setenv("NATIVE_SKILLS_ENABLED", "1")
    ticket = live_turn.install(user={"user_id": 7, "username": "u", "role": "admin"}, workspace_id=3)
    assert callable(agent_adapter.TURN_RUNNER) and callable(llm_adapter.LLM_CALLER)
    live_turn.uninstall(ticket)
    assert agent_adapter.TURN_RUNNER is None and llm_adapter.LLM_CALLER is None


def test_live_datasource_pin_reaches_the_turn_and_the_cli(monkeypatch):
    """多数据源身份下必须能钉住会话数据源/站点。

    不钉就会每轮撞「当前范围内有多个已授权数据源，请先在会话中选择」的正当拒绝，
    回合被拉长到超时——那是**度量环境**问题，会把阶段门 D 误测成“委派跑不完”。
    两层都要锁：CLI 有旗子并透传，`install` 真的把它交给 `run_turn`。
    """
    import inspect

    from backend.eval import live_turn, runner

    src = inspect.getsource(runner.main)
    assert '--live-datasource' in src and '--live-site' in src
    assert 'datasource_id=args.live_datasource' in src and 'site_code=args.live_site' in src

    seen: dict = {}

    def _fake_run_turn(question, **kwargs):
        seen.update(kwargs)
        return {"tool_calls": [], "delegations": [], "skills_native_loaded": [], "stats": {}}

    monkeypatch.setattr(live_turn, "run_turn", _fake_run_turn)
    monkeypatch.setenv("AGENT_DELEGATION_ENABLED", "1")
    monkeypatch.setenv("NATIVE_SKILLS_ENABLED", "1")
    ticket = live_turn.install(user={"user_id": 7, "username": "u", "role": "admin"},
                              workspace_id=3, datasource_id=1780478236183, site_code="cn")
    try:
        agent_adapter.TURN_RUNNER(_case({"mode": "turn"}))
    finally:
        live_turn.uninstall(ticket)
    assert seen["datasource_id"] == 1780478236183 and seen["site_code"] == "cn"


def test_case_payload_overrides_the_cli_pin(monkeypatch):
    """用例自带的 datasource_id 优先于 CLI 默认：否则一个环变量会盖住逐题差异。"""
    from backend.eval import live_turn

    seen: dict = {}
    monkeypatch.setattr(live_turn, "run_turn",
                        lambda question, **kw: seen.update(kw) or {"tool_calls": []})
    monkeypatch.setenv("AGENT_DELEGATION_ENABLED", "1")
    monkeypatch.setenv("NATIVE_SKILLS_ENABLED", "1")
    ticket = live_turn.install(user={"user_id": 7, "username": "u", "role": "admin"},
                              workspace_id=3, datasource_id=1)
    try:
        agent_adapter.TURN_RUNNER(_case({"mode": "turn", "datasource_id": 99}))
    finally:
        live_turn.uninstall(ticket)
    assert seen["datasource_id"] == 99


def test_case_timeout_override_reaches_the_turn(monkeypatch):
    """委派题可单独放宽回合上限，其余题仍走默认。

    实测一次**已成功**的委派（子线程 172.8s + 主助手合并答复）被 300s 默认上限判成失败：
    把“跑得慢”判成“功能够不了”是度量环境缺陷，会让阶段门 D 出假红灯（而 F 门的判据就是它）。
    非法值必须回默认而不是回 0 —— 那会把回合钉死成秒超时。
    """
    from backend.eval import live_turn

    seen: dict = {}
    monkeypatch.setattr(live_turn, "run_turn",
                        lambda question, **kw: seen.update(kw) or {"tool_calls": []})
    monkeypatch.setenv("AGENT_DELEGATION_ENABLED", "1")
    monkeypatch.setenv("NATIVE_SKILLS_ENABLED", "1")
    monkeypatch.setattr(live_turn, "LIVE_TURN_TIMEOUT_S", 300)
    ticket = live_turn.install(user={"user_id": 7, "username": "u", "role": "admin"},
                              workspace_id=3)
    try:
        agent_adapter.TURN_RUNNER(_case({"mode": "turn", "timeout_s": 480}))
        assert seen["timeout_s"] == 480, seen
        seen.clear()
        agent_adapter.TURN_RUNNER(_case({"mode": "turn"}))
        assert seen["timeout_s"] == 300, "没声明就走默认，上限不得被全局放宽"
        seen.clear()
        agent_adapter.TURN_RUNNER(_case({"mode": "turn", "timeout_s": 0}))
        assert seen["timeout_s"] == 300, "非法时限必须回默认，不能钉死回合"
    finally:
        live_turn.uninstall(ticket)


def test_live_identity_refuses_to_guess_user_or_workspace(monkeypatch):
    """这一档会付 Credits：没显式给身份就报错，不“默认拿 admin 与工作空间 1”。"""
    from backend.eval import live_turn

    monkeypatch.delenv("ADH_EVAL_LIVE_USER", raising=False)
    monkeypatch.delenv("ADH_EVAL_LIVE_WORKSPACE", raising=False)
    with pytest.raises(live_turn.LiveTurnError, match="ADH_EVAL_LIVE_USER"):
        live_turn.live_identity()


def test_unassembled_turn_cases_are_deferred_not_faked(monkeypatch):
    """真机档未装配时：turn 题既不算通过也不算失败，而是单列 `deferred_live`。

    算失败 = CI 永远红（没人敢留题）；算通过 = 阶段门 C/D 的“两类题都跑过”是假的。
    两个都不能接受，所以它们不进分母、但数量与原因必须出现在报告里。
    """
    from backend.eval import runner, store

    turn = {"case_key": "t_turn", "suite": "agent", "question": "q", "capability": "routing",
            "case_status": "active", "status_note": "", "tags": "agent,turn",
            "payload": {"mode": "turn"}, "expected": {"calls_include": ["Agent"]},
            "id": 1, "is_active": 1}
    gate = dict(turn, case_key="t_gate", id=2, tags="agent,delegate",
                payload={"mode": "gate", "delegates": _GATE_PAYLOAD["delegates"],
                         "visible_skills": [], "actions": [{"tool": "Read"}]},
                expected={"denied_tools": {"Read": "不在本平台的执行面内"}})
    monkeypatch.setattr(agent_adapter, "TURN_RUNNER", None)
    monkeypatch.setattr(store, "list_cases", lambda **k: [turn, gate])

    rep = runner.run_suite("agent", persist=False)
    assert rep["deferred_live_count"] == 1 and rep["deferred_live"][0]["case_key"] == "t_turn"
    assert rep["total"] == 1, "未装配的真机题不得混进分母"
    assert rep["failures"] == [] and rep["accuracy"] == 1.0
    assert runner.case_mode(_case({"mode": "turn"})) == "turn"

    monkeypatch.setattr(agent_adapter, "TURN_RUNNER", lambda case: {"tool_calls": []})
    assert runner.live_ready(_case({"mode": "turn"})) is True
    assert runner.live_ready(_case(_GATE_PAYLOAD)) is True, "确定性档不受影响"


# ── 3. 活库：两类题都在且全绿（未播种则 skip 并说明，不假装通过）─────────────
def _agent_cases():
    from backend.eval import store

    try:
        return store.list_cases(suite="agent", active_only=False)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"评测库不可用，本层用例无法核验（{type(exc).__name__}）")


def test_seeded_cases_cover_both_directions():
    rows = _agent_cases()
    if not rows:
        pytest.skip("agent 层未播种（先跑 ops/seed_eval_delegation_suite.py --apply）")
    tags = {str(r.get("tags") or "") for r in rows}
    yes = [t for t in tags if "delegate" in {x.strip() for x in t.split(",")}
           and "no_delegate" not in {x.strip() for x in t.split(",")}]
    no = [t for t in tags if "no_delegate" in {x.strip() for x in t.split(",")}]
    assert yes and no, f"两类题都必须有用例：该委派 {len(yes)} 条 / 不该委派 {len(no)} 条"
    active = [r for r in rows if r.get("case_status") == "active"]
    assert len(active) >= 8, f"活跃用例 {len(active)} 条低于覆盖度下界 8 条（删题刷通过率会被拦住）"


def test_agent_suite_is_green_and_meets_floor():
    from backend.eval.runner import run_suite

    if not _agent_cases():
        pytest.skip("agent 层未播种，跳过的是一次执行而不是门禁本身")
    rep = run_suite("agent", persist=False)
    assert not rep["failures"], [(f["case_key"], f["reason"]) for f in rep["failures"]]
    assert rep["floor_ok"] is True, rep["breaches"]
    assert rep["accuracy"] == 1.0


# ── 4. 真机度量必须随运行落库（阶段门 C/D 的凭据不能只活在 stdout）──────────────
def _stub_store(monkeypatch):
    """把 `run_suite` 的持久化面全部打桩，只留“它给 finish_run 传了什么”。

    零用例故意：本组用例要验的是“度量属于哪次运行”，而不是层的对错 ——
    掺进真用例就会随库里今天删没删题而飘。
    """
    from backend.eval import store

    captured: dict = {}
    monkeypatch.setattr(store, "list_cases", lambda **k: [])
    monkeypatch.setattr(store, "create_run", lambda *a, **k: 1)
    monkeypatch.setattr(store, "mark_run_running", lambda *a, **k: None)
    monkeypatch.setattr(store, "save_results", lambda *a, **k: None)
    monkeypatch.setattr(store, "latest_done_run", lambda *a, **k: None)
    monkeypatch.setattr(store, "list_gate_policies", lambda *a, **k: [])

    def _finish(run_id, **kw):
        captured.update(kw)

    monkeypatch.setattr(store, "finish_run", _finish)
    return captured


def test_live_metrics_persist_with_the_run(monkeypatch):
    """--live 的度量必须与运行记录同批落库。

    为什么锁这条：阶段门 C 的出门判据是「正文实际装载率 ≥ 现状」，而这个数字只能由真机
    回合给出。只 print 不落库时，“C/D 达标”这句话无任何第二人可复核，而阶段门 F
    的判据正是它 —— 门禁结论没凭据等于门禁没在。
    """
    from backend.eval.runner import run_suite

    captured = _stub_store(monkeypatch)
    metrics = {"body_load_rate": 1.0, "delegated_turns": 2}
    rep = run_suite("agent", collect_live_metrics=lambda: metrics)
    assert captured["live_metrics"] == metrics
    assert rep["live_metrics"] == captured["live_metrics"], "打印与落库必须同源（不得各取一次）"


def test_run_without_live_leaves_metrics_null(monkeypatch):
    """没跑真机档必须留 NULL（而不是空 dict）：把“没跑”写成“跑了零观测”就是造假日志。"""
    from backend.eval.runner import run_suite

    captured = _stub_store(monkeypatch)
    rep = run_suite("agent")
    assert captured["live_metrics"] is None
    assert "live_metrics" not in rep


def test_finish_run_writes_json_only_when_metrics_given(monkeypatch):
    """列级口径：有度量才写这一列；写的是 JSON 文本；迁移必须声明这一列。

    迁移没应用时运行结论仍照常落库（不能因为一个度量字段把整次运行带倒），
    但列存在与否以迁移为凭 —— 源码级护栏把两者钉在一起，避免“代码写了列、库里没迁移”。
    """
    from pathlib import Path

    from backend.eval import store

    calls: list = []
    monkeypatch.setattr(store, "_exec",
                        lambda sql, params=(), **kw: calls.append((sql, tuple(params or ()))))
    store.finish_run(1, total=1, passed=1, accuracy=1.0, by_tag={}, by_source={},
                     live_metrics={"body_load_rate": 1.0})
    writes = [c for c in calls if "SET live_metrics=%s" in c[0]]
    assert len(writes) == 1, f"度量应只写一次，实际 {len(writes)}"
    assert '"body_load_rate"' in writes[0][1][0], writes[0][1][0]

    calls.clear()
    store.finish_run(1, total=1, passed=1, accuracy=1.0, by_tag={}, by_source={})
    assert not [c for c in calls if "live_metrics" in c[0]], "未跑真机档不得碰这一列"

    mig = (Path(__file__).resolve().parents[1]
           / "docker" / "mysql" / "eval_live_metrics_migration.sql")
    assert "ADD COLUMN live_metrics JSON NULL" in mig.read_text(encoding="utf-8"), \
        "finish_run 写这一列，迁移就必须声明它（否则只有运行时 WARNING 才发现）"


def test_frontend_suite_union_tracks_server_suites():
    """源码级护栏：服务端加了评测层而前端 `Suite` 联合类型没跟上，新层就在页面上
    不可选、不可筛 —— 用例躺在库里没人看得见，运行与门禁却照常通过（静默的"配了看不见"）。
    """
    from pathlib import Path

    shared = (Path(__file__).resolve().parents[1]
              / "frontend" / "src" / "pages" / "admin" / "eval" / "shared.tsx")
    text = shared.read_text(encoding="utf-8")
    line = next((l for l in text.splitlines() if l.startswith("export type Suite =")), "")
    missing = [s for s in contract.SUITES if f"'{s}'" not in line]
    assert not missing, f"前端 Suite 类型缺 {'、'.join(missing)}（与 backend.eval.contract.SUITES 不同步）"
