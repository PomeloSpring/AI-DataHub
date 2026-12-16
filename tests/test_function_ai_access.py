"""功能项 AI 能力接入的回归门禁。

锁定四件事（对应 perm_link / function_tools / outbound_guard 的安全契约）：

1. **继承不静默**：角色缺权限码时功能动作进 unavailable 且带可读原因，绝不悄悄少注册。
2. **涉密不可抬**：代码层硬上界卡死，DB 把 ai_access 配成 write 也抬不上去。
3. **出站 fail-loud**：结果含敏感信息时拒绝下发并给出命中类别，不静默清空字段。
4. **两维度分区**：功能能力走角色权限码，数据工具（execute_sql 等）走 as_bot.tools，
   互不门控 —— 否则权限语义会与 enforcer/gates 打架。
"""
from types import SimpleNamespace

import pytest

from backend.core import perm_link
from backend.modules.mind.execution import function_tools, outbound_guard
from backend.modules.mind.execution import tool_policy as policies


# ── 夹具：一份"全权限"的角色授权 ───────────────────────────────────────────────

def _all_write_perms():
    return {
        spec["perm_code"]: {"ai_access": perm_link.AI_LEVEL_WRITE,
                            "label": spec["label"], "ai_note": ""}
        for spec in function_tools.FUNCTION_ACTION_SPECS.values()
    }


def _as_bot(tools=None):
    return {"as_bot_key": "test", "tools": tools if tools is not None else {}}


# ═══════════════════════════════════════════════════════════════════════════
# 1. 继承不静默
# ═══════════════════════════════════════════════════════════════════════════

def test_no_role_perms_registers_nothing_but_no_phantom_entry():
    """role_perms=None：不参与继承（非生产路径），不产生 unavailable 噪音条目。"""
    p = policies.compile_policy(_as_bot())
    assert not [t for t in p.allowed if t.startswith("mcp__datahub_functions__")]
    assert "__function_actions__" not in p.unavailable


def test_empty_role_perms_reports_every_action_with_reason():
    """角色无权限码：每个功能动作都要出现在 unavailable 里并给出可读原因。"""
    p = policies.compile_policy(_as_bot(), role_perms={})
    denied = {k: v for k, v in p.unavailable.items() if k.startswith("mcp__datahub_functions__")}
    assert set(denied) == {function_tools.qualified_tool_name(a)
                           for a in function_tools.FUNCTION_ACTION_SPECS}
    assert all(reason and "未授予" in reason for reason in denied.values())
    assert not p.function_names


def test_manifest_exposes_unavailable_reasons_to_user():
    """unavailable 必须能透传到 manifest（前端/会话能力面板要显示原因）。"""
    p = policies.compile_policy(_as_bot(), role_perms={})
    listed = {t["name"] for t in p.manifest()["unavailable_tools"]}
    assert function_tools.qualified_tool_name("report.list") in listed


def test_role_perms_inherit_function_tools():
    """角色有码 → 功能工具自动进入 allowed（AS-BOT 不用再勾一次）。"""
    p = policies.compile_policy(_as_bot(), role_perms=_all_write_perms())
    assert function_tools.qualified_tool_name("report.list") in p.allowed
    assert "list_reports" in p.function_names
    assert function_tools.qualified_tool_name("report.list") not in p.unavailable


def test_as_bot_subtraction_only_removes():
    """AS-BOT 仅做减法：disabled 关掉的动作不再注册，且给出原因。"""
    perms = _all_write_perms()
    p = policies.compile_policy(
        _as_bot({"functions": {"disabled": ["report.list"]}}), role_perms=perms)
    assert function_tools.qualified_tool_name("report.list") not in p.allowed
    assert "list_reports" not in p.function_names
    assert "已关闭" in p.unavailable[function_tools.qualified_tool_name("report.list")]
    # 其余动作不受影响
    assert function_tools.qualified_tool_name("dataset.list") in p.allowed


def test_invalid_functions_config_rejected():
    """减法开关写错形态要报错，不能默默忽略。"""
    with pytest.raises(ValueError):
        policies.compile_policy(_as_bot({"functions": ["report.list"]}), role_perms={})


# ═══════════════════════════════════════════════════════════════════════════
# 2. 涉密不可抬（配置不可覆盖）
# ═══════════════════════════════════════════════════════════════════════════

def test_secret_none_perm_cannot_be_raised_by_config():
    """涉密项即便配成 write，有效级别仍是 none。"""
    assert perm_link.cap_level("datasource:manage", "write") == perm_link.AI_LEVEL_NONE
    assert perm_link.cap_level("user:manage", "write") == perm_link.AI_LEVEL_NONE
    assert perm_link.cap_level("rls:read", "read") == perm_link.AI_LEVEL_NONE
    assert perm_link.cap_level("prompt:manage", "write") == perm_link.AI_LEVEL_NONE


def test_secret_readonly_perm_forbids_all_writes():
    """上限 read 的涉密项：禁止一切写。"""
    assert perm_link.cap_level("datasource:read", "write") == perm_link.AI_LEVEL_READ
    assert perm_link.cap_level("sensitive:read", "write") == perm_link.AI_LEVEL_READ


def test_effective_level_reports_capping_reason():
    """被硬上界压下来时必须给出原因（不能让人以为改了就生效）。"""
    level, reason = perm_link.effective_level("datasource:manage", "write", "输出含连接凭据")
    assert level == perm_link.AI_LEVEL_NONE
    assert "涉密边界收窄" in reason and "输出含连接凭据" in reason


def test_secret_action_blocked_even_with_write_config():
    """涉密动作即使角色有码 + 配 write，也被代码层硬上界卡死。

    用合成 spec 直接验证两条硬边界：
      * SECRET_BOUND_NONE_PERMS 上的动作 —— 连只读都不给（根本不进工具面）；
      * SECRET_BOUND_READ_ONLY_PERMS 上的动作 —— 只能只读，写被拒。
    """
    specs = {
        "ds.config": {"perm_code": "datasource:manage", "label": "配置数据源", "read_only": False},
        "ds.list": {"perm_code": "datasource:read", "label": "查看数据源", "read_only": True},
        "ds.write": {"perm_code": "datasource:read", "label": "改数据源", "read_only": False},
    }
    perms = {c: {"ai_access": perm_link.AI_LEVEL_WRITE, "label": c, "ai_note": ""}
             for c in ("datasource:manage", "datasource:read")}
    allowed, denied, _codes = perm_link.resolve_function_actions(specs, perms)

    # none 硬上界：连只读都不给
    assert "ds.config" not in allowed
    assert "涉密边界收窄" in denied["ds.config"]
    # read 硬上界：只读可用，写被拒
    assert allowed["ds.list"] == perm_link.AI_LEVEL_READ
    assert "ds.write" not in allowed
    # 原因要能解释给用户：点明它是写动作、当前只有只读、且被涉密边界收窄
    assert "写操作" in denied["ds.write"]
    assert "只读可见" in denied["ds.write"] and "收窄" in denied["ds.write"]


def test_registered_actions_stay_within_secret_bounds():
    """真实注册表里的动作配 write 后不得越出各自 perm 的硬上界。"""
    perms = {spec["perm_code"]: {"ai_access": perm_link.AI_LEVEL_WRITE,
                                  "label": spec["label"], "ai_note": ""}
             for spec in function_tools.FUNCTION_ACTION_SPECS.values()}
    allowed, _denied, _codes = perm_link.resolve_function_actions(
        function_tools.FUNCTION_ACTION_SPECS, perms)
    for action, level in allowed.items():
        perm = function_tools.FUNCTION_ACTION_SPECS[action]["perm_code"]
        assert level == perm_link.cap_level(perm, perm_link.AI_LEVEL_WRITE), action
        # 涉密只读上限的 perm 上，绝不允许出现写动作
        if perm_link.cap_level(perm, perm_link.AI_LEVEL_WRITE) != perm_link.AI_LEVEL_WRITE:
            assert function_tools.FUNCTION_ACTION_SPECS[action]["read_only"], action


def test_write_action_rejected_when_level_is_read():
    """写动作在 read 级别下必须被拒，且原因可读。"""
    perms = {"report:manage": {"ai_access": perm_link.AI_LEVEL_READ,
                               "label": "管理报告", "ai_note": ""}}
    allowed, denied, _codes = perm_link.resolve_function_actions(
        function_tools.FUNCTION_ACTION_SPECS, perms)
    assert "report.generate" not in allowed
    assert "写操作" in denied["report.generate"]


def test_invalid_ai_level_raises_not_falls_back():
    """级别取值非法要抛错，不静默回落成 none。"""
    with pytest.raises(ValueError):
        perm_link.normalize_level("allow_all")


# ═══════════════════════════════════════════════════════════════════════════
# 3. 出站 fail-loud
# ═══════════════════════════════════════════════════════════════════════════

def _tool_result(text):
    return {"content": [{"type": "text", "text": text}]}


@pytest.mark.parametrize("text,expected", [
    ('{"host":"47.103.50.8","port":611}', "sensitive_field"),
    # 基础设施键（完整键名）仍拦：数据源 host/内网地址不得随工具结果下发
    ('{"ip":"47.103.50.8","endpoint":"http://10.0.0.7:8123"}', "sensitive_field"),
    ('{"password":"abc"}', "sensitive_field"),
    ('{"datasource_id": 5}', "sensitive_field"),
    ("jdbc:mysql://47.103.50.8:611/adh2", "connection_string"),
    ("mysql://user:pass@db/x", "credential_in_url"),
    ("SELECT * FROM adh_reports", "generated_sql"),
    ("physical_table = adh_reports", "legacy_leak"),
    # 报错栈只拦能反推服务端/依赖库结构的那些（见下方沙箱堆栈放行用例）
    ('Traceback (most recent call last):\n  File "/srv/adh/backend/modules/x.py", line 12, in f',
     "error_stack"),
    ('Traceback (most recent call last):\n  File "/usr/lib/python3.11/site-packages/pymysql/cursors.py",'
     ' line 148, in execute', "error_stack"),
    # 驱动原始报错天然带物理列/表名（历史缺陷：catalog 旧列名报错直接下发 LLM）
    ('(1054, "Unknown column \'metric_name\' in \'field list\'")', "raw_db_error"),
    ('''pymysql.err.ProgrammingError: (1146, "Table 'adh2.adh_orders' doesn't exist")''',
     "raw_db_error"),
    ("ORA-00904: \"FOO\": invalid identifier", "raw_db_error"),
])
def test_outbound_guard_detects_leaks(text, expected):
    assert expected in outbound_guard.find_sensitive_hits(text)


@pytest.mark.parametrize("text", [
    '{"报表标题":"季度分析","生成时间":"2026-10-03 14:30:00","浏览次数":12}',
    '{"任务名称":"日报","执行周期表达式":"0 8 * * *","上次状态":"success"}',
    "created_at: 2026-10-03T14:30:00, run_count: 5",
    "pass_rate 98.5% total_rows 1000",
    "select the best option from the list of candidates",
    # 可操作业务提示不得被判敏感（否则模型拿不到“先做元数据同步”这类下一步）
    "数据源 prd-cn 无有效表元数据，请先执行元数据同步",
    "The selected dataset doesn't exist; pick another one",
    # 业务敏感列（客户端 IP）不被出站层误杀：能不能下发由 adh_sensitive_fields 裁决
    '{"rows":[{"客户端IP":"47.103.50.8","页面浏览量":20}]}',
    '{"rows":[{"客户端IP":"20***"}]}',
    # 模型在会话沙箱里跑自己写的脚本报错，是自纠错信号而非配置面泄露：
    # 2026-11-25 会话 c1a3b8a3 事故（读落盘文件失败 → FileNotFoundError 被整条拒发）
    '{"stdout":"","stderr":"ls: cannot access x\\nTraceback (most recent call last):\\n'
    '  File \\"<stdin>\\", line 2, in <module>\\nFileNotFoundError: [Errno 2]"}',
    'Traceback (most recent call last):\n  File "/workspace/gen_case_html.py", line 93, in <module>\n'
    'ValueError: unsupported format character',
    'Traceback (most recent call last):\n  File "<string>", line 3\nFileNotFoundError: x',
])
def test_outbound_guard_no_false_positive_on_normal_output(text):
    """时间戳/散文不能被误杀，否则正常取数结果全被判失败。"""
    assert outbound_guard.find_sensitive_hits(text) == []


def test_business_ip_is_governed_by_data_permission_not_egress_regex():
    """业务敏感列的裁决权在数据权限，出站层不得 hardcode 内容形态规则（护栏 §7）。

    历史缺陷：`ipv4_literal` 裸 IPv4 正则 + 裸 `ip` 键名判定叠加，使已建模的
    「客户端IP」维度无论怎么配 mask 都整体拒发，而管理员在「敏感数据」页
    查不到任何配置依据（代码常量不是规则）。两侧同时锁定，防回归：
    """
    # 1) 值形态规则清单里不得重现业务数据内容正则（IPv4 字面量/手机号/邮箱）
    assert "ipv4_literal" not in {label for label, _ in outbound_guard._VALUE_RES}
    assert outbound_guard.find_sensitive_hits("47.103.50.8") == []
    assert outbound_guard.find_sensitive_hits("13800138000") == []
    # 2) 中文业务维度标签不得被当成内部键 `ip`（词边界是 Unicode 口径）
    assert outbound_guard.find_sensitive_hits('{"客户端IP":"47.103.50.8"}') == []
    # 3) 但基础设施键仍必须拦（放宽不得越界到配置面泄露）
    assert "sensitive_field" in outbound_guard.find_sensitive_hits('{"ip":"47.103.50.8"}')
    # 4) 业务列的 block/mask 真值源仍是 enforcer 的敏感基线（注入查询 SQL）
    import inspect

    from backend.core import enforcer
    baseline_src = inspect.getsource(enforcer.PermissionEnforcer._get_sensitive_policies)
    assert "adh_sensitive_fields" in baseline_src


def test_outbound_guard_fails_loud_with_category_not_silent_strip():
    """命中必须拒发并说明类别，不许把字段悄悄删掉再返回部分结果。"""
    leaked = _tool_result('{"name":"ds1","password":"s3cret"}')
    result = outbound_guard.assert_no_sensitive(leaked, "test_tool")
    assert result["isError"] is True
    body = result["content"][0]["text"]
    assert "sensitive_field" in body            # 类别可诊断
    assert "s3cret" not in body                 # 原文不回显
    assert "已拒绝" in body


def test_outbound_guard_passes_clean_result_untouched():
    clean = _tool_result('{"name":"ds1","db_type":"mysql"}')
    assert outbound_guard.assert_no_sensitive(clean, "test_tool") is clean


# ═══════════════════════════════════════════════════════════════════════════
# 4. 两维度分区
# ═══════════════════════════════════════════════════════════════════════════

def test_data_tools_not_gated_by_menu_perms():
    """数据工具（execute_sql 等）不受菜单权限码门控 —— 它们走 as_bot.tools.mcp。"""
    p = policies.compile_policy(_as_bot({"mcp": {"query": ["execute_sql"]}}), role_perms={})
    assert "mcp__datahub_query__execute_sql" in p.allowed
    # 同时功能能力因无权限码被拒，两者互不影响
    assert function_tools.qualified_tool_name("report.list") not in p.allowed


def test_function_tools_not_selectable_via_as_bot_tools():
    """功能工具不得通过 as_bot.tools.mcp 勾选 —— 那会绕过角色权限继承。"""
    with pytest.raises(ValueError):
        policies.compile_policy(
            _as_bot({"mcp": {"functions": ["list_reports"]}}), role_perms={})


def test_function_actions_cannot_carry_datasource_id():
    """功能动作入参不得要求 LLM 传 datasource_id（守 §7 黑盒 / §2 不猜 id）。"""
    for action, spec in function_tools.FUNCTION_ACTION_SPECS.items():
        props = (spec.get("schema") or {}).get("properties") or {}
        assert "datasource_id" not in props, f"{action} 的入参暴露了 datasource_id"
        assert "datasource_id" not in (spec.get("schema") or {}).get("required", []), action


# ═══════════════════════════════════════════════════════════════════════════
# 5. 只读视图不泄密（静态列白名单）
# ═══════════════════════════════════════════════════════════════════════════

def test_safe_views_never_select_star():
    """所有功能 handler 的 SQL 必须是显式列白名单，绝不 SELECT *。"""
    import inspect
    import re
    for action, spec in function_tools.FUNCTION_ACTION_SPECS.items():
        src = inspect.getsource(spec["handler"])
        assert not re.search(r"SELECT\s+\*", src, re.I), f"{action} 用了 SELECT *"


def test_scheduled_task_view_excludes_webhook_secrets():
    """调度任务视图不得查 webhook_token / webhook_secret / last_error / task_config。"""
    import inspect
    src = inspect.getsource(function_tools._list_scheduled_tasks)
    for forbidden in ("webhook_token", "webhook_secret", "last_error", "task_config"):
        assert forbidden not in src, f"scheduled_task.list 泄露了 {forbidden}"


def test_report_view_excludes_content_and_share_tokens():
    import inspect
    src = inspect.getsource(function_tools._list_reports)
    for forbidden in ("content", "access_token", "share_token_hash",
                      "security_context", "evidence_summary", "analysis_source"):
        assert forbidden not in src, f"report.list 泄露了 {forbidden}"


def test_quality_check_result_projects_away_physical_table(monkeypatch):
    """质量检核结果要投影掉 target_table（物理表名）与采样。"""
    from backend.modules.mind.execution import function_tools as ft

    monkeypatch.setattr(ft, "_identity",
                        lambda: {"user_id": 1, "workspace_id": 1, "role": "admin"})
    monkeypatch.setattr(ft, "_select", lambda *a, **k: [{
        "id": 7, "workspace_id": 1, "rule_name": "非空校验", "rule_type": "not_null",
        "rule_config": {}, "target_table": "secret_table", "target_column": "c", "severity": "high"}])

    import backend.modules.gov.services.quality_engine as qe
    monkeypatch.setattr(qe, "execute_single_rule", lambda *a, **k: {
        "rule_name": "非空校验", "rule_type": "not_null", "target_table": "secret_table",
        "passed": True, "total_rows": 10, "failed_rows": 0, "pass_rate": 100.0,
        "execution": {"user_id": 1}, "detail_samples": [{"c": 1}], "elapsed_ms": 5,
        "check_time": "2026-10-03 00:00:00"})

    out = ft._run_quality_check({"rule_id": 7})
    body = out["content"][0]["text"]
    assert out.get("isError") is not True
    assert "secret_table" not in body
    assert "detail_samples" not in body and "execution" not in body
    assert "pass_rate" in body


# ═══════════════════════════════════════════════════════════════════════════
# 6. resolve_policy 必传 role_perms（防功能能力静默消失）
# ═══════════════════════════════════════════════════════════════════════════

def test_resolve_policy_always_supplies_role_perms(monkeypatch):
    """生产路径必须把角色权限与菜单门控事实传进 compile_policy，否则功能能力会静默消失。"""
    captured = {}
    real_compile = policies.compile_policy

    def fake_compile(as_bot, ceiling=None, role_perms=None, menu_gates=None):
        captured["role_perms"] = role_perms
        captured["menu_gates"] = menu_gates
        return real_compile(as_bot, ceiling, role_perms={}, menu_gates=None)

    monkeypatch.setattr(policies, "compile_policy", fake_compile)
    monkeypatch.setattr("backend.common.auth.resolve_execution_owner",
                        lambda *a, **k: {"role": "admin", "username": "u"})
    from backend.modules.mind.execution import as_bots
    monkeypatch.setattr(as_bots, "resolve_as_bots",
                        lambda *a, **k: [{"as_bot_key": "a", "tools": {}, "mcp_server_ids": [],
                                         "models": []}])
    monkeypatch.setattr(as_bots, "default_as_bot", lambda bots: bots[0] if bots else None)

    import backend.core.role_service as rs
    monkeypatch.setattr(rs.role_service, "get_user_role_ai_perms",
                        lambda *a, **k: {"report:read": {"ai_access": "read", "label": "x", "ai_note": ""}})
    monkeypatch.setattr(rs.role_service, "get_menu_ai_gates",
                        lambda *a, **k: {"data:datasets": {"label": "数据集",
                                                           "perm_code": "dataset:read",
                                                           "ai_access": "read", "is_active": True}})

    ctx = SimpleNamespace(user_id=1, workspace_id=0, user_role="", username="",
                          extra={"as_bot_key": ""})
    policies.resolve_policy(ctx, ceiling=None)
    assert captured["role_perms"] is not None, "resolve_policy 必须传 role_perms"
    assert "report:read" in captured["role_perms"]
    assert captured["menu_gates"], (
        "resolve_policy 必须传菜单门控事实 —— 缺了等于悄悄关掉第二道裁剪"
        "（菜单不可见的用户仍可经 AI 操作该菜单功能）")


# ═══════════════════════════════════════════════════════════════════════════
# 7. 注册表 ↔ DB 双侧一致（需真实元数据库；不可用则跳过，不假绿）
# ═══════════════════════════════════════════════════════════════════════════

def _db_conn():
    try:
        import pymysql
        import os
        env = {}
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "backend", ".env")
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
        return pymysql.connect(
            host=env["METADATA_DB_HOST"], port=int(env["METADATA_DB_PORT"]),
            user=env["METADATA_DB_USER"], password=env["METADATA_DB_PASSWORD"],
            database=env["METADATA_DB_DATABASE"], charset="utf8mb4", autocommit=True)
    except Exception:  # noqa: BLE001
        return None


def test_registry_matches_db_ai_action_keys():
    """DB 的 ai_action_key 与 FUNCTION_ACTION_SPECS 必须一一对应，perm_code 也要对得上。

    ai_action_key 与 api_pattern/api_method 同口径：一个权限点可挂多个功能动作（逗号分隔，
    如 report:manage 同时挂 report.generate 与 report.save），展开后逐项比对。
    """
    conn = _db_conn()
    if conn is None:
        pytest.skip("元数据库不可用，跳过双侧一致性断言")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT ai_action_key, perm_code FROM adh_perm_registry "
                        "WHERE ai_action_key <> ''")
            rows = cur.fetchall()
    finally:
        conn.close()

    db: dict[str, str] = {}
    for raw_key, code in rows:
        for action in str(raw_key).split(","):
            action = action.strip()
            if action:
                db[action] = code

    specs = function_tools.FUNCTION_ACTION_SPECS
    assert set(db) == set(specs), (
        f"DB 有注册表无: {sorted(set(db) - set(specs))}; "
        f"注册表有 DB 无: {sorted(set(specs) - set(db))}")
    mismatch = {k: (db[k], specs[k]["perm_code"]) for k in db if db[k] != specs[k]["perm_code"]}
    assert not mismatch, f"perm_code 不一致: {mismatch}"


def test_knowledge_proposal_mirrors_db_and_takes_stricter_level():
    """`knowledge_proposal.create` 的 DB 镜像 + 级别取更严者。

    为什么在全局集合一致性之外再单锁一条：这条动作的语义是「只提议、不直写资产」，
    一旦被人改成 `read_only=True` 或调到 read 级别，Chat 里就多出一个“看起来能改
    知识库”的假动作；反过来若只靠只读级别也拦不住写 —— 两种错都得在此拦下。
    """
    spec = function_tools.FUNCTION_ACTION_SPECS["knowledge_proposal.create"]
    assert spec["perm_code"] == "knowledge:manage"
    assert spec["read_only"] is False, "提议会落库，它不是读动作"

    conn = _db_conn()
    if conn is None:
        pytest.skip("元数据库不可用，跳过 DB 镜像断言")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT ai_access, ai_action_key FROM adh_perm_registry "
                        "WHERE perm_code='knowledge:manage'")
            row = cur.fetchone()
    finally:
        conn.close()
    assert row, "knowledge:manage 未登记，提议工具在角色页会无从归类"
    db_level, raw_keys = row[0], str(row[1] or "")
    keys = {k.strip() for k in raw_keys.split(",") if k.strip()}
    assert "knowledge_proposal.create" in keys, (
        f"DB ai_action_key 未镜像该动作（现为 {raw_keys!r}）—— 角色页会把它显示成"
        "「配了级别但无消费方」的空开关")

    # 级别取更严者：DB 配 write 也抬不过涉密硬上界；write 才放行这个写动作
    effective = perm_link.cap_level("knowledge:manage", db_level)
    for configured in ("none", "read", "write"):
        allowed, denied, _codes = perm_link.resolve_function_actions(
            {"knowledge_proposal.create": spec},
            {"knowledge:manage": {"ai_access": configured, "label": "知识管理",
                                 "ai_note": ""}})
        capped = perm_link.cap_level("knowledge:manage", configured)
        if capped == perm_link.AI_LEVEL_WRITE:
            assert allowed == {"knowledge_proposal.create": perm_link.AI_LEVEL_WRITE}
        else:
            assert not allowed, f"级别 {configured} 不该放行写动作"
            reason = denied["knowledge_proposal.create"]
            if capped == perm_link.AI_LEVEL_NONE:
                assert "未开放给 AI" in reason
            else:
                assert "是写操作" in reason and "只读" in reason
    assert effective in perm_link.AI_LEVELS


def test_db_levels_respect_secret_bounds():
    """DB 里的 ai_access 不得高于代码层硬上界（否则配置就是误导）。"""
    conn = _db_conn()
    if conn is None:
        pytest.skip("元数据库不可用，跳过级别上界断言")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT perm_code, ai_access FROM adh_perm_registry")
            rows = cur.fetchall()
    finally:
        conn.close()
    over = [(code, level) for code, level in rows
            if perm_link.cap_level(code, level) != perm_link.normalize_level(level)]
    assert not over, f"以下权限点的 DB 级别高于涉密硬上界: {over}"


# 数据工程域（同步 / DAG / UDF / 定时物化）：AI 零接入（data-sync-engineering §2）。
# 四道门缺一即违规：不进功能工具、不作为 AI 动作裁决码、代码层 cap 恒 none、通道如实标 none。
DATA_ENGINEERING_PERMS = (
    "sync:read", "sync:manage", "sync:execute", "sync-logs:read",
    "dag:read", "dag:manage", "udf:read", "udf:manage",
)


def test_data_engineering_perms_are_never_ai_callable():
    """数据工程域的有效级别必为 none（配置抬不上去），且不得被广告成已接入。"""
    for code in DATA_ENGINEERING_PERMS:
        # 无论 DB 配成什么（含 write / read / 空），有效级别恒为 none
        for configured in (perm_link.AI_LEVEL_WRITE, perm_link.AI_LEVEL_READ, "", None):
            assert perm_link.cap_level(code, configured) == perm_link.AI_LEVEL_NONE, (code, configured)
        # 无消费方：不得出现在按码把关清单里（进了就是"勾了能生效"的空承诺）
        assert code not in perm_link.PERM_GATED_ACTION_PERMS, code
        # 通道如实标 none，角色页才能标注"不接 AI"
        assert perm_link.ai_channel(code, "") == perm_link.AI_CHANNEL_NONE, code


def test_data_engineering_perms_not_registered_as_function_tools():
    """数据工程域不得登记为 AI 功能工具（作业影响面是一批下游，LLM 无从核验对错）。"""
    offenders = [f"{action}->{spec.get('perm_code')}"
                 for action, spec in function_tools.FUNCTION_ACTION_SPECS.items()
                 if str(spec.get("perm_code") or "") in DATA_ENGINEERING_PERMS]
    assert not offenders, f"数据工程域不得登记为 AI 功能工具: {offenders}"


# ═══════════════════════════════════════════════════════════════════════════
# 8. 接入通道（级别配置到底有没有消费方）
# ═══════════════════════════════════════════════════════════════════════════
#
# 背景：角色页的「AI 可调用级别」只有两类消费方 —— FUNCTION_ACTION_SPECS 登记的功能
# 工具（`resolve_function_actions` 据此注册），以及执行期 `require_write_perm` 按码把关。
# 历史缺陷是把后者误标成「未接 AI」（管理员以为配了没用，去改本来生效的配置），
# 以及让零消费方的码挂着可选下拉框（选了以为开通，实际什么也没发生 —— 空承诺）。


def _perm_codes_gated_in_code() -> set:
    """扫出代码里所有 `require_write_perm` / `check_write_perm` 调用点的 perm_code 字面量。

    两种形参形态都要覆盖（早期只扫三参形式，漏掉 `_require_write_perm(code, label)`
    封装，导致 ontology:create/activate/import 被当成未接入）：
      * `require_write_perm(user_id, workspace_id, "code", label)` → 第 3 个位置参；
      * `check_write_perm(role_perms, "code", label)` → 第 2 个；
      * 本模块外封装 `_require_write_perm("code", label)` → 第 1 个。
    """
    import ast
    import os as _os
    root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    found: set = set()
    for base, dirs, files in _os.walk(_os.path.join(root, "backend")):
        if "__pycache__" in base:
            continue
        for name in files:
            if not name.endswith(".py"):
                continue
            path = _os.path.join(base, name)
            tree = ast.parse(open(path, encoding="utf-8").read(), path)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                fname = fn.id if isinstance(fn, ast.Name) else (
                    fn.attr if isinstance(fn, ast.Attribute) else "")
                if fname.lstrip("_") not in ("require_write_perm", "check_write_perm"):
                    continue
                idx = 0 if (isinstance(fn, ast.Name) and fn.id.startswith("_")) else (
                    2 if fname.lstrip("_") == "require_write_perm" else 1)
                args = node.args
                if len(args) > idx and isinstance(args[idx], ast.Constant) \
                        and isinstance(args[idx].value, str):
                    found.add(args[idx].value)
    return found


def test_perm_gated_action_perms_match_call_sites():
    """PERM_GATED_ACTION_PERMS 必须与代码调用点一致（漂移守卫）。

    少登记 = 真实生效的码被标成「未接入」（误导管理员）；
    多登记 = 把没有把关点的码广告成已接入（空承诺）。两个方向都算缺陷。
    """
    sites = _perm_codes_gated_in_code()
    declared = set(perm_link.PERM_GATED_ACTION_PERMS)
    assert sites == declared, (
        f"代码有把关点但清单未登记: {sorted(sites - declared)}; "
        f"清单登记了但代码无把关点: {sorted(declared - sites)}")


def test_ai_channel_precedence_and_none():
    """通道判定：已登记功能工具优先，其次执行期按码把关，两者都无 = none。"""
    assert perm_link.ai_channel("report:read", "report.list") == perm_link.AI_CHANNEL_FUNCTION_ACTION
    # 双通道码（article:manage 既挂 content_* 动作又有把关点）以工具登记为准
    assert perm_link.ai_channel("article:manage", "content_draft.create") == perm_link.AI_CHANNEL_FUNCTION_ACTION
    # 故意不登记 ai_action_key 但执行期真把关的码不得被当成未接入
    for code in ("ontology:save", "ontology:create", "ontology:activate",
                 "ontology:import", "dashboard:manage", "scheduled:manage"):
        assert perm_link.ai_channel(code, "") == perm_link.AI_CHANNEL_PERM_GATE, code
    assert perm_link.ai_channel("quality-review:read", "") == perm_link.AI_CHANNEL_NONE
    # vis:manage 自 2026-12-15 起已补执行期把关（save_vis_component → require_write_perm），
    # 必须被判成 perm_gate 而不是 none —— 否则角色页把它误报成“未接 AI”。
    assert perm_link.ai_channel("vis:manage", "  ") == perm_link.AI_CHANNEL_PERM_GATE
    # 空白 ai_action_key 不得被当成已登记功能动作
    assert perm_link.ai_channel("vis:read", "  ") == perm_link.AI_CHANNEL_NONE


def test_action_spec_perm_codes_are_declared():
    """每个已登记功能动作必须绑一个非空 perm_code。

    perm_code 为空的动作在 ``resolve_function_actions`` 里永远命中
    “角色未授予”→ 工具注册了却永远不可用，且角色页无从归类（既不是
    function_action 也不是 perm_gate）—— 静默死工具，比不登记更坑。
    """
    empty = sorted(k for k, s in function_tools.FUNCTION_ACTION_SPECS.items()
                   if not (s.get("perm_code") or "").strip())
    assert not empty, f"以下功能动作未声明 perm_code（注册了也永远不可用）: {empty}"


# 当前“配了级别但无消费方”的已声明缺口：新增码必须走登记（补投影或补把关点），
# 不得默默多一个选了不生效的开关（no-silent-degradation §1）。
# 收敛方向：要么在 FUNCTION_ACTION_SPECS 补安全投影，要么把 ai_access 改回 none。
# 2026-11-28 已收敛一批 write 级空承诺 → 钉回 none 并移出本清单（迁移
# perm_wide_pattern_narrow_migration.sql）：catalog:manage / dataset:query / graph:manage /
# kb:manage / playground:execute / quality-review:manage / quality-rules:manage /
# report-template:manage / scheduled:execute / standard:manage / tags:manage /
# task-monitor:manage / workspace:manage。确需开放：同批补
# PERM_GATED_ACTION_PERMS 登记或 FUNCTION_ACTION_SPECS 安全投影并配用例，再显式抬级。
# 2026-12-15：vis:manage 走的就是这条路（save_vis_component 补 require_write_perm +
# 登记 PERM_GATED_ACTION_PERMS + 迁移抬权限点与菜单域到 write），已不再是缺口。
KNOWN_NO_CHANNEL_PERMS = frozenset({
    "asbot:use", "asset:read", "audit:read", "catalog:read", "chat:use",
    "glossary:read", "graph:read", "kbdoc:read",
    "knowledge:manage", "knowledge:read", "lineage:read", "metrics:manage", "metrics:read",
    "model:read", "monitor:read", "observability:read", "ontology:read",
    "playground:read", "quality-review:read",
    "quality-rules:read", "report-template:read",
    "sensitive:read", "standard:read", "sync-logs:read", "sync:execute",
    "sync:manage", "sync:read", "vis:read",
    "workspace:read",
})


def test_no_channel_ai_levels_are_declared_gap():
    """无消费方却配了级别的码必须是已声明缺口（防新增空承诺）。"""
    conn = _db_conn()
    if conn is None:
        pytest.skip("元数据库不可用，跳过缺口清单断言")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT perm_code, ai_access, ai_action_key FROM adh_perm_registry "
                        "WHERE is_active=1")
            rows = cur.fetchall()
    finally:
        conn.close()

    gap = {str(r[0]) for r in rows
           if perm_link.ai_channel(str(r[0]), str(r[2] or "")) == perm_link.AI_CHANNEL_NONE
           and perm_link.normalize_level(r[1]) != perm_link.AI_LEVEL_NONE}
    fresh = gap - KNOWN_NO_CHANNEL_PERMS
    assert not fresh, (
        f"新出现的「配了 AI 级别但无消费方」权限码: {sorted(fresh)} —— "
        f"要么在 function_tools.FUNCTION_ACTION_SPECS 登记安全投影并回填 ai_action_key，"
        f"要么把 ai_access 改回 none；不得留一个选了不生效的开关。")


# ═══════════════════════════════════════════════════════════════════════════
# 9. 惰性接入（功能清单按需下发，不常驻模型上下文）
# ═══════════════════════════════════════════════════════════════════════════
#
# 三条契约：
#   ① 只注册 list/run 两个壳，动作 schema 不再逐个进上下文（17 份 = 每轮白付 token）；
#   ② 清单与派发复用既有裁决（policy.function_names / 逐动作 check_tool），壳不是新裁决点；
#   ③ 本会话没有任何功能能力时连壳也不注册（不留“调了只会报错”的空入口）。


def _payload(result):
    import json
    return json.loads(result["content"][0]["text"])


def test_shell_tools_registered_only_when_actions_exist():
    """有功能能力才注册壳；动作精确名仍留在 allowed 里。"""
    shells = {function_tools.qualified_shell_name(n)
              for n in function_tools.shell_tool_names()}
    assert len(shells) == 2
    p = policies.compile_policy(_as_bot(), role_perms=_all_write_perms())
    assert shells <= set(p.allowed)
    # 逐动作授权不因改壳而削弱：run 内部 check_tool 裁的就是这个精确名
    assert function_tools.qualified_tool_name("report.list") in p.allowed
    empty = policies.compile_policy(_as_bot(), role_perms={})
    assert not (shells & set(empty.allowed)), "无功能能力时不得注册壳（空入口）"


def test_build_function_server_registers_shells_not_actions(monkeypatch):
    """server 里只有两个壳工具（且注册名是壳的精确名）；tool_names 空 → 不建 server。"""
    from backend.modules.mind.execution.sdk_tools import compat
    registered = []
    monkeypatch.setattr(compat, "make_server",
                        lambda backend, name, tools: {"name": name, "tools": tools})

    def fake_make_tool(backend, n, d, s, h, annotations=None, qualified_name=""):
        registered.append({"name": n, "qualified_name": qualified_name})
        return {"name": n}

    monkeypatch.setattr(compat, "make_tool", fake_make_tool)
    cfg = function_tools.build_function_server("qoder", tool_names=["list_reports"])
    assert cfg
    assert sorted(r["name"] for r in registered) == sorted(function_tools.shell_tool_names())
    # 注册名必须是壳的精确名（check_tool 按名裁决，写错就是全部拒）
    for r in registered:
        assert r["qualified_name"] == function_tools.qualified_shell_name(r["name"])
    assert function_tools.build_function_server("qoder", tool_names=[]) is None
    with pytest.raises(ValueError):
        function_tools.build_function_server("qoder", tool_names=["不存在的工具"])


def test_list_platform_functions_filters_by_role(monkeypatch):
    """清单只列本角色可用的功能，并带上不可用原因（与能力面板同一份数据）。"""
    policy = SimpleNamespace(
        function_names=("list_reports",),
        unavailable={function_tools.qualified_tool_name("dataset.list"):
                     "角色未授予「dataset:read」权限，功能「查看数据集」不可用"})
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, policy))
    data = _payload(function_tools._list_platform_functions({}))
    assert [f["function"] for f in data["functions"]] == ["list_reports"]
    item = data["functions"][0]
    assert item["read_only"] is True and item["label"]
    # 默认名表不带用途描述（它是预算里最大单项），要描述只能显式取详
    assert "description" not in item
    assert "limit" in item["params"]
    assert data["unavailable"][0]["function"] == "list_datasets"
    assert "未授予" in data["unavailable"][0]["reason"]
    # 不凭记忆猜：返回体必须自带调用方式说明
    assert function_tools.INVOKE_TOOL in data["how_to_call"]


def test_list_platform_functions_without_trusted_session_fails_loud(monkeypatch):
    """拿不到可信会话时报错，不静默返回空清单（会被当成“没功能”）。"""
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, None))
    res = function_tools._list_platform_functions({})
    assert res.get("isError") and "身份" in _payload(res)["error"]


def test_run_platform_function_dispatches_with_per_action_authorization(monkeypatch):
    """派发按**动作精确名**裁决并透传参数 —— 壳不得成为放宽口径的新裁决点。"""
    from backend.modules.mind.execution import resource_guard, tool_policy
    from backend.modules.mind.execution.sdk_tools import context as ctx_mod
    seen = {}
    monkeypatch.setattr(tool_policy, "check_tool",
                        lambda ctx, name: seen.setdefault("names", []).append(name))
    monkeypatch.setattr(resource_guard, "validate_tool_resources",
                        lambda ctx, name, args: dict(args, _injected=1))
    monkeypatch.setattr(ctx_mod, "get_execution_context",
                        lambda: SimpleNamespace(user_id=7, workspace_id=3))
    called = {}

    def fake_handler(args):
        called.update(args)
        return function_tools._text({"ok": True})

    monkeypatch.setitem(function_tools.FUNCTION_ACTION_SPECS["report.list"],
                        "handler", fake_handler)
    res = function_tools._run_platform_function(
        {"function": "list_reports", "arguments": {"limit": 5}})
    assert seen["names"] == [function_tools.qualified_tool_name("report.list")]
    assert called == {"limit": 5, "_injected": 1}
    assert _payload(res) == {"ok": True}


def test_run_platform_function_denies_unauthorized_with_reason(monkeypatch):
    """权限/资源拒绝：透传真因并补上业务功能名，不得换成“联系管理员”兼底文案。"""
    from backend.modules.mind.execution import tool_policy
    from backend.modules.mind.execution.sdk_tools import context as ctx_mod

    def deny(ctx, name):
        raise PermissionError("当前 AS-BOT 未授权该工具")

    monkeypatch.setattr(tool_policy, "check_tool", deny)
    monkeypatch.setattr(ctx_mod, "get_execution_context",
                        lambda: SimpleNamespace(user_id=7, workspace_id=3))
    res = function_tools._run_platform_function({"function": "list_datasets", "arguments": {}})
    assert res.get("isError")
    text = _payload(res)["error"]
    assert "查看数据集" in text and "未授权" in text


def test_run_platform_function_rejects_unknown_name_without_dispatch(monkeypatch):
    """未知功能名当场拒并指回清单，不进入任何裁决与 handler（防猜功能名）。"""
    from backend.modules.mind.execution import tool_policy

    def boom(ctx, name):
        raise AssertionError("未知功能不得走到裁决环节")

    monkeypatch.setattr(tool_policy, "check_tool", boom)
    for bad in ({"function": "list_secrets"}, {"arguments": {"limit": 1}},
                {"function": "list_reports", "arguments": "not-a-dict"}):
        res = function_tools._run_platform_function(bad)
        assert res.get("isError"), bad
        assert function_tools.DISCOVER_TOOL in _payload(res)["error"], bad


# ═══════════════════════════════════════════════════════════════════════════
# 5. 菜单功能权限裁剪（第二道裁剪：可见性 + 域上界）
# ═══════════════════════════════════════════════════════════════════════════

def _specs(read_only=True, perm_code="report:read"):
    return {"report.list": {"perm_code": perm_code, "read_only": read_only, "label": "查看报告"}}


def _grant(perm_code="report:read", level=perm_link.AI_LEVEL_WRITE, menu_key="system:reports"):
    """带 menu_key 的角色授权 —— 菜单门控必须读 grant.menu_key，缺了视为无菜单约束。"""
    return {perm_code: {"ai_access": level, "label": "查看报告", "ai_note": "",
                        "menu_key": menu_key}}


def _gates(ai_access="write", is_active=1, perm_code="report:read", menu_key="system:reports"):
    return {menu_key: {"label": "报告中心", "perm_code": perm_code,
                       "ai_access": ai_access, "is_active": is_active}}


def test_menu_gates_none_means_explicitly_no_menu_clipping():
    """menu_gates=None = 本次显式不参与菜单裁剪（仅存量单测用），不得被当成「菜单不可见」。"""
    allowed, denied, codes = perm_link.resolve_function_actions(
        _specs(), _grant(), menu_gates=None)
    assert allowed == {"report.list": perm_link.AI_LEVEL_WRITE}
    assert not denied and not codes


def test_menu_gate_missing_menu_row_fails_closed():
    """权限点声明的菜单在登记表里查不到 → fail-closed 拒，不当成「无菜单约束」放行。"""
    allowed, denied, codes = perm_link.resolve_function_actions(
        _specs(), _grant(menu_key="ghost:menu"), menu_gates={})
    assert not allowed
    assert codes["report.list"] == perm_link.MENU_GATE_NOT_FOUND
    assert "未登记" in denied["report.list"]


def test_menu_gate_inactive_menu_denies_with_reason():
    """菜单停用（入口不在导航）→ 该域功能不对 AI 开放，原因要能解释给用户。"""
    allowed, denied, codes = perm_link.resolve_function_actions(
        _specs(), _grant(), menu_gates=_gates(is_active=0))
    assert not allowed
    assert codes["report.list"] == perm_link.MENU_GATE_INACTIVE
    assert "已停用" in denied["report.list"]


def test_menu_gate_visibility_uses_union_not_only_primary_code():
    """一菜单多码：只持归属该菜单的非主码也算看得见（与角色页下发 menus 同一口径）。"""
    role_perms = {"article:review": {"ai_access": perm_link.AI_LEVEL_READ, "label": "审核",
                                     "ai_note": "", "menu_key": "system:reports"}}
    allowed, denied, codes = perm_link.resolve_function_actions(
        _specs(perm_code="article:review"), role_perms,
        menu_gates=_gates(perm_code="report:read"))
    assert allowed == {"report.list": perm_link.AI_LEVEL_READ}, (denied, codes)


def test_menu_gate_visibility_supports_module_wildcard():
    """角色持 module:* 通配时，菜单主码同样算持有（与 roles.py 同一口径）。"""
    role_perms = _grant()
    role_perms["report:*"] = {"ai_access": perm_link.AI_LEVEL_READ, "label": "",
                              "ai_note": "", "menu_key": ""}
    allowed, denied, codes = perm_link.resolve_function_actions(
        _specs(), role_perms, menu_gates=_gates(perm_code="report:manage"))
    assert allowed == {"report.list": perm_link.AI_LEVEL_WRITE}, (denied, codes)


def test_menu_gate_not_visible_when_role_holds_neither_code():
    """既不持主码也不持归属码 → 界面看不到的功能 AI 不代为操作。

    直接测 menu_gate：resolve_function_actions 里 grant 自身就归属该菜单，②归属反查
    必然命中，NOT_VISIBLE 在那条路径上不可达；这里把 role_perms 换成不含归属码的
    事实，锁的是可见性判定本身（主码 + 归属反查两条都不命中即拒）。
    """
    code, reason, cap = perm_link.menu_gate(
        "report:read",
        {"ai_access": perm_link.AI_LEVEL_WRITE, "label": "查看报告", "ai_note": "",
         "menu_key": "system:reports"},
        {"other:code": {"ai_access": perm_link.AI_LEVEL_READ, "menu_key": "system:other"}},
        _gates(perm_code="report:manage"))
    assert code == perm_link.MENU_GATE_NOT_VISIBLE
    assert cap == ""
    assert "界面看不到" in reason


def test_menu_gate_ai_none_denies_whole_domain():
    """菜单所在域 ai_access=none → 该域功能一律不对 AI 开放（权限点配成 write 也不抬）。"""
    allowed, denied, codes = perm_link.resolve_function_actions(
        _specs(), _grant(), menu_gates=_gates(ai_access="none"))
    assert not allowed
    assert codes["report.list"] == perm_link.MENU_GATE_AI_NONE


def test_menu_gate_level_cap_narrows_read_action_without_hiding_it():
    """菜单只开放到 read：只读动作收窄到 read 仍可用（不能因为菜单严就整条消失）。"""
    allowed, denied, codes = perm_link.resolve_function_actions(
        _specs(read_only=True), _grant(), menu_gates=_gates(ai_access="read"))
    assert allowed == {"report.list": perm_link.AI_LEVEL_READ}, (denied, codes)


def test_menu_gate_level_cap_blocks_write_action_with_menu_code():
    """菜单只开放到 read：写动作显式拒并标 menu_ai_level（与「角色无码」区分开）。"""
    allowed, denied, codes = perm_link.resolve_function_actions(
        _specs(read_only=False), _grant(), menu_gates=_gates(ai_access="read"))
    assert not allowed
    assert codes["report.list"] == perm_link.MENU_GATE_AI_LEVEL
    assert "写操作" in denied["report.list"] and "报告中心" in denied["report.list"]


def test_menu_gate_codes_reach_policy_unavailable_codes():
    """原因码必须透传到 ToolPolicy，模型/前端才能区分「谁裁的」，不靠文案匹配。"""
    p = policies.compile_policy(_as_bot(), role_perms=_grant(),
                                menu_gates=_gates(is_active=0))
    name = function_tools.qualified_tool_name("report.list")
    assert name not in p.allowed
    assert p.unavailable_codes[name] == perm_link.MENU_GATE_INACTIVE


def test_write_perm_check_respects_menu_gate():
    """写动作直执行把关同样吃菜单门控：菜单不可见 / 域未开放到 write 一律拒。"""
    ok, why = perm_link.check_write_perm(
        _grant(), "report:read", "生成报告", menu_gates=_gates(ai_access="read"))
    assert not ok and "写操作" in why
    ok, why = perm_link.check_write_perm(
        _grant(), "report:read", "生成报告", menu_gates=_gates(is_active=0))
    assert not ok and "已停用" in why
    ok, why = perm_link.check_write_perm(
        _grant(), "report:read", "生成报告", menu_gates=_gates(ai_access="write"))
    assert ok and not why


# ═══════════════════════════════════════════════════════════════════════════
# 6. run 壳入参严格校验（未知参数 / 必填 / 枚举 / 类型一律显式拒，不静默忽略）
# ═══════════════════════════════════════════════════════════════════════════

def _no_dispatch(monkeypatch):
    """把裁决与资源校验都换成「走到就算错」，证明坏入参在校验阶段就被拦下。"""
    from backend.modules.mind.execution import resource_guard, tool_policy

    def boom(*a, **kw):
        raise AssertionError("入参未通过校验时不得进入裁决/派发")

    monkeypatch.setattr(tool_policy, "check_tool", boom)
    monkeypatch.setattr(resource_guard, "validate_tool_resources", boom)


def test_run_rejects_unknown_argument_instead_of_ignoring(monkeypatch):
    """未知参数必须拒收：静默忽略会让模型以为传了生效（no-silent-degradation §1）。"""
    _no_dispatch(monkeypatch)
    res = function_tools._run_platform_function(
        {"function": "list_reports", "arguments": {"limit": 5, "page_size": 10}})
    assert res.get("isError")
    body = _payload(res)
    assert body["code"] == "INVALID_FUNCTION_ARGUMENTS"
    assert "page_size" in body["error"] and "不接受参数" in body["error"]


def test_run_rejects_missing_required_argument(monkeypatch):
    """缺必填项当场拒（与 P2 capability_runtime 的 jsonschema 校验同口径）。"""
    _no_dispatch(monkeypatch)
    res = function_tools._run_platform_function(
        {"function": "generate_report", "arguments": {}})
    assert res.get("isError")
    body = _payload(res)
    assert body["code"] == "INVALID_FUNCTION_ARGUMENTS"
    assert "title" in body["error"] and "缺少必填参数" in body["error"]


def test_run_rejects_enum_out_of_range(monkeypatch):
    """枚举越界拒收并回可选值，不静默当默认值处理。"""
    _no_dispatch(monkeypatch)
    res = function_tools._run_platform_function(
        {"function": "list_content_articles", "arguments": {"status": "published_or_not"}})
    assert res.get("isError")
    body = _payload(res)
    assert body["code"] == "INVALID_FUNCTION_ARGUMENTS"
    assert "不在可选值内" in body["error"] and "published" in body["error"]


def test_run_rejects_wrong_type(monkeypatch):
    """非数字字符串 / bool 都不能当整数：handler 用 int()/bool() 会静默改义。"""
    _no_dispatch(monkeypatch)
    for bad in ("abc", True, ["5"]):
        res = function_tools._run_platform_function(
            {"function": "list_reports", "arguments": {"limit": bad}})
        assert res.get("isError"), bad
        assert "类型不对" in _payload(res)["error"], bad


def test_run_accepts_numeric_string_for_integer_param(monkeypatch):
    """数值型接受数字字符串（handler 一律 int()/float()），不得误拒合法入参。"""
    from backend.modules.mind.execution import resource_guard, tool_policy
    from backend.modules.mind.execution.sdk_tools import context as ctx_mod
    monkeypatch.setattr(tool_policy, "check_tool", lambda ctx, name: None)
    monkeypatch.setattr(resource_guard, "validate_tool_resources",
                        lambda ctx, name, args: dict(args))
    monkeypatch.setattr(ctx_mod, "get_execution_context",
                        lambda: SimpleNamespace(user_id=7, workspace_id=3))
    called = {}
    monkeypatch.setitem(function_tools.FUNCTION_ACTION_SPECS["report.list"], "handler",
                        lambda args: called.update(args) or function_tools._text({"ok": True}))
    res = function_tools._run_platform_function(
        {"function": "list_reports", "arguments": {"limit": "5"}})
    assert not res.get("isError"), _payload(res)
    assert called == {"limit": "5"}


def test_run_rejects_identity_fields_before_schema_check(monkeypatch):
    """身份字段优先于参数校验：伪造执行身份先拒，不进 schema 判定也不派发。"""
    _no_dispatch(monkeypatch)
    res = function_tools._run_platform_function(
        {"function": "list_reports", "arguments": {"user_id": 1, "bogus": 2}})
    assert res.get("isError")
    assert "身份" in _payload(res)["error"]


# ═══════════════════════════════════════════════════════════════════════════
# 7. list 壳：原因码 / 分页三件套 / 预算超限显式报错
# ═══════════════════════════════════════════════════════════════════════════

def test_list_exposes_reason_code_per_unavailable_item(monkeypatch):
    """unavailable 逐项带 reason_code 与 perm_code，模型/前端不靠文案匹配猜「谁裁的」。"""
    name = function_tools.qualified_tool_name("dataset.list")
    policy = SimpleNamespace(
        function_names=(),
        unavailable={name: "角色未获得菜单「数据集」的入口，界面看不到的功能 AI 不代为操作"},
        unavailable_codes={name: perm_link.MENU_GATE_NOT_VISIBLE})
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, policy))
    data = _payload(function_tools._list_platform_functions({}))
    item = data["unavailable"][0]
    assert item["function"] == "list_datasets"
    assert item["reason_code"] == perm_link.MENU_GATE_NOT_VISIBLE
    assert item["perm_code"] == "dataset:read"


def _full_policy():
    names = tuple(s["tool_name"] for s in function_tools.FUNCTION_ACTION_SPECS.values())
    return SimpleNamespace(function_names=names, unavailable={}, unavailable_codes={},
                           resolved_inputs={"role_perms": {}, "menu_gates": {}})


def test_list_pagination_reports_true_total_and_next_offset(monkeypatch):
    """分页三件套：total 是不受 limit 影响的真总数，truncated 时给 next_offset。"""
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, _full_policy()))
    total = len(function_tools.FUNCTION_ACTION_SPECS)
    full = _payload(function_tools._list_platform_functions({}))
    assert full["total"] == total and full["truncated"] is False
    assert "next_offset" not in full

    page = _payload(function_tools._list_platform_functions({"limit": 3}))
    assert page["total"] == total, "total 不得随 limit 变小（否则模型会去数返回条数）"
    assert page["returned"] == 3 and page["limit"] == 3 and page["offset"] == 0
    assert page["truncated"] is True and page["next_offset"] == 3

    nxt = _payload(function_tools._list_platform_functions({"limit": 3, "offset": 3}))
    assert nxt["offset"] == 3 and nxt["returned"] == 3
    assert [f["function"] for f in nxt["functions"]] != [f["function"] for f in page["functions"]]


def test_list_detail_over_budget_fails_loud_with_way_out(monkeypatch):
    """detail=true 的全量实测超下发预算 → 显式报错并指路，绝不静默截断成半份清单。"""
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, _full_policy()))
    res = function_tools._list_platform_functions({"detail": True})
    assert res.get("isError")
    body = _payload(res)
    assert body["code"] == "TOOL_OUTPUT_BUDGET_EXCEEDED"
    assert body["truncated"] is True
    assert body["max_chars"] == function_tools.MAX_FUNCTION_RESULT_CHARS
    assert "detail=false" in body["error"] or "domain" in body["error"]


def test_list_default_shape_stays_within_budget(monkeypatch):
    """默认形状（detail=false）必须落在预算内 —— 否则加了闸门等于把清单永久拒发 。"""
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, _full_policy()))
    res = function_tools._list_platform_functions({})
    assert not res.get("isError"), _payload(res)
    assert function_tools._compact_len(_payload(res)) <= function_tools.MAX_FUNCTION_RESULT_CHARS


def test_list_default_shape_drops_descriptions_and_detail_restores_them(monkeypatch):
    """默认只给名表（无 description），detail=true 才补上描述与权限依据 —— 两侧都要有锁。

    预算只 15,000 字，而 43 个动作的描述就占 5,136 字；不拿掉它，任何域再加动作都会
    把整份清单顶成拒发（模型连“有哪些功能”都拿不到）。同时默认必须仍带 params 值域，
    否则模型只能猜值、被显式拒收后白耗一轮。
    """
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, _full_policy()))
    slim = _payload(function_tools._list_platform_functions({}))
    assert slim["functions"], "默认名表不得为空"
    assert all("description" not in it for it in slim["functions"]), \
        "默认形状不应下发逐项描述（超预算的根因）"
    assert all(it["params"] is not None and "required" in it for it in slim["functions"])
    assert "detail=true" in slim["how_to_call"], "去描述必须在调用指引里指路怎么取详"

    full = _payload(function_tools._list_platform_functions(
        {"detail": True, "domain": slim["functions"][0]["domain"]}))
    by_name = {it["function"]: it for it in full["functions"]}
    sample = by_name[slim["functions"][0]["function"]]
    assert sample["description"], "detail=true 必须回补描述"
    assert sample["action_key"] and sample["perm_code"] and "menu" in sample


def test_list_marks_basis_error_when_facts_missing(monkeypatch):
    """取不到角色权限码/菜单登记事实时显式标注 basis_error，不编造依据也不装作已按权限裁剪。"""
    policy = SimpleNamespace(function_names=("list_reports",), unavailable={}, unavailable_codes={})
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, policy))
    data = _payload(function_tools._list_platform_functions({}))
    assert data.get("basis_error")


# ═══════════════════════════════════════════════════════════════════════════
# 8. 补齐的 6 个只读能力：注册、权限码与能力域
# ═══════════════════════════════════════════════════════════════════════════

def test_new_read_actions_registered_with_domain_and_perm():
    """补齐的 6 个只读能力必须在注册表里带权限码、read_only 标记与真实能力域。"""
    from backend.modules.mind.execution.capability_contracts import action_domain
    expected = {
        "report_template.list": "report-template:read",
        "quality_result.list": "quality:read",
        "data_standard.list": "standard:read",
        "vis_component.list": "vis:read",
        "saved_query.list": "playground:read",
        "dashboard_design.list": "dashboard:read",
    }
    for key, code in expected.items():
        spec = function_tools.FUNCTION_ACTION_SPECS[key]
        assert spec["perm_code"] == code, key
        assert spec["read_only"] is True, key
        assert action_domain(key) != "general", f"{key} 未归能力域（会落进兜底域）"
        assert spec["tool_name"] and spec["label"] and spec["description"], key


def test_every_function_action_is_mapped_to_a_real_domain(monkeypatch):
    """全量断言：任何动作都不得落进兜底域 general，清单 note 也必须逐域解释。

    域是模型“先按域缩小选择面”的唯一入口（见 _ACTION_DOMAINS 注释）：前缀漏登记不会报错，
    只会静默把一批能力送到兜底域，而 note 里又没列那个域名——实际后果就是新加的整批动作
    第一跳就不会被选中（2026-12-16 新增 scenario.* 六个动作就是这么落进 general 的，
    固定样本抽查当时仍然绿）。所以这里扫全部，不抽查。
    """
    from backend.modules.mind.execution.capability_contracts import action_domain

    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, _full_policy()))
    unmapped = {k: action_domain(k) for k in function_tools.FUNCTION_ACTION_SPECS
                if action_domain(k) == "general"}
    assert not unmapped, f"未归能力域（会落进兜底域、按域选工具时选不到）: {sorted(unmapped)}"
    # note 必须逐域解释，否则模型拿到一个陌生域名只能猜
    note = str(_payload(function_tools._list_platform_functions({"domain": "__none__"}))
               .get("note") or "")
    for domain in sorted({action_domain(k) for k in function_tools.FUNCTION_ACTION_SPECS}):
        assert f"{domain}=" in note, f"清单 note 未解释域 {domain}，模型无从按域筛"


def test_prompt_rules_tell_lazy_flow():
    """提示词只教“先取清单再调用”，不再写死具体功能名清单。"""
    from backend.modules.mind.execution import prompt_composer as pc
    rules = pc.FUNCTION_ACTION_RULES
    assert function_tools.DISCOVER_TOOL in rules
    assert function_tools.INVOKE_TOOL in rules
    for spec in function_tools.FUNCTION_ACTION_SPECS.values():
        assert spec["tool_name"] not in rules, spec["tool_name"]


def test_prompt_lists_shells_not_action_names():
    """「实际工具权限」只列可调的壳，不列动作名（列了就是给模型一批调不了的入口）。

    不可用动作同样不逐条枚举（低权角色会刷出十几行），原因随清单返回。
    """
    from backend.modules.mind.execution.prompt_composer import compose_system_prompt
    p = policies.compile_policy(_as_bot(), role_perms={
        "report:read": {"ai_access": "read", "label": "查看报告", "ai_note": ""}})
    caps = p.manifest()
    prompt = compose_system_prompt(p.as_bot, [], username="u", user_role="viewer", capabilities=caps)
    assert function_tools.qualified_shell_name(function_tools.DISCOVER_TOOL) in prompt
    assert function_tools.qualified_tool_name("report.list") not in prompt
    # 被拒的动作也不得在提示词里逐条报“未启用”（它本来就不是可直接调的工具）
    assert function_tools.qualified_tool_name("dataset.list") not in prompt
    denied = {t["name"] for t in caps["unavailable_tools"]}
    assert function_tools.qualified_tool_name("dataset.list") in denied, "面板仍要逐条看到不可用原因"


# ═══════════════════════════════════════════════════════════════════════════
# 5. 下发结果必须过出站守卫（键名撞黑名单 = 整条拒发）
# ═══════════════════════════════════════════════════════════════════════════
# 守卫判定**只看完整键名、不看值**，撞名即拒**整条**工具结果（不是剥字段）。
# 2026-12-11 事故：清单顶层字段曾叫 `authorization`（正在 SENSITIVE_OUTPUT_KEYS
# 里）→ 整条清单被拒发，用户侧表现为“取不到平台功能清单”。历史同型：RAG 侧
# `provenance` 撞名让知识问答只会道歉。
# 纪律：本节用例**真跑守卫**（find_sensitive_hits），不靠“列字段清单自证干净”
# —— 只断言 JSON 结构查不出键名撞车。


def _guard_hits(result):
    return outbound_guard.find_sensitive_hits(result["content"][0]["text"])


@pytest.mark.parametrize("args", [
    {},                                # 默认全量
    {"detail": True},                  # 超预算的显式报错信封
    {"domain": "data"},
    {"limit": 3},
    {"offset": 5},
    {"domain": "data", "limit": 2},
])
def test_list_every_shape_passes_outbound_guard(monkeypatch, args):
    """清单的每种形状都必须能下发（改字段名修的，不给守卫加白名单）。"""
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, _full_policy()))
    result = function_tools._list_platform_functions(args)
    assert _guard_hits(result) == [], f"清单形状 {args} 撞出站守卫"


def test_list_envelope_keys_avoid_guard_blacklist(monkeypatch):
    """信封字段名不得与黑名单撞名（防后人把 access_basis 改回 authorization）。"""
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, _full_policy()))
    payload = _payload(function_tools._list_platform_functions({}))
    clash = [k for k in payload if k in outbound_guard.SENSITIVE_OUTPUT_KEYS]
    assert clash == [], f"信封字段名撞守卫黑名单：{clash}"
    assert "access_basis" in payload, "权限依据段仍要在（只是改名）"


def test_list_unavailable_entries_pass_outbound_guard(monkeypatch):
    """被裁条目（reason/reason_code/action_key/perm_code/menu）同样要能下发。

    用**真实** compile_policy 产出的拒因文案，不手写一份“看起来干净”的。
    """
    p = policies.compile_policy(_as_bot(), role_perms={
        "report:read": {"ai_access": "read", "label": "查看报告", "ai_note": ""}})
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, p))
    result = function_tools._list_platform_functions({})
    payload = _payload(result)
    assert len(payload["unavailable"]) > 1, "夹具要真产生被裁条目"
    assert _guard_hits(result) == []


def test_list_degraded_annotations_pass_guard_and_hide_exception_text(monkeypatch):
    """两个降级标注都要能下发，且**异常原文不得进结果**。

    DB/解析类异常的文案会带库表名甚至 SQL，拼进下发结果会被守卫整条拒发
    （护栏 §7：原始细节仅进服务端日志）。对外只留异常类型名，仍可诊断。
    """
    def boom():
        raise RuntimeError("select id from adh2.adh_ontology_objects where 1=1")

    # action_context_index 是 list 壳内部从 capability_contracts import 的，
    # patch 源模块才生效（函数内 import 每次调用都重新取属性）。
    from backend.modules.mind.execution import capability_contracts
    monkeypatch.setattr(capability_contracts, "action_context_index", boom)
    pol = SimpleNamespace(function_names=(), unavailable={}, unavailable_codes={},
                          resolved_inputs={"role_perms": None, "menu_gates": None})
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, pol))
    result = function_tools._list_platform_functions({})
    text = result["content"][0]["text"]
    payload = _payload(result)
    assert payload.get("context_error") and payload.get("basis_error"), "降级必须显式标注"
    assert "adh_ontology_objects" not in text, "异常原文（含库表名/SQL）不得下发"
    assert "RuntimeError" in payload["context_error"], "保留异常类型名，仍可诊断"
    assert _guard_hits(result) == []


def test_run_error_envelopes_pass_outbound_guard(monkeypatch):
    """run 壳的每条拒收信封都要能下发（拒因文案不得带内部标识）。"""
    monkeypatch.setattr(function_tools, "_live_function_policy", lambda: (None, _full_policy()))
    for args in ({},                                   # 缺 function
                 {"function": "no_such_function"},     # 未知功能
                 {"function": "report.list", "arguments": []}):  # arguments 非对象
        result = function_tools._run_platform_function(args)
        assert _guard_hits(result) == [], f"run 拒收信封撞守卫：{args}"
