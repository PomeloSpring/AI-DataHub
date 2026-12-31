"""ask 工具组 — 向用户提问并给候选选项（ask_user，**同流挂起**）。

为什么需要它
------------
提示词一直要求"口径缺失或多义就**先问用户再取数**"（``prompt_composer`` 的
「取数前语义确认」段），但工具面上从来没有 ``ask_user`` —— 模型只能把问题和候选
写进正文，用户得自己打字把选项复述一遍。实测缺陷有两层：
① 交互上费事且易答偏：用户回一个「A」，旧链路还可能把这种短回答当成噪声拦掉
   （见 ``intent_gate`` 的「2.5 上下文豁免」）；
② 行为上不可控：模型把选项写进正文后，往往顺手"先按最像的那个跑一遍"，于是
   错数比没答案危害大（no-silent-degradation §1 / 取数前语义确认纪律）。

本工具把"问"变成一次结构化工具调用，并且**作答直接接回本轮思考过程**：
- 问题与 2~4 个真实候选由执行层以 ``ask_user`` 事件**立刻**下发（``pending_interactions.
  emit_event``，经回合开头接好的 SSE 队列），前端渲染成选项卡；
- 工具调用**不返回**，挂起等用户点选/输入（上限 ``ASK_USER_WAIT_TIMEOUT_S``，默认 120s）；
- 作答到达后作为**本次 ask_user 调用的返回值**交回模型 —— 本轮不中断，模型接着往下推理，
  用户看到的是一条连续的执行过程，而不是"又发了一个问题"；
- 超时或用户取消同样把事实回给模型（``expired`` / ``cancelled``），并同步给前端一条
  ``status`` 事件，让卡片退化为"作为新一轮消息发出"的可见出口 —— 不静默吞掉答案。

职责边界
--------
- **不读数据源、不返回数据行、不做任何写动作**：``resource_guard.validate_tool_resources``
  对它早退（它不是数据工具，不该要求会话先选定数据源，也不该触发 ``_check_source``）。
- **机制组**（``MECHANISM_GROUPS``）：不进 AS-BOT 授权面，由 ``tool_policy.compile_policy``
  按事实自动接入，判据是"该助手本来就配了工具"（有工具面才有澄清的意义）。
  空配置 AS-BOT 仍然零授权（不变量：``test_empty_as_bot_never_grants_tools``）。
  应急回退阀：AS-BOT JSON 里显式写 ``"mcp": {"ask": []}`` 即关闭。
- **不回显模型传入的 question / options**：只回用户的作答原文与下一步指令。
  既避免模型把同一段话在正文里再抄一遍，也避免候选文案撞上 ``outbound_guard``
  的键名规则（只认键名不看值，撞名即整条拒发）。
- **等待期间占着并发名额**（``capacity`` 闸门全平台默认 6 个回合）：这正是等待必须有上限
  的原因。上限同时从回合墙钟里摘出去（见 ``pending_interactions.await_interaction``），
  所以"用户想了 2 分钟"不会把本轮算成超时，但也不会无限占槽。

无人值守链路（定时分析/评测）**不注册**本工具：那里没有可回答的用户，口径不明
用 ``needs_clarification`` 显式失败（见 ``scheduled_analysis``）。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Annotated
from uuid import uuid4

from backend.modules.mind.execution.sdk_tools.catalog_tools import _text

logger = logging.getLogger(__name__)

ASK_TOOL = "ask_user"
ASK_SERVER = "datahub_ask"
ASK_QUALIFIED = f"mcp__{ASK_SERVER}__{ASK_TOOL}"

#: 本回合已提问次数（只作诊断与文案，不做"一次问完就不许再问"的硬门：
#: 取数途中发现新的口径缺口时，模型应当能再问一次而不是被迫猜）。
ASK_COUNT_KEY = "_ask_count"

MAX_QUESTION_CHARS = 200
MAX_OPTION_CHARS = 60
MIN_OPTIONS = 2
MAX_OPTIONS = 4
#: 一次提问最多几个互相独立的确认项（前端逐项作答、一并发送）。
MAX_QUESTIONS = 5
#: 用户作答文本上限：多问题逐项作答时前端会按「1) 问题\n答：答案」拼接整段提交
#: （最多 MAX_QUESTIONS 项），整体上限放宽到 3000 字；仍然超长显式拒，不截断
#: ——截断等于改了用户说的话。
MAX_ANSWER_CHARS = 3000

# 作答到达后回给模型的正文：把答案交回去，并明确下一步是"继续本轮"，
# 不是"停下等回复"。
ASK_ANSWERED_TEMPLATE = (
    "用户已作答：{answer}\n"
    "请按这个口径**继续本轮**分析，不要重复提问同一项；"
    "作答里没覆盖到的次要选择，按对结论影响最小的方式处理并说明。")

# 超时：等待到点仍无人作答。必须让模型停下猜测（宁缺勿错）。
ASK_TIMEOUT_TEMPLATE = (
    "用户未在 {wait_s} 秒内作答，提问已超时结束。"
    "**不要臆测口径、不要按某个默认值跑数**：请基于已确认的信息收尾，"
    "并在正文里用一句话说清还缺哪一项口径、以及用户可以直接怎么回答。")

ASK_CANCELLED_TEXT = (
    "用户取消了这次提问（点了「取消」，不是选择了某个候选）。"
    "不要把它当成同意，也不要按某个默认值跑数；请基于已确认的信息收尾，"
    "并告诉用户可以补充口径后再问。")

# 本链路没有可挂起的流（如外部 MCP 网关调用）时的返回：**显式标注**没等到作答，
# 不是"已下发并会继续"。
ASK_DEFERRED_TEXT = (
    "当前链路没有可挂起等待的用户界面，问题未能送达（deferred=true）。"
    "请把需要确认的口径写进正文并停下等用户回复，不要自行假定。")


TECH_ROUTE_ERROR_CODE = "TECH_ROUTE_ASK_FORBIDDEN"
TECH_ROUTE_MESSAGE = (
    "技术通道/模式选路不应交给用户决定：请根据当前会话已授权工具清单与本轮模式能力自行决定并执行"
    "（多页数据用封装分页 SDK 或导出自动分页自行拉全，不要问是否继续分页；需要 SQL 但当前模式禁用时"
    "按当前模式用 run_semantic_query/沙箱语义桥完成，或在结论如实说明限制，由用户自行决定是否切模式）。"
    "只有用户才知道的纯业务口径（如指标口径、企业类型含义、统计区间、业务关联键）才可使用 ask_user；"
    "如问题里混有纯业务口径，请去掉技术选路项后单独提问。"
)

_MODE_SWITCH_RE = re.compile(r"(?:切(?:到|换到|成)?|换(?:成|为|到)?|改用)\s*solo", re.IGNORECASE)


def _tech_route_hit(text: str) -> str:
    """返回命中的技术选路类别（'' 表示非技术选路）。

    只匹配明确的工程通道/模式/分页机制词组；纯业务提问（如「选哪种企业类型口径」、
    「按哪个关联键合并」）一律返回空串，不误伤。
    """
    t = re.sub(r"\s+", "", str(text or ""))
    tl = t.lower()
    if ("切换模式" in t or "换模式" in t or "切换思考模式" in t or "改变模式" in t
            or _MODE_SWITCH_RE.search(t)):
        return "mode_switch"
    for phrase in ("选哪条通道", "哪条取数通道", "选哪种通道", "选哪个通道", "选哪条链路",
                   "换数据源通道", "更换取数通道", "换查询通道", "选哪个工具", "用哪个工具查",
                   "选哪种查询方式", "选哪种取数方式", "选哪条取数路径", "选哪种执行通道",
                   "用哪条通道", "走哪条通道"):
        if phrase in t:
            return "channel_choice"
    if "sql" in tl and any(p in tl for p in (
            "还是语义", "或语义", "语义还是", "用sql还是", "是否用sql", "要不要用sql",
            "改用sql", "换用sql", "用sql关联", "跨引擎一条sql", "一条sql跨", "直接一条sql",
            "sql还是脚本", "还是脚本", "直接写sql", "绕过语义层")):
        return "sql_vs_semantic_route"
    for phrase in ("继续分页拉取", "是否继续分页", "要不要分页", "继续分页查询", "调整分页参数",
                   "修改limit", "调大limit", "增大limit", "是否继续拉取剩余", "要不要继续导出剩余",
                   "是否继续导出剩余", "是否继续查询剩余页", "继续拉下一页"):
        if phrase in tl:
            return "pagination_mechanics"
    return ""


def _ctx():
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    return get_execution_context()


def ask_count(ctx) -> int:
    """本回合已提问次数（诊断用：执行统计与排障要能分辨"问了一次还是三次"）。"""
    extra = getattr(ctx, "extra", None)
    return int(extra.get(ASK_COUNT_KEY) or 0) if isinstance(extra, dict) else 0


def _reject(message: str) -> dict:
    """参数不合规：显式回错因（模型照着改），不静默兜底成"没有候选的开放提问"。"""
    return _text({"error": message}, is_error=True)


def _parse_options(raw, label: str = "options") -> tuple[list[str] | None, str | None]:
    """校验并归一候选选项（0 个 = 开放式；否则必须 2~4 个互不相同的非空串）。"""
    if isinstance(raw, str):
        # 模型偶尔把数组写成 JSON 字符串：能解析就按数组收，不能解析就如实拒（不猜）。
        text = raw.strip()
        if not text:
            raw = []
        else:
            try:
                raw = json.loads(text)
            except ValueError:
                return None, (f"{label} 必须是字符串数组（2~4 个真实候选）；"
                              "没有候选时不要传 options，改为开放式提问。")
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        return None, f"{label} 必须是字符串数组；没有候选时不要传 options，改为开放式提问。"

    options: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return None, f"{label} 的每一项都必须是非空字符串（候选的业务名/口径说明），不要放空串或数字。"
        text = item.strip()
        if len(text) > MAX_OPTION_CHARS:
            return None, (f"{label} 单项超过 {MAX_OPTION_CHARS} 字（当前 {len(text)} 字）："
                          "候选只写业务名，差别说明放 question。")
        if text in options:
            # 重复候选不静默去重：去重可能把 2 个候选变成 1 个，等于悄悄改变了"能选几个"。
            return None, f"{label} 里出现重复候选「{text}」：请给互不相同的真实候选。"
        options.append(text)
    if options and not (MIN_OPTIONS <= len(options) <= MAX_OPTIONS):
        return None, (f"{label} 只能给 {MIN_OPTIONS}~{MAX_OPTIONS} 个候选（当前 {len(options)} 个）；"
                      "只给 1 个不叫选择，候选不足 2 个时请改用开放式提问（不传 options）。")
    return options, None


def _parse_questions(args) -> tuple[list[dict] | None, str | None]:
    """解析单项（question+options）或多项（questions:[{question, options?}]）提问。

    多项是「互相独立的确认项」：每项自带候选（或开放式），前端逐项确认/自定义后一并提交。
    模型过去把多个问题塞进同一个 question、把不同问题的候选混在一个 options 列表里，
    前端只能整段单选/整段手输，等于逼用户复述全部口径——所以这里明确拒绝混写。
    """
    raw_q = args.get("questions")
    question = str(args.get("question") or "").strip()
    # 只有缺省 / 空串才算"没传 questions"；显式 [] 也要按非法多项如实拒。
    has_multi = raw_q is not None and not (isinstance(raw_q, str) and not raw_q.strip())

    if has_multi:
        if question:
            return None, ("question 与 questions 只能给其中一个：多个独立问题请全部放进 questions 逐项给"
                          "（每项自带 question 与可选 options），单项才用 question。")
        if isinstance(raw_q, str):
            raw_q = raw_q.strip()
            try:
                raw_q = json.loads(raw_q)
            except ValueError:
                return None, 'questions 必须是对象数组（每项 {"question": …}）；不能解析为 JSON。'
        if not isinstance(raw_q, list) or not raw_q:
            return None, "questions 必须是非空的对象数组（每项 {question, options?}）。"
        if len(raw_q) > MAX_QUESTIONS:
            return None, (f"questions 最多 {MAX_QUESTIONS} 项（当前 {len(raw_q)} 项）："
                          "请合并无关项，或把次要项拆到下一轮再问。")

        questions: list[dict] = []
        for i, item in enumerate(raw_q, start=1):
            if not isinstance(item, dict):
                return None, f"questions 第 {i} 项必须是对象 {{question, options?}}。"
            q_text = str(item.get("question") or "").strip()
            if not q_text:
                return None, f"questions 第 {i} 项的 question 不能为空：每项只写一个要确认的点。"
            if len(q_text) > MAX_QUESTION_CHARS:
                return None, (f"questions 第 {i} 项的 question 超过 {MAX_QUESTION_CHARS} 字"
                              f"（当前 {len(q_text)} 字）：只问最关键的那一项，把背景与候选差别放到 options 里。")
            opts, err = _parse_options(item.get("options"), f"questions 第 {i} 项 options")
            if err:
                return None, err
            questions.append({"question": q_text, "options": opts})
        return questions, None

    if not question:
        return None, ("question 不能为空（多问题请用 questions 逐项给出）：请写清要用户确认的那一项"
                      "（对象/指标口径、时间窗、站点、分组维度等）。")
    if len(question) > MAX_QUESTION_CHARS:
        return None, (f"question 超过 {MAX_QUESTION_CHARS} 字（当前 {len(question)} 字）："
                      "请只问最关键的那一项，把背景与候选差别放到 options 里。")
    opts, err = _parse_options(args.get("options"), "options")
    if err:
        return None, err
    return [{"question": question, "options": opts}], None


async def ask_user(args):
    """向用户提问并给候选选项；作答作为本次调用的返回值直接回到本轮推理。"""
    from backend.modules.mind.execution import pending_interactions as interactions

    ctx = _ctx()
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, dict):
        return _reject("当前回合没有可用的执行上下文，提问未能下发；请把问题与候选写进正文并停下等回复。")

    questions, err = _parse_questions(args)
    if err:
        return _reject(err)
    # 技术选路拦截必须在 register/emit_event/await_interaction 之前：不阻塞、不弹选项卡。
    for q in questions:
        haystacks = [q.get("question") or "", *(q.get("options") or [])]
        for h in haystacks:
            kind = _tech_route_hit(h)
            if kind:
                logger.info("[ask_user] 拦截技术选路提问(kind=%s)，不进入挂起等待", kind)
                return _text({"error_code": TECH_ROUTE_ERROR_CODE,
                              "status": "forbidden_tech_route",
                              "retryable": True,
                              "route_kind": kind,
                              "error": TECH_ROUTE_MESSAGE}, is_error=True)
    single = len(questions) == 1
    # 单项兼容旧字段（question/options）；多项顶层留空，前端按 questions 逐项渲染。
    event_question = questions[0]["question"] if single else ""
    event_options = list(questions[0]["options"]) if single else []

    request_id = uuid4().hex
    wait_s = interactions.ask_wait_timeout_s()
    conversation_id = int(extra.get("conversation_id") or 0)
    try:
        pending = interactions.register(
            "ask_user", request_id, user_id=int(getattr(ctx, "user_id", 0) or 0),
            conversation_id=conversation_id,
            payload={"question": event_question, "options": event_options, "questions": questions})
    except ValueError as exc:
        return _reject(f"提问未能登记，选项卡未下发：{exc}")

    inline = await interactions.emit_event(ctx, {
        "type": "ask_user", "request_id": request_id, "question": event_question,
        "options": event_options, "questions": questions,
        "wait_seconds": wait_s, "status": "waiting"})
    if not inline:
        interactions.discard("ask_user", request_id)
        logger.warning("[ask_user] 本链路无可挂起的用户界面，提问未送达: conversation=%s", conversation_id)
        return _text({"deferred": True, "message": ASK_DEFERRED_TEXT}, is_error=True)

    extra[ASK_COUNT_KEY] = ask_count(ctx) + 1
    logger.info("[ask_user] 同流等待用户作答: request_id=%s questions=%s options=%s wait=%ss",
                request_id, len(questions), len(event_options), wait_s)
    outcome = await interactions.await_interaction(ctx, pending, wait_s)

    if outcome is None:
        await interactions.emit_event(ctx, {"type": "ask_user", "request_id": request_id,
                                           "status": "expired", "question": event_question,
                                           "options": event_options, "questions": questions,
                                           "wait_seconds": wait_s})
        logger.info("[ask_user] 等待作答超时(%ss): request_id=%s", wait_s, request_id)
        return _text({"status": "expired", "wait_seconds": wait_s,
                      "message": ASK_TIMEOUT_TEMPLATE.format(wait_s=wait_s)})

    status = str((outcome or {}).get("status") or "")
    if status in ("cancelled", "turn_ended"):
        await interactions.emit_event(ctx, {"type": "ask_user", "request_id": request_id,
                                           "status": "cancelled"})
        return _text({"status": status, "message": ASK_CANCELLED_TEXT})

    answer = str((outcome or {}).get("answer") or "").strip()
    if not answer:
        await interactions.emit_event(ctx, {"type": "ask_user", "request_id": request_id,
                                           "status": "cancelled"})
        return _text({"status": "empty", "message": ASK_CANCELLED_TEXT})
    await interactions.emit_event(ctx, {"type": "ask_user", "request_id": request_id,
                                       "status": "answered"})
    logger.info("[ask_user] 用户作答已回到本轮: request_id=%s answer_chars=%s",
                request_id, len(answer))
    return _text({"status": "answered",
                  "message": ASK_ANSWERED_TEMPLATE.format(answer=answer)})


TOOL_SPECS = [
    {"name": ASK_TOOL,
     "description": (
         "向用户**提问并给候选选项**（口径缺失或多义时必须先用它，再取数）。"
         "用户界面会渲染成选项卡；本调用会**挂起等待作答**，用户的答案会作为本次调用的"
         "返回值直接回到本轮推理 —— 拿到答案后请继续本轮分析，不要把它当成用户的新提问。"
         "等待有上限（默认 120 秒），超时会把 expired 事实回给你：那时不要臆测口径，"
         "基于已确认信息收尾并说明缺哪一项。"
         "单个问题用 question（只问最关键的那一项：对象/指标口径、时间窗/粒度、站点/范围、"
         "分组维度、模板参数）；**一次要确认多个互相独立的项**（如通道、筛选口径、时间区间）"
         "必须用 questions 逐项给出（每项 {question, options?}，各自 2~4 个候选或开放式），"
         "前端会逐项让用户选择/自定义后再一并提交 —— 禁止把几个问题塞进同一个 question 文本，"
         "也禁止把不同问题的候选混进同一个 options 列表。"
         "options 传 2~4 个**真实候选**（来自目录/字典/知识库，写业务名，"
         "互不相同），候选不足 2 个时不要传 options，改为开放式提问。"
         "只问**纯业务口径**（指标/维度/枚举含义/统计区间/业务关联键等只有用户知道的口径）；"
         "**禁止问技术选路**（切模式、选 SQL/语义/导出通道、跨引擎一条 SQL、是否继续分页拉取），"
         "命中会被服务端以 TECH_ROUTE_ASK_FORBIDDEN 立即拒回且不阻塞——技术选路按当前授权与模式自行决定执行。"
         "边界：本工具不取数、不写任何数据；问题与候选不会回给你，你拿到的是用户的作答。"),
     "schema": {
         "question": Annotated[str | None,
                             "单个问题（业务语言，一句话说清，不超过 200 字）；"
                             "多问题请改用 questions，二者只给其一"],
         "options": Annotated[list[str] | None,
                             "question 的 2~4 个真实候选的业务名（每项不超过 60 字，互不相同）；"
                             "没有候选时不传，改为开放式提问"],
         "questions": Annotated[list[dict] | None,
                               "多个互相独立的确认项，逐项给出（最多 5 项）：每项 {question: 字符串, "
                               "options: 可选的 2~4 个互不相同真实候选（开放式项不传）}；"
                               "只传 questions 时不得同时传 question/options"],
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
