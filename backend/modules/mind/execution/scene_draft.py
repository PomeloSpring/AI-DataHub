"""Chat 回合 → 分析场景草稿（一次**无工具** SDK 回合；AI 只产草稿，不写库）。

为什么需要它
------------
用户 2026-12-07 拍板：Chat 里问出来的分析套路要能沉淀成「分析场景」，以后同类问题直接套用。
但"让模型自己把场景写进库"会把写动作交给 LLM（护栏 §2/§7 + as-bot-system-waker §2：AI 写动作
只落草案，保存由人确认）。所以这里只做**草稿生成**：

    定位回合（属主校验，正文只从库里读）
      → 抽业务面素材（剔除 SQL / 工具原始返回体 / 物理标识）
      → 一次无工具 SDK 回合（tools=[] + can_use_tool=deny_all，独立临时目录、不 resume 原会话）
      → 解析 JSON 草稿 → 主体按当前身份可见集合收敛 → 回给前端预填编辑器

隔离口径（为什么不用会话工作区）
--------------------------------
`SessionWorkspace` 必须绑定 `adh_agent_sessions` 行 + execution_token（执行权仲裁）。总结动作
**不该**占用用户会话的执行权（否则用户正在跑的那一轮会被这把锁挡住），也不该 resume 原会话
（否则模型上下文被塞进一段"总结"指令、还会把 SDK 会话指针改掉）。因此照
`scheduled_analysis._ScheduledRun.oneshot` 的**一次性单发**形态：`sdk.query(prompt, options)`，
无会话、不落 resume，临时目录用完即删。

失败一律显式暴露（no-silent-degradation §1）
--------------------------------------------
模型没交稿 / 输出不是可解析 JSON / 缺必填字段 / 草稿里带出 SQL 与基础设施信息 —— 全部抛
`SceneDraftFailed`（REST 层 502，带可诊断原因），**不做确定性兜底拼一份"看起来能用"的草稿**。
`subjects` 里越出当前身份可见主体的项会被丢弃，但**逐条随响应回 `subjects_dropped`**，
不是静默少给。
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: 墙钟上限：用户点「总结为分析场景」是要立刻看到结果的，跑满 300s 只会像按钮坏了。
SCENE_DRAFT_TIMEOUT_S = float(os.getenv("SCENE_DRAFT_TIMEOUT_SECONDS", "120"))

# ── 素材预算（防把整轮长回答灌进一次总结回合；超限一律截断并在响应里标注）──────
_MAX_QUESTION_CHARS = 1000
_MAX_ANSWER_CHARS = 4000
_MAX_TOOL_CALLS = 20
_MAX_ARG_CHARS = 120
_MAX_ARG_LIST = 20
_MAX_ARG_DEPTH = 4

# ── 草稿字段上限（与 adh_knowledge_items 的写入面匹配，避免保存时才被截断）──────
_MAX_TITLE_CHARS = 60
_MAX_SCENARIO_CHARS = 200
_MAX_CONTENT_CHARS = 4000
_MAX_TRIGGERS = 8
_MAX_TRIGGER_CHARS = 30
_MAX_SUBJECT_CANDIDATES = 60

#: 正文里的 SQL 围栏整块剔除（场景正文会被注入未来的提示词、还可能对他人可见）
_SQL_FENCE_RE = re.compile(
    r"```[ \t]*(?:sql|mysql|postgresql|postgres|psql|tsql|hive|doris)\b.*?```", re.S | re.I)

#: 工具入参里**绝不进素材**的键：物理结构 / 治理产物 / 内部标识。
#: 业务键（object / metrics / dimensions / filters / time_window / site / …）原样保留 ——
#: 场景正文要复用的正是这些业务名。
_BANNED_ARG_KEYS = frozenset({
    "sql", "raw_sql", "statement", "query_sql", "base_sql", "secured_sql",
    "result", "results", "rows", "columns", "data", "output",
    "table", "tables", "table_name", "column", "column_name", "physical_table",
    "physical_column", "db", "database", "schema", "catalog_ref",
    "provenance", "security_context", "datasource_id", "dataset_id", "id",
})


class SceneDraftFailed(RuntimeError):
    """总结确实没做成（REST 层转 502）。不得伪装成功、也不得用兜底草稿顶替。"""


# ── 素材抽取（只给业务面）───────────────────────────────────────────────────

def _banned(key: Any) -> bool:
    from backend.modules.mind.execution.outbound_guard import SENSITIVE_OUTPUT_KEYS
    k = str(key or "").strip().lower()
    return k in _BANNED_ARG_KEYS or k in SENSITIVE_OUTPUT_KEYS


def _safe_value(value: Any, depth: int = 0) -> Any:
    """工具入参值 → 可给模型的业务面形态（递归剔敏感键、截长、解析内嵌 JSON）。"""
    if depth > _MAX_ARG_DEPTH:
        return "…"
    if isinstance(value, dict):
        return {str(k): _safe_value(v, depth + 1) for k, v in value.items() if not _banned(k)}
    if isinstance(value, list):
        return [_safe_value(v, depth + 1) for v in value[:_MAX_ARG_LIST]]
    if isinstance(value, str):
        text = value.strip()
        # `run_semantic_query` 的业务参数整个藏在 intent_json / intents_json 字符串里，
        # 不解析就只剩一个被截断的半截 JSON（模型看不出用了哪些指标/维度）。
        if text[:1] in "{[":
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                return text[:_MAX_ARG_CHARS]
            if isinstance(parsed, (dict, list)):
                return _safe_value(parsed, depth + 1)
        return text[:_MAX_ARG_CHARS]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:_MAX_ARG_CHARS]


def _safe_args(args: Any) -> dict:
    if not isinstance(args, dict):
        return {}
    return {str(k): _safe_value(v) for k, v in args.items() if not _banned(k)}


def _business_material(answer: dict, messages: list) -> dict:
    """一轮对话 → 业务面素材。

    只取：可复跑问题（续问归位到真取数那一轮，与报表同一口径）、助手答案正文、
    工具名 + 业务入参。**不取** `tool_calls[].result`（工具原始返回体：目录转储 /
    物理列 / 报错栈）、`result` 结果集、SQL 围栏。
    """
    from backend.modules.viz.services import report_service

    question, carried = report_service.reproducible_question(messages, answer)
    answer_text = str(answer.get("content") or answer.get("reply") or "").strip()
    answer_text = _SQL_FENCE_RE.sub("（本轮 SQL 语句已省略）", answer_text)
    tools: list[dict] = []
    for call in (answer.get("tool_calls") or [])[:_MAX_TOOL_CALLS]:
        if not isinstance(call, dict):
            continue
        name = str(call.get("tool") or call.get("name") or "").rsplit("__", 1)[-1]
        if not name:
            continue
        item: dict = {"tool": name}
        args = _safe_args(call.get("arguments") or call.get("input") or {})
        if args:
            item["args"] = args
        tools.append(item)
    return {
        "question": (question or "")[:_MAX_QUESTION_CHARS],
        "question_carried": bool(carried),
        "answer": answer_text[:_MAX_ANSWER_CHARS],
        "answer_truncated": len(answer_text) > _MAX_ANSWER_CHARS,
        "tools": tools,
        "tools_truncated": len(answer.get("tool_calls") or []) > _MAX_TOOL_CALLS,
    }


# ── 提示词（要求只输出 JSON）────────────────────────────────────────────────

def _prompt(material: dict, subject_names: list[str]) -> str:
    names = subject_names[:_MAX_SUBJECT_CANDIDATES]
    if names:
        subject_block = ("可选主体（**只能从这里原样挑选业务名**，不要自造、不要写内部 key）：\n"
                         + "、".join(names))
    else:
        subject_block = "可选主体：当前身份没有可见主体，subjects 请填空数组。"
    tools_block = json.dumps(material.get("tools") or [], ensure_ascii=False) or "[]"
    return f"""你是「分析场景」归纳助手。输入是一轮数据分析对话的摘录（已剥离 SQL 语句与工具原始返回体）。
请把这一轮**可复用的分析套路**总结成一条分析场景，供以后同类问题直接套用。

只输出一个 JSON 对象，不要 Markdown 代码块、不要任何解释文字。字段：
- title：场景名（业务语言，≤ 24 字）
- triggers：3~6 个触发词（用户以后可能怎么问，每个 2~10 字）
- scenario：一句话说明适用场景（≤ 60 字）
- content：查询方案说明（Markdown，100~600 字）。写清分析步骤、用到的业务对象/指标/维度、
  时间窗口口径、容易搞错的口径提醒。**只写业务名**：不得出现 SQL 语句、物理表名、物理列名、
  数据源 id、主机地址或账号。
- subjects：本场景涉及的**业务对象名**，1~3 个。

{subject_block}

本轮对话摘录：
【用户问题】
{material.get('question') or '（未登记问题）'}

【助手回答】
{material.get('answer') or '（本轮没有正文）'}

【本轮用到的工具与业务参数】
{tools_block}
"""


# ── 无工具 SDK 回合 ────────────────────────────────────────────────────────

def _resolve_as_bot(conv: dict, workspace_id: int, user_role: str) -> dict:
    """取会话所属 AS-BOT（只为读它绑定的执行层；本回合不注册任何工具，能力面不涉及）。

    与上下文压缩同一口径：解析不出来就抛，不静默换成默认 AS-BOT —— 换一条层意味着
    换模型通道与计费口径，用户看到的"总结"会和会话本身不是同一条通道。
    """
    from backend.modules.mind.execution import as_bots

    key = str(conv.get("as_bot_key") or "")
    candidates = as_bots.resolve_as_bots(workspace_id, user_role or "", key,
                                         int(conv.get("user_id") or 0))
    return as_bots.default_as_bot(candidates) or {}


def _draft_options(sdk, adapter, root: Path):
    """总结回合的 SDK options：**不暴露任何工具**，且不 resume 任何会话。

    骨架与 `context_usage._compact_options` 同源（同一套 env 隔离 / 同一套 claude 直连与
    qoder 凭据分支 / 同一个模型四级链），差别只有两处且都是本动作自身的要求：
    - 不带 resume、不落会话指针（一次性单发）；
    - 不装 PreCompact/PostCompact hook（这不是压缩动作）。
    """
    from backend.modules.mind.execution.secure_sdk import (
        DEFAULT_MAX_TOOL_ROUNDS, _sdk_cli_path, resolve_access_token)
    from backend.modules.mind.execution.llm_resources import resolve_effective_model

    env = {k: None for k in os.environ if k not in ("PATH", "LANG", "LC_ALL")}
    home = str(root)
    env.update({"HOME": home, "XDG_CONFIG_HOME": home,
                "TMPDIR": str(root / "tmp"), "QODERCN_CONFIG_DIR": home + "/qoder-cn"})

    async def deny_all(name, args, context):
        return sdk.PermissionResultDeny(message="总结分析场景的回合不允许调用工具")

    max_turns = int((getattr(adapter, "config", None) or {}).get("max_turns") or DEFAULT_MAX_TOOL_ROUNDS)
    shared = dict(tools=[], allowed_tools=[], permission_mode="default", setting_sources=[],
                  cwd=str(root / "workspace"), add_dirs=[], env=env, mcp_servers={}, agents={},
                  system_prompt="", max_turns=max_turns, include_partial_messages=False,
                  can_use_tool=deny_all, hooks={})
    # 回合级传空是诚实的：总结动作没有人在现场选模型，从 Harness 级起算（与压缩同口径）。
    model = resolve_effective_model("", getattr(adapter, "model", "")) or None
    if (getattr(adapter, "backend", "") or "qoder") == "claude":
        from backend.modules.mind.execution import anthropic_direct as ad
        from backend.modules.mind.execution.sdk_tools.compat import sdk_options_class
        direct = ad.apply_direct_channel(env, home, model, "")
        direct.pop("_adh_channel", None)
        direct.pop("_adh_new_cli_session", None)
        return sdk_options_class(sdk)(**shared, cli_path=ad.resolve_claude_cli_path(
            (getattr(adapter, "config", None) or {}).get("cli_path") or ""), **direct)

    token = resolve_access_token((getattr(adapter, "config", None) or {}).get("env") or {})
    if not token:
        raise SceneDraftFailed("Harness 凭据未配置(QODERCN_PERSONAL_ACCESS_TOKEN)，无法总结分析场景")
    from qodercn_agent_sdk.auth import AccessTokenAuthOptions
    return sdk.QoderAgentOptions(**shared, resume=None, cli_path=_sdk_cli_path(adapter),
                                 model=model, auth=AccessTokenAuthOptions(access_token=token),
                                 strict_mcp_config=True, allowed_mcp_server_names=[], skills=[])


async def _consume(sdk, prompt: str, options) -> str:
    """排空一次性响应流，取模型终稿（优先 `ResultMessage.result`）。"""
    from contextlib import aclosing

    answer = ""
    final = None
    async with aclosing(sdk.query(prompt=prompt, options=options)) as stream:
        async for msg in stream:
            kind = type(msg).__name__
            if kind == "AssistantMessage":
                texts = [block.text for block in (getattr(msg, "content", None) or [])
                         if type(block).__name__ == "TextBlock" and getattr(block, "text", "")]
                if texts:
                    answer = "\n".join(texts)
            elif kind == "ResultMessage":
                final = msg
    if final is None:
        raise SceneDraftFailed("模型未返回结果：Harness 响应流提前结束")
    if getattr(final, "is_error", False):
        # 原始细节只进日志（护栏 §7），对外给可行动的中文原因
        logger.warning("分析场景总结被 CLI 判为错误: subtype=%s errors=%s",
                       getattr(final, "subtype", ""), getattr(final, "errors", None))
        raise SceneDraftFailed("模型服务未能完成总结，请稍后重试")
    return str(getattr(final, "result", "") or "").strip() or answer.strip()


# ── 输出解析与校验（失败显式抛，不做确定性兜底）──────────────────────────────

def _parse_json(raw: str) -> dict:
    text = (raw or "").strip()
    if not text:
        raise SceneDraftFailed("模型没有产出草稿内容，请稍后重试")
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S | re.I)
    candidate = fenced.group(1) if fenced else text
    data = None
    try:
        data = json.loads(candidate)
    except (ValueError, TypeError):
        start, end = candidate.find("{"), candidate.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(candidate[start:end + 1])
            except (ValueError, TypeError):
                data = None
    if not isinstance(data, dict):
        # 原始片段只给会话属主本人看（草稿是给他预填编辑器用的），便于他自己判断要不要手动建
        raise SceneDraftFailed("模型输出不是可解析的 JSON 草稿（未做兜底改写）。原始输出片段："
                               + text[:300])
    return data


def _clean_triggers(value: Any) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[,，、\n]", value)
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text[:_MAX_TRIGGER_CHARS])
        if len(out) >= _MAX_TRIGGERS:
            break
    return out


def _validate(data: dict) -> tuple[dict, list[str]]:
    """字段形状校验：必填缺失/类型不对一律抛（502），超长截断要留痕。"""
    notes: list[str] = []
    title = str(data.get("title") or "").strip()
    content = str(data.get("content") or "").strip()
    if not title:
        raise SceneDraftFailed("模型草稿缺少 title（场景名），未采用；请重试或手动新建场景")
    if not content:
        raise SceneDraftFailed("模型草稿缺少 content（查询方案说明），未采用；请重试或手动新建场景")
    if len(title) > _MAX_TITLE_CHARS:
        notes.append(f"标题超 {_MAX_TITLE_CHARS} 字已截断")
        title = title[:_MAX_TITLE_CHARS]
    if len(content) > _MAX_CONTENT_CHARS:
        notes.append(f"正文超 {_MAX_CONTENT_CHARS} 字已截断")
        content = content[:_MAX_CONTENT_CHARS]
    scenario = str(data.get("scenario") or "").strip()
    if len(scenario) > _MAX_SCENARIO_CHARS:
        notes.append(f"适用场景超 {_MAX_SCENARIO_CHARS} 字已截断")
        scenario = scenario[:_MAX_SCENARIO_CHARS]
    triggers = _clean_triggers(data.get("triggers"))
    if not triggers:
        notes.append("模型未给出触发词：保存后这条场景不会被自动命中，只能在输入框用 / 手动选用")
    raw_subjects = data.get("subjects")
    if isinstance(raw_subjects, str):
        raw_subjects = re.split(r"[,，、\n]", raw_subjects)
    if not isinstance(raw_subjects, list):
        raw_subjects = []
    return ({"title": title, "content": content, "scenario": scenario,
             "triggers": triggers, "raw_subjects": [str(s or "").strip() for s in raw_subjects]},
            notes)


def _map_subjects(raw: list[str], allowed_keys: set[str]) -> tuple[list[str], list[dict], list[str]]:
    """模型给的主体业务名/key → 当前身份可见的 object_key。

    越界项**逐条丢弃并回原因**（不静默少给）；业务名对应多个可见主体时不猜，标为需人工选择。
    """
    from backend.core import scenario_access

    by_key = {str(c.get("key")): str(c.get("display_name") or "").strip()
              for c in scenario_access.subject_catalog() if c.get("key")}
    by_name: dict[str, list[str]] = {}
    for key in sorted(allowed_keys):
        name = by_key.get(key, "")
        if name:
            by_name.setdefault(name.lower(), []).append(key)

    picked: list[str] = []
    dropped: list[dict] = []
    ambiguous: list[str] = []
    for item in raw:
        value = str(item or "").strip()
        if not value:
            continue
        if value in allowed_keys:
            if value not in picked:
                picked.append(value)
            continue
        hits = by_name.get(value.lower()) or []
        if len(hits) == 1:
            if hits[0] not in picked:
                picked.append(hits[0])
        elif len(hits) > 1:
            ambiguous.append(value)
            dropped.append({"value": value, "reason": "该业务名对应多个可见主体，需在编辑器里手动选择"})
        else:
            dropped.append({"value": value, "reason": "不在当前身份可见主体内，已丢弃"})
    return picked, dropped, ambiguous


def _assert_clean(draft: dict) -> None:
    """草稿要进库、还要注入未来的提示词并可能对他人可见：带出 SQL/基础设施信息就整份拒。"""
    from backend.modules.mind.execution import outbound_guard

    blob = "\n".join([draft["title"], draft["scenario"], draft["content"],
                      "、".join(draft["triggers"])])
    hits = outbound_guard.find_sensitive_hits(blob)
    if hits:
        logger.warning("[scene-draft] 模型草稿含不应沉淀的信息，已拒绝: hits=%s", hits)
        raise SceneDraftFailed(
            "模型产出的草稿包含不应沉淀的信息（命中: " + ", ".join(hits) + "），已整份拒绝；"
            "请让本轮回答只保留业务结论后重试，或手动新建场景")


# ── 入口 ───────────────────────────────────────────────────────────────────

async def build_scene_draft(*, user: dict, conversation_id: int,
                            message_index: int | None = None, message_uuid: str = "") -> dict:
    """生成分析场景草稿（不写库；保存由用户在前端确认可见范围后走 `POST /api/chat/scenarios`）。

    定位与属主校验复用报表草稿那一份实现（`_load_conversation_answer`）：正文一律从
    `adh_conversation_messages` 读，不信请求体（护栏 §2）。
    """
    from backend.core import scenario_access
    from backend.modules.mind.execution import service as exec_service
    from backend.modules.mind.execution.manager import get_execution_layer_manager
    from backend.modules.mind.execution.sdk_tools.compat import load_sdk
    from backend.modules.viz.services import report_service

    uid = int((user or {}).get("user_id") or 0)
    if uid <= 0:
        raise PermissionError("缺少可信身份")
    role = str((user or {}).get("role") or "")

    conv, answer, messages = await asyncio.to_thread(functools.partial(
        report_service._load_conversation_answer, user=user, conversation_id=conversation_id,
        message_index=message_index, message_uuid=message_uuid))
    ws_id = int(conv.get("workspace_id") or 0)
    if ws_id:
        # 授权按会话归属校验（与上下文压缩同口径），不按请求体里的入口空间
        from backend.common.auth import authorize_workspace
        authorize_workspace({"user_id": uid, "role": role}, ws_id)

    material = _business_material(answer, messages)
    if not material["answer"]:
        raise ValueError("该回合没有可总结的正文（可能执行失败或被中断）")

    allowed_keys = await asyncio.to_thread(functools.partial(
        scenario_access.visible_subject_keys, uid, ws_id, role=role, system_scope=False))
    subject_names = [n for n in scenario_access.subject_display_names(sorted(allowed_keys)) if n]

    try:
        layer = await asyncio.to_thread(
            exec_service.pick_layer_for_as_bot,
            await asyncio.to_thread(_resolve_as_bot, conv, ws_id, role), ws_id)
    except exec_service.LayerSelectionError as exc:
        raise SceneDraftFailed(f"无法总结分析场景：{exc}") from None
    if not layer:
        raise SceneDraftFailed("未找到可用的外部 Harness（层缺失或未启用），无法总结分析场景")
    adapter = get_execution_layer_manager().build_adapter(layer)
    backend = str(getattr(adapter, "backend", "") or "qoder")

    root = Path(tempfile.mkdtemp(prefix="adh-scene-draft-"))
    (root / "workspace").mkdir()
    (root / "tmp").mkdir()
    try:
        sdk = load_sdk(backend)
        options = _draft_options(sdk, adapter, root)
        raw = await asyncio.wait_for(_consume(sdk, _prompt(material, subject_names), options),
                                     SCENE_DRAFT_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise SceneDraftFailed(
            f"总结分析场景超过 {int(SCENE_DRAFT_TIMEOUT_S)} 秒未完成，已中止；请稍后重试") from None
    except SceneDraftFailed:
        raise
    except Exception as exc:  # noqa: BLE001 — 原始细节只进日志，对外给可行动原因（护栏 §7）
        logger.exception("分析场景总结回合未完成: conversation=%s", conversation_id)
        raise SceneDraftFailed("模型服务未能完成总结，请稍后重试") from exc
    finally:
        shutil.rmtree(root, ignore_errors=True)

    draft, notes = _validate(_parse_json(raw))
    _assert_clean(draft)
    subjects, dropped, ambiguous = _map_subjects(draft["raw_subjects"], allowed_keys)
    if not subjects:
        notes.append("未确定主体：保存前请在编辑器里选择这条场景绑定的业务对象（不选主体不会命中）")
    if material.get("answer_truncated"):
        notes.append(f"本轮回答超过 {_MAX_ANSWER_CHARS} 字，素材已截断后再总结")
    if material.get("tools_truncated"):
        notes.append(f"本轮工具调用超过 {_MAX_TOOL_CALLS} 次，素材只取前 {_MAX_TOOL_CALLS} 次")
    if material.get("question_carried"):
        notes.append("本轮是续问，问题已归位到会话里实际取数的那一轮")

    return {
        "title": draft["title"],
        "scenario": draft["scenario"],
        "content": draft["content"],
        "triggers": draft["triggers"],
        "subjects": subjects,
        "subject_names": scenario_access.subject_display_names(subjects),
        "subjects_dropped": dropped,
        "subjects_ambiguous": ambiguous,
        "notes": notes,
        "conversation_id": int(conv["id"]),
        "message_uuid": str(answer.get("message_uuid") or message_uuid or ""),
    }
