"""同流挂起（inline interaction）登记表 —— ask_user 提问与 SOLO SQL 审批共用。

为什么需要它
------------
这两类交互的产物都是**等一个人**：模型在 `ask_user` / `execute_sql`（审批档）里
问出问题或提交 SQL 后，必须拿到用户的作答才能继续推理。历史实现是"本轮先收尾，
用户的答案作为**新的一轮消息**再进来"，代价是用户点一下选项就等于重新提一个问题：
执行过程被切成两轮、上一轮已经查过的东西模型要重新想起来、界面上还多出一条
用户气泡（看着像自己又发了一遍问）。本模块把交互改成**同流挂起**：工具调用不返回，
等作答到达后把结果作为该工具的返回值交回模型 —— 作答直接接进本轮思考过程。

三条边界（缺一不可，否则是新的故障面）
--------------------------------------
1. **事件必须先下发、后挂起**：`_execute_stream` 的消息循环在等下一条 SDK 消息，
   而工具 handler 不返回就不会有下一条消息 —— 所以提问/审批事件不能再用
   "登记进 ctx.extra、等下一条消息 drain"的通道，必须经回合开头接好的
   `emit` 回调**立刻**推进 SSE 队列（见 ``emit_event``）。
2. **等待不吃掉回合墙钟**：回合时长上限算的是模型工作时长，用户思考的几分钟
   不该被算进去。`await_interaction` 在等待前把 deadline 顺延 `timeout_s`，
   返回后按**实际等待秒数**回扣（净顺延 = 实际等待），由 secure_sdk 注入的
   `extend_clock` 回调落到可变的 CancelScope deadline 上。
3. **有界等待 + 显式超时**：等待上限默认 120s（`ASK_USER_WAIT_TIMEOUT_S` /
   `SQL_APPROVAL_WAIT_TIMEOUT_S`）。到点必须把 `expired` 事实同时告诉模型（工具
   结果）与用户（`status=expired` 事件），由前端把答案退化为"作为新一轮消息发出"
   —— 不是静默继续等，也不是假装用户答了。

进程内口径（与 ``capacity`` 闸门同一条诚实记账）
------------------------------------------------
登记表是**进程内**的：web 是单进程（`backend/app/main.py`），本模块对交互链路即
等价于全局。多副本部署时作答请求可能落到没有该等待项的进程，必须换成 Redis
pub/sub 式租约，不得假装已跨进程挂起。

执行层不会提前把挂起的工具调用掐掉（取证 qoderclicn 内置实现）：`MCP_TOOL_TIMEOUT`
未配时默认 1e8 ms（≈ 27 小时），`MCP_TIMEOUT` 的 30s 默认值只管 MCP server **建连**，
不管工具调用 —— 所以 120s 的同流等待不会被 CLI 提前掐断。

属主校验
--------
`resolve` 只认服务端身份（JWT 解析出的 user_id）+ 请求体带的 conversation_id 与登记
时一致；不存在与不属本人**统一报同一条** LookupError（区分开等于泄露他人交互的存在性）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

#: secure_sdk 在回合开头写进 ctx.extra 的两个回调键（缺失 = 这条链路没有可挂起的流）。
EMIT_KEY = "_emit_event"
EXTEND_CLOCK_KEY = "_extend_turn_clock"
#: 无 emitter 时的兜底通道：事件登记进这里，由 _execute_stream 按既有 drain 口径下发
#: （外部 MCP 网关等非 SSE 链路会走到这里，返回体里带 deferred=True 显式标注）。
DEFERRED_EVENTS_KEY = "_deferred_events"

DEFAULT_WAIT_TIMEOUT_S = 120

#: 挂起等待期间给模型的拒因（secure_sdk.before_tool 用它 deny 其它工具）。
INTERACTION_PENDING_REASON = (
    "本回合有一次提问或 SQL 审批正在等用户作答：作答前不要再调用任何工具，也不要按"
    "某个默认值把数跑了 —— 作答会作为刚才那次工具调用的结果回到你手里。")


def _env_int(name: str, default: int) -> int:
    """环境变量**延时读**（与 capacity 同口径）：导入时定值会让改了配置静默不生效。"""
    try:
        return int(str(os.getenv(name, "")).strip() or default)
    except (TypeError, ValueError):
        return default


def ask_wait_timeout_s() -> int:
    """ask_user 等待作答的上限秒数（<=0 视为配置非法，回落默认值并留日志）。"""
    value = _env_int("ASK_USER_WAIT_TIMEOUT_S", DEFAULT_WAIT_TIMEOUT_S)
    if value <= 0:
        logger.warning("ASK_USER_WAIT_TIMEOUT_S=%s 非法，按默认 %ss 执行", value, DEFAULT_WAIT_TIMEOUT_S)
        return DEFAULT_WAIT_TIMEOUT_S
    return value


def approval_wait_timeout_s() -> int:
    """SQL 审批等待决定的上限秒数。"""
    value = _env_int("SQL_APPROVAL_WAIT_TIMEOUT_S", DEFAULT_WAIT_TIMEOUT_S)
    if value <= 0:
        logger.warning("SQL_APPROVAL_WAIT_TIMEOUT_S=%s 非法，按默认 %ss 执行", value, DEFAULT_WAIT_TIMEOUT_S)
        return DEFAULT_WAIT_TIMEOUT_S
    return value


@dataclass
class PendingInteraction:
    """一次正在等用户的交互：kind ∈ {ask_user, sql_approval}。"""

    kind: str
    ref_id: str
    user_id: int
    conversation_id: int
    payload: dict = field(default_factory=dict)
    future: Optional[asyncio.Future] = None
    loop: Optional[asyncio.AbstractEventLoop] = None
    created_at: float = 0.0

    @property
    def waited_s(self) -> float:
        return max(0.0, time.monotonic() - self.created_at) if self.created_at else 0.0


_REGISTRY: dict[str, PendingInteraction] = {}


def register(kind: str, ref_id: str, *, user_id: int, conversation_id: int,
             payload: dict | None = None) -> PendingInteraction:
    """登记一个等待项。ref_id 全局唯一（uuid / 审批单 id），重复登记视为缺陷显式抛错。"""
    key = f"{kind}:{ref_id}"
    if key in _REGISTRY:
        raise ValueError(f"交互等待项重复登记：{key}")
    pending = PendingInteraction(
        kind=kind, ref_id=str(ref_id), user_id=int(user_id or 0),
        conversation_id=int(conversation_id or 0), payload=dict(payload or {}),
        future=asyncio.get_running_loop().create_future(),
        loop=asyncio.get_running_loop(), created_at=time.monotonic())
    _REGISTRY[key] = pending
    return pending


def get(kind: str, ref_id: str) -> PendingInteraction | None:
    return _REGISTRY.get(f"{kind}:{ref_id}")


def discard(kind: str, ref_id: str) -> None:
    _REGISTRY.pop(f"{kind}:{ref_id}", None)


def has_pending(extra: dict | None) -> bool:
    """本回合是否还有未结束的挂起项（secure_sdk.before_tool 的防御门）。

    正常情况下模型在等这条工具返回，不会并发发起别的工具；这里兜的是执行层
    并发派发工具调用的形态 —— 挂起期间放行其它工具就等于"边问边把没确认的口径跑了"。
    """
    refs = (extra or {}).get("_pending_refs") or {}
    for key in list(refs.keys()):
        pending = _REGISTRY.get(key)
        if pending is None or (pending.future is not None and pending.future.done()):
            refs.pop(key, None)
    return bool(refs)


async def emit_event(ctx, event: dict) -> bool:
    """把事件**立刻**推给前端；返回是否走了同流通道。

    True  = 已进 SSE 队列（调用方可以挂起等待）；
    False = 这条链路没有可挂起的流（外部 MCP 网关等），事件落 ctx.extra 兜底通道，
            调用方**不得**挂起，必须回退到"作为下一轮消息/系统事件回来"的旧范式，
            并在给模型的返回体里显式标注 deferred（不是静默降级）。
    """
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, dict):
        return False
    # 回合已在收尾（done 已发/客户端已断）：队列再往里塞事件只会把 handler 卡在 put 上，
    # 不如当作“无可挂起通道”当场返回（调用方会把事实如实回给模型）。
    if getattr(extra.get("secure_runtime"), "closing", False):
        return False
    emit: Callable[[dict], Any] | None = extra.get(EMIT_KEY)
    if not callable(emit):
        events = extra.get(DEFERRED_EVENTS_KEY)
        if isinstance(events, list):
            events.append(event)
        else:
            extra[DEFERRED_EVENTS_KEY] = [event]
        return False
    await emit(event)
    return True


def track(ctx, pending: PendingInteraction) -> None:
    """把等待项挂到回合的引用表上，供 ``has_pending`` 判定（before_tool 防御门）。"""
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, dict):
        return
    refs = extra.get("_pending_refs")
    if not isinstance(refs, dict):
        refs = extra["_pending_refs"] = {}
    refs[f"{pending.kind}:{pending.ref_id}"] = True


def untrack(ctx, pending: PendingInteraction) -> None:
    extra = getattr(ctx, "extra", None)
    refs = (extra or {}).get("_pending_refs") if isinstance(extra, dict) else None
    if isinstance(refs, dict):
        refs.pop(f"{pending.kind}:{pending.ref_id}", None)


async def await_interaction(ctx, pending: PendingInteraction, timeout_s: int) -> dict | None:
    """等待作答；返回 None = 超时（调用方必须把 expired 事实同时告诉模型与用户）。

    墙钟顺延：等待前把回合 deadline 推后 ``timeout_s``，返回后按实际等待秒数回扣，
    净顺延 = 实际等待时长 —— 用户思考的时间不计入模型工作时长，但也不会让一个
    已经跑满上限的回合凭空多出预算。
    """
    track(ctx, pending)
    extend = (getattr(ctx, "extra", None) or {}).get(EXTEND_CLOCK_KEY)
    t0 = time.monotonic()
    if callable(extend):
        try:
            extend(float(timeout_s))
        except Exception as exc:  # noqa: BLE001 — 顺延失败不得让挂起本身卡死
            logger.warning("回合墙钟顺延失败（等待仍会继续）: %s", exc)
    try:
        return await asyncio.wait_for(pending.future, timeout=float(timeout_s))
    except asyncio.TimeoutError:
        return None
    finally:
        waited = time.monotonic() - t0
        untrack(ctx, pending)
        discard(pending.kind, pending.ref_id)
        if callable(extend):
            try:
                extend(waited - float(timeout_s))
            except Exception as exc:  # noqa: BLE001 — 回扣失败只影响本回合时长上限的精度
                logger.warning("回合墙钟回扣失败: %s", exc)


def resolve(kind: str, ref_id: str, *, user_id: int, conversation_id: int = 0,
            result: dict | None = None) -> dict:
    """用户作答/决定到达：唤醒等待中的工具 handler，返回登记时的 payload。

    可在**线程池**里调用（SQL 审批的 decide 端点是同步 def）：future 的唤醒经
    `call_soon_threadsafe` 回事件循环，不跨线程直接 set_result。
    不存在/不属主 → LookupError；已被处理（超时或重复提交）→ ValueError。
    """
    pending = get(kind, ref_id)
    if pending is None or int(pending.user_id or 0) != int(user_id or 0):
        raise LookupError("提问或审批不存在、已超时或不属于当前用户")
    if conversation_id and int(pending.conversation_id or 0) != int(conversation_id or 0):
        raise LookupError("作答与提问不在同一会话，已忽略")
    future = pending.future
    if future is None or future.done():
        raise ValueError("这次提问或审批已经处理过了（超时或已作答），本轮未收到该作答")
    payload = dict(pending.payload)

    def _wake() -> None:
        if not future.done():
            future.set_result(dict(result or {}))

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None and running is pending.loop:
        _wake()
    elif pending.loop is not None:
        pending.loop.call_soon_threadsafe(_wake)
    else:  # 理论不可达：登记时一定有运行中的循环
        raise LookupError("交互等待项已失效（执行进程已重启），请重新发起")
    return payload


def cancel_all(kind: str = "", *, conversation_id: int = 0, reason: str = "cancelled") -> int:
    """回合结束/断连/服务关停时清掉仍在等的项，返回清理条数（不静默留僵尸等待）。

    `conversation_id` 必须显式给出：传 0 视为“定位不到回合”，**一条都不撤**——
    定位失败就全量清理，会把别的用户正在等的提问/审批打挂（那比留一条会自己超时的等待严重点）。
    """
    if not conversation_id:
        return 0
    removed = 0
    for key in list(_REGISTRY.keys()):
        pending = _REGISTRY.get(key)
        if pending is None:
            continue
        if kind and pending.kind != kind:
            continue
        if pending.conversation_id != int(conversation_id or 0):
            continue
        discard(pending.kind, pending.ref_id)
        if pending.future is not None and not pending.future.done():
            pending.future.set_result({"status": reason})
        removed += 1
    return removed
