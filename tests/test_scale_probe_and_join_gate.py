"""会话 1783069459386（AS100 设备性能分析）暴露的四类缺陷回归。

锁四件事（与用户 2026-12-15 拍板一致：**取数策略的依据是实时量级，不是元数据水位**）：

1. `probe_object_scale` 探量：走统一治理执行口（护栏 §1/§2）、只出聚合计数、
   输出不得含物理表/列名（护栏 §7）；数据集对象不可改写 → fail-loud 而非回 0；
   SLS 无时间谓词的全表计数不可信 → 不给 total。
2. 未收窄的跨对象 JOIN → 工具层回抛 `needs_probe`（现网两次各烧满 30s 读超时，
   且对外文案是"稍后重试"，模型用同一姿势重发）；带 `confirm_unbounded_join` 才放行。
3. JOIN 场景主表列必须带表限定（现网 `COUNT(DISTINCT serial_number)` 与 JOIN 侧
   同名列撞车 → MySQL 1052，31ms 即错被说成"数据源不可用"）；单表路径零变化。
4. 对象引用归一纳入 `display_name`（现网 `设备操作日志` 直接判"未绑定到任何物理表"，
   而绑定行其实 `status='active'`）。
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.eval.adapters.compile import _patched_resolver_catalog
from backend.eval.fixtures import demo_semantics as demo
from backend.modules.mind.execution.models import ExecutionContext
from backend.semantics import binding_resolver, planner
from backend.modules.mind.execution.sdk_tools import semantic_query as sq
from backend.semantics.models import SemanticQuery

JOIN_TABLES = ["t_case_records", "t_customer"]


def _ctx(user_id=1778154925):
    return ExecutionContext(
        user_id=user_id, username="admin", user_role="admin", workspace_id=301,
        datasource_id=1,
        extra={"site_code": "cn", "as_bot_key": "admin",
               "available_datasource_ids": [1],
               "secure_runtime": SimpleNamespace(
                   policy=SimpleNamespace(selection={}, as_bot={}), tool_tasks=set())})


def _plan(sql="SELECT 1", resolved_tables=None, provenance=None, warnings=None):
    return SimpleNamespace(
        sql=sql, warnings=list(warnings or []), dialect="mysql",
        resolved_tables=list(resolved_tables or []),
        provenance=provenance or {},
        guardrail=SimpleNamespace(query_mode="raw_source", size_class="small",
                                  allow_full_scan=True))


def _binding(object_key="scan_session"):
    return SimpleNamespace(
        object_key=object_key, model_id=1, datasource_id=1, datasource_name="prd-cn",
        column_map={}, physical_table="t_equipment_operation_shadow", dataset_ref="",
        db_type="mysql", bind_kind="primary",
        guardrail=SimpleNamespace(query_mode="raw_source", size_class="small",
                                  allow_full_scan=True))


# ── 1. `_join_unbounded_scan` 真值表（只看请求，不读元数据）────────────

def _q(**kw):
    base = {"object": "scan_session", "metrics": ["扫描会话数"]}
    base.update(kw)
    return SemanticQuery.model_validate(base)


def test_join_unbounded_scan_truth_table():
    b = demo.binding_for(1, "case")
    # 无任何收窄 → 判为未收窄
    assert planner._join_unbounded_scan(_q(object="case"), b) is True
    # 时间条件任一存在即算已收窄
    assert planner._join_unbounded_scan(_q(object="case", time_window="7d"), b) is False
    assert planner._join_unbounded_scan(_q(object="case", time_range="last_month"), b) is False
    assert planner._join_unbounded_scan(
        _q(object="case", time_start="2026-01-01", time_end="2026-02-01"), b) is False
    # 主对象自身维度的谓词算收窄
    assert planner._join_unbounded_scan(
        _q(object="case", filters=[{"dim": "就诊医院", "op": "eq", "value": "A"}]), b) is False
    # 限定到主对象自身（case.就诊医院）同样算收窄
    assert planner._join_unbounded_scan(
        _q(object="case", filters=[{"dim": "case.就诊医院", "op": "eq", "value": "A"}]), b) is False
    # 谓词全在 JOIN 右侧 → 不会减少主表扫描量，仍算未收窄（现网实证）
    assert planner._join_unbounded_scan(
        _q(object="case", filters=[{"dim": "客户.行业", "op": "eq", "value": "齿科"}]), b) is True


# ── 2. 工具层 needs_probe 门 ──────────────────────────────────────

def _stub_join(monkeypatch):
    monkeypatch.setattr(binding_resolver, "resolve_binding",
                        lambda *a, **k: (_binding(), []))
    from backend.modules.mind.execution import resource_guard
    monkeypatch.setattr(resource_guard, "validate_binding", lambda *a, **k: None)
    monkeypatch.setattr(planner, "plan", lambda q, b, **kw: _plan(
        sql="SELECT 1", resolved_tables=JOIN_TABLES))


def test_unnarrowed_cross_object_join_is_blocked_before_execution(monkeypatch):
    """未收窄的跨对象 JOIN 不得下发数据源，且必须给出探量动作（不是"稍后重试"）。"""
    called = []
    from backend.semantics import execute
    _stub_join(monkeypatch)
    monkeypatch.setattr(execute, "execute_plan",
                        lambda *a, **k: called.append(1))

    payload, is_err = asyncio.run(sq._execute_single(
        {"object": "scan_session", "metrics": ["扫描会话数"],
         "dimensions": ["Equipment.设备型号"], "datasource_id": 1}, _ctx()))

    assert is_err is True and not called, "拦下就必须真的没执行"
    assert payload["needs_probe"] is True
    assert payload["joined_objects"] == ["Equipment"]
    assert "probe_object_scale" in payload["hint"]
    assert "time_window" in payload["hint"]
    assert "confirm_unbounded_join" in payload["retry_with"]
    # 不得把这一步写成"未建模/数据源故障"
    for wrong in ("未绑定到任何物理表", "稍后重试", "连接"):
        assert wrong not in payload["error"], wrong


def test_probe_confirmation_lets_join_through(monkeypatch):
    """量级确认后显式带 confirm_unbounded_join=true → 放行（决策权在模型/用户，不在代码）。"""
    from backend.semantics import execute
    _stub_join(monkeypatch)
    monkeypatch.setattr(execute, "execute_plan", lambda *a, **k: SimpleNamespace(
        columns=[SimpleNamespace(name="扫描会话数")], rows=[(3,)], row_count=1,
        elapsed_ms=5, applied_rls=[], masked_columns=[]))
    from backend.modules.mind.execution.sdk_tools import context as sdk_context
    monkeypatch.setattr(sdk_context, "record_unattended_query", lambda *a, **k: None)

    payload, is_err = asyncio.run(sq._execute_single(
        {"object": "scan_session", "metrics": ["扫描会话数"],
         "dimensions": ["Equipment.设备型号"], "datasource_id": 1,
         "confirm_unbounded_join": True}, _ctx()))
    assert is_err is False, payload
    assert payload.get("needs_probe") is None


def test_dry_run_join_is_not_blocked(monkeypatch):
    """dry_run 不碰数据源，本就要拿编译形状，不得被探量门拦住。"""
    from backend.semantics import execute
    _stub_join(monkeypatch)
    reached = []
    monkeypatch.setattr(execute, "execute_plan", lambda *a, **k: reached.append(1) or SimpleNamespace(
        columns=[SimpleNamespace(name="扫描会话数")], rows=[(1,)], row_count=1,
        elapsed_ms=1, applied_rls=[], masked_columns=[]))
    from backend.modules.mind.execution.sdk_tools import context as sdk_context
    monkeypatch.setattr(sdk_context, "record_unattended_query", lambda *a, **k: None)

    payload, _is_err = asyncio.run(sq._execute_single(
        {"object": "scan_session", "metrics": ["扫描会话数"],
         "dimensions": ["Equipment.设备型号"], "datasource_id": 1,
         "dry_run": True}, _ctx()))
    assert not payload.get("needs_probe") and reached, "dry_run 不得走探量确认门"


# ── 3. JOIN 场景主表列带表限定 ────────────────────────────────────

def _demo_plan(intent: dict):
    q = SemanticQuery.model_validate(intent)
    binding = demo.binding_for(1, q.object)
    with _patched_resolver_catalog():
        return planner.plan(q, binding)


def test_join_plan_qualifies_main_table_columns():
    p = _demo_plan({"object": "case", "metrics": ["案例数量"],
                    "dimensions": ["就诊医院", "客户.行业"], "time_window": "7d",
                    "limit": 10})
    assert p.sql, p.warnings
    assert "LEFT JOIN t_customer AS t1" in p.sql
    # 主表列带物理表名限定（同名列不再歧义），JOIN 侧仍走别名
    assert "t_case_records." in p.sql, p.sql
    assert "t1." in p.sql


def test_single_table_plan_is_unchanged():
    """无 JOIN 时不得凭空加前缀（避免把存量 SQL 形状整体改掉）。"""
    p = _demo_plan({"object": "case", "metrics": ["案例数量"],
                    "dimensions": ["就诊医院"], "limit": 10})
    assert p.sql and "JOIN" not in p.sql
    assert "t_case_records." not in p.sql, p.sql


# ── 4. 探量构件与工具 ────────────────────────────────────────────

def test_build_scale_probe_mysql_total_and_buckets():
    spec = planner.build_scale_probe(demo.binding_for(1, "case"))
    assert spec["ok"] is True, spec
    assert "COUNT(*) AS total_rows" in spec["sql"]
    assert spec["buckets"] == ["7d", "30d", "90d"]
    assert all(f"last_{w}" in spec["sql"] for w in spec["buckets"])
    assert spec["total_reliable"] is True
    # 计数语句不带库名外的内部标识、只有一张表（探量不做 JOIN）
    assert spec["sql"].count("FROM") == 1


def test_build_scale_probe_refuses_dataset_object():
    """数据集对象不可改写为计数 → 显式说明并指路 query_dataset（不得回 0 冒充空表）。"""
    spec = planner.build_scale_probe(demo.binding_for(1, "funnel"))
    assert spec["ok"] is False and "query_dataset" in spec["reason"]


def test_build_scale_probe_sls_skips_unreliable_total():
    """SLS 无 `__time__` 谓词只扫默认窗（≈15 分钟），全表计数会把模型带反 → 不给 total。"""
    sls_binding = demo.binding_for(5, "funnel").model_copy(
        update={"bind_kind": "primary", "dataset_ref": "",
                "physical_table": "observability_rum"})
    spec = planner.build_scale_probe(sls_binding)
    if not spec["ok"]:      # 该源未登记时间维时按 fail-loud 返回，不得伪造 total
        assert spec["reason"]
    else:
        assert "total_rows" not in spec["sql"]
        assert spec["total_reliable"] is False


def _probe_env(monkeypatch, rows=None, boom=None):
    monkeypatch.setattr(binding_resolver, "resolve_binding",
                        lambda *a, **k: (_binding(), []))
    from backend.modules.mind.execution import resource_guard
    monkeypatch.setattr(resource_guard, "validate_binding", lambda *a, **k: None)
    monkeypatch.setattr(planner, "build_scale_probe", lambda b, *a, **k: {
        "ok": True, "sql": "SELECT COUNT(*) AS total_rows FROM stardb.t_x",
        "dialect": "mysql", "engine": "mysql", "time_dim": "会话日期",
        "buckets": ["7d"], "total_reliable": True, "reason": ""})
    import backend.core.governed_query as gq
    seen = {}

    def _exec(sql, ds_id, user_id, workspace_id, username, timeout_sec):
        seen.update(sql=sql, ds=ds_id, uid=user_id, timeout=timeout_sec)
        if boom:
            raise boom
        return {"columns": ["total_rows", "last_7d"],
                "rows": rows or [{"total_rows": 9_031_245, "last_7d": 12345}],
                "row_count": 1, "elapsed_ms": 880}

    monkeypatch.setattr(gq, "governed_execute", _exec)
    return seen


def test_probe_object_scale_goes_through_governed_entry(monkeypatch):
    """探量必须经统一治理执行口（护栏 §1），身份由服务端 ctx 注入（护栏 §2）。"""
    from backend.modules.mind.execution.sdk_tools import context as sdk_context
    monkeypatch.setattr(sdk_context, "get_execution_context", lambda: _ctx())
    seen = _probe_env(monkeypatch)

    out = json.loads(asyncio.run(sq.probe_object_scale(
        {"object": "scan_session"}))["content"][0]["text"])

    assert out["probed"] is True and out["total_rows"] == 9_031_245
    assert out["buckets"] == {"7d": 12345}
    assert seen["uid"] == 1778154925, "身份必须来自服务端上下文"
    from backend.common.db.datasource_db import DEFAULT_READ_TIMEOUT_SEC
    assert seen["timeout"] == min(sq._PROBE_TIMEOUT_SEC, int(DEFAULT_READ_TIMEOUT_SEC)), \
        "探量预算只能比取数缺省更短（只收紧不抬高，护栏 §5）"
    # 实测下界（2026-12-15，prd-cn）：9,155,280 行的会话表 count+3 个时间分桶真实跑 15.0s。
    # 预算低于此档 = 探量恰在它要解决的问题（大表）上必然超时，模型只能拿 query_timeout 去猜，
    # 相当于装了个用不上的闸门。上调同样受上一行约束（不得抬过取数天花板）。
    assert sq._PROBE_TIMEOUT_SEC >= 20, "探量预算必须覆盖实测大表耗时档位（理由见 _PROBE_TIMEOUT_SEC 注释）"
    # 护栏 §7：对外不出物理表名/内部 id
    for leak in ("t_equipment_operation_shadow", "stardb", "datasource_id"):
        assert leak not in json.dumps(out, ensure_ascii=False), leak
    # 量级 → 策略：9M 行必须给出"必须收窄"的档位
    assert "必须收窄" in out["strategy_guidance"] or "必然超时" in out["strategy_guidance"]


def test_probe_object_scale_reports_timeout_not_empty(monkeypatch):
    """探量失败必须带错因类别，不得退成"0 行/没数据"。"""
    from backend.modules.mind.execution.sdk_tools import context as sdk_context
    monkeypatch.setattr(sdk_context, "get_execution_context", lambda: _ctx())
    _probe_env(monkeypatch, boom=RuntimeError(
        "(2013, Lost connection to MySQL server during query (timed out))"))

    env = json.loads(asyncio.run(sq.probe_object_scale(
        {"object": "scan_session"}))["content"][0]["text"])

    assert env["probed"] is False and env["failure_category"] == "query_timeout"
    assert env.get("total_rows") is None
    assert "连计数都跑不完" in env["hint"]


def test_probe_tool_is_registered_and_keeps_registration_order():
    """新工具必须进注册链（否则任何 AS-BOT 都授权不到），且不得顶掉取数主路的位次。

    `run_semantic_query` 排首是契约依赖：`tests/test_site_scope.py` 按 SEM[0] 的
    description 锁「必须暴露 site 业务名」，探量插到首位会让那条护栏静默失效。
    """
    from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS

    names = [s["name"] for s in sq.TOOL_SPECS]
    assert names[0] == "run_semantic_query", names
    assert "probe_object_scale" in names
    assert "probe_object_scale" in TOOL_SERVER_TOOLS["semantic"][1], \
        "未登记进 TOOL_SERVER_TOOLS 会被 normalize_tools 判为未知工具，永远授权不到"
    assert sq.TOOL_SPECS[names.index("probe_object_scale")]["handler"] is sq.probe_object_scale


# ── 5. 对象引用归一纳入 display_name ───────────────────────────────

class _FakeConn:
    def __init__(self, rows):
        self._rows = rows

    def cursor(self):
        outer = self

        class _C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                self._sql = sql

            def fetchall(self):
                return outer._rows
        return _C()


def _norm(object_key, rows, warnings=None):
    w = warnings if warnings is not None else []
    return binding_resolver._resolve_key_by_alias(
        _FakeConn(rows), object_key, 1, w), w


def test_display_name_is_a_legal_object_reference():
    """`设备操作日志` 只在 display_name 上登记（未写进 aliases）也必须能解到 key。"""
    rows = [{"object_key": "equipment_operation_log", "display_name": "设备操作日志",
             "aliases": "操作日志,设备日志"}]
    key, warns = _norm("设备操作日志", rows)
    assert key == "equipment_operation_log"
    assert not warns
    # 别名与 key 本身仍是合法入口
    assert _norm("操作日志", rows)[0] == "equipment_operation_log"
    assert _norm("equipment_operation_log", rows)[0] == "equipment_operation_log"


def test_display_name_collision_is_not_guessed():
    """同一名称命中多个对象 → 不归一、回抛候选（宁缺勿错，ontology-modeling §7）。"""
    rows = [{"object_key": "equipment_operation_log", "display_name": "设备操作日志",
             "aliases": ""},
            {"object_key": "cloud_es_equipment_operation_log", "display_name": "设备操作日志",
             "aliases": ""}]
    key, warns = _norm("设备操作日志", rows)
    assert key == "设备操作日志", "歧义不得猜"
    assert any("命中多个对象" in w for w in warns), warns


def test_no_hit_returns_ref_unchanged():
    rows = [{"object_key": "case", "display_name": "案例", "aliases": "订单案例"}]
    key, warns = _norm("设备", rows)
    assert key == "设备" and not warns
