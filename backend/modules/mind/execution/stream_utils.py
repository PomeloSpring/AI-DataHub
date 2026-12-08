"""执行层流式可观测工具 — 工具事件跟踪与输出限长.

参考项目(ChatBI)streamProcessor 的设计:工具输出在 chat 时间线上
展示时做限长与摘要,避免大结果撑爆前端;ToolEventTracker 供
claude/qoder SDK 适配器共享,将 SDK 消息流中的 ToolUseBlock /
ToolResultBlock 映射为 tool_start / tool_result 流事件,并累计
完整 tool_calls 供 done 事件持久化(历史消息回放)。
"""

import json
import logging
import re
import time

from backend.core.analysis_process import summarize_tool_input

logger = logging.getLogger(__name__)

# ── 工具输出展示限长 ──────────────────────────────────────────────

DEFAULT_TOOL_DISPLAY_LIMIT = 2000
TOOL_OUTPUT_LIMITS: dict[str, int] = {
    "execute_sql": 8000,
    "get_table_schema": 8000,
    "search_metadata": 4000,
    "knowledge_search": 4000,
    # 血缘回包含链路 + 每表新鲜度（多站时 5 条上游）：2000 会把 freshness 截掉，
    # 而“数据新不新”恰恰是下钻时最该看见的一段。
    "get_lineage": 4000,
}
TRUNCATE_SUFFIX = "\n... (truncated)"


def tool_display_limit(tool: str) -> int:
    """按工具名取展示长度上限;mcp__server__tool 匹配尾段工具名."""
    name = (tool or "").rsplit("__", 1)[-1]
    return TOOL_OUTPUT_LIMITS.get(name, DEFAULT_TOOL_DISPLAY_LIMIT)


def truncate_for_display(text: str, limit: int) -> str:
    if text is None:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + TRUNCATE_SUFFIX


def extract_result_text(content) -> str:
    """ToolResultBlock.content → 展示文本.

    content 可能是 str,也可能是 TextBlock/dict 列表(SDK 差异),
    逐项提取 text 后拼接。
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(str(getattr(item, "text", "") or ""))
        return "\n".join(p for p in parts if p)
    return str(content)


def cap_arguments(arguments, max_str_len: int = 300) -> dict:
    """工具入参限长:字符串值截断,避免大参数(如文件内容)撑爆 SSE."""
    if not isinstance(arguments, dict):
        return {}
    out = {}
    for k, v in arguments.items():
        if isinstance(v, str) and len(v) > max_str_len:
            out[k] = v[:max_str_len] + "..."
        else:
            out[k] = v
    return out


# ── knowledge_search 引用摘要（轻量、不受落库截断影响）───────────────────

_KNOWLEDGE_TOOLS = {"knowledge_search", "search_business_knowledge"}
# 从 chunk 正文提取标题（与前端 sourceTitleOf 同口径）
_HEADING_OBJ = re.compile(r"^##\s*业务对象[:：]\s*([^(（\n]+)", re.MULTILINE)
_HEADING_MODEL = re.compile(r"^#\s*本体模型[:：]\s*(.+)$", re.MULTILINE)
#: 每段命中正文随摘要落库的长度。侧栏「查看命中内容」要能读到一段像样的文字
#: （排查知识是否不全/错误、或直接学习），但不能把 3×2400 的检索结果整份再存一遍；
#: 上界 = 6 段 × (标题 60 + 库名 80 + 正文 400)，完整原文仍在该轮执行过程里。
_CITATION_EXCERPT_CHARS = 400
_CITATION_MAX_SOURCES = 6


def _is_knowledge_tool(name: str) -> bool:
    return (name or "").rsplit("__", 1)[-1] in _KNOWLEDGE_TOOLS


def _extract_citation_summary(raw: str) -> list[dict]:
    """从 knowledge_search 原始 JSON 提取轻量引用摘要。

    返回 ``[{question, sources: [{title, knowledge_base, excerpt, excerpt_truncated}]}]``。

    必须在**原始结果**上抽取（早于展示限长与落库截断）：`result` 对知识检索几乎
    总被截断（3 段 × 2400 字 > 4000 上限 → JSON 半截解析不了），只存标题的话
    侧栏「查看知识内容」对绝大多数会话都是空的。体积受 `_CITATION_MAX_SOURCES` ×
    `_CITATION_EXCERPT_CHARS` 封顶，不受 CONV_TOOL_RESULT_MAX_CHARS 截断影响。
    """
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    groups = data.get("results") if isinstance(data.get("results"), list) else (
        [data] if data else [])
    out: list[dict] = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        question = str(g.get("question") or "").strip()[:80]
        sources: list[dict] = []
        seen: set[tuple] = set()
        for chunk in (g.get("chunks") or []):
            if not isinstance(chunk, dict):
                continue
            title = str(chunk.get("title") or "").strip()[:60]
            content = str(chunk.get("content") or "")
            if not title:
                m = _HEADING_OBJ.search(content)
                if m:
                    title = f"业务对象 · {m.group(1).strip()[:40]}"
                else:
                    m2 = _HEADING_MODEL.search(content)
                    if m2:
                        title = f"本体模型 · {m2.group(1).strip()[:40]}"
            kb = str(chunk.get("knowledge_base") or "").strip()[:80]
            # 同标题不同库是两处出处，不能按标题合并掉（与 _citations_of 同口径）
            key = (title, kb)
            if not title or key in seen:
                continue
            seen.add(key)
            text = content.strip()
            excerpt = text[:_CITATION_EXCERPT_CHARS]
            sources.append({
                "title": title,
                "knowledge_base": kb,
                "excerpt": excerpt,
                "excerpt_truncated": len(text) > len(excerpt),
            })
        if sources:
            out.append({"question": question, "sources": sources[:_CITATION_MAX_SOURCES]})
    return out


# ── 工具事件跟踪器 ────────────────────────────────────────────────


class ToolEventTracker:
    """跟踪 SDK 消息流中的工具调用,产出前端时间线事件.

    用法(适配器 _consume_stream 内):
    - AssistantMessage.ToolUseBlock → on_tool_use()  → yield tool_start
    - UserMessage.ToolResultBlock   → on_tool_result() → yield tool_result
    结束后 calls / count 写入 ExecutionResult.meta,供 done 事件
    携带完整 tool_calls 与统计信息。
    """

    def __init__(self):
        self._t0: dict[str, float] = {}
        self._names: dict[str, str] = {}
        self._records: dict[str, dict] = {}
        self.calls: list[dict] = []
        self.count = 0

    def on_tool_use(self, block) -> dict:
        """ToolUseBlock → tool_start 事件."""
        tool_call_id = getattr(block, "id", "") or f"tc_{self.count + 1}"
        name = getattr(block, "name", "") or "unknown"
        raw_input = getattr(block, "input", None)
        arguments = cap_arguments(raw_input)
        self.count += 1
        self._t0[tool_call_id] = time.time()
        self._names[tool_call_id] = name
        record = {
            "step": self.count,
            "tool": name,
            "arguments": arguments,
            "result": None,
            "result_preview": None,
            "error": None,
            "elapsed": None,
        }
        # 既定过程的采集点：必须在**原始入参**上派生业务层意图摘要（白名单字段，不含 SQL）。
        # `cap_arguments` 会把 intent_json 截成半截 JSON，从落库后的 arguments 反推意图
        # 等于拿残缺口径当"属主跑通过的过程"（no-silent-degradation §1）。摘要随 record
        # 落库（project_message 只裁 result），存报表/建定时任务时据此固化。
        summaries = summarize_tool_input(name, raw_input)
        if summaries:
            record["intent_summary"] = summaries
        self._records[tool_call_id] = record
        self.calls.append(record)
        logger.info("[ExecLayer] tool start #%d: %s (%s)", self.count, name, tool_call_id)
        return {
            "type": "tool_start",
            "tool_call_id": tool_call_id,
            "tool": name,
            "arguments": arguments,
        }

    def on_tool_result(self, block) -> dict | None:
        """ToolResultBlock → tool_result 事件;未跟踪过的 id 返回 None."""
        tool_call_id = getattr(block, "tool_use_id", "") or ""
        record = self._records.get(tool_call_id)
        name = self._names.get(tool_call_id) or getattr(block, "name", "") or "unknown"
        raw = extract_result_text(getattr(block, "content", None))
        is_error = bool(getattr(block, "is_error", False))
        output = truncate_for_display(raw, tool_display_limit(name))
        elapsed = None
        t0 = self._t0.pop(tool_call_id, None)
        if t0 is not None:
            elapsed = round(time.time() - t0, 3)
        if record is not None:
            record["result"] = output
            record["result_preview"] = output[:200] if output else None
            record["error"] = output if is_error else None
            record["elapsed"] = elapsed
            if is_error:
                record["result"] = None
            # knowledge_search 结果体大且常被截断，提前抽取轻量引用摘要（不受落库截断影响）
            if not is_error and _is_knowledge_tool(name):
                record["citation_summary"] = _extract_citation_summary(raw)
        logger.info(
            "[ExecLayer] tool result: %s (%s) error=%s elapsed=%s",
            name, tool_call_id, is_error, elapsed,
        )
        return {
            "type": "tool_result",
            "tool_call_id": tool_call_id,
            "tool": name,
            "output": output,
            "error": output if is_error else "",
            "elapsed": elapsed,
        }

    def update_meta(self, meta: dict) -> None:
        """done 前调用:把完整工具调用清单与统计写入 meta."""
        if self.calls:
            meta["tool_calls"] = self.calls
            meta["tool_call_count"] = self.count

    def arguments_of(self, tool_call_id: str) -> dict:
        """按 tool_call_id 取回工具入参(供可观测记录 SQL/参数等产物输入)."""
        rec = self._records.get(tool_call_id)
        return (rec or {}).get("arguments") or {}
