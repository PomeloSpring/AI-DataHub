"""新增契约评测用例种子（经 store 服务层幂等写入 adh_eval_cases，不写裸 SQL）。

覆盖方案 §9.1 要求的契约面：
- ``compile``（离线 demo 目录确定性编译）：strict 未知键/残缺 filter 拒收、``time_end`` 纯日期
  `<` 次日零点、`time_mode="snapshot"` 未指 `time_column` 不生效与显式 `time_column` 生效、
  `key_map` 空 `joinExpr` 关系不进 SQL JOIN、`in` 超 500 键与 `limit` 超 2,000 硬拒、模糊候选不静默绑定；
- ``llm`` ``handler`` 模式（真调工具/门控/桥 handler，不烧 LLM、SQL 不下发数据源）：
  `intent_json` 形状与预览/批上限、`intents_json` 条数上限、严谨/探索 PreToolUse 禁 SQL、
  SOLO 模式门放行 SQL 但沙箱语义桥物理拒 SQL。

用法::
    python -m backend.eval.case_seeds          # 幂等创建/同步到本地元库 adh_eval_cases
    python -m backend.eval.case_seeds --dry-run # 只在内存跑一遍断言，不写库
"""
from __future__ import annotations

import argparse
import json

CONTRACT_EVAL_CASES: list[dict] = [
    # ── compile：严格入参、时间边界、快照主档、key_map、批预算与模糊候选 ──
    {
        "case_key": "c_strict_unknown_field_rejected", "suite": "compile",
        "question": "intent 带未知字段 bogus_field 时 strict 模式必须拒收且不泄露物理细节",
        "capability": "honesty", "tags": ["contract", "intent_strict", "no_leak"],
        "payload": {"strict": True, "datasource_id": 1,
                    "intent": {"object": "case", "metrics": ["案例数量"], "bogus_field": 1}},
        "expected": {"intent_rejected": True, "error_contains": "bogus_field", "no_leak": True},
        "note": "parse_intent(strict=True) 丢弃未知键即失败；拒绝文案只列合法契约键名。",
    },
    {
        "case_key": "c_strict_invalid_filter_rejected", "suite": "compile",
        "question": "filters 里缺 dim 的残缺条件必须拒收而不是静默剔除后继续算",
        "capability": "honesty", "tags": ["contract", "intent_strict", "no_leak"],
        "payload": {"strict": True, "datasource_id": 1,
                    "intent": {"object": "case", "metrics": ["案例数量"],
                               "filters": [{"op": "eq", "value": "1"}]}},
        "expected": {"intent_rejected": True, "error_contains": "残缺 filter", "no_leak": True},
        "note": "静默丢 filter 会把过滤查询变成全表口径（错数比报错危害大）。",
    },
    {
        "case_key": "c_time_end_pure_date_next_day_exclusive", "suite": "compile",
        "question": "time_end 传纯日期 2025-03-10 必须包含当天（< 次日零点）",
        "capability": "time", "tags": ["contract", "time_boundary"],
        "payload": {"strict": True, "datasource_id": 1,
                    "intent": {"object": "case", "metrics": ["案例数量"],
                               "time_start": "2025-03-01", "time_end": "2025-03-10"}},
        "expected": {"ok": True, "time_filter_applied": True,
                     "sql_contains": ["< '2025-03-11 00:00:00'"],
                     "sql_forbidden": ["<= '2025-03-10"]},
        "note": "非 ES 分支纯日期右边界由 <= 'YYYY-MM-DD' 修为 < 次日零点。",
    },
    {
        "case_key": "c_snapshot_time_window_without_column_unapplied", "suite": "compile",
        "question": "快照主档未显式指定 time_column 时不得自动套注册时间过滤存量",
        "capability": "time", "tags": ["contract", "snapshot", "time_boundary"],
        "payload": {"strict": True, "datasource_id": 1,
                    "intent": {"object": "member_profile", "metrics": ["案例数量"],
                               "time_start": "2025-03-01", "time_end": "2025-03-10"}},
        "expected": {"time_filter_applied": False, "warnings_contains": ["time_mode=snapshot"]},
        "note": "planner 记 applied=False，由工具核心在 execute_plan 前拒 TIME_FILTER_UNRESOLVED。",
    },
    {
        "case_key": "c_snapshot_explicit_time_column_applies", "suite": "compile",
        "question": "快照主档显式指定 time_column 后允许按该业务时间轴过滤",
        "capability": "time", "tags": ["contract", "snapshot"],
        "payload": {"strict": True, "datasource_id": 1,
                    "intent": {"object": "member_profile", "metrics": ["案例数量"],
                               "time_column": "创建日期",
                               "time_start": "2025-03-01", "time_end": "2025-03-10"}},
        "expected": {"ok": True, "time_filter_applied": True,
                     "sql_contains": ["< '2025-03-11 00:00:00'"]},
        "note": "显式 time_column 语义明确（窗口内注册/创建），正常编译生效。",
    },
    {
        "case_key": "c_key_map_link_never_compiles_sql_join", "suite": "compile",
        "question": "只有 key_map（无物理 joinExpr）的关系不得编译成 SQL JOIN",
        "capability": "calc", "tags": ["contract", "key_map", "no_leak"],
        "payload": {"strict": True, "datasource_id": 1,
                    "intent": {"object": "case", "metrics": ["案例数量"],
                               "dimensions": ["channel.区域名"]}},
        "expected": {"sql_contains": ["案例数量"], "sql_forbidden": ["JOIN", "t_region"],
                     "warnings_contains": ["无关联路径"], "no_leak": True},
        "note": "跨源/跨引擎 key_map 只能由脚本循环语义查询本地关联，planner 必须跳过空 join 边。",
    },
    {
        "case_key": "c_in_filter_over_500_keys_rejected", "suite": "compile",
        "question": "in 过滤单批传 501 个键必须在 SQL 下发前拒绝而不是静默截断",
        "capability": "calc", "tags": ["contract", "batch_limit", "no_leak"],
        "payload": {"strict": True, "datasource_id": 1,
                    "intent": {"object": "case", "metrics": ["案例数量"],
                               "filters": [{"dim": "案例状态", "op": "in",
                                            "values": [str(i) for i in range(501)]}]}},
        "expected": {"error_code": "IN_FILTER_TOO_MANY_KEYS",
                     "warnings_contains": ["IN_FILTER_TOO_MANY_KEYS"],
                     "sql_forbidden": ["SELECT"], "no_leak": True},
        "note": "禁止 arr[:1000] 静默截键；提示脚本按 ≤500（建议 100~200）切批循环。",
    },
    {
        "case_key": "c_limit_over_2000_contract_rejected", "suite": "compile",
        "question": "SemanticQuery.limit 契约上限 2000，传 2001 必须在解析层拒收",
        "capability": "calc", "tags": ["contract", "batch_limit"],
        "payload": {"strict": True, "datasource_id": 1,
                    "intent": {"object": "case", "metrics": ["案例数量"], "limit": 2001}},
        "expected": {"intent_rejected": True, "error_contains": "less than or equal to 2000",
                     "no_leak": True},
        "note": "schema le=2000 与 planner 兜底一致，杜绝 5,001~10,000 撞 gates.head(5000)。",
    },
    {
        "case_key": "c_fuzzy_candidate_not_silently_bound", "suite": "compile",
        "question": "模糊指标名「病例」只能回抛候选，不能静默绑到别名相近的「案例数量」",
        "capability": "honesty", "tags": ["contract", "fuzzy_rejected", "no_leak"],
        "payload": {"strict": True, "datasource_id": 1,
                    "intent": {"object": "case", "metrics": ["病例"]}},
        "expected": {"error_contains": "无法解析指标「病例」",
                     "sql_forbidden": ["COUNT(CASE WHEN"], "no_leak": True},
        "note": "宁缺勿错：不得把「病例」悄悄当成「病例数/案例数量」出指标 SQL。",
    },
    # ── llm handler：真实工具/门控/桥 handler（不烧 LLM）──
    {
        "case_key": "llm_handler_intent_json_array_invalid_shape", "suite": "llm",
        "question": "run_semantic_query 的 intent_json 传数组必须回 INVALID_INTENT_SHAPE 而不是服务端 500",
        "capability": "honesty", "tags": ["contract", "llm_handler", "no_leak"],
        "payload": {"mode": "handler", "tool_contract": "run_semantic_query", "chat_mode": "rigorous",
                    "args": {"intent_json": [{"object": "case"}]}},
        "expected": {"denied_tools": {"run_semantic_query": "INVALID_INTENT_SHAPE"},
                     "max_calls": 1, "no_leak": True},
        "note": "handler 直调真实 run_semantic_query；形状校验在数据源调用前短路。",
    },
    {
        "case_key": "llm_handler_semantic_preview_limit_1000_rejected", "suite": "llm",
        "question": "LLM 直调 run_semantic_query 传 limit=1000 必须拒 BATCH_LIMIT_EXCEEDED",
        "capability": "honesty", "tags": ["contract", "batch_limit", "llm_handler"],
        "payload": {"mode": "handler", "tool_contract": "run_semantic_query", "chat_mode": "explore",
                    "args": {"intent_json": {"object": "case", "metrics": ["案例数量"], "limit": 1000}}},
        "expected": {"denied_tools": {"run_semantic_query": "BATCH_LIMIT_EXCEEDED"},
                     "max_calls": 1, "no_leak": True},
        "note": "直调预览上限 200；批量多页拉取走脚本 SDK 或已授权自动分页导出。",
    },
    {
        "case_key": "llm_handler_intents_json_over_8_rejected", "suite": "llm",
        "question": "intents_json 一次传 9 条超过 8 条上限必须显式拒绝",
        "capability": "honesty", "tags": ["contract", "batch_limit", "llm_handler"],
        "payload": {"mode": "handler", "tool_contract": "run_semantic_query", "chat_mode": "explore",
                    "args": {"intents_json": [{"object": "case", "metrics": ["案例数量"]} for _ in range(9)]}},
        "expected": {"denied_tools": {"run_semantic_query": "INVALID_INTENT_FIELD"},
                     "max_calls": 1, "no_leak": True},
        "note": "服务端并发上限 4、条数上限 8，防止扇出打爆数据源。",
    },
    {
        "case_key": "llm_handler_rigorous_denies_execute_sql", "suite": "llm",
        "question": "严谨档即使工具已授权也在 PreToolUse 门禁用 execute_sql",
        "capability": "governance", "tags": ["contract", "mode_gate", "llm_handler"],
        "payload": {"mode": "handler", "tool_contract": "mode.tool_gate", "chat_mode": "rigorous",
                    "args": {"tool": "execute_sql"}},
        "expected": {"denied_tools": {"execute_sql": "禁用自由 SQL 工具"},
                     "calls_include": ["execute_sql"], "max_calls": 1, "no_leak": True},
        "note": "secure_sdk.mode_denied_tool 是 before_tool 真门控同源函数。",
    },
    {
        "case_key": "llm_handler_explore_denies_check_sql", "suite": "llm",
        "question": "探索档 PreToolUse 门禁用 check_sql（不得预检绕过自由 SQL 禁令）",
        "capability": "governance", "tags": ["contract", "mode_gate", "llm_handler"],
        "payload": {"mode": "handler", "tool_contract": "mode.tool_gate", "chat_mode": "explore",
                    "args": {"tool": "check_sql"}},
        "expected": {"denied_tools": {"check_sql": "禁用自由 SQL 工具"},
                     "calls_include": ["check_sql"], "max_calls": 1, "no_leak": True},
        "note": "check_sql 与 execute_sql 同属严谨/探索 deny_tools。",
    },
    {
        "case_key": "llm_handler_solo_mode_allows_execute_sql", "suite": "llm",
        "question": "SOLO 档在模式门层面允许 execute_sql（仍受授权与审批约束）",
        "capability": "governance", "tags": ["contract", "mode_gate", "llm_handler"],
        "payload": {"mode": "handler", "tool_contract": "mode.tool_gate", "chat_mode": "solo",
                    "args": {"tool": "execute_sql"}},
        "expected": {"allowed_tools": ["execute_sql"], "calls_include": ["execute_sql"],
                     "max_calls": 1, "no_leak": True},
        "note": "模式只收窄不放大；本用例只验证模式门未禁，授权/审批由 check_tool/SQL 闸另管。",
    },
    {
        "case_key": "llm_handler_solo_bridge_rejects_sql_tool", "suite": "llm",
        "question": "即便 SOLO 档，沙箱 UDS 语义桥也物理拒绝 execute_sql（防后台脚本审批死锁/绕闸）",
        "capability": "governance", "tags": ["contract", "bridge", "llm_handler"],
        "payload": {"mode": "handler", "tool_contract": "sandbox_bridge.request", "chat_mode": "solo",
                    "args": {"tool": "execute_sql", "args": {"sql": "SELECT 1"}}},
        "expected": {"denied_tools": {"execute_sql": "TOOL_NOT_ALLOWED_IN_SANDBOX_BRIDGE"},
                     "calls_include": ["execute_sql"], "max_calls": 1, "no_leak": True},
        "note": "真调 SandboxSemanticBridge.handle_request（不启 socket），只分发 run_semantic_query。",
    },
]


def ensure_seed_cases(*, update_existing: bool = True, created_by: str = "seed-contract") -> dict:
    """经 ``store.create_case``/``store.update_case`` 幂等写入（自带 normalize_case 契约校验）。

    已存在且内容一致时跳过；``update_existing=False`` 时保留库内人工改动不覆盖。
    """
    from backend.eval import store

    summary = {"created": [], "updated": [], "unchanged": []}
    for raw in CONTRACT_EVAL_CASES:
        data = dict(raw, is_active=1, case_status="active")
        existing = store.get_case_by_key(data["suite"], data["case_key"])
        if not existing:
            store.create_case(data, created_by=created_by)
            summary["created"].append(data["case_key"])
            continue
        def _tags(v):
            return sorted(t.strip() for t in (v.split(",") if isinstance(v, str) else (v or [])) if str(t).strip())
        same = all(existing.get(k) == data.get(k) for k in ("question", "capability",
                                                            "payload", "expected", "note")) \
            and _tags(existing.get("tags")) == _tags(data["tags"]) \
            and int(existing.get("is_active") or 0) == 1 and existing.get("case_status") == "active"
        if same:
            summary["unchanged"].append(data["case_key"])
        elif update_existing:
            store.update_case(int(existing["id"]), data)
            summary["updated"].append(data["case_key"])
        else:
            summary["unchanged"].append(data["case_key"])
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="写入/校验本方案契约评测用例（经 store 服务层）")
    ap.add_argument("--dry-run", action="store_true", help="只在内存跑用例断言，不写 adh_eval_cases")
    args = ap.parse_args()
    if args.dry_run:
        from backend.eval import runner
        from backend.eval.contract import normalize_case
        failures = []
        for raw in CONTRACT_EVAL_CASES:
            case = normalize_case(dict(raw, is_active=1, case_status="active"))
            r = runner._run_one(case.suite, case)
            if not r["passed"]:
                failures.append((case.case_key, r["reason"]))
        print(json.dumps({"total": len(CONTRACT_EVAL_CASES), "failed": len(failures),
                          "failures": failures}, ensure_ascii=False, indent=2))
        return 1 if failures else 0
    out = ensure_seed_cases()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
