"""Phase 6 契约先行 —— 语义层跨语言唯一契约与执行门面护栏。

- SemanticQuery/SemanticResult JSON Schema 导出锁定（extra="forbid" → additionalProperties=false）；
- 对外错误码稳定（只增不改）；
- 对外失败文案口径（护栏 §7）：引擎原始错误仅进日志，对外通用文案，绝不泄露 SQL/主机/账号/IP；
- execute / execute_sql 门面契约：拒绝/失败抛 SemanticError，成功返回 SemanticResult；
  身份/数据源只信 policy_ctx（护栏 §2），序列化经 df_to_columns_rows（护栏 §8）。
"""

import pandas as pd
import pytest

from backend.semantics import contract
from backend.semantics import execute as facade
from backend.semantics.contract import EXEC_FAIL_HINT, ErrorCode, SemanticError
from backend.semantics.gates import SemanticExecution
from backend.semantics.models import PlannedExecution, ResolvedBinding, SemanticQuery, SemanticResult

# ── 契约导出 ─────────────────────────────────────────────────────


def test_export_schemas_contract_locked():
    schemas = contract.export_schemas()
    assert schemas["contract_version"] == contract.CONTRACT_VERSION

    q_schema = schemas["SemanticQuery"]
    assert "object" in q_schema.get("required", [])
    assert q_schema.get("additionalProperties") is False  # extra="forbid"
    for prop in ("metrics", "dimensions", "filters", "order", "limit",
                 "time_grain", "time_window", "params", "dry_run"):
        assert prop in q_schema["properties"], f"SemanticQuery 缺契约字段 {prop}"

    r_schema = schemas["SemanticResult"]
    assert r_schema.get("additionalProperties") is False
    for prop in ("columns", "rows", "row_count", "applied_rls", "masked_columns",
                 "resolved_tables", "provenance", "warnings", "elapsed_ms"):
        assert prop in r_schema["properties"], f"SemanticResult 缺契约字段 {prop}"


def test_error_codes_frozen():
    """错误码跨版本稳定：只增不改（消费方/前端按值匹配）。"""
    assert {e.value for e in ErrorCode} == {
        "INVALID_INTENT", "UNBOUND", "NO_IDENTITY", "FORBIDDEN",
        "GUARDRAIL_BLOCKED", "RLS_BLOCKED", "APPROVAL_REQUIRED",
        "EXEC_FAILED", "INTERNAL",
    }


def test_block_code_mapping():
    assert contract.block_code("execute") is ErrorCode.EXEC_FAILED
    assert contract.block_code("rls") is ErrorCode.RLS_BLOCKED
    assert contract.block_code("identity") is ErrorCode.NO_IDENTITY
    assert contract.block_code("approval") is ErrorCode.APPROVAL_REQUIRED
    assert contract.block_code("未知环节") is ErrorCode.INTERNAL


# ── 对外失败文案口径（护栏 §7） ──────────────────────────────────


def test_sanitize_execute_reason_hides_engine_detail():
    raw = "执行失败: Access denied for user 'root'@'10.0.0.9' (using password: YES)"
    out = contract.sanitize_execute_reason(raw, "execute")
    assert out == EXEC_FAIL_HINT
    assert "10.0.0.9" not in out and "root" not in out

    # blocked_at 为空但 reason 形如执行失败 → 同样脱敏
    assert contract.sanitize_execute_reason(raw, "") == EXEC_FAIL_HINT

    # 非执行阶段的闸门声明式拒绝原样返回
    keep = "RLS 改写失败, 拒绝执行未过滤查询: 别名缺失"
    assert contract.sanitize_execute_reason(keep, "rls") == keep


def test_safe_warnings_filters_leak_keywords():
    out = contract.safe_warnings(
        ["查询被安全护栏拦截", "physical_table=t_user not in adh_table_info"],
        ["catalog_ref=adh.db.t", "已自动补 LIMIT 1000"],
    )
    assert out == ["查询被安全护栏拦截", "已自动补 LIMIT 1000"]


def test_safe_governance_notes_no_physical_column_for_llm():
    """护栏 §7：对 LLM 下发的治理串不得含物理列名/物理表名。"""
    notes = contract.safe_governance_notes(
        ["sensitive_block:activator_ip,mobile,user_name", "rls:t_case_records:dept=1"],
        ["mobile"],
        label_map={"mobile": "手机号", "user_name": "用户名称"},
        redact=["t_case_records"],
    )
    joined = " ".join(notes["applied_rls"] + notes["masked_columns"])
    for leak in ("activator_ip", "mobile", "user_name", "t_case_records"):
        assert leak not in joined, f"物理标识泄露给 LLM: {leak}"
    assert any("手机号、用户名称" in s for s in notes["applied_rls"]), notes["applied_rls"]
    assert any("另有 1 个受管控列是其他字段" in s for s in notes["applied_rls"]), notes["applied_rls"]
    assert notes["masked_columns"] == ["手机号"], notes["masked_columns"]


def test_safe_governance_notes_does_not_imply_capability_absent():
    """全局敏感基线在册列名与本次字段不同(ARMS RUM 实案),不得跨字段推断"IP 被屏蔽"。"""
    out = contract.safe_governance_notes(
        ["sensitive_block:activator_ip,bank_card,card_no,email,id_card,idcard,mobile,nick_name,"
         "passwd,password,phone,real_name,tel,user_name,username"],
        [],
        label_map={},
    )
    assert len(out["applied_rls"]) == 1
    text = out["applied_rls"][0]
    # 物理列名不外泄,但“全局基线在册”这个事实要保留(全局生效是正确设计)
    assert "activator_ip" not in text and "bank_card" not in text
    assert "全局敏感字段基线在册 15 列" in text and "对所有数据源生效" in text
    # 关键:禁止跨字段推断(RUM 的 IP 是 net.ip,与 activator_ip 是不同字段)
    assert "不得据此推断别的字段被屏蔽/不存在" in text


def test_safe_governance_notes_keeps_declarative_policy_names():
    """不含物理标识的声明式策略名原样保留（不静默丢治理信息）。"""
    out = contract.safe_governance_notes(
        ["row_filter:本部门可见", "sensitive_fields:身份证"], ["身份证"], label_map={},
    )
    assert "row_filter:本部门可见" in out["applied_rls"]
    # 列清单类条目映不到业务名时不列名,只报数量(且不得跨字段推断)
    assert any(s.startswith("sensitive_fields: 全局敏感字段基线在册 1 列") for s in out["applied_rls"]), out


# ── execute 门面 ─────────────────────────────────────────────────


def _fake_binding() -> ResolvedBinding:
    return ResolvedBinding(object_key="Case", datasource_id=7, physical_table="t_case_records")


def _fake_plan() -> PlannedExecution:
    return PlannedExecution(
        sql="SELECT m1, d1 FROM t_case_records", secured_sql="SELECT m1, d1 FROM t_case_records",
        dialect="mysql", datasource_id=7, resolved_tables=["t_case_records"],
        provenance={"resolution_sources": ["bindings"]},
    )


def test_execute_facade_success(monkeypatch):
    monkeypatch.setattr(facade, "resolve_binding", lambda obj, datasource_id=0: (_fake_binding(), []))
    monkeypatch.setattr(facade, "plan", lambda q, b: _fake_plan())
    monkeypatch.setattr(
        facade, "execute_semantic",
        lambda q, b, p, uc, question: SemanticExecution(
            allowed=True, base_sql=p.sql, secured_sql=p.secured_sql,
            result={"columns": ["m1", "d1"], "rows": [{"m1": 5, "d1": "x"}],
                    "row_count": 1, "execution_ms": 12},
            provenance={"gate_trail": ["identity"]},
        ),
    )
    q = SemanticQuery(object="Case", metrics=["m1"], dimensions=["d1"], datasource_id=7)
    res = facade.execute(q, facade.PolicyContext(user_id=42, username="bob", datasource_id=7))

    assert isinstance(res, SemanticResult)
    assert [(c.name, c.role) for c in res.columns] == [("m1", "measure"), ("d1", "dimension")]
    assert res.rows == [[5, "x"]] and res.row_count == 1 and res.elapsed_ms == 12
    assert res.provenance.get("gate_trail") == ["identity"]


def test_execute_facade_identity_from_policy_ctx_only(monkeypatch):
    """身份/数据源只信 policy_ctx：query 内声明字段被权威覆盖（护栏 §2）。"""
    captured = {}

    def fake_resolve(obj, datasource_id=0):
        captured["datasource_id"] = datasource_id
        return _fake_binding(), []

    monkeypatch.setattr(facade, "resolve_binding", fake_resolve)
    monkeypatch.setattr(facade, "plan", lambda q, b: _fake_plan())
    monkeypatch.setattr(
        facade, "execute_semantic",
        lambda q, b, p, uc, question: captured.update(user_context=uc)
        or SemanticExecution(allowed=True, result={"columns": [], "rows": [], "row_count": 0}),
    )
    q = SemanticQuery(object="Case", metrics=["m1"], datasource_id=1, user_id=999)
    facade.execute(q, {"user_id": 42, "username": "bob", "workspace_id": 5, "datasource_id": 7})

    assert captured["datasource_id"] == 7  # policy_ctx 覆盖 query 声明的 1
    assert captured["user_context"]["user_id"] == 42 and captured["user_context"]["workspace_id"] == 5


def test_execute_facade_exec_error_hides_detail(monkeypatch):
    monkeypatch.setattr(facade, "resolve_binding", lambda obj, datasource_id=0: (_fake_binding(), []))
    monkeypatch.setattr(facade, "plan", lambda q, b: _fake_plan())
    monkeypatch.setattr(
        facade, "execute_semantic",
        lambda q, b, p, uc, question: SemanticExecution(
            allowed=False, blocked_at="execute",
            reason="执行失败: Access denied for user 'root'@'10.0.0.9'",
        ),
    )
    with pytest.raises(SemanticError) as ei:
        facade.execute(SemanticQuery(object="Case", metrics=["m1"], datasource_id=7))
    assert ei.value.code is ErrorCode.EXEC_FAILED
    assert "10.0.0.9" not in str(ei.value) and "root" not in str(ei.value)
    assert ei.value.to_dict()["code"] == "EXEC_FAILED"


def test_execute_facade_unbound_and_guardrail(monkeypatch):
    monkeypatch.setattr(facade, "resolve_binding", lambda obj, datasource_id=0: (None, []))
    with pytest.raises(SemanticError) as ei:
        facade.execute(SemanticQuery(object="Ghost", metrics=["m1"], datasource_id=7))
    assert ei.value.code is ErrorCode.UNBOUND and ei.value.blocked_at == "binding"

    monkeypatch.setattr(facade, "resolve_binding", lambda obj, datasource_id=0: (_fake_binding(), []))
    monkeypatch.setattr(
        facade, "plan",
        lambda q, b: PlannedExecution(sql="", warnings=["physical_table=t_case_records 全表扫描被拒"]),
    )
    with pytest.raises(SemanticError) as ei:
        facade.execute(SemanticQuery(object="Case", metrics=["m1"], datasource_id=7))
    assert ei.value.code is ErrorCode.GUARDRAIL_BLOCKED
    # detail 里的原因经 safe_warnings 过滤（不得带物理表）
    assert all("physical_table" not in str(w) for w in ei.value.detail.get("reason", []))


def test_execute_facade_rejects_sql_intent():
    with pytest.raises(SemanticError) as ei:
        facade.execute({"object": "Case", "sql": "SELECT * FROM t_user"})
    assert ei.value.code is ErrorCode.INVALID_INTENT


def test_execute_plan_error_detail_service_payload(monkeypatch):
    """execute_plan（run_semantic_query 等调用方的执行段）：错误 detail 带服务内消费产物，
    对外投影（to_dict）不泄 detail。"""
    monkeypatch.setattr(facade, "resolve_binding", lambda obj, datasource_id=0: (_fake_binding(), []))
    monkeypatch.setattr(facade, "plan", lambda q, b: _fake_plan())
    monkeypatch.setattr(
        facade, "execute_semantic",
        lambda q, b, p, uc, question: SemanticExecution(
            allowed=False, blocked_at="approval", needs_approval=True,
            proposed_edit={"op": "alias"}, applied_rls=["p1"], masked_columns=["phone"],
            reason="高风险需审批",
        ),
    )
    q = SemanticQuery(object="Case", metrics=["m1"], datasource_id=7)
    b, _ = facade.resolve_binding("Case")
    p = facade.plan(q, b)
    with pytest.raises(SemanticError) as ei:
        facade.execute_plan(q, b, p, {"user_id": 42})
    assert ei.value.code is ErrorCode.APPROVAL_REQUIRED
    assert ei.value.detail["needs_approval"] is True
    assert ei.value.detail["proposed_edit"] == {"op": "alias"}
    assert ei.value.detail["applied_rls"] == ["p1"]
    assert ei.value.detail["masked_columns"] == ["phone"]
    assert "proposed_edit" not in ei.value.to_dict()  # 对外投影不含 detail


# ── execute_sql 门面 ─────────────────────────────────────────────

# 桩签名必须与 `semantics.execute.execute_sql` 的真实调用同步（含 `timeout_sec`）。
# 历史遗留：这里四个桩漏收 `timeout_sec`，真实调用直接 TypeError，而异常文本里带着
# 参数名 `timeout_sec`——拿它去 `classify_exec_failure` 会因“timeout”字样被判成
# connectivity/query_timeout，用例“绿在错因上”（假阳性）。同族坑见
# `tests/test_execute_sql_governance.py:55`。


def test_execute_sql_facade_governed_and_serialized(monkeypatch):
    captured = {}

    def fake_exec(sql, datasource_id=None, user_context=None, workspace_id=0,
                  timeout_sec=None):
        captured.update(sql=sql, datasource_id=datasource_id,
                        user_context=user_context, workspace_id=workspace_id,
                        timeout_sec=timeout_sec)
        return pd.DataFrame([{"a": 1}]), 5, 1

    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", fake_exec)
    res = facade.execute_sql("SELECT 1 AS a", {"user_id": 9, "username": "u", "workspace_id": 3, "datasource_id": 7})

    assert captured["sql"] == "SELECT 1 AS a" and captured["datasource_id"] == 7
    assert captured["user_context"]["user_id"] == 9 and captured["workspace_id"] == 3
    # 分析面不得自带读超时预算（只有数据工程通道能显式下发）
    assert captured["timeout_sec"] is None
    assert res.rows == [[1]] and res.row_count == 1


def test_execute_sql_facade_error_mapping(monkeypatch):
    def fail(sql, datasource_id=None, user_context=None, workspace_id=0, timeout_sec=None):
        raise RuntimeError("Access denied for user 'root'@'10.0.0.9'")

    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", fail)
    with pytest.raises(SemanticError) as ei:
        facade.execute_sql("SELECT 1", {"datasource_id": 7})
    assert ei.value.code is ErrorCode.EXEC_FAILED
    assert "10.0.0.9" not in str(ei.value)

    def denied(sql, datasource_id=None, user_context=None, workspace_id=0, timeout_sec=None):
        raise PermissionError("角色无该数据源权限")

    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", denied)
    with pytest.raises(SemanticError) as ei:
        facade.execute_sql("SELECT 1", {"datasource_id": 7})
    assert ei.value.code is ErrorCode.FORBIDDEN


# ── 执行失败分类口径（确定性缺陷不得被掩成"系统抖动，稍后重试"）──────────
# 历史缺陷（会话 1783069459277）：SLS 方言的 SQL 被定到本站 MySQL 业务库，服务端报
# 1064（能报 1064 就说明连接是通的），而门面把原始异常直接换成 EXEC_FAIL_HINT 下发，
# 模型据此向用户报"数据源在执行阶段连接失败（系统侧问题），建议稍后重试"。


def test_classify_exec_failure_distinguishes_deterministic_defects():
    assert contract.classify_exec_failure("(1064, You have an error in your SQL syntax)") [0] \
        == "sql_dialect"
    assert contract.classify_exec_failure("(1146, Table 'db.x' doesn't exist)")[0] == "missing_object"
    assert contract.classify_exec_failure('(1054, Unknown column "geo.country")')[0] == "missing_object"
    assert contract.classify_exec_failure("line 1:47: mismatched input") [0] == "sql_dialect"
    # 抖动类与认不出的仍回通用文案（分类失败不得编造原因）
    assert contract.classify_exec_failure("(2002, Can't connect to MySQL server)")[0] == "connectivity"
    assert contract.classify_exec_failure("boom")[0] == "unclassified"
    # 优先级：缺表不得被归成语法错（两者文本常共现）
    assert contract.classify_exec_failure("1064 syntax error; Table 'x' doesn't exist")[0] \
        == "missing_object"


def test_classify_exec_failure_separates_query_timeout_from_connectivity():
    """查询超时必须单独成档（会话 1783069459386 现网取证）。

    旧口径把 `timed out` 一律算 connectivity，于是「9M 行大表无时间窗聚合撞满 30s
    读超时」也被说成“连接/凭据暂不可用，稍后重试”——模型拿不到“该收窄区间”这个
    事实，用同一姿势隔 1 分钟重发再烧 30s（现网两轮共 60s 白耗后只能 ask_user）。
    同时连接类必须先判，否则 `2003 Can't connect ... (110 Connection timed out)`
    会被说成“查询跑不完”（真因是根本没连上）。
    """
    cat, hint = contract.classify_exec_failure(
        "(2013, Lost connection to MySQL server during query (timed out))", "mysql")
    assert cat == "query_timeout"
    assert "不是" in hint and "连接或凭据问题" in hint
    assert "probe_object_scale" in hint and "time_window" in hint
    assert contract.classify_exec_failure("query exceeded max_execution_time")[0] == "query_timeout"
    assert contract.classify_exec_failure("Lock wait timeout exceeded")[0] == "query_timeout"
    # 连不上仍是 connectivity（不得反向把拖动说成“跑不完”）
    assert contract.classify_exec_failure(
        "(2003, Can't connect to MySQL server on 'x' (110 'Connection timed out')")[0] \
        == "connectivity"
    # 把裸 `connection`/`timeout` 从连接标记里摘掉后，连接**阶段**的失败必须靠显式
    # 标记接住（否则“没连上/连接满”会被后面的 timeout 档抢走，又回到“跑不完”的误诊）
    assert contract.classify_exec_failure(
        "could not connect to server: Connection timed out")[0] == "connectivity"
    assert contract.classify_exec_failure("(1040, Too many connections)")[0] == "connectivity"


def test_classify_exec_failure_recognises_ambiguous_column():
    """JOIN 同名列歧义必须单档（MySQL 1052 / PG ambiguous column name）。

    它既不是“列不存在”也不是方言不符：处置是改用主对象自身维度，而不是换引号写法。
    历史缺陷：planner 主表列不带表前缀，`COUNT(DISTINCT serial_number)` 与 JOIN
    侧同名列撞车，31ms 即错却被说成“稍后重试”。
    """
    cat, hint = contract.classify_exec_failure(
        "(1052, Column 'serial_number' in field list is ambiguous)", "mysql")
    assert cat == "ambiguous_column"
    assert "重试不会好" in hint and "同名列" in hint
    # 护栏 §7：文案不得回显物理列名/SQL
    assert "serial_number" not in hint
    assert contract.classify_exec_failure("reference to column is ambiguous")[0] == "ambiguous_column"


def test_classify_exec_failure_hint_is_actionable_and_leak_free():
    raw = '(1064, You have an error in your SQL syntax near ' \
          '"SELECT \\"geo.country\\" FROM prd-cn.logstore-rum" at host 10.0.0.9 user root)'
    category, hint = contract.classify_exec_failure(raw, "mysql")
    assert category == "sql_dialect"
    assert "重试不会好" in hint and "方言" in hint
    assert "目标源类型：mysql" in hint
    # 护栏 §7：对外文案不含主机/账号/物理表/原始语句
    for secret in ("10.0.0.9", "root", "logstore-rum", "prd-cn"):
        assert secret not in hint, secret


def test_sanitize_execute_reason_passes_db_type_and_keeps_declared_rejections():
    out = contract.sanitize_execute_reason("执行失败: (1064) syntax error", "execute", "sls")
    assert "方言" in out and "目标源类型：sls" in out
    # 非执行阶段的闸门声明式文案仍原样返回
    keep = "查询被行级策略拦截"
    assert contract.sanitize_execute_reason(keep, "rls", "mysql") == keep


def test_execute_sql_facade_classifies_before_masking(monkeypatch):
    """分类必须发生在门面里：原始异常一被换成通用文案，上层再怎么分类都分不出来。"""
    monkeypatch.setattr(facade, "lookup_db_type", lambda ds_id: "mysql")

    def fail(sql, datasource_id=None, user_context=None, workspace_id=0, timeout_sec=None):
        raise RuntimeError('(1064, You have an error in your SQL syntax near \'"\\"\\""...\')')

    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", fail)
    with pytest.raises(SemanticError) as ei:
        facade.execute_sql('SELECT 1 FROM "rum_event"', {"datasource_id": 7})
    err = ei.value
    assert err.code is ErrorCode.EXEC_FAILED
    assert err.detail.get("failure_category") == "sql_dialect"
    assert "方言" in err.message and "重试不会好" in err.message
    assert err.message != EXEC_FAIL_HINT, "确定性缺陷不得回抖动文案"
    assert "1064" not in err.message, "原始报错细节只进服务端日志（护栏 §7）"


def test_execute_sql_facade_connectivity_still_generic(monkeypatch):
    """真抖动（连不上）仍回通用文案 + 稍后重试，不得反向误导成"重写 SQL"。"""
    monkeypatch.setattr(facade, "lookup_db_type", lambda ds_id: "mysql")

    def fail(sql, datasource_id=None, user_context=None, workspace_id=0, timeout_sec=None):
        raise RuntimeError("(2003, Can't connect to MySQL server on '10.0.0.9')")

    monkeypatch.setattr("backend.core.query_executor.execute_query_with_permission", fail)
    with pytest.raises(SemanticError) as ei:
        facade.execute_sql("SELECT 1", {"datasource_id": 7})
    assert ei.value.detail.get("failure_category") == "connectivity"
    assert ei.value.message == EXEC_FAIL_HINT
    assert "10.0.0.9" not in ei.value.message
