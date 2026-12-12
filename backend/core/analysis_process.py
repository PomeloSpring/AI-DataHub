"""个人 AI 分析过程的固化真值源 — 把会话里**实际跑通过**的分析过程压成可复跑的既定过程。

为什么需要它（缺陷由来，不是"加个功能"）：
定时任务与报表重跑过去只带一句「问题正文」，执行时模型从零开始猜口径，于是两件事同时出问题：
① 技能正文只能全量常驻（`force_all_skill_bodies`）——本链路实测系统提示词 180,943 字节，
   整份塞进 argv 直接撞 Linux 单参数上限（`MAX_ARG_STRLEN = 32 × PAGE_SIZE = 131072`），
   CLI 子进程根本起不来（2026-12-07 报表重跑整轮失败的真因）；
② 每次重跑的过程与属主当初在会话里看到的那一次**不是同一个过程**（取数步骤、口径、用到的
   技能都可能漂移），「定时报告」名不副实。

本模块是这套固化内容的**唯一真值源**，四个消费面都只调这里：
- 采集：`stream_utils.ToolEventTracker.on_tool_use`（必须在**原始**入参上派生，见下）；
- 写入：`function_tools._create_scheduled_task` / `report_service`（存报表、建任务、重跑）；
- 消费：`scheduled_analysis`（注入提示词段、固化技能必达）；
- 校验：`scheduled_task_service.sanitize_task_config` / `scheduled_analysis.load_profile`。
不得各写一份字段清单 —— 两份清单必然漂移，漂移方向就是"固化进去一个物理列名"。

安全边界（护栏 §7）：固化内容只有**业务名**（对象/指标/维度/时间/站点/源业务名）。
SQL、物理结构、凭据、溯源字段出现即整步拒收（不是"悄悄删掉那个键"——那会让一份含 SQL 的
固化内容看起来通过了校验）；`datasource_id`/`workspace_id`/`user_id` 这类**内部标识**在采集期
由白名单自然剥除（它们不代表这一步不可复跑，拒收只会让本该固化的步骤凭空消失），
但在写入侧校验（`sanitize_process`）里仍零容忍 —— 已成型的 process 里出现它就说明内容被污染。

采集为什么必须在原始入参上做：`cap_arguments(max_str_len=300)` 会把 `intent_json` 截成半截
JSON，从落库后的 `arguments` 反推意图等于拿残缺口径当既定过程（no-silent-degradation §1）。
所以 tracker 先派生业务层摘要写进 record，再做展示限长；摘要不受落库截断影响。

可变量与固化前确认（2026-12-07 补）：
固化的目的不是"把上次那一次原样重放"，而是"把那次分析变成可重复执行的报告"。两者差在
**参数**：一次查询里的「2026-01-01 至 2026-11-17」是那一次的事实，重跑时照抄它就等于永远
停在那天（真机：报告 1796641152202596 连续两版都写着"截至 11 月 17 日"）。所以固化前必须
与人对齐这几类参数：时间区间 / 站点范围 / 条数上限 / 过滤条件里的字面量。
- 本模块是**可变量识别与换算的唯一真值源**（`detect_variables` / `apply_variable_choices`），
  chat 侧（技能指导 ask_user）与 HTTP 侧（报告中心确认弹窗）共用同一份，不各写一套判据。
- **绝对区间一律要人确认**（`must_confirm=True`），不分起止是否齐全：固化下来就等于每次
  执行都停在那一天（真机：报告 1796641152202596 的「区间 2026-01-01 至 2026-11-17」
  连续两版照抄）。起止齐全时额外给一个等长相对窗口作**推荐项**（`321d`），选不选由人定；
  「截至某天」这类只有一端的**算不出长度，不得猜**（用户口径：llm 识别，但不能猜）——
  它只能由人给起点或直接选「近 N 个月」。
- **自动换算只用于存量回填**（`auto_normalize`）：那里没有人在现场，且属主已拍板"自动换成
  等长相对窗口"。交互入口（chat 固化 / 报告中心两个按钮）不得替属主做这个决定。
- 换算与改写一律**留痕**：`variables_note` 写清原口径与新口径，由 `render_process_block`
  原样渲染进无人值守提示词，并在报告口径行显式标注（口径变了必须看得见）。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime

logger = logging.getLogger(__name__)

#: 固化结构版本。结构变了就 +1：旧版本的任务/报表在消费侧显式拒（不猜、不半截兼容）。
PROCESS_VERSION = 1

# 体积上界（固化内容会进无人值守系统提示词，必须有硬顶）
MAX_STEPS = 12
MAX_SKILLS = 8
MAX_NAME_CHARS = 64
MAX_VALUE_CHARS = 120
MAX_LIST_ITEMS = 12
MAX_DEPTH = 3

#: 可固化的意图字段（业务名层）。与 `run_semantic_query` 的 intent_json 契约同源，
#: 但只收「重跑时仍然有意义」的字段：`dry_run` 这类一次性开关不收。
#: 2026-12-07 补 `time_start` / `time_end`：语义层的 `time_range` 是**受控枚举**
#: （today/this_month/this_year…），装不下绝对日期，绝对区间只能走这两个字段。白名单
#: 此前不含它们 ⇒「截至某天」的取数固化后**丢失时间条件**，重跑时模型只能从问题原文或
#: 上一版报告正文里抄死区间（真机：报告 1796641152202596）。它们是 ISO 日期字符串，
#: 不含物理结构与凭据，固化它们不违反护栏 §7。
INTENT_FIELDS = (
    "object", "metrics", "dimensions", "filters", "having", "computed_metrics",
    "nest", "order", "limit", "time_grain", "time_window", "time_range",
    "time_start", "time_end", "time_column", "site", "datasource", "params", "window",
)

#: 出现即拒收的键（护栏 §7：生成 SQL / 内部标识 / 物理结构 / 凭据不得固化）。
FORBIDDEN_KEYS = frozenset({
    "sql", "raw_sql", "statement", "base_sql", "secured_sql", "query_sql",
    "datasource_id", "workspace_id", "user_id", "catalog_ref", "physical_table",
    "dataset_ref", "host", "port", "account", "password", "token", "endpoint",
    "provenance", "connection", "conn_str",
})

#: 内部标识：不该固化，但**不代表这一步不可复跑**。采集期（`summarize_intent`）由
#: `INTENT_FIELDS` 白名单自然剥除 —— 若在这里一并拒收，模型只要多传一个 `datasource_id`
#: 就会让本该固化的步骤凭空消失（唯一步被拒时 `build_process` 回 `{}`，任务静默退回通用
#: 口径，正是 no-silent-degradation §1 禁止的掩盖）。写入侧校验仍按 `FORBIDDEN_KEYS`
#: 全量零容忍。
INTERNAL_KEYS = frozenset({"datasource_id", "workspace_id", "user_id"})

#: 采集期出现即整步拒收的键：SQL / 物理结构 / 凭据 / 溯源 —— 出现说明这份意图不是业务层
#: 口径（护栏 §6/§7），拿它当既定过程等于把 SQL 抄进下一次重跑。
REJECT_KEYS = FORBIDDEN_KEYS - INTERNAL_KEYS

#: 技能正文三条通道落在回合 meta 上的键（与 conversation_store._SKILL_META_KEYS 同源）。
SKILL_META_KEYS = ("skills_loaded", "skills_attached", "skills_fetched")


# ── 形状工具 ────────────────────────────────────────────────────────────


def _find_forbidden(value, keys: frozenset = FORBIDDEN_KEYS, depth: int = 0) -> str:
    """深度优先找第一个禁固化键名；没有回空串。"""
    if depth > MAX_DEPTH + 2:
        return ""
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).strip().lower() in keys:
                return str(key)
            hit = _find_forbidden(item, keys, depth + 1)
            if hit:
                return hit
    elif isinstance(value, (list, tuple)):
        for item in value:
            hit = _find_forbidden(item, keys, depth + 1)
            if hit:
                return hit
    return ""


def _clip_value(value, depth: int = 0):
    """按上界裁剪任意值（只裁不猜：超长就截到上界，不做语义补全）。"""
    if depth >= MAX_DEPTH:
        return "…"
    if isinstance(value, dict):
        out: dict = {}
        for key, item in list(value.items())[:MAX_LIST_ITEMS]:
            out[str(key)[:MAX_NAME_CHARS]] = _clip_value(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_clip_value(item, depth + 1) for item in list(value)[:MAX_LIST_ITEMS]]
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    return str(value)[:MAX_VALUE_CHARS]


def _loads(value):
    """宽松解析：dict/list 原样，字符串按 JSON 解；解不出回 None（不猜）。"""
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except (ValueError, TypeError):
            return None
    return None


# ── 派生 ────────────────────────────────────────────────────────────────


def summarize_intent(intent) -> dict | None:
    """把一个语义意图压成可固化的业务层摘要；不可固化回 ``None``。

    拒收三类（都不是"降级"，是"这一步本来就不该被当成既定过程"）：
    - 带 `REJECT_KEYS`（SQL/物理结构/凭据/溯源）——整步拒，不做"删掉那个键继续用"；
    - 没有对象名——`parse_intent` 也要求它，缺了无法复跑；
    - 不是对象（None/字符串残片）。

    内部标识（`INTERNAL_KEYS`）不在拒收之列：白名单已经保证它们不会进固化内容，这里只
    剥除并留痕，拒收反而会让本该固化的步骤凭空消失。
    """
    if not isinstance(intent, dict):
        return None
    hit = _find_forbidden(intent, REJECT_KEYS)
    if hit:
        logger.warning("[analysis_process] 意图含禁固化字段 %s，整步不固化", hit)
        return None
    dropped = [k for k in intent if str(k).strip().lower() in INTERNAL_KEYS]
    if dropped:
        logger.debug("[analysis_process] 意图里的内部标识 %s 未固化（白名单外）", "、".join(dropped))
    out: dict = {}
    for key in INTENT_FIELDS:
        if key not in intent:
            continue
        value = intent[key]
        if value is None or value == "" or value == [] or value == {}:
            continue
        out[key] = _clip_value(value)
    if not str(out.get("object") or "").strip():
        return None
    return out


def _intents_from_mapping(mapping) -> list[dict]:
    """从 `{intent_json | intents_json}` 形状派生意图摘要列表。

    与 `run_semantic_query` 的入参优先级同源：``intents_json`` 解析出非空数组就走批量，
    否则按单条 ``intent_json`` —— 不在这里另造一套"两个都跑一遍"的口径。
    """
    if not isinstance(mapping, dict):
        return []
    batch = _loads(mapping.get("intents_json"))
    items = batch if isinstance(batch, list) and batch else None
    if items is None:
        single = _loads(mapping.get("intent_json"))
        items = [single] if isinstance(single, dict) else []
    out: list[dict] = []
    for item in items:
        summary = summarize_intent(item)
        if summary:
            out.append(summary)
    return out


def summarize_tool_input(tool_name: str, raw_input) -> list[dict]:
    """从**原始**工具入参（未被展示限长截断）派生业务层意图摘要。

    tracker 的采集入口：必须在 ``cap_arguments`` 之前调用。
    """
    if str(tool_name or "").rsplit("__", 1)[-1] != "run_semantic_query":
        return []
    return _intents_from_mapping(raw_input)


def summarize_tool_call(call) -> dict | None:
    """从一条 tool_call record 派生一步既定过程；不可固化回 ``None``。

    优先吃采集期写下的 ``intent_summary``（原始入参派生）；没有才回退解析 ``arguments``
    —— 那份已被 300 字符截断，解析出来的必然标 ``incomplete=True``，让渲染与排查都看得见
    "这一步的意图来自残缺入参"，而不是当成完整口径。
    """
    if not isinstance(call, dict):
        return None
    tool = str(call.get("tool") or "").rsplit("__", 1)[-1]
    if tool != "run_semantic_query" or call.get("error"):
        # 失败的一步不是"跑通过的过程"；execute_sql 另由 sql_steps 计数（SQL 形状不可固化）
        return None
    raw = call.get("intent_summary")
    incomplete = False
    if isinstance(raw, list) and raw:
        summaries = [s for s in (summarize_intent(x) for x in raw) if s]
    else:
        summaries = _intents_from_mapping(call.get("arguments"))
        incomplete = True
    if not summaries:
        return None
    return {"tool": tool, "intents": summaries, "incomplete": incomplete}


def build_process(turn) -> dict:
    """从**一个**助手回合派生既定过程；空 dict = 无可固化内容（调用方据此不写 process）。

    只认会话事实：本轮真送达过的技能 + 成功的语义取数意图序列。不信模型自述，
    也不从 quick_path（平台通用分析场景）里借内容 —— 那是另一回事，叠加会让两套口径打架。
    """
    if not isinstance(turn, dict):
        return {}
    skills: list[str] = []
    for key in SKILL_META_KEYS:
        for name in (turn.get(key) or []):
            text = str(name).strip()[:MAX_NAME_CHARS]
            if text and text not in skills:
                skills.append(text)
    collected: list[dict] = []
    sql_steps = 0
    incomplete = False
    for call in (turn.get("tool_calls") or []):
        if not isinstance(call, dict) or call.get("error"):
            continue
        if str(call.get("tool") or "").rsplit("__", 1)[-1] == "execute_sql":
            sql_steps += 1
            continue
        step = summarize_tool_call(call)
        if not step:
            continue
        for intent in step["intents"]:
            collected.append({"tool": step["tool"], "intent": intent})
        incomplete = incomplete or bool(step["incomplete"])
    if not skills and not collected and not sql_steps:
        return {}
    return {
        "version": PROCESS_VERSION,
        "skills": skills[:MAX_SKILLS],
        "steps": collected[:MAX_STEPS],
        "sql_steps": sql_steps,
        "incomplete": bool(incomplete),
        "steps_omitted": max(0, len(collected) - MAX_STEPS),
    }


# ── 校验（写入侧 / 消费侧共用）──────────────────────────────────────────


def sanitize_process(value) -> dict:
    """把外部传入的 process 归一成"可进提示词"的形状；非法即抛 ``ValueError``。

    这是**唯一**允许把外部 process 变成可消费内容的地方：只保留白名单字段，禁键出现即拒。
    空过程（无技能、无步骤、无 SQL 步）归一成 ``{}`` —— 调用方据此不写、不注入，
    走 chat 口径的渐进披露，而不是塞一个空标题进提示词。
    """
    if value is None or value == {}:
        return {}
    if not isinstance(value, dict):
        raise ValueError("process 必须是对象")
    hit = _find_forbidden(value)
    if hit:
        raise ValueError(f"process 含不得固化的字段 {hit}（SQL / 内部标识 / 物理结构），已拒绝")
    try:
        version = int(value.get("version", PROCESS_VERSION) or 0)
    except (TypeError, ValueError):
        raise ValueError("process.version 必须是整数") from None
    if version != PROCESS_VERSION:
        raise ValueError(f"process 版本 {version} 不受支持（当前 {PROCESS_VERSION}）")

    skills: list[str] = []
    for name in (value.get("skills") or []):
        text = str(name).strip()[:MAX_NAME_CHARS]
        if text and text not in skills:
            skills.append(text)
        if len(skills) >= MAX_SKILLS:
            break

    steps: list[dict] = []
    for raw in (value.get("steps") or []):
        if not isinstance(raw, dict):
            raise ValueError("process.steps 的每一项必须是对象")
        tool = str(raw.get("tool") or "").rsplit("__", 1)[-1].strip()[:MAX_NAME_CHARS]
        intent = summarize_intent(raw.get("intent"))
        if not tool or not intent:
            raise ValueError("process.steps 的每一项必须带 tool 与可固化的 intent（含对象名）")
        steps.append({"tool": tool, "intent": intent})
        if len(steps) >= MAX_STEPS:
            break

    for key in ("sql_steps", "steps_omitted"):
        try:
            int(value.get(key) or 0)
        except (TypeError, ValueError):
            raise ValueError(f"process.{key} 必须是非负整数") from None
    sql_steps = max(0, min(int(value.get("sql_steps") or 0), 99))
    omitted = max(0, min(int(value.get("steps_omitted") or 0), 99))

    if not skills and not steps and not sql_steps:
        return {}
    out = {
        "version": PROCESS_VERSION,
        "skills": skills,
        "steps": steps,
        "sql_steps": sql_steps,
        "incomplete": bool(value.get("incomplete")),
        "steps_omitted": omitted,
    }
    # 属主确认过的可变量口径与口径变更说明：可选项（存量没有这两个键），但一旦有就必须
    # 原样带到提示词与报告里 —— 口径变过这件事不能只活在调用方的返回值里。
    variables = value.get("variables")
    if isinstance(variables, dict) and variables:
        out["variables"] = _clip_value(variables)
    note = str(value.get("variables_note") or "").strip()[:MAX_VALUE_CHARS]
    if note:
        out["variables_note"] = note
    return out


# ── 可变量：固化前必须与人对齐的那几类参数 ────────────────────────────────

#: 可变量类别 → 展示名（确认清单、错误文案与前端选择框同源；只业务名，不含物理标识）
VARIABLE_LABELS = {
    "time_range": "时间区间",
    "site": "站点范围",
    "limit": "条数上限",
    "filter_literal": "过滤条件取值",
}

#: 相对窗口形状（与 `semantics.models.SemanticQuery.time_window` 的 pattern 同源）。
#: 这里只校形状、不重复实现编译；单位大小写敏感：`M`=月、`m`=分钟。
_RELATIVE_WINDOW_RE = re.compile(r"^\d{1,4}[smhdwMy]$")

#: 确认清单里的常用相对档（起止齐全时还会额外补一个“与原区间等长”）。
#: 全部用天/月/年表达，避开小时/分钟档：定时报告的时间口径不会细到那个粒度。
COMMON_WINDOWS = (
    ("7d", "近 7 天"), ("30d", "近 30 天"), ("90d", "近 90 天"),
    ("180d", "近 180 天"), ("365d", "近 365 天"),
    ("1M", "近 1 个月"), ("3M", "近 3 个月"), ("6M", "近 6 个月"), ("1y", "近 1 年"),
)

_DATE_PAT = r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?"
#: 起止齐全的绝对区间（连接符：起至/至/到/~/～/—/–/-）
_RANGE_RE = re.compile(_DATE_PAT + r"\s*(?:起至|至|到|~|～|—|–|-)\s*" + _DATE_PAT)
#: 只有终点（截至/截止/止于）。**不收单独的“到”**：它同时是区间连接符，会与 `_RANGE_RE` 抢匹配。
_OPEN_END_RE = re.compile(r"(?:截至|截止|止于)\s*" + _DATE_PAT)


class VariablesUnconfirmed(ValueError):
    """必须由人确认的可变量还没确认（固化/重跑前被确定性拦下）。

    带 `.variables`（清单）供调用方原样告知用户或让前端弹窗；不带任何物理标识。
    """

    def __init__(self, variables: list[dict]):
        self.variables = list(variables or [])
        items = "；".join(f"{v.get('label')}（{v.get('current')}）" for v in self.variables[:4])
        super().__init__(f"还有 {len(self.variables)} 项参数需要确认后才能固化：{items}")


def _date_from_groups(groups) -> date | None:
    try:
        return date(int(groups[0]), int(groups[1]), int(groups[2]))
    except (TypeError, ValueError, IndexError):
        return None


def equal_length_window(start: date, end: date) -> str:
    """起止齐全的绝对区间 → 等长相对窗口（形如 ``321d``）；算不出回空串。

    含头含尾计天：`2026-01-01 ~ 2026-11-17` = 321 天 → ``321d``，编译后是
    `col >= now() - INTERVAL 321 DAY`，窗口长度不变、终点改为执行时刻。
    **只有一端时算不出长度**，调用方据此不得猜（用户口径：识别但不猜）。
    """
    try:
        days = (end - start).days + 1
    except (TypeError, AttributeError):
        return ""
    if days <= 0 or days > 9999:
        return ""
    return f"{days}d"


def _window_options(auto: str) -> list[dict]:
    """确认清单的时间候选：等长档（若有）排第一，其余常用档。"""
    out: list[dict] = []
    if auto:
        out.append({"value": auto, "label": f"近 {auto[:-1]} 天（与原区间等长）"})
    for value, label in COMMON_WINDOWS:
        if value != auto:
            out.append({"value": value, "label": label})
    return out


def _time_variable(*, vid: str, scope: str, step: int, current: str,
                   start: date | None, end: date | None, open_ended: bool, why: str) -> dict:
    """一个绝对时间区间的可变量条目；**一律** ``must_confirm=True``。

    不分起止是否齐全：绝对区间一旦固化，重跑就永远停在那一天。起止齐全只意味着
    "能算出一个等长相对窗口当推荐项"（``auto``），不意味着可以替属主做决定——
    沿用原区间是合法选择（属主就是要看那段时间），换成滚动窗口也是合法选择。
    """
    auto = equal_length_window(start, end) if (start and end) else ""
    if open_ended or not auto:
        # 只有一端（或起止反了）：长度未知，连推荐项都给不出。
        why_text = why + "只有一端，算不出等长窗口；请选一个相对档或直接给起止日期。"
    else:
        why_text = (why + "起止齐全，可换成等长相对窗口（终点改为每次执行时刻）；"
                    "沿用原绝对区间则每次执行都停在同一天。")
    return {
        "id": vid, "kind": "time_range", "label": VARIABLE_LABELS["time_range"],
        "scope": scope, "step": step, "current": current,
        # 属主选「沿用原区间」时前端要能原样回填，不必让用户再手输一遍日期。
        "current_start": start.isoformat() if start else "",
        "current_end": end.isoformat() if end else "",
        "auto": auto, "auto_label": f"近 {auto[:-1]} 天（与原区间等长）" if auto else "",
        "options": _window_options(auto),
        "must_confirm": True,
        "why": why_text,
    }


def detect_variables(process, question: str = "", id_prefix: str = "") -> dict:
    """识别固化内容里“重跑时不该照抄”的参数，回确认清单（只业务名，无物理标识）。

    判据只认**字段形状与日期字面量**，不猜语义：
    - 时间：intent 的 ``time_start``/``time_end``（绝对区间）与问题原文里的绝对日期列为
      可变量且**必须确认**；``time_window``/``time_range`` 已是滚动口径 → 只展示、不必确认。
    - 站点 / 条数上限 / 过滤取值：列出来供人看，默认沿用（``must_confirm=False``）——
      猜不出哪一项该跟着时间滚动，就不自动改。

    ``id_prefix`` 给**多问题**场景隔离 id（定时任务一次带多个分析问题）：问题原文里的
    序号是"在这段文字里第几个"，两个问题各有一个 ``time:question:1`` 时不隔离就会
    互相串味（把第一个问题的选择应用到第二个问题的日期上）。过程级 id 不带前缀。

    返回 ``{"variables": [...], "must_confirm": [id...], "has_variables": bool}``；
    调用方（chat 技能 / HTTP 端点 / 迁移脚本）都读这一份，不各写一套判据。
    """
    out: list[dict] = []
    proc = process if isinstance(process, dict) else {}
    for index, step in enumerate(proc.get("steps") or [], 1):
        if not isinstance(step, dict):
            continue
        intent = step.get("intent") if isinstance(step.get("intent"), dict) else {}
        start = _date_from_groups(_match_date(intent.get("time_start")))
        end = _date_from_groups(_match_date(intent.get("time_end")))
        if start or end:
            current = f"{intent.get('time_start') or '?'} 至 {intent.get('time_end') or '?'}"
            out.append(_time_variable(
                vid=f"time:step{index}", scope="intent", step=index, current=current,
                start=start, end=end, open_ended=not (start and end),
                why=f"第 {index} 步取数写死了绝对区间。"))
        elif str(intent.get("time_window") or "").strip():
            out.append({
                "id": f"time:step{index}", "kind": "time_range",
                "label": VARIABLE_LABELS["time_range"], "scope": "intent", "step": index,
                "current": f"相对窗口 {str(intent.get('time_window')).strip()}",
                "auto": "", "auto_label": "", "options": [], "must_confirm": False,
                "why": f"第 {index} 步已是相对窗口，重跑时终点随执行时刻滚动，无需确认。",
            })
        elif str(intent.get("time_range") or "").strip():
            out.append({
                "id": f"time:step{index}", "kind": "time_range",
                "label": VARIABLE_LABELS["time_range"], "scope": "intent", "step": index,
                "current": f"日历档位 {str(intent.get('time_range')).strip()}",
                "auto": "", "auto_label": "", "options": [], "must_confirm": False,
                "why": f"第 {index} 步用的是日历档位（本周/本月…），本身就会滚动，无需确认。",
            })
        site = str(intent.get("site") or "").strip()
        if site:
            out.append({
                "id": f"site:step{index}", "kind": "site", "label": VARIABLE_LABELS["site"],
                "scope": "intent", "step": index, "current": site,
                "auto": "", "auto_label": "", "options": [], "options_source": "authorized_sites",
                "must_confirm": False,
                "why": f"第 {index} 步固定了站点；每次执行是否仍只看这个站，请确认。",
            })
        if intent.get("limit") is not None:
            out.append({
                "id": f"limit:step{index}", "kind": "limit", "label": VARIABLE_LABELS["limit"],
                "scope": "intent", "step": index, "current": str(intent.get("limit")),
                "auto": "", "auto_label": "", "options": [], "must_confirm": False,
                "why": f"第 {index} 步带条数上限；报告要 Top N 还是不限，请确认。",
            })
        for pos, flt in enumerate(intent.get("filters") or []):
            if not isinstance(flt, dict):
                continue
            dim = str(flt.get("dim") or flt.get("by") or flt.get("name") or "").strip()
            if not dim:
                continue
            val = flt.get("value") if flt.get("value") is not None else flt.get("values")
            if val is None or val == "" or val == []:
                continue
            out.append({
                "id": f"filter:step{index}:{pos}", "kind": "filter_literal",
                "label": VARIABLE_LABELS["filter_literal"], "scope": "intent", "step": index,
                "current": f"{dim} {str(flt.get('op') or '').strip()} {val}".strip(),
                "auto": "", "auto_label": "", "options": [], "must_confirm": False,
                "why": f"第 {index} 步的过滤条件写死了取值；重跑时是否仍按这个值，请确认。",
            })

    text = str(question or "")
    for order, match in enumerate(_RANGE_RE.finditer(text), 1):
        groups = match.groups()
        start, end = _date_from_groups(groups[:3]), _date_from_groups(groups[3:])
        out.append(_time_variable(
            vid=f"{id_prefix}time:question:{order}", scope="question", step=0,
            current=match.group(0).strip(),
            start=start, end=end, open_ended=not (start and end),
            why="可复跑问题原文里写死了绝对区间。"))
    for order, match in enumerate(_OPEN_END_RE.finditer(text), 1):
        end = _date_from_groups(match.groups())
        out.append(_time_variable(
            vid=f"{id_prefix}time:question:open{order}", scope="question", step=0,
            current=match.group(0).strip(),
            start=None, end=end, open_ended=True,
            why="可复跑问题原文只给了终点。"))

    return {
        "variables": out,
        "must_confirm": [v["id"] for v in out if v.get("must_confirm")],
        "has_variables": bool(out),
    }


def _match_date(value):
    """从 intent 的时间字段里取 (年, 月, 日) 三元组；不是日期回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    m = re.match(_DATE_PAT, text)
    return m.groups() if m else None


def apply_variable_choices(process, question: str = "", choices=None,
                            id_prefix: str = "") -> tuple[dict, str, list[str]]:
    """把属主确认的口径应用到固化内容上，回 ``(process, question, 变更说明)``。

    ``choices`` 形如 ``{变量 id: {"mode": ..., "value": ...}}``：
    - ``{"mode": "keep"}``（缺省）沿用原值；
    - ``{"mode": "relative", "value": "3M"}`` 时间改相对窗口；
    - ``{"mode": "absolute", "start": "...", "end": "..."}`` 时间改指定区间；
    - ``{"mode": "set", "value": ...}`` 改站点 / 条数上限 / 过滤取值。

    ``id_prefix`` 与 `detect_variables` 同义：只用于筛出问题原文那一段的选择
    （多问题场景下不同问题的序号相同，不隔离会互相串味）。

    变更一律**留痕**：说明进 ``process.variables_note``，由 ``render_process_block``
    原样渲染进提示词，并在报告口径行可见（口径变过不能静默）。
    """
    choices = choices if isinstance(choices, dict) else {}
    proc = json.loads(json.dumps(process)) if isinstance(process, dict) else {}
    text = str(question or "")
    notes: list[str] = []
    recorded: dict = dict(proc.get("variables") or {}) if isinstance(proc.get("variables"), dict) else {}

    def _choice(vid: str) -> dict:
        raw = choices.get(vid)
        return raw if isinstance(raw, dict) else {}

    for index, step in enumerate(proc.get("steps") or [], 1):
        if not isinstance(step, dict):
            continue
        intent = step.get("intent") if isinstance(step.get("intent"), dict) else None
        if intent is None:
            continue
        pick = _choice(f"time:step{index}")
        mode = str(pick.get("mode") or "keep").strip().lower()
        old = f"{intent.get('time_start') or ''} 至 {intent.get('time_end') or ''}".strip(" 至")
        if mode == "relative":
            value = str(pick.get("value") or "").strip()
            if not _RELATIVE_WINDOW_RE.match(value):
                raise ValueError(f"相对窗口 {value!r} 形状不合法（应形如 7d/30d/3M/1y）")
            intent.pop("time_start", None)
            intent.pop("time_end", None)
            intent["time_window"] = value
            notes.append(f"第 {index} 步时间：{old or '原区间'} → 相对窗口 {value}（终点随每次执行滚动）")
            recorded[f"time:step{index}"] = {"mode": "relative", "value": value}
        elif mode == "absolute":
            start, end = str(pick.get("start") or "").strip(), str(pick.get("end") or "").strip()
            if not start or not end:
                raise ValueError("指定区间必须同时给起止日期")
            intent.pop("time_window", None)
            intent["time_start"], intent["time_end"] = start, end
            notes.append(f"第 {index} 步时间：{old or '原区间'} → 指定区间 {start} 至 {end}")
            recorded[f"time:step{index}"] = {"mode": "absolute", "start": start, "end": end}
        pick = _choice(f"site:step{index}")
        if str(pick.get("mode") or "keep").strip().lower() == "set":
            value = str(pick.get("value") or "").strip()
            if not value:
                raise ValueError("站点不能设为空")
            notes.append(f"第 {index} 步站点：{intent.get('site') or '未限定'} → {value}")
            intent["site"] = value
            recorded[f"site:step{index}"] = {"mode": "set", "value": value}
        pick = _choice(f"limit:step{index}")
        if str(pick.get("mode") or "keep").strip().lower() == "set":
            try:
                value = int(pick.get("value"))
            except (TypeError, ValueError):
                raise ValueError("条数上限必须是正整数") from None
            if value <= 0:
                raise ValueError("条数上限必须是正整数")
            notes.append(f"第 {index} 步条数上限：{intent.get('limit')} → {value}")
            intent["limit"] = value
            recorded[f"limit:step{index}"] = {"mode": "set", "value": value}
        for pos, flt in enumerate(intent.get("filters") or []):
            pick = _choice(f"filter:step{index}:{pos}")
            if str(pick.get("mode") or "keep").strip().lower() != "set" or not isinstance(flt, dict):
                continue
            value = pick.get("value")
            dim = str(flt.get("dim") or flt.get("by") or flt.get("name") or "").strip()
            before = flt.get("value") if flt.get("value") is not None else flt.get("values")
            # 成对区间/多值用 values 承载，单值用 value：按原形状回写，不把单值改成列表。
            if "values" in flt or isinstance(before, list):
                flt["values"] = value if isinstance(value, list) else [value]
                flt.pop("value", None)
            else:
                flt["value"] = value
            notes.append(f"第 {index} 步过滤 {dim}：{before} → {value}")
            recorded[f"filter:step{index}:{pos}"] = {"mode": "set", "value": value}

    # 问题原文里的绝对日期：按确认结果改写（留原文在 notes 里，可追溯）。
    if text:
        picks = {k: v for k, v in choices.items()
                 if str(k).startswith(f"{id_prefix}time:question:")}
        if picks:
            text, text_notes = _rewrite_question_dates(text, picks, id_prefix)
            notes.extend(text_notes)
            recorded.update({k: v for k, v in picks.items() if isinstance(v, dict)})

    if recorded:
        proc["variables"] = recorded
    if notes:
        prev = str(proc.get("variables_note") or "").strip()
        merged = "；".join([prev] + notes) if prev else "；".join(notes)
        proc["variables_note"] = merged[:MAX_VALUE_CHARS]
    return proc, text, notes


def _rewrite_question_dates(text: str, picks: dict, id_prefix: str = "") -> tuple[str, list[str]]:
    """按确认结果改写问题原文里的绝对日期，回 ``(新原文, 变更说明)``。

    只改**已确认**的那几段；未给选择（``keep``）的段原样保留 —— 原文是用户的诉求，
    擅自改写不在确认范围内的句子等于替用户改口径。
    """
    notes: list[str] = []
    out = text
    # 区间优先（先替区间，再替单独的"截至"），否则区间里的终点会被当成开端先替掉。
    # 按 span 倒序替换：正序会让后面的偏移量因前面长度变化而错位。
    for pattern, key_prefix in ((_RANGE_RE, "time:question:"),
                                (_OPEN_END_RE, "time:question:open")):
        for order, match in reversed(list(enumerate(pattern.finditer(text), 1))):
            pick = picks.get(f"{id_prefix}{key_prefix}{order}") or {}
            if str(pick.get("mode") or "keep").strip().lower() == "keep":
                continue
            replacement = _question_time_phrase(pick)
            if not replacement:
                continue
            old = match.group(0).strip()
            start, end = match.span()
            out = out[:start] + replacement + out[end:]
            notes.append(f"问题原文时间：{old} → {replacement}")
    notes.reverse()
    return out, notes


def _question_time_phrase(pick: dict) -> str:
    """确认结果 → 写进问题原文的人话时间说法。"""
    mode = str(pick.get("mode") or "keep").strip().lower()
    if mode == "relative":
        value = str(pick.get("value") or "").strip()
        if not _RELATIVE_WINDOW_RE.match(value):
            raise ValueError(f"相对窗口 {value!r} 形状不合法（应形如 7d/30d/3M/1y）")
        for cand, label in COMMON_WINDOWS:
            if cand == value:
                return label
        unit, num = value[-1], value[:-1]
        names = {"d": "天", "w": "周", "M": "个月", "y": "年",
                 "h": "小时", "m": "分钟", "s": "秒"}
        return f"近 {num} {names.get(unit, unit)}"
    if mode == "absolute":
        start, end = str(pick.get("start") or "").strip(), str(pick.get("end") or "").strip()
        if not start or not end:
            raise ValueError("指定区间必须同时给起止日期")
        return f"{start} 至 {end}"
    return ""


def auto_normalize(process, question: str = "") -> tuple[dict, str, list[str]]:
    """把**能确定性换算**的绝对区间自动换成等长相对窗口（存量处理用），回 ``(process, question, 说明)``。

    只动起止齐全的区间（等长天数算得出来）；只有一端的（「截至某天」）**不动**——
    长度未知，替用户选一个就是猜。这类项仍留在 `detect_variables` 的 `must_confirm` 里，
    由重跑/固化时的确认环节拦下（no-silent-degradation：不能静默拿一个猜的窗口充数）。
    """
    detected = detect_variables(process, question)
    choices: dict = {}
    for var in detected["variables"]:
        if var.get("kind") != "time_range" or not var.get("auto"):
            continue
        choices[var["id"]] = {"mode": "relative", "value": var["auto"]}
    if not choices:
        return (process if isinstance(process, dict) else {}), str(question or ""), []
    return apply_variable_choices(process, question, choices)


def _pending_variables(detected: dict, picked: dict) -> list[dict]:
    """必须由人确认、但本次调用里还沿用原值（``mode=keep``）的可变量。"""
    return [v for v in (detected or {}).get("variables") or []
            if v.get("must_confirm")
            and str((picked.get(v["id"]) or {}).get("mode") or "keep").strip().lower() == "keep"]


def require_variables_confirmed(process, question: str = "", choices=None,
                                id_prefix: str = "") -> tuple[dict, str, list[str]]:
    """固化/重跑前的确定性闸：必须由人确认的可变量没确认就抛 ``VariablesUnconfirmed``。

    这是"不要指望模型自觉"的落点：chat 侧模型可能跳过 ask_user 直接调固化动作，
    HTTP 侧用户可能直接点按钮 —— 两种情况都由这一处拦下并给出可操作的确认清单。

    **id 口径（两套不互通，不得混传）**：本函数是**单问题**入口（报告中心重跑/建任务），
    问题级 id 无前缀（``time:question:1``）；多问题入口见
    `require_variables_confirmed_for_questions`，那里的问题级 id 带 ``q{n}:`` 前缀。
    回传错前缀不会被静默接受，而是再次拒收并重新给清单（宁多一轮确认，不错口径）。
    """
    picked = choices if isinstance(choices, dict) else {}
    pending = _pending_variables(detect_variables(process, question, id_prefix), picked)
    if pending:
        raise VariablesUnconfirmed(pending)
    return apply_variable_choices(process, question, choices, id_prefix)


def require_variables_confirmed_for_questions(process, questions, choices=None):
    """**多问题**固化（定时任务）的确定性闸，回 ``(process, 改写后的问题列表, 变更说明)``。

    定时任务一次带多个分析问题，而问题原文里的变量序号是"在这段文字里第几个" ——
    把多个问题拼成一段去识别就会串味（两个问题各有一个 ``time:question:1``，一份选择
    会同时落到两句话上）。所以这里**逐个问题**识别：问题级 id 带 ``q{n}:`` 前缀，
    过程级（intent）变量只判一次。

    清单里的 id 就是 `variables` 入参的键，调用方原样回传即可；**不要**把单问题入口
    （`require_variables_confirmed`）的无前缀 id 传进来 —— 少前缀不会被静默接受，
    而是再次拒收并重新给清单（把无前缀当别名收下，多问题下会串味）。
    """
    picked = choices if isinstance(choices, dict) else {}
    texts = [str(q or "") for q in (questions or [])]
    pending = _pending_variables(detect_variables(process, ""), picked)
    scoped: list[tuple[str, str]] = []
    for index, text in enumerate(texts, 1):
        prefix = f"q{index}:"
        pending += _pending_variables(detect_variables({}, text, prefix), picked)
        scoped.append((prefix, text))
    if pending:
        raise VariablesUnconfirmed(pending)

    proc, _, notes = apply_variable_choices(process, "", picked)
    out_questions: list[str] = []
    for prefix, text in scoped:
        # 过程传空：问题级只改原文，不重复动已经应用过的过程级选择（否则会重复记笔记）。
        sub, new_text, q_notes = apply_variable_choices({}, text, picked, prefix)
        out_questions.append(new_text)
        notes.extend(q_notes)
        recorded = sub.get("variables")
        if isinstance(recorded, dict) and recorded:
            proc["variables"] = {**(proc.get("variables") or {}), **recorded}
        q_note = str(sub.get("variables_note") or "").strip()
        if q_note:
            prev = str(proc.get("variables_note") or "").strip()
            merged = "；".join([prev, q_note] if prev else [q_note])
            proc["variables_note"] = merged[:MAX_VALUE_CHARS]
    return proc, out_questions, notes


# ── 渲染（无人值守提示词段）────────────────────────────────────────────


def _names(value) -> list[str]:
    out: list[str] = []
    for item in (value or []):
        if isinstance(item, dict):
            text = str(item.get("name") or "").strip()
        else:
            text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _describe_predicates(value, label: str) -> str:
    parts: list[str] = []
    for item in (value or [])[:6]:
        if not isinstance(item, dict):
            continue
        dim = str(item.get("dim") or item.get("by") or item.get("name") or "").strip()
        op = str(item.get("op") or "").strip()
        val = item.get("value")
        if not dim:
            continue
        text = f"{dim} {op}".strip()
        if val is not None and val != "":
            text += f" {val}"
        parts.append(text)
    return f"{label} " + "；".join(parts) if parts else ""


def describe_intent(intent: dict) -> str:
    """把一个意图摘要写成一行可读文字（只业务名，供提示词与排查）。"""
    if not isinstance(intent, dict):
        return "（无意图）"
    parts: list[str] = []
    obj = str(intent.get("object") or "").strip()
    if obj:
        parts.append(f"对象「{obj}」")
    for label, key in (("指标", "metrics"), ("维度", "dimensions")):
        names = _names(intent.get(key))
        if names:
            parts.append(f"{label} {'、'.join(names)}")
    derived = _names(intent.get("computed_metrics"))
    if derived:
        parts.append(f"派生指标 {'、'.join(derived)}")
    for label, key in (("过滤", "filters"), ("聚合后过滤", "having"), ("排序", "order")):
        text = _describe_predicates(intent.get(key), label)
        if text:
            parts.append(text)
    if isinstance(intent.get("nest"), dict):
        parts.append("两段聚合（nest）")
    limit = intent.get("limit")
    if limit is not None:
        parts.append(f"limit {limit}")
    for label, key in (("时间窗", "time_window"), ("日历区间", "time_range"),
                       ("时间粒度", "time_grain"), ("时间维度", "time_column")):
        val = str(intent.get(key) or "").strip()
        if val:
            parts.append(f"{label} {val}")
    # 绝对区间单独成段：它是“属主明确要固定这段”的口径，排查时必须一眼看得到，
    # 写进一行文字里反而会被当成普通时间窗。
    start, end = str(intent.get("time_start") or "").strip(), str(intent.get("time_end") or "").strip()
    if start or end:
        parts.append(f"绝对区间 {start or '?'} 至 {end or '?'}")
    for label, key in (("站点", "site"), ("数据源", "datasource")):
        val = str(intent.get(key) or "").strip()
        if val:
            parts.append(f"{label} {val}")
    return "；".join(parts) or "（空意图）"


def render_process_block(process) -> str:
    """把既定过程渲染成无人值守提示词段；空过程回空串（调用方据此不注入空标题）。"""
    if not isinstance(process, dict):
        return ""
    skills = [str(s).strip() for s in (process.get("skills") or []) if str(s).strip()]
    steps = [s for s in (process.get("steps") or []) if isinstance(s, dict)]
    sql_steps = int(process.get("sql_steps") or 0)
    if not skills and not steps and not sql_steps:
        return ""
    lines = [
        "## 本任务既定执行过程（固化自属主上一次真实跑通的分析）",
        "本任务不是从零开始：下面是属主当初在会话里**实际跑通过**的过程，重跑时以它为准。",
        "- 步骤里全是业务名（对象/指标/维度/过滤/时间），不是 SQL；时间口径以每一步写明的为准："
        "写的是相对窗口（time_window）就照用、**不要改写成绝对日期**；写的是绝对区间"
        "（time_start/time_end）说明属主明确要固定那段，照用并在报告里写明区间。",
        "- 步骤是「上次怎么取数」的事实，不是禁令：数据或口径确实变了就按事实调整，"
        "并在结论里写明偏离了第几步、为什么。",
        "- 不得跳过取数直接凭常识或系统表给结论：每一步仍要真的调 run_semantic_query 拿到数据。",
    ]
    note = str(process.get("variables_note") or "").strip()
    if note:
        # 口径变更必须看得见：模型照抄上一版正文里的旧区间就会把变更盖掉。
        lines.append(f"- ⚠ 属主已把可重复执行的参数口径确认/调整过：{note}。"
                     "报告的统计口径行必须按新口径写明（含相对窗口的终点为本次执行时刻），"
                     "不得再写回原来的绝对区间。")
    if process.get("incomplete"):
        lines.append("- ⚠ 固化时部分步骤的入参在落库时被截断，这里只保留了能确认的部分；"
                     "拿不准的字段按名称依据（get_metrics / 知识库语义层文档）重新确认，不要照抄残缺值。")
    omitted = int(process.get("steps_omitted") or 0)
    if omitted:
        lines.append(f"- ⚠ 另有 {omitted} 步超出固化上限未登记。")
    if sql_steps:
        lines.append(f"- 过程中有 {sql_steps} 步是受治理的裸 SQL 取数（execute_sql）：SQL 形状不可固化，"
                     "重跑时须自行构造等价查询并先过 check_sql。")
    if skills:
        lines.append("")
        lines.append("### 本任务用到的技能（作业细则不常驻提示词；首次用到该域工具时随结果送达）")
        lines.extend(f"- {name}" for name in skills)
    if steps:
        lines.append("")
        lines.append("### 取数步骤（按序）")
        for index, step in enumerate(steps, 1):
            tool = str(step.get("tool") or "run_semantic_query")
            lines.append(f"{index}. {tool}：{describe_intent(step.get('intent') or {})}")
    return "\n".join(lines)
