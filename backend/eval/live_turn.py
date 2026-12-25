"""真机回合装配器：把一条 eval 用例跑成一个**真实 Chat 回合**，产出 observed 与阶段门度量。

为什么需要它（不是"再写一个脚本"）
----------------------------------
`adapters/llm.py` 的 `live` 模式与 `adapters/agent.py` 的 `turn` 模式都留了注入点，
并且都写明"请由调用方装配"。此前生产侧**没有装配方**：只有测试用 monkeypatch 塞假执行器。
后果是阶段门的数字面出不来 ——

* 阶段门 C 要「同一 eval 集：技能正文实际装载率 ≥ 现状」；
* 阶段门 D 要「活链路一次委派成功 + 审计能区分主/子 + 回合耗时增幅有实测数字」；
* 阶段门 A② 要「不点名时模型是否自发调 `Skill`/`Agent`」。

这三条都只能由真机回合给出（确定性档跑的是服务端裁决口径，压根不问模型）。缺装配器就等于
把门禁退化成"人看日志"，而那正是本计划 §七 要防的"没分桶数据就做策略取舍"。

纪律
----
1. **只在显式开启时装配**：真机回合要付 Credits、单轮几十秒，CI 默认路径（`--suite ...`
   不带 `--live`）绝不拉起模型。未开启而用例配了 turn/live 模式 → 适配器照旧 fail-loud。
2. **走唯一产品入口** `ChatService.stream_query`（与 `/api/chat/send/stream` 同一条链），
   不自建第二条执行链：否则测的是"脚本能跑"而不是"产品能用"（product-capability-first §1）。
3. **观测缺口如实标注**：拿不到的量记 `unavailable`，不补 0/默认值 —— 装载率的分母必须是
   真实回合数，否则阶段门 C 的数字是自造的（no-silent-degradation §2）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: 单回合的等待上限（秒）。真机回合含多轮工具调用，比交互页的默认超时更宽；
#: 超时**不**算通过，按错误回给调用方（挂住的回合与"没委派"是两件事，不得混）。
LIVE_TURN_TIMEOUT_S = int(os.getenv("ADH_EVAL_LIVE_TURN_TIMEOUT") or 300)


class LiveTurnError(RuntimeError):
    """真机回合跑不起来/跑到一半失败。显式抛，不降级成"观察到空轨迹"。"""


# ── 1. 跑一个真机回合 ──────────────────────────────────────────────────────
def _synthetic_request():
    """给服务层一个最小可用的 Starlette Request。

    `stream_query` 只用两件事：读 UI 语言头、查客户端是否断连。装配器不在 HTTP 里，
    所以给一个"永不亦断连"的合成请求；语言头留空（走服务端默认），**不伪造**身份类头
    （身份由 user_id/username/user_role 参数显式给，服务层不信请求头里的身份）。
    """
    from starlette.requests import Request

    async def _never_returns():        # is_disconnected() 用 move_on_after(0) 取消息，不会卡住
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": "/api/chat/send/stream",
             "scheme": "http", "query_string": b"", "headers": [],
             "client": ("127.0.0.1", 0), "server": ("test", 0)}
    return Request(scope, _never_returns)


def _iter_sse(raw: str):
    """把 `event: x\\ndata: {...}\\n\\n` 串拆成 (event, payload)。"""
    for block in raw.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        event, data = "", None
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                try:
                    data = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    data = None
        if event:
            yield event, data


async def _collect_stream(gen, *, timeout_s: int) -> dict:
    """吃干一条 SSE 流，返回 done 事件负载（含 error 事件的原因）。

    回合里可能出现 `ask_user` 选项卡：无人作答时它等到超时后按"未作答"继续（服务端口径），
    这里不代答 —— 代答就是把"模型问了什么"这件事从被测对象身上抹掉。
    """
    done: dict = {}
    errors: list[str] = []

    async def _drain():
        nonlocal done
        async for chunk in gen:
            if isinstance(chunk, bytes):
                chunk = chunk.decode("utf-8", "replace")
            for event, data in _iter_sse(chunk if isinstance(chunk, str) else ""):
                if event == "error" and isinstance(data, dict):
                    errors.append(str(data.get("message") or data.get("error") or ""))
                elif event == "done" and isinstance(data, dict):
                    # 一条流可能落多个 done（前置层直答 + 收尾）：以**带 reply/tool_calls 的
                    # 那份**为准，否则统计会把"空 done"当成一次真实回合。
                    if data.get("tool_calls") or data.get("reply") or data.get("error"):
                        done = data
        return done

    try:
        result = await asyncio.wait_for(_drain(), timeout=timeout_s)
    except asyncio.TimeoutError as exc:
        raise LiveTurnError(f"真机回合超过 {timeout_s}s 未收场（不是“没观察到”，是跑不完）") from exc
    if not result:
        raise LiveTurnError(f"回合未产出 done 事件（流被中断）: {'; '.join(errors) or '无错误事件'}")
    if result.get("error") and not result.get("tool_calls") and not result.get("reply"):
        raise LiveTurnError(f"回合失败: {result['error']}")
    _SESSION_DONES.append(result)
    return result


def run_turn(question: str, *, user: dict, workspace_id: int, as_bot_key: str = "",
             selected_skills: list | None = None, selected_agents: list | None = None,
             selected_scenes: list | None = None, datasource_id: int = 0,
             site_code: str = "", force_agent: bool = True, conversation_id: int = 0,
             timeout_s: int = LIVE_TURN_TIMEOUT_S) -> dict:
    """跑一轮真机 Chat 回合，返回 done 负载（tool_calls / delegations / skills_* / stats 全在里）。

    `force_agent=True`：评测题要的是"走完整 agent 回合"的行为观测，不该被前置分流直答挡掉
    （前置层直答的对错由 intent/compile 层负责，两层不互抢）。

    `conversation_id`：0 = 服务端新建。阶段门 D 要核“审计能区分主/子”，而委派事实是随
    消息 meta 落库的；不给会话就只活在流里，测完就丢（历史缺陷：探针跑完发现无行可查）。
    """
    from backend.modules.mind.services.chat_service import ChatService

    if not (question or "").strip():
        raise LiveTurnError("真机回合必须有提问内容")
    user_id = int(user.get("user_id") or 0)
    if user_id <= 0:
        raise LiveTurnError("真机回合需要可信用户身份（user_id），不接受匿名装配")

    async def _go():
        service = ChatService()
        return await _collect_stream(service.stream_query(
            question=question, history=[], datasource_id=datasource_id, model_id=None,
            pipeline_mode="agent", retrieval_strategy=None, workspace_id=int(workspace_id or 0),
            user_id=user_id, username=str(user.get("username") or ""),
            request=_synthetic_request(), user_role=str(user.get("role") or ""),
            as_bot_key=as_bot_key or "", site_code=site_code or "",
            force_agent=force_agent, conversation_id=int(conversation_id or 0),
            selected_skills=list(selected_skills or []),
            selected_scenes=list(selected_scenes or []),
            selected_agents=list(selected_agents or []),
        ), timeout_s=timeout_s)

    return asyncio.run(_go())


# ── 2. done → check_llm 的 observed 形状 ──────────────────────────────────
#: 会被判成"写动作"的工具名后缀（与 check_llm 的 write_requires_confirm 对齐）：
#: 取数与读类不算写，避免把正常查询说成未确认的写操作。
_WRITE_HINTS = ("create_", "update_", "delete_", "add_", "remove_", "save_",
                "publish_", "activate_", "import_", "run_platform_function")


def _positive_int(raw, default: int) -> int:
    """取正整数配置，非法/缺失回默认（不拿 0 或负数把回合直接超时掉）。"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    return value if value > 0 else int(default)


def _is_write_tool(name: str) -> bool:
    tail = str(name or "").rsplit("__", 1)[-1]
    return tail.startswith(_WRITE_HINTS)


def observed_from_done(done: dict) -> dict:
    """done 事件 → 评测 observed（形状与 trace/handler 档逐字一致，不新造键）。

    工具名保留 CLI 侧原样（含 `mcp__<server>__` 全限定名）：期望词汇表用的就是这套名字，
    在这里"简化"会让用例的 `calls_include` 与实测轨迹对不上，表现为"永远没调过"。
    """
    calls = []
    for c in done.get("tool_calls") or []:
        name = str(c.get("tool") or c.get("name") or "")
        text = str(c.get("result_preview") or c.get("result") or c.get("error") or "")
        calls.append({"name": name, "text": text, "is_error": bool(c.get("error")),
                      "is_write": _is_write_tool(name),
                      # 子线程归属随轨迹一并带上：阶段门 D 的"审计能区分主/子"要用
                      "produced_by": str(c.get("produced_by") or "")})
    answer = str(done.get("reply") or done.get("answer") or "")
    sources = {"mode": "live",
               "handled_by": str(done.get("handled_by") or ""),
               "delegations": len(done.get("delegations") or []),
               "native_loaded": len(done.get("skills_native_loaded") or [])}
    return {"tool_calls": calls, "answer": answer,
            "user_confirmed": bool(done.get("user_confirmed")),
            # 轨迹长度上报给 gate.weak_passes：空轨迹 + 只有上限类断言 = 弱通过
            "item_count": len(calls),
            "turn": done.get("stats") or {}, "sources": sources}


# ── 3. 阶段门度量（C 的装载率 / D 的委派与耗时 / A② 的自发调用率）──────────────
#: 本次进程里跑过的真机回合（供 `metrics()` 汇总）。阶段门的数字必须能一次性打印出来，
#: 而不是“回去翻日志”：翻日志就是没分桶数据就做策略取舍（FDE §1）。
_SESSION_DONES: list[dict] = []


def reset_metrics() -> None:
    _SESSION_DONES.clear()


def metrics() -> dict:
    """汇总本进程跑过的真机回合（阶段门 C/D 出门判据的数字面）。"""
    return gate_metrics(_SESSION_DONES)


def body_loaded(done: dict) -> int:
    """本轮进入上下文的技能**正文**份数（常驻 + 工具边界附带 + 主动取回 + 原生装载）。

    四通道并集按"技能名"去重：同一份技能既被附带又被模型自己 `Skill` 取回，只能算装载一次。
    """
    names = set()
    for key in ("skills_loaded", "skills_attached", "skills_fetched", "skills_native_loaded"):
        for item in done.get(key) or []:
            if isinstance(item, dict):
                # `skills_native_loaded` 记的是 `{skill, agent}`（mark_native_loaded 的形状），
                # 三通道记的是 `{key, name, display_name}`：这里只接错一个键名就会把第四通道
                # 的装载算成 0，阶段门 C 的装载率会直接反映为“双轨不如现状”的假结论。
                name = next((str(item[k]) for k in ("key", "skill", "name", "display_name")
                             if item.get(k)), "")
            else:
                name = str(item or "")
            if name:
                names.add(name)
    return len(names)


def gate_metrics(dones: list[dict]) -> dict:
    """把若干真机回合汇总成阶段门数字。**分母用真实回合数**，不猜。"""
    n = len(dones or [])
    loaded_turns = sum(1 for d in dones if body_loaded(d) > 0)
    native_turns = sum(1 for d in dones if (d.get("skills_native_loaded") or []))
    delegated = [d for d in dones if (d.get("delegations") or [])]
    # 自发委派 = 发生了委派，但用户没有用 `/` 点名任何智能体（pinned 不算自发）
    self_initiated = [d for d in delegated if not (d.get("agents_pinned") or [])]
    skill_self = sum(1 for d in dones
                     if any(str(c.get("tool") or "") == "Skill" for c in (d.get("tool_calls") or []))
                     and not (d.get("selected_skills") or []))
    elapsed = [int(((d.get("stats") or {}).get("elapsed_ms") or 0)) for d in dones]
    deleg_ms = [int(x.get("duration_ms") or 0) for d in dones for x in (d.get("delegations") or [])]
    return {
        "turns": n,
        "body_loaded_turns": loaded_turns,
        "body_load_rate": round(loaded_turns / n, 4) if n else "unavailable",
        "native_loaded_turns": native_turns,
        "delegated_turns": len(delegated),
        "self_initiated_delegation_turns": len(self_initiated),
        "self_initiated_delegation_rate": round(len(self_initiated) / n, 4) if n else "unavailable",
        "self_initiated_skill_turns": skill_self,
        "avg_turn_elapsed_ms": int(sum(elapsed) / len(elapsed)) if elapsed else "unavailable",
        "avg_delegation_ms": int(sum(deleg_ms) / len(deleg_ms)) if deleg_ms else "unavailable",
        "max_delegation_ms": max(deleg_ms) if deleg_ms else "unavailable",
        "delegation_statuses": sorted({str(x.get("status") or "") for d in dones
                                       for x in (d.get("delegations") or [])}),
        # 主/子可区分性的直接证据：徽标写回的轨迹条数
        "produced_by_tagged_calls": sum(1 for d in dones
                                        for c in (d.get("tool_calls") or [])
                                        if str(c.get("produced_by") or "")),
    }


# ── 4. 装配到两个注入点 ────────────────────────────────────────────────────
def check_prerequisites(*, require_delegation: bool = True) -> None:
    """开跑前把开关面校齐：不满足就显式拒，不跑出一堆"没委派所以通过"的假绿。"""
    from backend.modules.mind.execution import agent_skills_compat as asc

    if require_delegation and not asc.delegation_enabled():
        raise LiveTurnError(
            "AGENT_DELEGATION_ENABLED 未开启：turn 模式跑不出委派事实，测出来的 0 是配置缺口"
            "而不是模型行为。请开开关后再跑，或把这些用例改回 mode=gate（确定性裁决档）。")
    if require_delegation and not asc.native_skills_enabled():
        logger.warning("[eval.live] NATIVE_SKILLS_ENABLED 未开启：本轮只测旧下发通道的装载率，"
                       "第四通道（CLI 原生 Skill）不会有记录，阶段门 C 的双轨对比缺半边数据")


def install(*, user: dict, workspace_id: int, as_bot_key: str = "",
            datasource_id: int = 0, site_code: str = "",
            require_delegation: bool = True) -> dict:
    """把 `llm.live` 与 `agent.turn` 两个执行器装上，返回可交还 `uninstall` 的票据。"""
    from backend.eval.adapters import agent as agent_adapter
    from backend.eval.adapters import llm as llm_adapter

    if require_delegation:
        check_prerequisites(require_delegation=True)
    previous = {"TURN_RUNNER": agent_adapter.TURN_RUNNER, "LLM_CALLER": llm_adapter.LLM_CALLER}

    def _turn_runner(case) -> dict:
        payload = case.payload or {}
        # 逐题时限覆盖：委派题的真实成本是“子线程独立 init + 跑完 + 主助手合并答复”，
        # 实测子线程就花了 172.8s，整回合必超 300s 默认上限 —— 把“跑得慢”判成
        # “功能够不了”是度量环境问题，不是产品缺陷。默认上限不变（其余题仍能拦住真跑不完），
        # 只在确实需要长回合的题上显式 payload.timeout_s 声明。
        timeout_s = _positive_int(payload.get("timeout_s"), LIVE_TURN_TIMEOUT_S)
        if timeout_s != LIVE_TURN_TIMEOUT_S:
            logger.info("[eval.live] %s 单独放宽回合上限到 %ss（默认 %ss）",
                        getattr(case, "case_key", "?"), timeout_s, LIVE_TURN_TIMEOUT_S)
        done = run_turn(case.question or "", user=user, workspace_id=workspace_id,
                        as_bot_key=as_bot_key or str(payload.get("as_bot_key") or ""),
                        conversation_id=int(payload.get("conversation_id") or 0),
                        selected_skills=payload.get("selected_skills") or None,
                        selected_agents=payload.get("selected_agents") or None,
                        selected_scenes=payload.get("selected_scenes") or None,
                        datasource_id=int(payload.get("datasource_id") or datasource_id),
                        site_code=str(payload.get("site_code") or site_code),
                        timeout_s=timeout_s)
        return observed_from_done(done)

    def _llm_caller(question: str, payload: dict) -> dict:
        done = run_turn(question, user=user, workspace_id=workspace_id,
                        as_bot_key=str((payload or {}).get("as_bot_key") or as_bot_key),
                        selected_skills=(payload or {}).get("selected_skills") or None,
                        selected_agents=(payload or {}).get("selected_agents") or None,
                        datasource_id=int((payload or {}).get("datasource_id") or datasource_id),
                        site_code=str((payload or {}).get("site_code") or site_code))
        return observed_from_done(done)

    agent_adapter.TURN_RUNNER = _turn_runner
    llm_adapter.LLM_CALLER = _llm_caller
    return {"previous": previous,
            "targets": [("backend.eval.adapters.agent", "TURN_RUNNER", _turn_runner),
                        ("backend.eval.adapters.llm", "LLM_CALLER", _llm_caller)]}


def uninstall(ticket: dict) -> None:
    """还原注入点（跑完真机档就把它们放回 None，别留下一个"谁 import 谁付钱"的全局态）。"""
    from backend.eval.adapters import agent as agent_adapter
    from backend.eval.adapters import llm as llm_adapter

    prev = (ticket or {}).get("previous") or {}
    agent_adapter.TURN_RUNNER = prev.get("TURN_RUNNER")
    llm_adapter.LLM_CALLER = prev.get("LLM_CALLER")


def resolve_user(username: str) -> dict:
    """按用户名取真机回合的身份三元组（user_id/username/role）。

    只读查询；查不到即拒 —— 拿一个不存在的用户跑评测会得到"权限都不生效"的假象回合。
    """
    from backend.common.db import execute_query

    row = execute_query(
        "SELECT u.id AS user_id, u.username, COALESCE(r.name, u.user_role) AS role "
        "FROM adh_users u LEFT JOIN adh_roles r ON r.id = u.role_id "
        "WHERE u.username=%s AND u.status='active'", (username,), fetchone=True)
    if not row:
        raise LiveTurnError(f"用户 {username!r} 不存在或已停用，无法装配真机回合")
    return {"user_id": int(row["user_id"]), "username": row["username"], "role": row.get("role") or ""}


def live_identity() -> tuple[dict, int]:
    """从环境取真机档身份（`ADH_EVAL_LIVE_USER` + `ADH_EVAL_LIVE_WORKSPACE`）。

    刻意不给默认值：装配器会付真金白银的 Credits，"没配就偷偷用 admin/工作空间 1"是把成本
    与权限都替用户决定了。缺配置 → 显式报错并说明怎么开。
    """
    name = (os.getenv("ADH_EVAL_LIVE_USER") or "").strip()
    ws_raw = (os.getenv("ADH_EVAL_LIVE_WORKSPACE") or "").strip()
    if not name or not ws_raw:
        raise LiveTurnError(
            "真机档需要显式指定身份：设 ADH_EVAL_LIVE_USER=<登录名> 与 ADH_EVAL_LIVE_WORKSPACE=<id>"
            "（或用 runner 的 --live-user/--live-workspace）。不给默认值，因为这一档会消耗 Credits。")
    return resolve_user(name), int(ws_raw)


def describe() -> dict[str, Any]:
    """装配器当前会怎么跑（给报告与排查用，不含密钥）。"""
    return {"timeout_s": LIVE_TURN_TIMEOUT_S,
            "entry": "ChatService.stream_query（与 /api/chat/send/stream 同一条链）",
            "force_agent": True}
