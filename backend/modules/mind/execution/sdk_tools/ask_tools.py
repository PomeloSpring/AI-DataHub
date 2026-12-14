"""ask 工具组 — 向用户提问并给候选选项（ask_user）。

为什么需要它
------------
提示词一直要求"口径缺失或多义就**先问用户再取数**"（``prompt_composer`` 的
「取数前语义确认」段），但工具面上从来没有 ``ask_user`` —— 模型只能把问题和候选
写进正文，用户得自己打字把选项复述一遍。实测缺陷有两层：
① 交互上费事且易答偏：用户回一个「A」，旧链路还可能把这种短回答当成噪声拦掉
   （见 ``intent_gate`` 的「2.5 上下文豁免」）；
② 行为上不可控：模型把选项写进正文后，往往顺手"先按最像的那个跑一遍"，于是
   错数比没答案危害大（no-silent-degradation §1 / 取数前语义确认纪律）。

本工具把"问"变成一次结构化工具调用：
- 问题与 2~4 个真实候选由执行层以 ``ask_user`` 事件下发，前端渲染成选项卡
  （``pendingAsk``：选项按钮 + 自由输入 + 取消）；
- 用户点选后**作为新的一轮普通消息**回到对话 —— 不做同流挂起、不建 resume 队列、
  不占执行权，也不需要 ``/api/pipeline/ask/respond`` 端点；
- 本轮提问之后**不再放行任何工具**（``secure_sdk.before_tool`` 直接 deny），
  模型只能收尾，所以不会出现"边问边跑数"。

职责边界
--------
- **不读数据源、不返回数据行、不做任何写动作**：``resource_guard.validate_tool_resources``
  对它早退（它不是数据工具，不该要求会话先选定数据源，也不该触发 ``_check_source``）。
- **机制组**（``MECHANISM_GROUPS``）：不进 AS-BOT 授权面，由 ``tool_policy.compile_policy``
  按事实自动接入，判据是"该助手本来就配了工具"（有工具面才有澄清的意义）。
  空配置 AS-BOT 仍然零授权（不变量：``test_empty_as_bot_never_grants_tools``）。
  应急回退阀：AS-BOT JSON 里显式写 ``"mcp": {"ask": []}`` 即关闭。
- **成功结果不回显**模型传入的 question / options，只回一条固定收尾指令：
  既避免模型把同一段话在正文里再抄一遍，也避免候选文案撞上 ``outbound_guard``
  的键名/值形态规则（只认键名不看值，撞名即整条拒发）。

无人值守链路（定时分析/评测）**不注册**本工具：那里没有可回答的用户，口径不明
用 ``needs_clarification`` 显式失败（见 ``scheduled_analysis``）。
"""

from __future__ import annotations

import json
import logging
from typing import Annotated
from uuid import uuid4

from backend.modules.mind.execution.sdk_tools.catalog_tools import _text

logger = logging.getLogger(__name__)

ASK_TOOL = "ask_user"
ASK_SERVER = "datahub_ask"
ASK_QUALIFIED = f"mcp__{ASK_SERVER}__{ASK_TOOL}"

# 事件与"本轮已问过"标记都放 ctx.extra：ExecutionContext 每回合新建，天然回合级，
# 与 _context_events / _tool_rounds 用的是同一套共享方式（hook 回调与消息循环同任务）。
ASK_EVENTS_KEY = "_ask_events"
ASK_ISSUED_KEY = "_ask_issued"

MAX_QUESTION_CHARS = 200
MAX_OPTION_CHARS = 60
MIN_OPTIONS = 2
MAX_OPTIONS = 4

# 给模型的收尾指令（secure_sdk.before_tool 在本轮已问过之后 deny 任何工具时也用它）。
ASK_DENY_REASON = (
    "本轮已用 ask_user 向用户提问，用户作答前不要再调用任何工具；"
    "请直接收尾，不要重复问题或候选，也不要先按某个默认值跑数。"
)

# 成功结果：固定文案，**不回显** question / options（理由见模块 docstring）。
ASK_RESULT_TEXT = (
    "已把问题与候选选项下发到用户界面，本轮到此为止：不要再调用任何工具，"
    "不要在正文里重复这些问题或候选，也不要先按某个默认值跑数；"
    "用户作答后会作为新的一轮消息进来，届时按回答继续。"
)


def _ctx():
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    return get_execution_context()


def ask_issued(ctx) -> bool:
    """本回合是否已经向用户提过问（提问后本轮不再放行任何工具）。"""
    extra = getattr(ctx, "extra", None)
    return bool(extra.get(ASK_ISSUED_KEY)) if isinstance(extra, dict) else False


def drain_ask_events(extra: dict) -> list:
    """取走本回合登记的待下发 ask_user 事件（按发生顺序），取完即清空。

    与 ``secure_sdk._drain_context_events`` 同口径：同一个列表跨重试回合复用，
    不清就会把旧事件再发一遍。
    """
    events = (extra or {}).get(ASK_EVENTS_KEY)
    if not events:
        return []
    drained = list(events)
    events.clear()
    return drained


def _reject(message: str) -> dict:
    """参数不合规：显式回错因（模型照着改），不静默兜底成"没有候选的开放提问"。"""
    return _text({"error": message}, is_error=True)


async def ask_user(args):
    """向用户提问并给候选选项；用户作答后会作为新的一轮消息回到对话。"""
    ctx = _ctx()
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, dict):
        return _reject("当前回合没有可用的执行上下文，提问未能下发；请把问题与候选写进正文并停下等回复。")
    if ask_issued(ctx):
        return _reject("本轮已经向用户提过一次问：一次问清即可，不要连环反问。"
                       "请直接收尾，等用户作答后再继续。")

    question = str(args.get("question") or "").strip()
    if not question:
        return _reject("question 不能为空：请写清要用户确认的那一项（对象/指标口径、时间窗、站点、分组维度等）。")
    if len(question) > MAX_QUESTION_CHARS:
        return _reject(f"question 超过 {MAX_QUESTION_CHARS} 字（当前 {len(question)} 字）："
                       "请只问最关键的那一项，把背景与候选差别放到 options 里。")

    raw_options = args.get("options")
    if isinstance(raw_options, str):
        # 模型偶尔把数组写成 JSON 字符串：能解析就按数组收，不能解析就如实拒（不猜）。
        text = raw_options.strip()
        if not text:
            raw_options = []
        else:
            try:
                raw_options = json.loads(text)
            except ValueError:
                return _reject("options 必须是字符串数组（2~4 个真实候选）；"
                               "没有候选时不要传 options，改为开放式提问。")
    if raw_options is None:
        raw_options = []
    if not isinstance(raw_options, list):
        return _reject("options 必须是字符串数组；没有候选时不要传 options，改为开放式提问。")

    options: list[str] = []
    for item in raw_options:
        if not isinstance(item, str) or not item.strip():
            return _reject("options 的每一项都必须是非空字符串（候选的业务名/口径说明），不要放空串或数字。")
        text = item.strip()
        if len(text) > MAX_OPTION_CHARS:
            return _reject(f"options 单项超过 {MAX_OPTION_CHARS} 字（当前 {len(text)} 字）："
                           "候选只写业务名，差别说明放 question。")
        if text in options:
            # 重复候选不静默去重：去重可能把 2 个候选变成 1 个，等于悄悄改变了"能选几个"。
            return _reject(f"options 里出现重复候选「{text}」：请给互不相同的真实候选。")
        options.append(text)
    if options and not (MIN_OPTIONS <= len(options) <= MAX_OPTIONS):
        return _reject(f"options 只能给 {MIN_OPTIONS}~{MAX_OPTIONS} 个候选（当前 {len(options)} 个）；"
                       "只给 1 个不叫选择，候选不足 2 个时请改用开放式提问（不传 options）。")

    event = {
        "type": "ask_user",
        "request_id": uuid4().hex,
        "question": question,
        "options": options,
    }
    events = extra.get(ASK_EVENTS_KEY)
    if isinstance(events, list):
        events.append(event)
    else:
        extra[ASK_EVENTS_KEY] = [event]
    extra[ASK_ISSUED_KEY] = True
    logger.info("[ask_user] 本轮向用户提问: options=%s question_chars=%s",
                len(options), len(question))
    return _text(ASK_RESULT_TEXT)


TOOL_SPECS = [
    {"name": ASK_TOOL,
     "description": (
         "向用户**提问并给候选选项**（口径缺失或多义时必须先用它，再取数）。"
         "用户界面会渲染成选项卡：点选或自由输入后，作答会作为**新的一轮消息**回到对话，"
         "所以本轮到此为止——提问后不要再调用任何工具、不要在正文里重复问题或候选、"
         "更不要先按某个默认值跑出结果再解释。"
         "question 只问最关键的那一项（对象/指标口径、时间窗/粒度、站点/范围、分组维度、模板参数），"
         "一次问清、不连环反问；options 传 2~4 个**真实候选**（来自目录/字典/知识库，写业务名，"
         "互不相同），候选不足 2 个时不要传 options，改为开放式提问。"
         "边界：本工具不取数、不写任何数据；问题与候选不会作为结果回给你，"
         "用户看到的只有你这次传下去的内容。"),
     "schema": {
         "question": Annotated[str, "要用户确认的那一项（业务语言，一句话说清，不超过 200 字）"],
         "options": Annotated[list[str] | None,
                             "2~4 个真实候选的业务名（每项不超过 60 字，互不相同）；"
                             "没有候选时不传，改为开放式提问"],
     },
     "handler": ask_user},
]


def build_ask_server(backend: str = "qoder", tool_names=None):
    """构建 ask 进程内 MCP server（qoder / claude）。tool_names 给定时按逐工具粒度注册。"""
    from backend.modules.mind.execution.sdk_tools.compat import make_server, make_tool

    specs = list(TOOL_SPECS)
    if tool_names is not None:
        selected = set(tool_names)
        specs = [s for s in specs if s["name"] in selected]
    if not specs:
        return None
    tools = [make_tool(backend, s["name"], s["description"], s["schema"], s["handler"],
                       annotations={"readOnlyHint": True}) for s in specs]
    return make_server(backend, ASK_SERVER, tools)
