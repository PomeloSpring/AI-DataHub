"""语义层跨语言唯一契约 —— JSON Schema 导出 + 错误口径（Phase 6 契约先行）。

`SemanticQuery` / `SemanticResult`（models.py，全部 `extra="forbid"`）是跨语言唯一契约：
本模块导出其 JSON Schema（前端/外部客户端/CI 据此生成类型与校验），并登记
**错误码与对外失败文案的唯一口径**（护栏 §7）：

- 引擎原始错误仅进服务端日志，对外一律通用文案（`EXEC_FAIL_HINT`）；
- 对外下发文本绝不回显 SQL/数据源/主机/账号/IP/物理表（`LEAK_KEYWORDS` 过滤）；
- 场景特化文案（如数据集换源提示、DAG 节点提示）须自行保证不含敏感细节，
  执行阶段失败的通用口径以本模块为唯一真源。
"""

from __future__ import annotations

import enum
import logging
from typing import Any

from backend.semantics.models import (
    SemanticFilter,
    SemanticOrder,
    SemanticQuery,
    SemanticResult,
)

logger = logging.getLogger(__name__)

CONTRACT_VERSION = "1.0"


class ErrorCode(str, enum.Enum):
    """对外稳定错误码（SemanticError.code）。只增不改，跨版本兼容。"""

    INVALID_INTENT = "INVALID_INTENT"         # intent 非法/含 SQL 字段被拒
    UNBOUND = "UNBOUND"                       # 对象未绑定到任何物理表
    NO_IDENTITY = "NO_IDENTITY"               # 无可信身份（fail-closed）
    FORBIDDEN = "FORBIDDEN"                   # 权限拒绝（数据源/表/列 RBAC）
    GUARDRAIL_BLOCKED = "GUARDRAIL_BLOCKED"   # 护栏拒绝（full_scan/size/LIMIT 等）
    RLS_BLOCKED = "RLS_BLOCKED"               # RLS 改写失败/行策略拒绝
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"   # 高风险需提案审批
    EXEC_FAILED = "EXEC_FAILED"               # 执行阶段失败（对外通用文案）
    INTERNAL = "INTERNAL"                     # 语义层内部错误（对外通用文案）


# 执行阶段失败对外统一文案（原始报错仅进服务端日志，护栏 §7）。
EXEC_FAIL_HINT = (
    "取数在执行阶段失败（通常是数据源连接/凭据或物理表暂不可用）。这是系统侧问题，"
    "与你的查询意图无关。请勿猜测或向用户展示数据源主机、账号、IP、生成的 SQL 等细节，"
    "建议稍后重试或联系管理员核实数据源可用性。"
)

# 执行失败的**分类口径**（类别进日志与结果标注，对外只给类别 + 可操作下一步）。
# 为什么不能一律回 EXEC_FAIL_HINT：它把每个执行失败都说成“连接/凭据暂不可用，建议
# 稍后重试”，而 1064/1054/1146 这类是**确定性缺陷**（方言不符、表/列不存在、选错源），
# 重试永远复现。历史缺陷（会话 1783069459277）：SLS/Presto 方言的 SQL 被选到了本站的
# MySQL 业务库上，服务端报 1064（能报 1064 就说明连接是通的），而模型拿到“连接失败”文案后
# 向用户报“数据源在执行阶段连接失败（系统侧问题）+建议稍后重试”——真因被掩成抖动。
#
# 2026-12-15 补两类（会话 1783069459386 现网取证）：旧口径把 `timed out` 一律算进
# `connectivity`，于是「9M 行大表无时间窗聚合撞满读超时」也被说成“连接/凭据暂不可用，
# 稍后重试”。模型据此认为“再试一次也许就好”，用**同一姿势**（同样不带 time_window、
# 同样跨对象 JOIN）隔 1 分钟重发，再烧 30s，两轮 60s 白耗后只能 ask_user——而正确处置是
# 先探量再收窄区间。故把「查询超时」从连接故障里拆出来单独成档，文案给探量/收窄动作。
# `connectivity` 仍保留**显式连接类**判据（2002/2003/can't connect 等），所以
# “2003 Can't connect ... (110 Connection timed out)” 这类连不上的抖动不会被抢进超时档。
_SQL_SHAPE_MARKERS = ("1064", "syntax error", "parse error", "mismatched input",
                      "unexpected token", "not a valid sql")
_MISSING_OBJECT_MARKERS = ("1146", "1054", "unknown table", "unknown column",
                           "no such table", "no such column", "table not found",
                           "column not found", "does not exist", "doesn't exist",
                           "cannot resolve", "logstore does not exist")
_CONNECTIVITY_MARKERS = ("2002", "2003", "1045", "1040", "access denied", "authentication",
                         "connection refused", "connection timed out", "connection timeout",
                         "could not connect", "too many connections", "unreachable",
                         "reset by peer", "broken pipe",
                         "unknownhost", "no route to host", "name or service not known",
                         "can't connect", "cannot connect", "unable to connect")
# 查询已下发、引擎侧跑不完/被中断：读超时、超语句预算、锁等待、执行中被 kill。
_QUERY_TIMEOUT_MARKERS = ("timeout", "timed out", "max_execution_time",
                          "exceeded the maximum", "lock wait timeout",
                          "lost connection to server during query",
                          "lost connection to mysql server during query",
                          "killed", "cancelled by", "canceling statement")
# 跨对象 JOIN 引入同名列后，主表裸列被引擎判歧义（MySQL 1052 / PG ambiguous column
# name / Presto "is ambiguous"）。它既不是“列不存在”也不是方言不符：处置方向是给
# 列加表限定或改问主对象自身维度，而不是换引号写法（历史缺陷：planner 主表列不带
# 前缀，`COUNT(DISTINCT serial_number)` 与 JOIN 侧同名列撞车，31ms 即错被说成抖动）。
_AMBIGUOUS_COLUMN_MARKERS = ("1052", "is ambiguous", "ambiguous column",
                             "column is ambiguous", "ambiguous reference")
# 聚合形状非法：SELECT 里的非聚合列既没进 GROUP BY 也没套聚合函数（Presto/SLS 与
# MySQL 严格模式的原始文本）。**单列一类**而不混进 `sql_dialect`：它不是方言问题，
# 换源/改标识符引号都不会好，处置方向是改聚合声明（历史缺陷 2026-11-13：数据集
# `agg=NONE` 预聚合度量与维度同选时编出非法 SQL，因本类无判据而退成“稍后重试”）。
# 不用裸 `1140` 做判据：数字会撞上无关文本，而 MySQL 那句必含
# “not in GROUP BY clause”。
_GROUP_BY_MARKERS = ("must be an aggregate expression", "not in group by clause",
                     "column must be in the group by", "only_full_group_by")

# 查询超时的对外处置（不含 SQL/表名/主机，护栏 §7）：把“先确认量级再定策略”交给模型。
QUERY_TIMEOUT_HINT = (
    "本次查询已下发到数据源，但在读超时预算内没有跑完（这**不是**连接或凭据问题，"
    "用同样的姿势重试还会超时）。请先用 probe_object_scale 查该对象的数据量级，再据结果定策略："
    "补 time_window/time_range 收窄统计区间；把过滤条件落在**主对象自己已登记的维度**上"
    "（跨对象 JOIN 侧的过滤不会减少主表扫描量）；去掉高基数分组或改小 limit；"
    "量级大到连计数都跑不出来时，如实改走预制数据集/物化通道而不是反复重试语义查询。"
    "不得据此向用户说“数据源不可用”，也不得回显生成的 SQL。")

AMBIGUOUS_COLUMN_HINT = (
    "本次查询要关联其他对象的字段，而两张表存在同名列，引擎无法判断该取哪一列"
    "（这是确定性缺陷，重试不会好）。请改用主对象**自身已登记**的维度/指标提问，"
    "或去掉跨对象限定名（形如「对象名.业务名」的引用）；不要把物理列名写进意图。"
    "不得向用户回显生成的 SQL，也不得据此说“数据源不可用”。")


def failure_hint_for(category: str, db_type: str = "") -> str:
    """错因类别 → 对外处置文案（`classify_exec_failure` 的第二返回位，单一实现）。

    为何单独可取：抛错方（`governed_query` / `semantics.execute`）在原始引擎异常还在手上时
    已把类别写进异常（`exec_category` / `detail['failure_category']`），调用方只该
    **取类别 + 取文案**，不得拿翻译后的中文再判一遍（判据是 1052/does not exist 这类
    英文标记，对译文必失配→确定性缺陷被说成“稍后重试”）。
    未识别类（含 connectivity 与空类别）回 `EXEC_FAIL_HINT`：归类失败不得编造原因。
    """
    cat = str(category or "").strip()
    src = f"（目标源类型：{db_type}）" if db_type else ""
    if cat == "ambiguous_column":
        return AMBIGUOUS_COLUMN_HINT
    if cat == "query_timeout":
        return QUERY_TIMEOUT_HINT
    if cat == "missing_object":
        return (f"目标数据源里没有这条 SQL 引用的表或列{src}。这是确定性失败，重试不会好："
                "表名/列名请先用 get_table_schema 或 search_metadata 确认（不要把语义对象名当表名用），"
                "并核对本次选定的数据源/站点是否就是数据所在的那个源。"
                "不得向用户展示物理表名/列名，也不得据此说“该站点无数据”。")
    if cat == "sql_shape":
        return (f"查询的聚合形状被目标数据源拒绝{src}：SELECT 里的非聚合列既没进 GROUP BY，也没套聚合函数。"
                "这是确定性失败，重试不会好：请核对度量的聚合声明（正文已预聚合的列不要再按维度二次聚合，"
                "直接取列绘图），或把分组补进正文的聚合口径。不得据此向用户说“数据源不可用”。")
    if cat == "sql_dialect":
        return (f"SQL 与目标数据源的方言不匹配{src}，被服务端拒绝。这是确定性失败，重试不会好："
                "请按目标源方言重写标识符引号、时间列与函数（不同方言系对双引号标识符、"
                "UNIX 时间函数、内置时间列的写法不同）；若目标源选错了，改用 datasource（业务名）"
                "显式指向数据真正所在的那个源。不得向用户回显生成的 SQL。")
    return EXEC_FAIL_HINT


def failure_category_of(exc) -> str:
    """从异常上读**已分好**的错因类别（抛错方在原始引擎异常还在手上时写进来的）。

    两个载体同一含义：`governed_query` 的 `RuntimeError.exec_category`（raw SQL 路）与
    `SemanticError.detail['failure_category']`（语义路）。拿不到回 ''，由调用方按原文判一次。
    """
    cat = str(getattr(exc, "exec_category", "") or "").strip()
    if cat:
        return cat
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        return str(detail.get("failure_category") or "").strip()
    return ""


# 判序即优先级（与 `classify_exec_failure` docstring 一致）：列歧义 → 连接/凭据 → 查询超时
# → 表/列不存在 → 聚合形状 → 方言/语法。后面的文本常与前面共现，顺序颠倒会误诊。
_CATEGORY_MARKERS: tuple[tuple[tuple[str, ...], str], ...] = (
    (_AMBIGUOUS_COLUMN_MARKERS, "ambiguous_column"),
    (_CONNECTIVITY_MARKERS, "connectivity"),
    (_QUERY_TIMEOUT_MARKERS, "query_timeout"),
    (_MISSING_OBJECT_MARKERS, "missing_object"),
    (_GROUP_BY_MARKERS, "sql_shape"),
    (_SQL_SHAPE_MARKERS, "sql_dialect"),
)


def classify_exec_failure(reason: str, db_type: str = "") -> tuple[str, str]:
    """按原始异常文本归类执行失败 → (类别, 对外文案)。

    对外文案只说类别与下一步，不含 SQL、表名、主机、账号（护栏 §7）；
    认不出来时回 `EXEC_FAIL_HINT`（归类失败不得编造原因）。
    优先级见 `_CATEGORY_MARKERS` 行注：先判“不存在”能避免把缺表归成语法错；聚合形状排在
    方言之前，否则 Presto 那句会被 `syntax error` 类标记误报成“方言不匹配”；
    连接类必须排在超时之前，否则 `2003 Can't connect ... Connection timed out` 会被
    说成“查询跑不完”，而真因是根本没连上。
    **只能对原始引擎异常调用**：已翻译成中文的文案请走 `failure_category_of`。
    """
    text = str(reason or "").lower()
    for markers, category in _CATEGORY_MARKERS:
        if any(m in text for m in markers):
            return category, failure_hint_for(category, db_type)
    return "unclassified", EXEC_FAIL_HINT


# 可能泄露物理表/数据源/catalog 的告警关键字，不随结果对外下发。
LEAK_KEYWORDS = ("physical_table", "catalog", "datasource", "catalog_ref", "not in adh_table_info")

# 闸门拦截环节 -> 对外错误码（gates.blocked_at 口径）
BLOCK_CODE_MAP: dict[str, ErrorCode] = {
    "intent": ErrorCode.INVALID_INTENT,
    "binding": ErrorCode.UNBOUND,
    "identity": ErrorCode.NO_IDENTITY,
    "permission": ErrorCode.FORBIDDEN,
    "preflight": ErrorCode.GUARDRAIL_BLOCKED,
    "proposal": ErrorCode.GUARDRAIL_BLOCKED,
    "rls": ErrorCode.RLS_BLOCKED,
    "approval": ErrorCode.APPROVAL_REQUIRED,
    "execute": ErrorCode.EXEC_FAILED,
}


class SemanticError(Exception):
    """语义层对外错误。message 一律为可安全下发的通用/声明式文案。

    原始引擎错误不得进 message（仅 logger），detail 仅在服务内消费、不得整包下发。
    """

    def __init__(self, code: ErrorCode, message: str, *,
                 blocked_at: str = "", detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.blocked_at = blocked_at
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        """对外安全投影（LLM/前端只拿这个，不拿 detail）。"""
        return {"error": self.message, "code": self.code.value, "blocked_at": self.blocked_at}


def safe_warnings(*groups: list[str] | None) -> list[str]:
    """过滤掉会泄露物理表/数据源/catalog 细节的告警，仅保留可下发文本。"""
    out: list[str] = []
    for ws in groups:
        for w in (ws or []):
            lw = str(w).lower()
            if any(k in lw for k in LEAK_KEYWORDS):
                continue
            if w and w not in out:
                out.append(w)
    return out


#: ``unresolved[].reason`` 的白名单（数据契约，见 spec §5.1）。
#: 前四项由 planner 产出；后三项是工具层对三类失败的**事实判定**（D4 三分类），
#: 必须与 ``unbound/forbidden/no_source`` 一一对应，不得互相借用。
UNRESOLVED_REASONS = (
    "fuzzy_rejected", "unresolved", "not_found", "no_join_path",
    "unbound", "forbidden", "no_source",
)
UNRESOLVED_TYPES = ("metric", "dimension", "object", "filter")
_UNRESOLVED_MAX_ITEMS = 8
_UNRESOLVED_MAX_TERM_CHARS = 64
_UNRESOLVED_MAX_CANDIDATES = 8


def safe_unresolved(provenance: dict | None = None, *, reason: str = "", term: str = "",
                    type: str = "", candidates: list | None = None) -> list[dict]:
    """把缺口归一到可下发的 ``unresolved[]``（护栏 §7：只留业务名）。

    两个来源合流：

    * ``provenance["unresolved_terms"]``：planner 已产出的结构化缺口（F1），
      这里只做白名单/长度/去重裁剪，**不重算分类**（分类是 planner 的职责）；
    * 单条显式构造：未定源/未绑定/无权三个分支没有 provenance，
      由工具层按事实传入 ``reason``（``no_source``/``unbound``/``forbidden``）。

    为什么必须有这一层而不是直接透传：provenance 里可能带有 planner 的内部字段
    （resolution 档位、物理列名），而 ``candidates`` 是对 LLM 的**业务名清单**。
    与 :func:`safe_warnings` 同一取向——白名单取值，越界即丢，不猜。
    """
    out: list[dict] = []

    def _add(item_term, item_type, item_reason, item_cands) -> None:
        t = str(item_term or "").strip()[:_UNRESOLVED_MAX_TERM_CHARS]
        if not t:
            return
        r = str(item_reason or "").strip()
        ty = str(item_type or "").strip()
        cands: list[str] = []
        for c in (item_cands or []):
            cc = str(c or "").strip()[:_UNRESOLVED_MAX_TERM_CHARS]
            if not cc or any(k in cc.lower() for k in LEAK_KEYWORDS):
                continue
            if cc not in cands:
                cands.append(cc)
        entry = {
            "term": t,
            # 非白名单值一律置空：宁可少一个字段，也不把内部枚举透出去
            "type": ty if ty in UNRESOLVED_TYPES else "",
            "reason": r if r in UNRESOLVED_REASONS else "unresolved",
            "candidates": cands[:_UNRESOLVED_MAX_CANDIDATES],
        }
        if not any(x["term"] == t and x["reason"] == entry["reason"] for x in out):
            out.append(entry)

    for item in ((provenance or {}).get("unresolved_terms") or []):
        if isinstance(item, dict):
            _add(item.get("term"), item.get("type"), item.get("reason"),
                 item.get("candidates"))
        else:
            _add(item, "", "", [])
    if str(term or "").strip():
        _add(term, type, reason, candidates)
    return out[:_UNRESOLVED_MAX_ITEMS]


def sanitize_execute_reason(reason: str, blocked_at: str = "", db_type: str = "") -> str:
    """执行阶段原始报错（可含 MySQL Access denied/IP）仅进服务端日志，对外回分类后的可操作文案。

    非执行阶段的拒绝原因（闸门声明式文案）原样返回。
    口径与 `classify_exec_failure` 同源：不得把确定性的方言/缺表失败说成“稍后重试”（历史缺陷：
    会话 1783069459277 的 1064 被掩成“数据源连接失败（系统侧问题）”）。
    """
    reason = str(reason or "")
    if blocked_at == "execute" or reason.startswith("执行失败"):
        category, hint = classify_exec_failure(reason, db_type)
        logger.error("[semantics] execute-stage failed (%s, detail server-side only): %s",
                     category, reason)
        return hint
    return reason


def block_code(blocked_at: str) -> ErrorCode:
    """闸门拦截环节 -> 稳定错误码。未知环节按内部错误兜底（fail-loud 不吞）。"""
    return BLOCK_CODE_MAP.get(blocked_at or "", ErrorCode.INTERNAL)


class InFilterTooManyKeysError(ValueError):
    """`in`/`nin` 单批键数超过 `SEMANTIC_IN_FILTER_MAX_KEYS`（SQL 下发前硬拒）。"""

    error_code = "IN_FILTER_TOO_MANY_KEYS"


#: `tool_error_meta` 默认元数据表：只写稳定机器可读口径，不替代 `failure_category`。
_TOOL_ERROR_DEFAULTS: dict[str, tuple[str, bool, str]] = {
    "GOVERNANCE_BLOCKED": ("governance", False,
                         "权限或治理策略拒绝，禁止换工具或换参数绕过；请核对授权范围或如实告知用户。"),
    "QUERY_TIMEOUT": ("execute", True,
                      "查询超时：请用 time_window/time_range 收窄时间窗或先 probe_object_scale 探量后再试。"),
    "DATASOURCE_AMBIGUOUS": ("binding", True,
                             "数据源多义：请从候选业务名中带 site（站点业务名）或 datasource（源业务名）指定其一，不要猜。"),
    "SOURCE_NOT_RESOLVED": ("binding", True,
                            "未确定生效数据源：请带 site 或 datasource（业务名）指定后重试。"),
    "OBJECT_UNBOUND_ON_SOURCE": ("binding", False,
                                 "该对象在当前生效源未绑定：先用 get_metrics 核对对象目录，或换已部署该对象的 site/datasource。"),
    "NEEDS_SCALE_PROBE": ("plan", True,
                          "未收窄跨对象关联：先调 probe_object_scale 探量，再补时间窗/主对象过滤或确认 confirm_unbounded_join。"),
    "INVALID_INTENT_FIELD": ("validate", True, "按合法契约字段与业务名修正 intent 后重试。"),
    "INVALID_INTENT_SHAPE": ("validate", True,
                             "intent_json 传单个 JSON 对象；多条 intent 请改用 intents_json（JSON 数组，≤8 条）。"),
    "UNRESOLVED_FIELD_NAME": ("plan", True,
                              "存在未解析的指标/维度/过滤字段，已拒绝按缺条件执行；请用 get_metrics(object=...) 核对名称或从候选中选择。"),
    "TIME_FILTER_UNRESOLVED": ("plan", True,
                               "时间过滤未生效，已拒绝裸跑；请核对可用业务时间维度名并显式传 time_column（快照主档统计存量请去掉时间窗）。"),
    "BATCH_LIMIT_EXCEEDED": ("validate", True,
                             "单批 limit 超过上限；请调小单批 limit 或用分页迭代器 iter_semantic_pages / 自动分页导出拉取多页。"),
    "IN_FILTER_TOO_MANY_KEYS": ("validate", True,
                                "in/nin 单批键数超上限；请在脚本中按 ≤500（建议 100~200）切分 keys[i:i+200] 循环查询后本地合并。"),
    "PAGE_INCOMPLETE": ("execute", True, "分页页数据不完整或被闸门截断，未落盘；请减小 page_size 后重试。"),
    "BATCH_PAGE_BY_REQUIRED": ("validate", True,
                               "结果超过单批上限且维度不唯一，请给 page_by 指定一个唯一业务键维度名。"),
}


def tool_error_meta(
    error_code: str | ErrorCode = "",
    *,
    stage: str = "",
    retryable: bool | None = None,
    retry_hint: str = "",
    failure_category: str = "",
    blocked_at: str = "",
) -> dict[str, Any]:
    """统一产出工具错误的 `error_code` / `stage` / `retryable` / `retry_hint`（纯函数）。

    复用既有 `ErrorCode` 与 `failure_category`，不另造平行错误体系；`failure_category` 原样保留。
    """
    code = str(error_code.value if isinstance(error_code, ErrorCode) else (error_code or "")).strip()
    cat = str(failure_category or "").strip()
    b_at = str(blocked_at or "").strip()

    if code in _TOOL_ERROR_DEFAULTS:
        def_stage, def_retry, def_hint = _TOOL_ERROR_DEFAULTS[code]
        return {
            "error_code": code,
            "stage": stage or def_stage,
            "retryable": def_retry if retryable is None else bool(retryable),
            "retry_hint": retry_hint or def_hint,
        }

    # 未显式指定细分码时按既有 ErrorCode / failure_category / blocked_at 归类
    if (code in (ErrorCode.FORBIDDEN.value, ErrorCode.NO_IDENTITY.value, ErrorCode.RLS_BLOCKED.value)
            or b_at in ("permission", "identity", "rls")):
        mapped = "GOVERNANCE_BLOCKED"
    elif cat == "query_timeout":
        mapped = "QUERY_TIMEOUT"
    elif code == ErrorCode.UNBOUND.value:
        mapped = "OBJECT_UNBOUND_ON_SOURCE"
    elif code == ErrorCode.INVALID_INTENT.value:
        mapped = "INVALID_INTENT_FIELD"
    elif code == ErrorCode.APPROVAL_REQUIRED.value:
        mapped = "GOVERNANCE_BLOCKED"
    else:
        mapped = code or "INTERNAL_EXECUTION_ERROR"
    def_stage, def_retry, def_hint = _TOOL_ERROR_DEFAULTS.get(
        mapped, (stage or "execute", False if mapped == "GOVERNANCE_BLOCKED" else True, ""))
    return {
        "error_code": mapped,
        "stage": stage or def_stage,
        "retryable": def_retry if retryable is None else bool(retryable),
        "retry_hint": retry_hint or def_hint,
    }


# 治理串里“冒号后是逗分隔的物理列清单”的那一类前缀（enforcer.policies_applied 口径）
_GOVERNANCE_COL_PREFIXES = ("sensitive_block", "sensitive_fields", "hidden_columns", "column_policy")


def safe_governance_notes(
    applied_rls: list[str] | None,
    masked_columns: list[str] | None,
    label_map: dict[str, str] | None = None,
    *,
    redact: list[str] | None = None,
) -> dict[str, list[str]]:
    """把治理生效信息里的**物理列名**换成业务名（护栏 §7：数据源对 LLM 是黑盒）。

    入参形如 `"sensitive_block:activator_ip,mobile"`（全局敏感基线按列名登记，跨源
    同名即在册，**对所有数据源生效是正确设计**）。直接下发会出两类事：
      1) 物理列名进 LLM 视野后被转述给用户（历史缺陷：回答里出现 `activator_ip`）；
      2) 模型拿“某个字段的治理策略”去推断**另一个字段**被屏蔽/不存在
         （历史缺陷：基线里的 `activator_ip` 被推断成“RUM 的 IP 字段被合规屏蔽”，
         而 RUM 的 IP 是 `net.ip`，是另一个字段）。

    口径：
      - 能映到本对象列（label_map: 物理列 -> 业务名）→ 只报业务名；
      - 映不到 → **不列名**，只报数量并明确“只约束它自己那几列，不得跨字段推断”；
        被 block 的列定义上不会返回，该陈述可验证，不是降级掩盖；
      - 非列清单类条目过 `LEAK_KEYWORDS` 与 `redact`（物理表名）后才保留；
      - 原始策略串仍完整留在服务端 provenance/审计与评测契约里，本函数只影响对 LLM 下发。
    """
    lm: dict[str, str] = {}
    for col, name in (label_map or {}).items():
        for key in (str(col), str(col).rsplit(".", 1)[-1]):
            if key:
                lm.setdefault(key.lower(), str(name))
    redacts = [str(r) for r in (redact or []) if r]

    def _label_of(token: str) -> str:
        t = token.strip().lower()
        return lm.get(t) or lm.get(t.rsplit(".", 1)[-1]) or ""

    def _redactable(text: str) -> bool:
        low = text.lower()
        return any(k in low for k in LEAK_KEYWORDS) or any(r.lower() in low for r in redacts)

    notes: list[str] = []
    for raw in list(applied_rls or []):
        s = str(raw or "").strip()
        if not s:
            continue
        kind, _, payload = s.partition(":")
        tokens = [t.strip() for t in payload.split(",") if t.strip()] if payload else []
        if kind in _GOVERNANCE_COL_PREFIXES and tokens:
            named = [lbl for lbl in (_label_of(t) for t in tokens) if lbl]
            if named:
                uniq = sorted(set(named))
                extra = len(tokens) - len(named)
                text = f"{kind}: 已对 {len(uniq)} 列生效（{'、'.join(uniq)}）"
                if extra > 0:
                    text += f"；另有 {extra} 个受管控列是其他字段（不同列名），未作用于本次结果"
                notes.append(text)
            else:
                notes.append(
                    f"{kind}: 全局敏感字段基线在册 {len(tokens)} 列（按列名匹配、对所有数据源生效），"
                    "本次查询的字段与它们是不同列名：基线只约束它自己那几列，"
                    "不得据此推断别的字段被屏蔽/不存在；某字段是否可用只看 get_metrics 目录与实际取数"
                )
            continue
        if _redactable(s):
            continue
        if s not in notes:
            notes.append(s)

    masked_out: list[str] = []
    unmapped = 0
    for col in list(masked_columns or []):
        lbl = _label_of(str(col))
        if lbl:
            if lbl not in masked_out:
                masked_out.append(lbl)
        else:
            unmapped += 1
    if unmapped:
        masked_out.append(f"另有 {unmapped} 个脱敏列是其他字段（不同列名），未作用于本次结果")
    return {"applied_rls": notes, "masked_columns": masked_out}


def export_schemas() -> dict[str, Any]:
    """导出跨语言唯一契约的 JSON Schema（OpenAPI 可直接 $ref）。

    SemanticQuery/SemanticResult 各自携带 $defs（SemanticFilter/SemanticOrder/
    ResultColumn 等嵌套模型），additionalProperties=false 由 extra="forbid" 保证。
    """
    return {
        "contract_version": CONTRACT_VERSION,
        "SemanticQuery": SemanticQuery.model_json_schema(),
        "SemanticResult": SemanticResult.model_json_schema(),
        "SemanticFilter": SemanticFilter.model_json_schema(),
        "SemanticOrder": SemanticOrder.model_json_schema(),
    }
