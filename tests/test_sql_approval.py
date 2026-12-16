"""SOLO 档 SQL 审批闸门的契约测试（挂起 / 预览 / 决定 / 回灌 / 审计）。

为什么这些用例必须存在
----------------------
审批闸门是**用户唯一能拦住模型执行 SQL 的地方**，它一旦失效是静默的：模型照常调
`execute_sql`、SQL 照常执行，而用户以为自己在逐条确认。因此本文件锁住六条不变量
（对应 Spec「测试与回归」点名的六项）：

1. **digest 不一致即拒** —— 批准的对象必须是用户看过的那条 SQL（防"看完预览模型换 SQL"）；
2. **blocked 不可批** —— 即使挂起时是 warn、复验时策略已变 blocked，也必须拒；
3. **属主 fail-closed** —— 不存在与不属本人统一 `LookupError`（区分开等于泄露他人审批单存在性）；
4. **决定必落审计** —— status / decided_by / decided_at / 结果行数都要写进 `adh_sql_approvals`；
5. **pending 期间 deny 后续工具** —— 否则模型会"边等审批边换一条路把数跑了"，用户批的就不再是
   实际执行的那条；
6. **warn 强制人工** —— auto 档遇到 warn 也挂起（SLS 默认时间窗 / 缺 LIMIT / huge 全扫都是错数风险）。

另外锁住两条护栏口径：**审批不替代治理**（批准后仍走 `semantics.execute.execute_sql`，
即 `execute_query_with_permission`），以及**预览面只回 base SQL + 治理结论**
（不回改写后的 secured SQL / 凭据 / 数据源 id，护栏 §7）。

全部用例不连库：DB 走 `backend.common.db` 打桩，治理预检与执行口打桩。
"""

import asyncio
import inspect
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import backend.common.db as dbmod
import backend.modules.mind.execution.sdk_tools.query_tools as qt
import backend.semantics.execute as sem_exec
from backend.core import query_executor as qexec
from backend.core.role_service import role_service
from backend.modules.mind.execution import secure_sdk, slash_commands, sql_approval
from backend.modules.mind.execution import pending_interactions as pi
from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import context as ctxmod

SQL = "SELECT a FROM t LIMIT 10"


# ── 夹具与桩 ────────────────────────────────────────────────────────────────

def _ctx(**extra):
    """真实 ExecutionContext（含 extra）：查询工具的授权集解析读 ctx.extra，
    用 SimpleNamespace 拼假上下文会把它打成 AttributeError（历史回归源）。"""
    return ExecutionContext(user_id=42, username="alice", workspace_id=7, datasource_id=8,
                            user_role="admin", extra=dict(extra))


def _payload(result):
    return json.loads(result["content"][0]["text"])


def _patch_check(monkeypatch, payload, is_error=False):
    """钉死治理预检结论：闸门与决定复验复用同一份 `_check_sql_payload`，这里只换结论。"""
    monkeypatch.setattr(qt, "_check_sql_payload", lambda args, ctx=None: (payload, is_error))


def _patch_ds(monkeypatch, ds_id=8):
    monkeypatch.setattr(qt, "_resolve_datasource_arg", lambda args, ctx, hint="": ds_id)


def _pending_recorder(monkeypatch, approval_id=101):
    """挂起落库打桩：记录调用参数，返回 (id, digest)。"""
    calls = []

    def fake_create(ctx, sql, datasource_id, check_payload):
        calls.append({"ctx": ctx, "sql": sql, "datasource_id": datasource_id,
                      "check_payload": check_payload})
        return approval_id, sql_approval.sql_digest(sql)

    monkeypatch.setattr(sql_approval, "create_pending", fake_create)
    return calls


def _row(**over):
    row = {
        "id": 11, "conversation_id": 99, "user_id": 42, "workspace_id": 7,
        "as_bot_key": "nl2sql_expert", "chat_mode": "solo",
        "sql_text": SQL, "sql_digest": sql_approval.sql_digest(SQL),
        "datasource_id": 8, "check_verdict": "ok",
        "check_payload": json.dumps({"verdict": "ok", "warnings": []}, ensure_ascii=False),
        "status": "pending", "decided_by": None, "decided_at": None, "result_summary": "",
        "created_at": datetime.now(),
    }
    row.update(over)
    return row


class FakeDB:
    """`backend.common.db` 三件套打桩（sql_approval 在函数内 import，打模块属性即可）。"""

    def __init__(self, row=None):
        self.row = row
        self.writes = []
        self.inserts = []

    def install(self, monkeypatch):
        monkeypatch.setattr(dbmod, "execute_query",
                            lambda sql, params=None, fetchone=False: self.row)
        monkeypatch.setattr(dbmod, "execute_write",
                            lambda sql, params=None: (self.writes.append((sql, params)), 1)[1])
        monkeypatch.setattr(dbmod, "execute_insert",
                            lambda sql, params=None: (self.inserts.append((sql, params)), 101)[1])
        return self


def _fake_result(columns=("a",), rows=((1,), (2,)), row_count=2):
    return SimpleNamespace(columns=[SimpleNamespace(name=c) for c in columns],
                           rows=[list(r) for r in rows], row_count=row_count, elapsed_ms=5)


def _approve_env(monkeypatch, *, row=None, verdict="ok", allowed=(8,), validate=(True, ""),
                 result=None, workspace_root=None):
    """决定路径的公共桩：DB + 复验 + 授权 + 执行口 + 结果落盘。"""
    db = FakeDB(row if row is not None else _row()).install(monkeypatch)
    monkeypatch.setattr(qexec, "validate_sql", lambda sql, require_limit=True: validate)
    monkeypatch.setattr(role_service, "get_user_allowed_datasources",
                        lambda user_id, workspace_id=0: list(allowed))
    _patch_check(monkeypatch, {"verdict": verdict, "warnings": []})
    executed = []

    def fake_exec(sql, policy_ctx=None):
        executed.append({"sql": sql, "ctx": policy_ctx})
        return result if result is not None else _fake_result()

    monkeypatch.setattr(sem_exec, "execute_sql", fake_exec)
    if workspace_root is None:
        monkeypatch.setattr(
            "backend.modules.mind.execution.session_workspace.conversation_workspace_root",
            lambda conversation_id, user_id: _raise_no_workspace())
    else:
        monkeypatch.setattr(
            "backend.modules.mind.execution.session_workspace.conversation_workspace_root",
            lambda conversation_id, user_id: workspace_root)
    return db, executed


def _raise_no_workspace():
    raise RuntimeError("会话工作区不可用（用例未提供目录）")


# ── 1. 挂起：ask 档不执行，auto 档看 verdict ────────────────────────────────

def test_ask_level_suspends_and_never_executes(monkeypatch):
    """ask 档（无可挂起流的链路）：execute_sql **不执行**，落 pending + 显式 deferred。

    走完整 `execute_sql` 工具路径（不是只测闸门函数），因为"不执行"这条不变量
    只有在整条链路上才成立 —— 闸门返回 None 就等于放行。
    本用例的 ctx 没接 emitter（外部 MCP 网关形态）：必须回 deferred=true，
    不得静默挂起等一个永远不会来的决定。
    """
    ctx = _ctx(chat_mode="solo", sql_approval="ask")
    ctxmod.set_execution_context(ctx)
    _patch_check(monkeypatch, {"verdict": "ok", "warnings": []})
    _patch_ds(monkeypatch)
    calls = _pending_recorder(monkeypatch)

    ran = []
    monkeypatch.setattr(sem_exec, "execute_sql",
                        lambda *a, **k: ran.append(a) or _fake_result())

    out = _payload(asyncio.run(qt.execute_sql({"sql": SQL})))

    assert ran == [], "ask 档不得执行任何 SQL"
    assert out["pending"] is True and out["verdict"] == "ok" and out["deferred"] is True
    assert len(calls) == 1 and calls[0]["sql"].strip().upper().startswith("SELECT")
    # deferred 路径不留挂起项（否则回合结束了登记表里还有一行）
    assert pi.has_pending(ctx.extra) is False
    events = secure_sdk._drain_deferred_events(ctx.extra)
    assert [e["type"] for e in events] == ["sql_approval"]
    assert events[0]["approval_id"] == 101
    assert events[0]["digest"] == sql_approval.sql_digest(calls[0]["sql"])
    # 事件里只带 id/digest/verdict/等待口径：SQL 由前端走专用 REST 取，不进 SSE
    assert set(events[0]) == {"type", "approval_id", "digest", "verdict", "wait_seconds", "status"}


def test_ask_level_waits_inline_and_returns_result_in_same_turn(monkeypatch):
    """同流挂起（交互链路）：事件先下发 → handler 不返回 → 决定到达后结果回到本轮。

    锁三件事：① 事件必须在挂起**之前**就出去（否则自死锁）；② 等待期间 `has_pending`
    为真（before_tool 据此 deny 其它工具，杜绝"边等审批边换条路把数跑了"）；
    ③ 工具链本身不执行 SQL —— 执行只发生在用户点「执行」后的 decide 里。
    """
    events: list = []

    async def emit(event):
        events.append(event)

    ctx = _ctx(chat_mode="solo", sql_approval="ask", **{pi.EMIT_KEY: emit,
                                                        pi.EXTEND_CLOCK_KEY: lambda s: None})
    ctxmod.set_execution_context(ctx)
    _patch_check(monkeypatch, {"verdict": "warn", "warnings": ["缺 LIMIT"]})
    _patch_ds(monkeypatch)
    calls = _pending_recorder(monkeypatch)
    ran = []
    monkeypatch.setattr(sem_exec, "execute_sql",
                        lambda *a, **k: ran.append(a) or _fake_result())

    async def drive():
        loop = asyncio.get_running_loop()
        task = loop.create_task(qt.execute_sql({"sql": SQL}))
        for _ in range(2000):
            await asyncio.sleep(0)
            if events:
                break
        else:
            raise AssertionError("审批事件未下发（同流挂起的前置条件破了）")
        assert not task.done(), "事件刚下发就返回 = 没有真的挂起"
        assert pi.has_pending(ctx.extra) is True
        pi.resolve("sql_approval", "101", user_id=42,
                   result={"decision": "approved", "status": "executed",
                           "followup": "〔SQL 审批结果〕已由用户批准并执行完成", "row_count": 3,
                           "columns": ["a"], "verdict": "warn"})
        return await task

    out = _payload(asyncio.run(drive()))

    assert ran == [], "批准后的执行发生在 decide，不在工具 handler 里"
    assert out["approved"] is True and out["row_count"] == 3 and out["verdict"] == "warn"
    assert "已由用户批准并执行完成" in out["message"]
    assert len(calls) == 1
    assert pi.has_pending(ctx.extra) is False, "唤醒后必须撤销挂起项"
    assert [e.get("status") for e in events] == ["waiting"], events


def test_suspended_payload_carries_no_sql_and_no_approval_id(monkeypatch):
    """回给模型的内容不含 SQL，也不含 approval_id（模型用不上，且会诱发它在正文里贴 SQL）。"""
    ctx = _ctx(chat_mode="solo", sql_approval="ask")
    _patch_check(monkeypatch, {"verdict": "warn", "warnings": ["缺 LIMIT"]})
    _patch_ds(monkeypatch)
    _pending_recorder(monkeypatch)

    out = asyncio.run(qt._sql_approval_gate({"sql": SQL}, ctx, SQL))
    text = out["content"][0]["text"]

    assert "SELECT a FROM t" not in text
    assert "101" not in text
    assert "pending" in text


def test_auto_level_with_ok_verdict_runs_without_approval(monkeypatch):
    """auto 档 + verdict=ok：直接放行（SOLO 现状行为），不落审批单。"""
    ctx = _ctx(chat_mode="solo", sql_approval="auto")
    _patch_check(monkeypatch, {"verdict": "ok", "warnings": []})
    calls = _pending_recorder(monkeypatch)

    assert asyncio.run(qt._sql_approval_gate({"sql": SQL}, ctx, SQL)) is None
    assert calls == []


def test_warn_forces_manual_approval_even_in_auto(monkeypatch):
    """warn 强制人工：auto 档遇到 warn 也必须挂起（错数风险不能靠自动放行）。"""
    ctx = _ctx(chat_mode="solo", sql_approval="auto")
    _patch_check(monkeypatch, {"verdict": "warn", "warnings": ["SLS 默认时间窗"]})
    _patch_ds(monkeypatch)
    calls = _pending_recorder(monkeypatch)

    out = _payload(asyncio.run(qt._sql_approval_gate({"sql": SQL}, ctx, SQL)))

    assert out["pending"] is True and out["verdict"] == "warn"
    assert len(calls) == 1
    assert calls[0]["check_payload"]["warnings"] == ["SLS 默认时间窗"]


def test_blocked_is_hard_rejected_and_never_suspended(monkeypatch):
    """blocked 硬拒：不落 pending（人工批准也不放行），更不能"挂起等用户点执行"。"""
    ctx = _ctx(chat_mode="solo", sql_approval="ask")
    _patch_check(monkeypatch, {"verdict": "blocked", "warnings": ["越权表"]})
    calls = _pending_recorder(monkeypatch)

    out = asyncio.run(qt._sql_approval_gate({"sql": SQL}, ctx, SQL))

    assert out.get("isError") is True or _payload(out).get("error")
    assert "blocked" in json.dumps(_payload(out), ensure_ascii=False)
    assert calls == []
    assert pi.has_pending(ctx.extra) is False


def test_modes_without_approval_never_touch_the_gate(monkeypatch):
    """严谨/探索（与未传模式的存量链路）不引入审批：行为与改造前逐字一致。"""
    calls = _pending_recorder(monkeypatch)
    for mode in ("rigorous", "explore", ""):
        ctx = _ctx(chat_mode=mode, sql_approval="ask")
        assert asyncio.run(qt._sql_approval_gate({"sql": SQL}, ctx, SQL)) is None
    assert calls == []


def test_unknown_approval_level_is_rejected_not_defaulted(monkeypatch):
    """未知档位显式拒：静默回落默认档 = 用户以为在逐条确认而实际自动执行。"""
    ctx = _ctx(chat_mode="solo", sql_approval="always")
    calls = _pending_recorder(monkeypatch)

    out = _payload(asyncio.run(qt._sql_approval_gate({"sql": SQL}, ctx, SQL)))

    assert "未知的 SQL 审批档位" in out["error"]
    assert calls == []


def test_fanout_is_rejected_under_manual_approval(monkeypatch):
    """一次审批只对应一条 SQL 与一个数据源：扇出无法在审批卡上如实预览，必须拒。"""
    ctx = _ctx(chat_mode="solo", sql_approval="ask")
    calls = _pending_recorder(monkeypatch)

    out = _payload(asyncio.run(
        qt._sql_approval_gate({"sql": SQL, "sites": ["中国", "日本"]}, ctx, SQL)))

    assert "扇出" in out["error"]
    assert calls == []


def test_suspend_failure_is_loud_not_silently_executed(monkeypatch):
    """挂起失败必须显式拒：不能静默变成"直接执行"（那等于审批开关是假的）。"""
    ctx = _ctx(chat_mode="solo", sql_approval="ask")
    _patch_check(monkeypatch, {"verdict": "ok", "warnings": []})
    _patch_ds(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("审批表不可用")

    monkeypatch.setattr(sql_approval, "create_pending", boom)

    out = _payload(asyncio.run(qt._sql_approval_gate({"sql": SQL}, ctx, SQL)))

    assert "提交审批失败" in out["error"] and "未执行" in out["error"]


# ── 2. 落库口径：预览面只存治理结论 ────────────────────────────────────────

def test_create_pending_stores_only_whitelisted_preview_keys(monkeypatch):
    """落库的 check_payload 只留预览面白名单：secured SQL / 凭据 / 数据源 id 一律不落。"""
    db = FakeDB().install(monkeypatch)
    ctx = _ctx(chat_mode="solo", conversation_id=99, as_bot_key="nl2sql_expert")

    approval_id, digest = sql_approval.create_pending(ctx, SQL, 8, {
        "verdict": "warn", "warnings": ["缺 LIMIT"], "security": {"ok": True},
        "secured_sql": "SELECT a FROM (SELECT * FROM t WHERE rls) AS t",
        "datasource_id": 8, "host": "10.0.0.9", "password": "secret",
    })

    assert approval_id == 101 and digest == sql_approval.sql_digest(SQL)
    stored = json.loads(db.inserts[0][1][-1])
    assert stored["verdict"] == "warn" and stored["warnings"] == ["缺 LIMIT"]
    for leaked in ("secured_sql", "datasource_id", "host", "password"):
        assert leaked not in stored
    # SQL 正文与 digest 落库（与 adh_query_audit.generated_sql 同口径：服务端存储）
    params = db.inserts[0][1]
    assert SQL in params and digest in params
    assert "'pending'" in db.inserts[0][0]


def test_create_pending_rejects_empty_and_oversized_sql(monkeypatch):
    FakeDB().install(monkeypatch)
    ctx = _ctx(chat_mode="solo")
    with pytest.raises(ValueError):
        sql_approval.create_pending(ctx, "   ", 8, {})
    with pytest.raises(ValueError):
        sql_approval.create_pending(ctx, "SELECT " + "x" * sql_approval.MAX_SQL_CHARS, 8, {})


def test_preview_returns_base_sql_and_verdict_only(monkeypatch):
    """预览面：base SQL + 治理结论，不含数据源 id / 改写后 SQL / 凭据。"""
    FakeDB(_row()).install(monkeypatch)

    out = sql_approval.preview(11, user_id=42, conversation_id=99)

    assert out["sql"] == SQL and out["digest"] == sql_approval.sql_digest(SQL)
    assert out["verdict"] == "ok" and out["status"] == "pending"
    for leaked in ("datasource_id", "secured_sql", "host", "password", "as_bot_key"):
        assert leaked not in out


# ── 3. 决定：digest / blocked / 属主 / 复验 / 审计 ──────────────────────────

def test_digest_mismatch_is_rejected_and_nothing_executes(monkeypatch):
    """批准对象变了（模型看完预览换了一条 SQL）→ 拒，且一条 SQL 都不执行。"""
    db, executed = _approve_env(monkeypatch)

    with pytest.raises(ValueError) as exc:
        sql_approval.decide(11, user_id=42, decision="approve",
                            digest=sql_approval.sql_digest("SELECT b FROM t LIMIT 10"),
                            conversation_id=99)

    assert "不一致" in str(exc.value)
    assert executed == []
    assert db.writes == [], "digest 不一致不得改状态（不记账成已执行/已拒绝）"


def test_blocked_cannot_be_approved_even_if_pending_was_warn(monkeypatch):
    """挂起时 warn、复验时策略已变 blocked → 拒（blocked 不可批，护栏 §6）。"""
    db, executed = _approve_env(monkeypatch, verdict="blocked")

    with pytest.raises(ValueError) as exc:
        sql_approval.decide(11, user_id=42, decision="approve",
                            digest=sql_approval.sql_digest(SQL), conversation_id=99)

    assert "复验被护栏拒绝" in str(exc.value)
    assert executed == []
    assert db.writes and db.writes[0][1][0] == "failed"


def test_owner_check_is_fail_closed(monkeypatch):
    """属主校验：不属本人 / 不属当前会话统一 LookupError（不泄露他人审批单存在性）。"""
    FakeDB(_row()).install(monkeypatch)

    with pytest.raises(LookupError):
        sql_approval.decide(11, user_id=7, decision="approve",
                            digest=sql_approval.sql_digest(SQL))
    with pytest.raises(LookupError):
        sql_approval.decide(11, user_id=42, decision="approve",
                            digest=sql_approval.sql_digest(SQL), conversation_id=1234)
    with pytest.raises(LookupError):
        sql_approval.preview(11, user_id=7)


def test_decide_revalidates_sql_before_executing(monkeypatch):
    """决定时重新校验：不信任挂起时的结论，也不信任前端。"""
    db, executed = _approve_env(monkeypatch, validate=(False, "非只读语句"))

    with pytest.raises(ValueError) as exc:
        sql_approval.decide(11, user_id=42, decision="approve",
                            digest=sql_approval.sql_digest(SQL), conversation_id=99)

    assert "复验未通过" in str(exc.value)
    assert executed == []
    assert db.writes[0][1][0] == "failed"


def test_decide_rechecks_datasource_authorization(monkeypatch):
    """挂起之后用户被收回数据源授权 → 审批单作废，不执行。"""
    db, executed = _approve_env(monkeypatch, allowed=())

    with pytest.raises(ValueError) as exc:
        sql_approval.decide(11, user_id=42, decision="approve",
                            digest=sql_approval.sql_digest(SQL), conversation_id=99)

    assert "无权使用该数据源" in str(exc.value)
    assert executed == []
    assert db.writes[0][1][0] == "failed"


def test_already_decided_and_expired_are_rejected(monkeypatch):
    """已处理 / 已过期的审批单不得二次执行（重复点「执行」不能重跑一遍）。"""
    FakeDB(_row(status="executed")).install(monkeypatch)
    with pytest.raises(ValueError) as exc:
        sql_approval.decide(11, user_id=42, decision="approve",
                            digest=sql_approval.sql_digest(SQL), conversation_id=99)
    assert "已处理" in str(exc.value)

    db = FakeDB(_row(created_at=datetime.now() - timedelta(
        hours=sql_approval.APPROVAL_TTL_HOURS + 1))).install(monkeypatch)
    with pytest.raises(ValueError) as exc:
        sql_approval.decide(11, user_id=42, decision="approve",
                            digest=sql_approval.sql_digest(SQL), conversation_id=99)
    assert "过期" in str(exc.value)
    assert db.writes and db.writes[0][1][0] == "expired"


def test_approve_runs_through_governed_executor_and_is_audited(monkeypatch, tmp_path):
    """批准后仍走全平台唯一取数执行口（审批不替代治理），并落审计（status/决定人/行数）。"""
    db, executed = _approve_env(monkeypatch, workspace_root=tmp_path)

    out = sql_approval.decide(11, user_id=42, username="alice", user_role="admin",
                              decision="approve", digest=sql_approval.sql_digest(SQL),
                              conversation_id=99)

    assert len(executed) == 1
    policy_ctx = executed[0]["ctx"]
    assert executed[0]["sql"] == SQL
    assert policy_ctx.user_id == 42 and policy_ctx.workspace_id == 7
    assert policy_ctx.datasource_id == 8
    assert "sql-approval:11" in policy_ctx.question  # 审计同源注入
    assert out["status"] == "executed" and out["row_count"] == 2 and out["columns"] == ["a"]

    sql, params = db.writes[0]
    assert "UPDATE adh_sql_approvals" in sql
    assert params[0] == "executed" and params[1] == 42      # status + decided_by
    assert "行数 2" in params[2]                            # result_summary（不含数据行与 SQL）
    assert SQL not in params[2]


def test_reject_is_audited_and_forbids_retrying_same_sql(monkeypatch):
    """拒绝也落审计；回灌文案必须明令"不得原样重试同一条 SQL"。"""
    db, executed = _approve_env(monkeypatch)

    out = sql_approval.decide(11, user_id=42, decision="reject",
                              digest=sql_approval.sql_digest(SQL), conversation_id=99)

    assert executed == []
    assert out["status"] == "rejected"
    assert db.writes[0][1][0] == "rejected" and db.writes[0][1][1] == 42
    assert "不得原样重试同一条 SQL" in out["followup"]
    assert SQL not in out["followup"]


def test_result_is_written_to_conversation_workspace(monkeypatch, tmp_path):
    """完整结果写会话工作区文件，回灌消息只带摘要 + 文件引用（不整表塞进新一轮）。"""
    _approve_env(monkeypatch, workspace_root=tmp_path)

    out = sql_approval.decide(11, user_id=42, decision="approve",
                              digest=sql_approval.sql_digest(SQL), conversation_id=99)

    assert out["result_file"] == f"{sql_approval.RESULT_DIR}/approval-11.csv"
    assert out["result_file_error"] == ""
    written = (tmp_path / "workspace" / sql_approval.RESULT_DIR / "approval-11.csv").read_text()
    assert written.splitlines()[0] == "a" and "1" in written
    assert out["result_file"] in out["followup"]


def test_result_write_failure_is_reported_not_silent(monkeypatch):
    """结果落盘失败必须写进回灌消息（no-silent-degradation），不能假装完整结果在手。"""
    _approve_env(monkeypatch)  # 未给目录 → 落盘必失败

    out = sql_approval.decide(11, user_id=42, decision="approve",
                              digest=sql_approval.sql_digest(SQL), conversation_id=99)

    assert out["status"] == "executed"
    assert out["result_file"] == "" and out["result_file_error"]
    assert "完整结果未能落盘" in out["followup"]


def test_unknown_decision_is_rejected(monkeypatch):
    _approve_env(monkeypatch)
    with pytest.raises(ValueError) as exc:
        sql_approval.decide(11, user_id=42, decision="maybe",
                            digest=sql_approval.sql_digest(SQL), conversation_id=99)
    assert "未知的审批动作" in str(exc.value)


# ── 4. pending 期间 deny 后续工具 ──────────────────────────────────────────

def test_pending_marks_turn_and_denies_further_tools():
    """同流挂起期间任何工具都不放行：否则模型会"边等审批边换条路把数跑了"。

    行为锁在 `pending_interactions.has_pending`（before_tool 的唯一判据，与 ask_user 共用一份）
    + 接线锁在 `build_options` 源码（`before_tool` 是闭包，无法单独取用）。
    """
    ctx = _ctx(chat_mode="solo", sql_approval="ask")
    assert pi.has_pending(ctx.extra) is False

    async def drive():
        # register 需要运行中的事件循环（future 要绑到回合所在的 loop）
        pending = pi.register("sql_approval", "101", user_id=42, conversation_id=99,
                              payload={"digest": "digest-x"})
        pi.track(ctx, pending)
        assert pi.has_pending(ctx.extra) is True
        pi.discard("sql_approval", "101")
        return True

    assert asyncio.run(drive())
    src = inspect.getsource(secure_sdk.build_options)
    assert "interactions.has_pending(ctx.extra)" in src
    assert "INTERACTION_PENDING_REASON" in src
    assert "permissionDecision" in src
    # 拒因必须点名"作答前不要调用其它工具"，否则模型会当成普通失败再试一次
    assert "作答前不要再调用任何工具" in pi.INTERACTION_PENDING_REASON


def test_wait_timeout_keeps_approval_row_and_reports_expired(monkeypatch):
    """等待到点：审批单仍是 pending（用户稍后可批 → 系统事件回灌），但本轮显式拿到 expired。"""
    events: list = []

    async def emit(event):
        events.append(event)

    ctx = _ctx(chat_mode="solo", sql_approval="ask", **{pi.EMIT_KEY: emit,
                                                        pi.EXTEND_CLOCK_KEY: lambda s: None})
    _patch_check(monkeypatch, {"verdict": "warn", "warnings": ["缺 LIMIT"]})
    _patch_ds(monkeypatch)
    _pending_recorder(monkeypatch)
    monkeypatch.setattr(pi, "approval_wait_timeout_s", lambda: 0)

    out = _payload(asyncio.run(qt._sql_approval_gate({"sql": SQL}, ctx, SQL)))

    assert out["pending"] is True and out["expired"] is True, out
    assert "没有决定" in out["message"] and "没有被执行" in out["message"], out
    assert [e.get("status") for e in events] == ["waiting", "expired"], events
    assert pi.has_pending(ctx.extra) is False


def test_drain_deferred_events_clears_after_read():
    """兜底通道取走即清空：不清就会在重试回合把旧提问/审批卡再发一遍。"""
    extra = {pi.DEFERRED_EVENTS_KEY: [
        {"type": "sql_approval", "approval_id": 1},
        {"type": "ask_user", "request_id": "r2"},
    ]}

    drained = secure_sdk._drain_deferred_events(extra)

    assert [e.get("approval_id") or e.get("request_id") for e in drained] == [1, "r2"]
    assert secure_sdk._drain_deferred_events(extra) == []


# ── 5. 模式表同源：只有带 approval 的档位才走闸门 ───────────────────────────

def test_gate_reads_mode_table_not_a_second_list():
    """闸门不得另写一份"哪些模式要审批"的清单：真值源只有 slash_commands.MODES。"""
    assert slash_commands.mode_supports_approval("solo") is True
    assert slash_commands.mode_supports_approval("rigorous") is False
    assert slash_commands.mode_supports_approval("explore") is False
    assert slash_commands.sql_mode_label() == "SOLO"
    src = inspect.getsource(qt._sql_approval_gate)
    assert "slash_commands.mode_spec" in src and "normalize_approval" in src
