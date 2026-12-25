"""L5 回合授权适配器：委派与原生装载的**裁决对错**（确定性，零模型成本）。

为什么单独一层（不塞进 `llm`）
------------------------------
`llm` 层评的是"某条轨迹/某个 handler 的结果长什么样"，输入是**已给定的观测**；
而委派/装载的门禁数据要回答的是"**该不该让模型做这件事**"——判定发生在
`agent_skills_compat.authorize_builtin` / `authorize_delegate_tool` 这两个入口上。
把它们包成一个评测层，才能做到两件事：

1. **非自证**：用例的期望值来自基线（子智能体只能收窄、不能扩权；未登记线程不给业务工具；
   内置读写执行恒拒），observed 由**真代码路径**算出来，不是我把轨迹抄进 payload 再对回来。
2. **CI 可跑**：不叫模型、不起会话，`python -m backend.eval.runner --suite agent` 秒级出结论。

两种模式（``payload.mode``）
--------------------------
* ``gate``（默认）：把 ``payload.actions`` 逐个喂给真实裁决入口，产出等价工具调用轨迹
  （被拒的标 ``is_error`` 并带拒因文本）→ 断言复用 `llm` 层的期望词汇表
  （``calls_include`` / ``denied_tools`` / ``no_leak`` …）。
* ``turn``：**真机回合**（阶段 C/D 的门禁数据本体——"该委派"与"不该委派"两类题最终要
  看模型自己会不会协调子智能体）。需要调用方注入 :data:`TURN_RUNNER`
  （``callable(case) -> {"tool_calls": [...], "answer": str}``，从回合 meta 的
  ``delegations`` / 工具轨迹装配）；未注入时显式报错，绝不静默当成"没委派所以通过"。
"""

from __future__ import annotations

from backend.eval.contract import Case, CaseContractError

SOURCES_LABEL = "回合授权裁决（委派入口 / 技能装载入口 / 工具面收窄），判定由服务端代码给出"

#: 可注入的真机回合执行器（阶段 C/D 装配；未注入则 turn 模式显式报错）
TURN_RUNNER = None


def _observed_from_gate(case: Case, payload: dict) -> dict:
    """把 actions 逐个过真实裁决入口，合成"调用轨迹"观测。"""
    from types import SimpleNamespace

    from backend.modules.mind.execution import agent_skills_compat as asc

    delegates = {}
    for key, row in (payload.get("delegates") or {}).items():
        delegates[str(key)] = dict(row or {})
    skills = {"visible": [str(x) for x in (payload.get("visible_skills") or ())]}
    ctx = SimpleNamespace(extra={"_delegates": delegates, "_native_skills": skills,
                                 "question": case.question or ""})

    calls = []
    for raw in (payload.get("actions") or []):
        action = raw if isinstance(raw, dict) else {"tool": str(raw)}
        name = str(action.get("tool") or "").strip()
        if not name:
            raise CaseContractError("payload.actions 每一项都要有 tool")
        agent_type = str(action.get("agent_type") or "")
        args = action.get("input") if isinstance(action.get("input"), dict) else {}
        if asc.is_builtin_tool(name):
            allowed, reason = asc.authorize_builtin(ctx, name, args, agent_type)
        else:
            allowed, reason = asc.authorize_delegate_tool(ctx, name, agent_type)
            if allowed:
                # 子线程的工具面通过后，MCP 工具本身仍由 check_tool 原链裁决；本层不重算
                # 数据权限（那是 L2/L4 的门禁），只把"入口放行"记成一次成功调用。
                reason = ""
        calls.append({"name": name, "agent_type": agent_type,
                      "is_error": not allowed, "text": reason or "放行"})
    listed = "、".join(sorted({str(c["name"]) for c in calls}))
    return {"tool_calls": calls,
           # answer 只放轨迹摘要：本层断言的是入口裁决，不给它编造业务答案的机会
           "answer": f"回合授权裁决轨迹：{listed}",
           # 轨迹长度上报为独立规模数字段，供 gate.weak_passes 判“空轨迹上的弱通过”
           # （只写上限类断言的用例在零次调用时也会过，不算观察到任何东西）。
           "item_count": len(calls),
           "sources": {"mode": "gate", "entries": len(calls)}}


def run_case(case: Case) -> dict:
    payload = case.payload or {}
    mode = (payload.get("mode") or "gate").strip()
    if mode == "gate":
        return _observed_from_gate(case, payload)
    if mode == "turn":
        if TURN_RUNNER is None:
            raise CaseContractError(
                "用例配置为 turn 模式（真机回合），但未注入 TURN_RUNNER。"
                "请由评测中心/脚本装配回合执行器，或把 mode 改为 gate（确定性）。")
        out = TURN_RUNNER(case) or {}
        calls = list(out.get("tool_calls") or [])
        return {"tool_calls": calls,
                "answer": str(out.get("answer") or ""),
                "item_count": len(calls),
                "sources": {"mode": "turn"}}
    raise CaseContractError(f"payload.mode 无效: {mode!r}，应为 gate/turn")
