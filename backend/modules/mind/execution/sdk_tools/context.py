"""工具调用上下文传递 — ContextVar 注入工作空间/用户信息.

qodercn-agent-sdk 的 @tool handler 只接收 args,不携带调用方身份;
由 QoderSDKAdapter 在 execute_stream 中 set_execution_context(),
同一 asyncio 任务链内的工具 handler 通过 get_execution_context() 读取。
"""

import contextvars
from typing import Optional

from backend.modules.mind.execution.models import ExecutionContext

_context_var: contextvars.ContextVar[Optional[ExecutionContext]] = contextvars.ContextVar(
    "execution_tool_context", default=None
)

ExecutionContextVar = _context_var


def set_execution_context(ctx: ExecutionContext) -> contextvars.Token:
    """派发前注入上下文,返回 token 供 reset."""
    return _context_var.set(ctx)


def get_execution_context() -> ExecutionContext:
    """工具 handler 内读取上下文;未注入时返回空上下文(workspace_id=0)."""
    return _context_var.get() or ExecutionContext()


# 工具调用的**发起 agent** 归属（主线程 = "__main__"）。
# 为何需要它：子 agent 与主助手跑同一个进程内 MCP server，而“正文已送达”的记账必须按
# 线程分桶（否则子 agent 取细则会被判成“已在上下文”只回一句说明，口径在它那里整轮丢失）。
# 为何走 contextvar 而不是 ctx.extra：并行子 agent 下“最近一次 hook”的全局指针必然串号，
# 而每次工具调用是一个独立 asyncio 任务 —— contextvar 天然按任务隔离。默认值与
# `agent_skills_compat.MAIN_AGENT_BUCKET` 逐字一致（由 tests/test_agent_attribution.py 锁定）。
_agent_scope_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "tool_agent_scope", default="__main__"
)


def set_agent_scope(bucket: str):
    """工具调用开始时登记归属，返回 token 供 finally 回滚。"""
    return _agent_scope_var.set(str(bucket or "__main__"))


def reset_agent_scope(token) -> None:
    try:
        _agent_scope_var.reset(token)
    except Exception:  # noqa: BLE001 — token 属于另一上下文时不得影响工具调用
        pass


def get_agent_scope() -> str:
    """当前工具调用的归属桶名；未经登记的回主线程桶（不猜是哪个子 agent）。"""
    return _agent_scope_var.get() or "__main__"


def record_unattended_query(ctx, *, sql, datasource_id, dialect, columns, rows,
                            row_count, truncated, source) -> bool:
    """无人值守报告的取数结果采集点（定时任务专用，唯一入口）。

    只有无人值守链路会在 ``ctx.extra["unattended_query_sink"]`` 里挂采集回调；交互链路
    没有这个键，本函数直接返回 False——那不是我偷偷回退，而是交互回合的结果另有归属
    （会话消息与结果卡）。采集回调抛错必须向上冒：定时任务拿不到受控结果=报告没有证据，
    不能静默产出一份空报告（no-silent-degradation）。

    只登记服务端事实（待执行 SQL / 生效源 / 方言 / 行列），这些均不下发 LLM（护栏 §7）；
    报告侧据此算来源权限快照，与 ``report_service.execute_semantic_source`` 同一口径。
    """
    sink = (getattr(ctx, "extra", None) or {}).get("unattended_query_sink")
    if sink is None:
        return False
    sink({"sql": sql, "datasource_id": int(datasource_id or 0), "dialect": dialect or "mysql",
          "columns": list(columns or []), "rows": list(rows or []),
          "row_count": int(row_count or 0), "truncated": bool(truncated), "source": source})
    return True
