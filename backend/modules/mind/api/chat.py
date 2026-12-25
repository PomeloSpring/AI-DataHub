"""Chat API — Send messages, manage conversations.

消息派发 qoder 执行层(agent 模式);quick 单发管道已退役。
"""

import json
import logging
import mimetypes
import os
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from backend.common.auth import (
    get_current_user, authorize_workspace, get_file_user, resolve_user_default_workspace_id,
)
from backend.common.ttl_cache import conversation_cache
from backend.models.schemas import UserInfo

logger = logging.getLogger(__name__)
router = APIRouter()


# ── 会话缓存辅助 ────────────────────────────────────────────────────────

def _conv_list_key(user_id: int, workspace_id: int, as_bot_key: str,
                   limit: int = 0, offset: int = 0,
                   exclude_studio_surface: bool = False) -> str:
    """列表缓存键必须带分页口径：漏了会把「第一页 20 条」当整份缓存住，翻页永远读不到旧页。

    也必须带历史作用域（`exclude_studio_surface`）：问数与 Studio 看到的不是同一份列表，
    漏了会把问数的那份当成 Studio 的（反之亦然）。

    前缀 `list:{user_id}:` 是失效锚点（`_invalidate_conv_cache` 按前缀清），后缀只加不改前缀。
    """
    return (f"list:{user_id}:{workspace_id}:{as_bot_key}"
            f"|{int(limit)}|{int(offset)}|{int(bool(exclude_studio_surface))}")


def _conv_detail_key(conv_id: int, msg_limit: int = 0, before_seq: int = -1) -> str:
    """详情缓存键必须带分页口径：漏了参数会把“最近 60 条”当整份缓存住，翻页永远读不到旧页。"""
    return f"detail:{conv_id}|{int(msg_limit)}|{int(before_seq)}"


def _invalidate_conv_cache(user_id: int, conv_id: int = 0) -> None:
    """失效该用户的列表缓存 + 指定会话详情缓存（详情有多个分页键，按前缀清）。"""
    conversation_cache.invalidate_prefix(f"list:{user_id}:")
    if conv_id:
        conversation_cache.invalidate_prefix(f"detail:{conv_id}|")


# ── Request/Response Models ──────────────────────────────────────────

class SendMessageRequest(BaseModel):
    question: str
    history: Optional[list[dict]] = []
    datasource_id: Optional[int] = 0
    model_id: Optional[int] = None
    pipeline_mode: Optional[str] = "agent"  # agent(quick 管道已退役)
    retrieval_strategy: Optional[str] = None
    workspace_id: Optional[int] = 0
    attachments: list[dict] = []  # 服务端解析回填的上传附件(send_payload);JSON 请求不得携带
    model_ref: Optional[str] = ""  # 执行层运行时模型(如 provider/model_name)
    session_id: Optional[str] = ""  # 执行层会话 ID(SDK 多轮对话 resume)
    conversation_id: Optional[int] = 0  # chat 会话 ID(qoder 长对话池 key)
    as_bot_key: Optional[str] = ""  # 聊天端选定的 AS-BOT
    report_theme: Optional[str] = ""  # 报告交付主题 id(前端已将"跟随"解析为当前 App 主题; 空=回落默认)
    site_code: Optional[str] = ""  # 会话查询站点(adh_sites.site_code); 只影响默认取数范围, 不改变权限裁决
    # 前置意图漏斗：True = 用户点「转深度分析」显式绕过分流。
    # 它只能关"要不要叫模型"，不能关任何数据/权限护栏（护栏仍由执行层统一入口施加）。
    force_agent: Optional[bool] = False
    # 聊天输入框 `/` 选中的技能名（只影响提示词展开哪份作业细则，不是权限开关）
    selected_skills: Optional[list[str]] = []
    # 聊天输入框 `/` 选中的分析场景 id（与 /slash-options 下发的 scenes 同源）：
    # 服务端按“场景所绑主体”裁决后强制注入查询方案，无权/不存在的连同原因告知用户。
    selected_scenes: Optional[list[str]] = []
    # 聊天输入框 `@` 选中的文件引用 [{source: asset|session, ref}]：服务端在同一收口点
    # 展开成 attachments（归档资产从对象存储取回落盘 uploads/；会话文件按既有路径校验）
    cloud_files: Optional[list[dict]] = []
    # `/` 选中的指令 key（只接受 slash_commands 已登记项，未知 key 直接拒）
    slash_command: Optional[str] = ""
    # 输入框思考模式（slash_commands.MODES：rigorous / explore / solo）：钉本轮剧本 + 允许哪条
    # 取数通道（严谨/探索运行期硬禁 check_sql / execute_sql）。它**不放大任何权限**，
    # 缺准入工具时在入口 403 显式拒（见 _assert_mode_capability）。
    chat_mode: Optional[str] = ""
    # SOLO 的 SQL 审批档位（auto / ask）：用户自选、随请求上送、落审计。未知值 400 显式拒。
    sql_approval: Optional[str] = ""
    # 系统事件回灌（**不是用户输入**）：SOLO SQL 审批结果这类由系统产生的内容走这里。
    # 服务端把它注入回合提示词的「系统事件」段，**不进「用户问题」槽位、不落会话消息历史**，
    # 前端据此渲染系统提示条而不是用户气泡。question 与 system_event 至少要有一个非空。
    system_event: Optional[str] = ""
    # Studio `@` 选中的具体目标资源 [{kind, id, name}]（看板/数据集/知识库/本体对象）。
    # 发送时服务端按可见性**重新查一遍**并取权威 name（前端递来的 name 不可信，
    # 它会进提示词，伪造名字等于让模型认错对象）；查不到即 400，不静默丢掉目标。
    studio_targets: Optional[list[dict]] = []
    # `/` 选中的**可协调智能体** key（= 告诉主 AS-BOT 本轮必须协调它，不是替换主助手）。
    # 与运行时同一个生效集（`tools.delegates` ∩ 角色可达）复验，不在集内 → 403 显式拒。
    selected_agents: Optional[list[str]] = []


def _assert_slash_command(key: str) -> None:
    """未知指令显式拒（不静默当成“没选”），否则用户点了菜单却没人执行。

    客户端动作类指令（kind=action，如清空当前会话）不得当作本轮指令上送：
    它不是模型手里的能力，下发只会得到一句“我这边不能清空会话”的回复，而用户
    看到的是“选了没生效”。这类动作由前端就地执行，拒回时把原因说清。
    """
    if not key:
        return
    from backend.modules.mind.execution import slash_commands
    if not slash_commands.is_known_command(key):
        raise HTTPException(status_code=400,
                            detail=f"未知的快捷指令「{key}」，请在输入框用 / 重新选择")
    if slash_commands.command_kind(key) == "action":
        label = next((c["label"] for c in slash_commands.list_commands() if c["key"] == key), key)
        raise HTTPException(
            status_code=400,
            detail=f"「{label}」是会话操作：在 / 面板里选中即执行，不作为本轮指令下发")


def _assert_capability_allowed(key: str, policy) -> None:
    """能力项（`capability:<action_key>`）入口复验，fail-closed。

    `/` 面板的能力清单是**上一刻**的策略快照；面板打开到点下发送之间，角色授权 / 菜单
    门控 / AS-BOT 可能已经变了。这里用本轮 preflight 解析出的**同一份** policy 再核一次，
    不一致就 403 并把裁剪原因给用户 —— 而不是让模型去调一个必被 `check_tool` 拒的工具
    （用户看到的是「选了没生效」）。不另造第二套裁决：`policy.allowed` 就是运行时真值。
    """
    if not key:
        return
    from backend.modules.mind.execution import slash_commands

    if not slash_commands.is_capability_key(key):
        return
    from backend.modules.mind.execution.function_tools import qualified_tool_name

    action_key = slash_commands.capability_action(key)
    spec = slash_commands.capability_spec(key) or {}
    label = spec.get("label") or action_key
    qualified = qualified_tool_name(action_key)
    if policy is None:
        raise HTTPException(status_code=403,
                            detail=f"能力「{label}」仅在 Agent 执行模式下可用")
    if qualified in set(policy.allowed or ()):
        return
    reason = str((policy.unavailable or {}).get(qualified) or "当前角色未授权该能力")
    code = str((policy.unavailable_codes or {}).get(qualified) or "")
    raise HTTPException(
        status_code=403,
        detail=f"能力「{label}」本次不可用：{reason}" + (f"（reason_code={code}）" if code else ""))


def _assert_chat_mode(mode: str) -> None:
    """未知问答模式同样显式拒（不静默回落默认模式）。"""
    if not mode:
        return
    from backend.modules.mind.execution import slash_commands
    if not slash_commands.is_known_mode(mode):
        # 候选名从同一份 MODES 拿（label 是业务名），不在此写死模式名：
        # 否则改一个地方就会给用户报出一个已经不存在的选择项。
        names = "、".join(m["label"] for m in slash_commands.list_modes())
        raise HTTPException(status_code=400,
                            detail=f"未知的问答入口「{mode}」，请重新选择（可选：{names}）")


def _assert_mode_capability(mode: str, policy) -> None:
    """模式准入裁决（fail-closed）：本会话生效策略里缺该模式要求的工具即 403。

    位置必须在 `preflight_request` **之后**：用的是本轮解析出的同一份 `policy.allowed`，
    不另造第二套「谁能用什么」判断。缺工具时**点名缺哪个**，不静默降级成
    “少几个工具也能跑”（那等于用户选了 SOLO 却拿到一个写不了 SQL 的 SOLO）。
    """
    if not mode:
        return
    from backend.modules.mind.execution import slash_commands

    if policy is None:
        raise HTTPException(status_code=403, detail="当前会话未解析出生效策略，无法进入该思考模式")
    missing = slash_commands.missing_mode_tools(
        mode, slash_commands.tool_suffixes(policy.allowed))
    if not missing:
        return
    label = slash_commands.label_for_mode(mode)
    raise HTTPException(
        status_code=403,
        detail=f"「{label}」模式本次不可用：缺少 {'、'.join(missing)} 工具授权，"
               "请联系管理员在「AS-BOT 配置」里授权后重试")


def _assert_sql_approval(mode: str, approval: str) -> None:
    """未知 SQL 审批档位显式拒（400）：静默回落默认档 = 用户以为在逐条确认而实际自动执行。"""
    if not approval:
        return
    from backend.modules.mind.execution import slash_commands
    try:
        slash_commands.normalize_approval(mode, approval)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


#: 系统事件单次上限：审批结果回灌带前 N 行预览，20K 字符足够且不至于刷爆回合提示词。
MAX_SYSTEM_EVENT_CHARS = 20000


def _assert_turn_payload(question: str, system_event: str) -> None:
    """本轮内容校验：问题与系统事件不能同时为空；系统事件长度有上限。

    空问题 + 空事件 = 没有任何可下发的内容，必须 400（不得起一个空回合）。
    """
    if not str(question or "").strip() and not str(system_event or "").strip():
        raise HTTPException(status_code=400, detail="本轮内容为空（问题与系统事件都没给）")
    if len(str(system_event or "")) > MAX_SYSTEM_EVENT_CHARS:
        raise HTTPException(status_code=400,
                            detail=f"系统事件过长（上限 {MAX_SYSTEM_EVENT_CHARS} 字符）")


def _resolve_studio_targets(raw: Optional[list[dict]], user: UserInfo, *,
                            workspace_id: int = 0, as_bot_key: str = "") -> list[dict]:
    """Studio `@` 目标资源的发送时复验（**两条发送入口共用**，不得各自实现一遍）。

    前端递来的 name 会进提示词，伪造名字等于让模型认错对象：这里按可见性重查一遍并取
    服务端权威 name。查不到 / 越权一律显式拒（403 / 400），**不静默丢掉目标**。

    历史缺陷（2026-12 修复）：`/api/pipeline/send/stream` 的请求模型没声明 `studio_targets`，
    pydantic 把前端上送的目标整段吞掉 —— 用户看着输入框上方的目标 chip，模型却自己
    `list_ontology_models` 去找别的资源，而前端毫无察觉（典型的静默降级）。
    """
    if not raw:
        return []
    from backend.modules.mind.execution import studio_targets as studio_target_service

    try:
        return studio_target_service.resolve(
            raw, user=user, workspace_id=workspace_id, as_bot_key=as_bot_key)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


# ── Chat Send (Streaming) ────────────────────────────────────────────

@router.post("/send/stream")
async def chat_send_stream(
    request: Request,
    user: UserInfo = Depends(get_current_user),
):
    """Send a message with SSE streaming response.

    消息派发 qoder 执行层(agent 模式)。
    请求体双模: JSON(无附件)或 multipart(payload + files,附件随消息上传落盘会话工作区)。
    """
    from backend.modules.mind.api.send_payload import parse_send_request
    from backend.modules.mind.services.chat_service import ChatService

    from backend.modules.mind.execution.session_workspace import preflight_request
    from starlette.concurrency import run_in_threadpool
    req = await parse_send_request(request, SendMessageRequest, user_id=int(user["user_id"]))
    _assert_slash_command(req.slash_command or "")
    _assert_chat_mode(req.chat_mode or "")
    _assert_sql_approval(req.chat_mode or "", req.sql_approval or "")
    _assert_turn_payload(req.question or "", req.system_event or "")
    # preflight 已经解析过一次生效策略，直接透传给漏斗（不重复查权限/工具配置）
    policy = await run_in_threadpool(preflight_request, req, user)
    _assert_capability_allowed(req.slash_command or "", policy)
    _assert_agents_allowed(req.selected_agents, policy, user, req.workspace_id or 0)
    # 模式准入与能力项同一位置（preflight 之后、开流之前）：403 要以 HTTP 错误回到用户，
    # 而不是变成“发出去了但模型拿不到 SQL 工具”。
    _assert_mode_capability(req.chat_mode or "", policy)
    studio_targets = _resolve_studio_targets(
        req.studio_targets, user, workspace_id=req.workspace_id or 0,
        as_bot_key=req.as_bot_key or "")
    service = ChatService()
    return StreamingResponse(
        service.stream_query(
            question=req.question,
            history=req.history or [],
            datasource_id=req.datasource_id or 0,
            model_id=req.model_id,
            pipeline_mode=req.pipeline_mode or "agent",
            retrieval_strategy=req.retrieval_strategy,
            workspace_id=req.workspace_id or 0,
            user_id=user["user_id"],
            username=user["username"],
            request=request,
            attachments=req.attachments or [],
            model_ref=req.model_ref or "",
            session_id=req.session_id or "",
            conversation_id=req.conversation_id or 0,
            user_role=user.get("role") or "",
            as_bot_key=req.as_bot_key or "",
            report_theme=req.report_theme or "",
            site_code=req.site_code or "",
            force_agent=bool(req.force_agent),
            selected_skills=list(req.selected_skills or []),
            selected_scenes=list(req.selected_scenes or []),
            selected_agents=list(req.selected_agents or []),
            slash_command=req.slash_command or "",
            chat_mode=req.chat_mode or "",
            sql_approval=req.sql_approval or "",
            system_event=req.system_event or "",
            studio_targets=studio_targets,
            policy=policy,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Chat 可用 AS-BOT 清单 ──────────────────────────────────

@router.get("/as-bots")
def list_chat_as_bots(
    workspace_id: int = Query(0, description="Workspace ID"),
    user: UserInfo = Depends(get_current_user),
):
    """返回当前 (工作空间 + 用户角色) 可选的 AS-BOT 清单(含各自的可用模型).

    与运行时 resolve_as_bots 解析口径一致(工作空间绑定回退全局 + 角色白名单),
    确保聊天端选择器展示的候选与后端实际允许的集合对齐。

    清单含两类来源(每项带 grant_source):role = 角色 1:1 绑定的默认 AS-BOT(问数定位);
    extra = 经 adh_role_as_bot_grants 额外授权的 AS-BOT(Studio 系统能力模式)。
    **只有存在 extra 项时前端才渲染 Studio/Quest 切换器**，单模式用户无感知。

    本接口只负责列举「能主动切到哪些」，不参与裁决：真正能不能用某个 key 仍由
    `resolve_as_bots(..., as_bot_key=...)` 在每轮起点与每次工具调用时 fail-closed 复核。
    """
    from backend.modules.mind.execution import as_bots as as_bot_service

    # workspace_id=0（侧边 bot 等全局入口）→ 解析为用户默认工作空间，与建会话同口径。
    # 不解析的话 authorize_workspace 对非 admin 直接 403，侧边 bot 就拿不到「有没有
    # Studio 授权」这个判据（入口显隐会退化成“猜”）。
    workspace_id = int(workspace_id or 0) or resolve_user_default_workspace_id(user["user_id"])

    # 缓存 key 必须带 user_id：解析走的是该用户的**全部角色**（get_user_roles），
    # 而 user.role 只是主角色名；只按 role 名缓存会让同主角色不同角色组合的用户
    # 互相读到对方的候选（额外授权放大了这个差异）。
    cache_key = f"as_bots:{workspace_id}:{user.get('user_id')}"
    cached = conversation_cache.get(cache_key)
    if cached is not None:
        return cached

    authorize_workspace(user, workspace_id)
    resolved = as_bot_service.resolve_selectable_as_bots(
        workspace_id, user.get("role") or "", user_id=user["user_id"], include_unavailable=True)
    result = [
        {
            "id": w.get("id"),
            "as_bot_key": w.get("as_bot_key"),
            "name": w.get("name"),
            "display_name": w.get("display_name") or w.get("name"),
            "description": w.get("description") or "",
            "models": w.get("models") or [],
            "is_default": bool(w.get("is_default")),
            "available": w.get("available", True),
            "unavailable_reason": w.get("unavailable_reason", ""),
            "grant_source": w.get("grant_source") or "role",
            # 会话表面（chat|studio）：前端的外壳 / `/` 面板类别 / `@` 目标域靠它判，
            # **不再拿 grant_source 当 Studio 语义**（可达性≠表面；新域助手会错穿外壳）。
            "chat_surface": w.get("chat_surface") or "chat",
        }
        for w in resolved
    ]
    conversation_cache.set(cache_key, result)
    return result


# ── Chat 输入框「/」快捷检索候选 ─────────────────────────

def _assert_agents_allowed(keys, policy, user: dict, workspace_id: int) -> None:
    """`/` 点名的智能体复验（pinned 语义），不在**本轮生效集**内 → 403 显式拒。

    为什么不静默忽略：用户看见的是“选了个智能体、答案跟它毫不相干”——那是把配置缺口
    伪装成模型行为。生效集与运行时同源（`tools.delegates` ∩ 角色可达），不另造第二套判据；
    委派开关未开时名单一定不生效，同样当场拒而不是“看起来选了但什也没发生”。
    """
    picked = [str(x).strip() for x in (keys or []) if str(x).strip()]
    if not picked:
        return
    from backend.modules.mind.execution import agent_skills_compat as asc
    from backend.modules.mind.execution import as_bots as as_bot_service

    if not asc.delegation_enabled():
        raise HTTPException(status_code=403,
                            detail="当前未开启智能体委派（服务端开关），无法指定子智能体协助")
    declared = list(getattr(policy, "delegates", ()) or ())
    effective = as_bot_service.resolve_delegatable_as_bots(
        int(workspace_id or 0), (user.get("role") or ""), user_id=int(user["user_id"]),
        declared_keys=declared, main_key=str((getattr(policy, "as_bot", None) or {}).get("as_bot_key") or ""))
    by_key = {str(r.get("as_bot_key")): r for r in effective}
    bad = [k for k in picked if k not in by_key]
    if bad:
        candidates = "、".join(str(r.get("display_name") or r.get("name") or k)
                              for k, r in by_key.items()) or "（本轮无可协调智能体）"
        raise HTTPException(
            status_code=403,
            detail=f"「{'、'.join(bad)}」不在当前助手可协调的智能体清单里（未授权、已停用或未配置）。"
                   f"可协调：{candidates}")


@router.get("/slash-options")
def list_chat_slash_options(
    workspace_id: int = Query(0, description="Workspace ID"),
    datasource_id: int = Query(0, description="当前会话数据源；站点已选择时由 site_code 重算"),
    site_code: str = Query("", description="当前会话站点（优先于 datasource_id）"),
    as_bot_key: str = Query("", description="会话已选 AS-BOT（空=按角色解析全部生效 AS-BOT 合并）"),
    user: UserInfo = Depends(get_current_user),
):
    """返回智能问数输入框用 `/` 可检索选择的候选：场景 / 技能 / 定时任务 / 快捷指令。

    口径与运行时一致，不给前端假选项：
    * **场景**只列「当前身份有权使用的分析场景」——场景按所绑**主体**（本体对象）授权，
      主体不在角色授权数据源覆盖范围内就不候选，也不会在提示词里命中（同源判定，
      见 backend/core/scenario_access.py）；因权限被隐去的条数会如实告知（hidden_count），
      不静默少返；
    * **技能**只列「当前生效 AS-BOT 实际绑定的那些」——未绑的技能选了也不会展开作业
      细则（提示词会显式告知用户“没按该技能执行”，见 prompt_composer），所以不候选；
    * **定时任务**只列本人（属主）在本工作空间的 Agent 任务，不越权枚举他人任务；
      SQL 任务暂不开放（与任务调度页同一口径）。
    返回体只含业务可读名称与描述，不含数据源/内部 id（护栏 §7）。
    """
    from backend.modules.mind.execution import as_bots as as_bot_service
    from backend.modules.mind.execution import slash_commands

    authorize_workspace(user, workspace_id)
    datasource_id = int(datasource_id or 0)
    if site_code:
        from backend.modules.mind.services.chat_service import _apply_session_site
        try:
            datasource_id = _apply_session_site(
                site_code, datasource_id, int(user["user_id"]), int(workspace_id or 0))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
    elif datasource_id:
        from backend.core.role_service import role_service
        allowed_sources = set(role_service.get_user_allowed_datasources(
            int(user["user_id"]), int(workspace_id or 0)))
        if datasource_id not in allowed_sources:
            raise HTTPException(status_code=403, detail="当前用户无权使用该数据源")
    # 技能候选必须按**会话已选 AS-BOT** 解析（额外授权的 Studio 也在内）：授权表只在
    # 显式传 as_bot_key 时参与，默认路径不读授权表，行为与改造前逐字一致。
    # 未授权的 key 显式拒（403），不得静默回退到默认问数 bot —— 那会让 `/` 面板列出
    # 「选了也不会展开」的假技能（口径与运行时 resolve_policy 同源）。
    try:
        resolved = as_bot_service.resolve_as_bots(
            workspace_id, user.get("role") or "",
            as_bot_key=as_bot_key or "", user_id=user["user_id"])
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    from backend.common import i18n

    names = as_bot_service.collect_skill_names(resolved)
    skills = []
    for s in as_bot_service.load_skills(names):
        row, _missing = i18n.localize_row(
            {"display_name": s.get("display_name") or s.get("name"),
             "description": (s.get("description") or "").strip(),
             "i18n": s.get("i18n") or {}},
            "", ("display_name", "description"))
        skills.append({"name": s.get("name"),
                       "display_name": row["display_name"],
                       "description": row["description"],
                       # 卡片上的一句短描述（frontmatter 的 `intent`）；长 description 不占版面
                       "intent": str(s.get("intent") or "").strip(),
                       # 预制对话模板（SKILL.md frontmatter 的 `starter`）：Studio 空态技能卡片
                       # 点一下就把它填进输入框。没配就如实给空串，前端据此置灰并写明原因。
                       "starter": str(s.get("starter") or "").strip()})

    tasks: list[dict] = []
    try:
        from backend.common.db import execute_query
        rows = execute_query(
            "SELECT id, name, task_config, cron_expression FROM adh_scheduled_tasks "
            "WHERE owner_id=%s AND task_type='agent' "
            "AND (%s = 0 OR workspace_id IN (0, %s)) "
            "ORDER BY updated_at DESC LIMIT 50",
            (int(user["user_id"]), int(workspace_id or 0), int(workspace_id or 0))) or []
        for row in rows:
            cfg = row.get("task_config")
            if isinstance(cfg, str):
                cfg = json.loads(cfg or "{}")
            questions = (cfg or {}).get("questions") or []
            first = next((q for q in questions if isinstance(q, dict) and (q.get("question") or "").strip()),
                         None)
            if not first:
                continue    # 没有问题正文的任务无法复用，不候选（不给出选了没内容的项）
            tasks.append({
                "id": int(row["id"]),
                "name": row.get("name") or "",
                "question": str(first.get("question") or "").strip(),
                "cron_expression": row.get("cron_expression") or "",
            })
    except Exception as e:  # noqa: BLE001 — 候选清单不可用必须可诊断，不得静默回空集当“没有任务”
        logger.warning("slash-options 定时任务候选加载失败: %s", e)
        raise HTTPException(status_code=503,
                            detail="定时任务候选加载失败，请重试（技能与指令仍可用）") from None

    # 能力候选（Studio `/` 面板）与系统能力面判定共用**同一次**策略解析：两者都是
    # 「当前角色 × 菜单功能权限 × AS-BOT」这同一个事实，解析两次就可能漂移。
    # 能力清单加载失败时 fail-closed（一个都不列）但**如实告知**（capabilities_error），
    # 不把「查不到」伪装成「你没有能力」。
    capabilities: list[dict] = []
    capabilities_hidden = 0
    capabilities_error = ""
    _scope = False
    _allowed: set = set()
    try:
        from backend.modules.mind.execution.function_tools import (
            FUNCTION_ACTION_SPECS, qualified_tool_name)
        from backend.modules.mind.execution.models import ExecutionContext
        from backend.modules.mind.execution.tool_policy import is_system_scope, resolve_policy

        _ctx = ExecutionContext(user_id=user["user_id"], user_role=user.get("role") or "",
                                workspace_id=int(workspace_id or 0),
                                extra={"as_bot_key": as_bot_key or ""})
        _policy = resolve_policy(_ctx)
        _scope = is_system_scope(_policy)
        _allowed = set(_policy.allowed or ())
        for action_key, spec in FUNCTION_ACTION_SPECS.items():
            if qualified_tool_name(action_key) not in _allowed:
                continue
            capabilities.append({
                "key": f"{slash_commands.CAPABILITY_PREFIX}{action_key}",
                "label": spec.get("label") or action_key,
                "description": spec.get("description") or "",
                "read_only": bool(spec.get("read_only")),
            })
        # 被裁掉的能力数如实告知（与 scenes_hidden 同语义）：不静默少返。
        capabilities_hidden = len(_policy.unavailable or {})
    except Exception as e:  # noqa: BLE001
        logger.warning("slash-options 能力候选加载失败（场景候选按无系统能力处理）: %s", e)
        capabilities_error = "能力候选加载失败，请重试"

    # 分析场景候选：与运行时注入同一主体判定（不能只过滤展示层）
    scenes: list[dict] = []
    scenes_hidden = 0
    try:
        from backend.core import scenario_access
        from backend.modules.mind.execution.quick_paths import list_visible_paths

        allowed_subjects = scenario_access.visible_subject_keys(
            int(user["user_id"]), int(workspace_id or 0),
            role=user.get("role") or "", system_scope=_scope)
        _viewer = scenario_access.viewer_from_user(int(user["user_id"]), user.get("role") or "")
        scenes, scenes_hidden = list_visible_paths(
            allowed_subjects=allowed_subjects,
            workspace_id=int(workspace_id or 0), datasource_id=datasource_id,
            viewer=_viewer)
    except Exception as e:  # noqa: BLE001 — 场景候选不可用不能拖死整个面板，但必须可诊断
        logger.warning("slash-options 分析场景候选加载失败（技能与任务仍可用）: %s", e)

    # 思考模式候选：逐档带**准入事实**（available + reason + 缺的工具名），与发送时
    # `_assert_mode_capability` 用的是同一个 `missing_mode_tools` —— 不给“点了会被拒”的假选项。
    # 能力清单加载失败时 fail-closed：全部置灰并如实给原因，不把“查不到”伪装成“你没工具”。
    if capabilities_error:
        modes = [{**m, "available": False, "missing_tools": [],
                  "reason": capabilities_error,
                  "requires_tools": slash_commands.mode_requires_tools(m["key"]),
                  "deny_tools": slash_commands.mode_deny_tools(m["key"]),
                  "approval": str((slash_commands.mode_spec(m["key"]) or {}).get("approval") or "")}
                 for m in slash_commands.list_modes()]
    else:
        modes = slash_commands.list_modes_for(slash_commands.tool_suffixes(_allowed))

    # 可协调智能体候选（委派）：与运行时同一个生效集 —— `tools.delegates` 声明 ∩ 角色可达，
    # 交集外的 key 不候选（选了必被 403，那才是真选项）。只给业务名与描述，不给内部标识。
    agents: list[dict] = []
    delegation_on = False
    try:
        from backend.modules.mind.execution import agent_skills_compat as asc
        from backend.modules.mind.execution.tool_policy import compile_policy

        delegation_on = asc.delegation_enabled()
        if delegation_on:
            _main_key = str((resolved[0] if resolved else {}).get("as_bot_key") or "")
            _declared = list(compile_policy(resolved[0]).delegates) if resolved else []
            for row in as_bot_service.resolve_delegatable_as_bots(
                    workspace_id, user.get("role") or "", user_id=user["user_id"],
                    declared_keys=_declared, main_key=_main_key):
                _row, _missing = i18n.localize_row(
                    {"display_name": row.get("display_name") or row.get("name"),
                     "description": (row.get("description") or "").strip(),
                     "i18n": row.get("i18n") or {}}, "", ("display_name", "description"))
                agents.append({"key": row.get("as_bot_key"),
                               "display_name": _row["display_name"],
                               "description": _row["description"]})
    except Exception as e:  # noqa: BLE001 — 候选不可用不得拖死整个面板，但必须可诊断
        logger.warning("slash-options 智能体候选加载失败（技能与指令仍可用）: %s", e)

    return {"skills": skills, "tasks": tasks, "commands": slash_commands.list_commands(),
            "modes": modes, "scenes": scenes, "agents": agents,
            "delegation_enabled": delegation_on,
            "scenes_hidden": scenes_hidden,
            "capabilities": capabilities, "capabilities_hidden": capabilities_hidden,
            "capabilities_error": capabilities_error}


# ── SOLO SQL 审批（专用 REST：SQL 不进 SSE / 聊天历史 / 普通图表响应）─────────

@router.get("/sql-approvals/{approval_id}")
def get_sql_approval(
    approval_id: int,
    conversation_id: int = Query(0, description="当前会话 id（传了就校审批单归属该会话）"),
    user: UserInfo = Depends(get_current_user),
):
    """审批卡预览面：base SQL + 治理结论（**不含**改写后的 secured SQL 与连接凭据）。

    属主 fail-closed：不存在与不属本人统一 404 —— 区分开等于泄露他人审批单的存在性。
    权限走会话属主 + pending 归属校验（个人自助面，不新增权限码）。
    """
    from backend.modules.mind.execution import sql_approval

    try:
        return sql_approval.preview(int(approval_id), user_id=int(user["user_id"]),
                                    conversation_id=int(conversation_id or 0))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


class SqlApprovalDecisionRequest(BaseModel):
    # approve / reject
    decision: str
    # 预览时拿到的 sql_digest：与库里 SQL 的 digest 不一致即拒（防“看完预览后模型换 SQL”）
    digest: str
    conversation_id: Optional[int] = 0


@router.post("/sql-approvals/{approval_id}/decide")
def decide_sql_approval(
    approval_id: int,
    req: SqlApprovalDecisionRequest,
    user: UserInfo = Depends(get_current_user),
):
    """用户决定：approve → 服务端**重新校验**后执行；reject → 记账拒绝。

    **必须是同步 def**（跑在线程池）：复验要同步调治理预检与全平台唯一取数执行口，
    在事件循环里嵌套执行会报错或静默换一条执行路径。
    响应里的 `followup` 是服务端生成的回灌文案：前端把它作为**系统事件**上送
    （`system_event` 字段，不占「用户问题」槽位、不渲染成用户气泡），不引入同流 resume。
    """
    from backend.modules.mind.execution import sql_approval

    try:
        return sql_approval.decide(
            int(approval_id), user_id=int(user["user_id"]),
            username=str(user.get("username") or ""), user_role=str(user.get("role") or ""),
            decision=str(req.decision or ""), digest=str(req.digest or ""),
            conversation_id=int(req.conversation_id or 0))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


# ── ask_user 作答（同流挂起的唤醒口）──────────────────────────────────────

class AskUserRespondRequest(BaseModel):
    # 用户点选或手输的原文（action=answer 时必填）
    answer: Optional[str] = ""
    # answer（默认）/ cancel（用户点了取消）
    action: Optional[str] = "answer"
    conversation_id: Optional[int] = 0


@router.post("/ask/{request_id}/respond")
async def respond_ask_user(
    request_id: str,
    req: AskUserRespondRequest,
    user: UserInfo = Depends(get_current_user),
):
    """把用户的作答交回**仍在挂起的那次 ask_user 工具调用**（同流，不新开一轮）。

    身份只取服务端 JWT（不信请求体 user_id）；会话归属不一致同样 404。
    不存在/不属本人 → 404（前端据此把作答退化为“作为新一轮消息发出”并**显式告知**）；
    已处理（超时/重复提交）→ 409；文案超长 → 400（不截断用户说的话）。
    本端点不写任何业务数据，只唤醒等待中的 handler（与 SQL 审批同为个人自助面，不新增权限码）。
    """
    from backend.modules.mind.execution import pending_interactions as interactions
    from backend.modules.mind.execution.sdk_tools.ask_tools import MAX_ANSWER_CHARS

    action = str(req.action or "answer").strip().lower()
    answer = str(req.answer or "").strip()
    if action not in ("answer", "cancel"):
        raise HTTPException(status_code=400, detail=f"未知的作答动作「{action}」（可选：answer / cancel）")
    if action == "answer" and not answer:
        raise HTTPException(status_code=400, detail="answer 不能为空：请选中一个候选或输入口径")
    if len(answer) > MAX_ANSWER_CHARS:
        raise HTTPException(status_code=400,
                            detail=f"作答超过 {MAX_ANSWER_CHARS} 字（当前 {len(answer)} 字），请精简后重发")

    try:
        interactions.resolve(
            "ask_user", request_id, user_id=int(user["user_id"]),
            conversation_id=int(req.conversation_id or 0),
            result=({"status": "cancelled"} if action == "cancel"
                    else {"status": "answered", "answer": answer}))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"status": "delivered", "request_id": request_id, "action": action}


# ── Studio 输入框「@」目标资源（先选类型 → 输入名称搜索，不展开全量）─────────────

@router.get("/studio-targets")
def list_chat_studio_targets(
    workspace_id: int = Query(0, description="Workspace ID"),
    kind: str = Query("", description="目标类型；留空只返回类型菜单"),
    q: str = Query("", description="名称关键字；带 kind 时必填（不提供全量列表）"),
    as_bot_key: str = Query("", description="会话已选 AS-BOT（决定系统本体对象是否可见）"),
    limit: int = Query(20, description="单次返回上限，服务端夹死 1~50"),
    user: UserInfo = Depends(get_current_user),
):
    """Studio `@` 的两段式目标选择。

    * `kind` 留空 → 返回类型菜单（`[{kind,label,available,reason}]`）：不可用的类型
      **如实列出并给原因**，不静默少返；
    * `kind` + `q` → 按名称关键字搜索（`q` 为空直接 400 —— 这是「不要全部列表展开」的
      契约层强制，不提供不带关键字的全量旁路）。

    可见性一律复用各资源自己的唯一裁决点（看板/数据集/知识库/本体对象），再叠一道
    域读权限码门；越权 403、参数错 400，均显式拒。
    """
    from backend.modules.mind.execution import studio_targets as studio_target_service

    authorize_workspace(user, workspace_id)
    if not kind:
        return {"kinds": studio_target_service.list_kinds(user, int(workspace_id or 0))}
    try:
        return studio_target_service.search(
            kind, q, user=user, workspace_id=int(workspace_id or 0),
            as_bot_key=as_bot_key or "", limit=limit)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


# ── Studio 能力清单面板（选一个系统能力 → 浏览条目，服务端真分页）─────────────

@router.get("/studio-panel")
def list_chat_studio_panel(
    workspace_id: int = Query(0, description="Workspace ID"),
    capability: str = Query("", description="系统能力菜单码；留空返回五项全景"),
    q: str = Query("", description="名称关键字（可空：面板是显式浏览面，允许无关键字翻页）"),
    as_bot_key: str = Query("", description="会话已选 AS-BOT（决定技能清单与系统本体对象可见性）"),
    kind: str = Query("", description="子类型（仅多子类型能力如「语义资产」需要；留空取第一个可用子类型）"),
    page: int = Query(1, description="页码，从 1 开始"),
    page_size: int = Query(20, description="每页条数，服务端夹死 1~50"),
    user: UserInfo = Depends(get_current_user),
):
    """Studio 左侧「系统能力」清单面板。

    * `capability` 留空 → 五项全景（可用性 + 条目总数）；单项失败如实标 `error`；
    * `capability` 有值 → 该能力的条目清单（服务端真分页；与 `@` 不同，**允许无关键字**）。

    可见性复用各资源自己的唯一裁决点，再叠一道与侧栏菜单**同一个** perm_code 复核；
    越权 403、未知能力 400，均显式拒。
    """
    from backend.modules.mind.execution import studio_panels

    authorize_workspace(user, workspace_id)
    if not capability:
        return {"capabilities": studio_panels.overview(
            user=user, workspace_id=int(workspace_id or 0), as_bot_key=as_bot_key or "")}
    try:
        return studio_panels.browse(
            capability, user=user, workspace_id=int(workspace_id or 0),
            as_bot_key=as_bot_key or "", page=page, page_size=page_size, q=q,
            # 直接调函数（用例/内部调用）时 kind 可能是 Query 默认对象而非 str：归一后再传，
            # 否则会被当成「未知子类型」误拒成 400
            kind=kind if isinstance(kind, str) else "")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


# ── 会话上下文用量 / 手动压缩 / 并发容量 ──────────────────────

class ContextCompactRequest(BaseModel):
    """手动压缩只需会话 id：身份一律服务端解析（护栏 §2），不接受任何用户传入的 user/角色字段。"""
    conversation_id: int


@router.get("/context-usage")
def get_chat_context_usage(
    conversation_id: int = Query(..., description="会话 ID"),
    user: UserInfo = Depends(get_current_user),
):
    """本会话最近一次采集的上下文占用（聊天框进度条的唯一数据源）。

    口径：数值来自执行层 SDK 的 `get_context_usage()`（即 CLI `/context` 同源），平台
    不自算 token、不写第二套阈值。从未测量时 `available=false` 且**不回 0%**（0% 会被
    读成“还有很大余量”，是假信号）；只回业务可读百分比与分类名，不含
    sdk_session_id / 主机 / 内部 id（护栏 §7）。
    """
    from backend.modules.mind.execution import context_usage
    return context_usage.get_usage(int(conversation_id), int(user["user_id"]))


@router.post("/context-compact")
async def post_chat_context_compact(
    req: ContextCompactRequest,
    user: UserInfo = Depends(get_current_user),
):
    """手动压缩本会话的模型上下文（任务进行中天然不可压缩）。

    互斥不造第二套锁：压缩与问答回合共用 `adh_agent_sessions` 的执行权条件更新，
    所以“本轮任务进行中”拿不到锁 → 409（带可读原因）；反方向（压缩中发新消息）
    照旧被现有 preflight 409 拦住。
    失败一律显式报错，不回 `success=true`：用户点了按钮却“看着成功了但条没降”是最坏结果。
    """
    from backend.modules.mind.execution import context_usage
    conv_id = int(req.conversation_id or 0)
    if conv_id <= 0:
        raise HTTPException(status_code=400, detail="缺少会话 id，无法定位要压缩的上下文")
    try:
        return await context_usage.compact_conversation(
            conv_id, int(user["user_id"]), user.get("role") or "")
    except context_usage.ContextCompactNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except context_usage.ContextCompactBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc),
                            headers={"Retry-After": "15"}) from None
    except context_usage.ContextCompactFailed as exc:
        logger.error("上下文压缩失败: conversation=%s err=%s", conv_id, exc)
        raise HTTPException(status_code=502, detail=str(exc),
                            headers={"Retry-After": "30"}) from None


@router.get("/capacity")
def get_chat_capacity(user: UserInfo = Depends(get_current_user)):
    """当前并发水位（limit/active/queued/预计等待）+ 账号 credit 配额。

    两者**分开**不混谈：排队是“平台现在人多”，配额是“账号还剩多少 credit”，
    合成一条提示用户就无从判断下一步。quota 只读缓存（不起 CLI 子进程），未采到
    则明说未采到。本端点不依赖工作空间参数，仅登录用户可见聚合数字（护栏 §2/§7）。
    """
    from backend.modules.mind.execution import capacity
    from backend.modules.mind.execution.qoder_quota import peek_quota
    snapshot = capacity.capacity_snapshot()
    snapshot["quota"] = peek_quota()
    return snapshot


# ── Chat 输入框「@」文件引用候选 ───────────────────────────

_MENTION_LIMIT = 30


def _mention_usable(filename: str, size: int) -> bool:
    """`@` 候选必须真的能被本轮上下文消费：附件白名单类型 + 不超附件大小上限。

    不给假选项（与 /slash-options 同纪律）：清单里出现一个点了就报"不支持的文件类型"
    或"超过 20MB"的文件，等于让用户白选一次。
    """
    from backend.modules.mind.multimodal import MAX_FILE_SIZE, classify_extension
    ext = os.path.splitext(filename or "")[1].lower()
    if classify_extension(ext) is None:
        return False
    return int(size or 0) <= MAX_FILE_SIZE


@router.get("/mention-files")
def list_chat_mention_files(
    q: str = Query("", description="文件名检索词(空=按最近更新给前若干条)"),
    conversation_id: int = Query(0, description="当前会话(0=新会话，只列归档资产)"),
    workspace_id: int = Query(0, description="当前工作空间"),
    user: UserInfo = Depends(get_current_user),
):
    """返回输入框 `@` 可检索的文件候选：归档资产（账号级）+ 本会话工作区既有文件。

    口径（产品决策 2026-11-04）：**上云 = 备份，归档 = 资产**。
    * `@` 只列「已归档进我的资产清单的文件」与「当前会话工作区里已有的文件」；
    * 自动上云的会话产物副本属于备份层（换节点/清理时自动回落，不丢文件），**不摊进**
      `@` 清单——否则每个会话的中间产物都混进"可跨会话复用"的选择面，用户十次有八次
      选到自己没打算留的东西。
    要复用别的会话的产物：先在那条消息里归档（一次显式的资产动作），再在任何会话 `@` 它。

    属主 fail-closed：只查 `user_id` = 本人的资产行、只列本人会话的工作区文件；与
    /api/assets 同域（接口不经权限码拦，入口显隐由 asset:read ↔ workspace:assets 裁决）。
    """
    from backend.common.db.metadata_db import get_metadata_conn
    from backend.modules.mind.api.user_assets import list_session_files
    from backend.modules.mind.multimodal import classify_extension

    uid = int(user["user_id"])
    keyword = (q or "").strip().lower()

    assets = []
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            sql = ("SELECT a.id, a.name, a.filename, a.category, a.size, a.created_at, "
                   "       w.name AS origin_workspace_name "
                   "FROM adh_user_assets a LEFT JOIN adh_workspaces w ON w.id = a.origin_workspace_id "
                   "WHERE a.user_id = %s")
            params = [uid]
            if keyword:
                sql += " AND (a.filename LIKE %s OR a.name LIKE %s)"
                like = f"%{keyword}%"
                params += [like, like]
            sql += f" ORDER BY a.created_at DESC LIMIT {_MENTION_LIMIT * 3}"
            cur.execute(sql, tuple(params))
            for r in cur.fetchall():
                if not _mention_usable(r.get("filename") or "", int(r.get("size") or 0)):
                    continue
                assets.append({
                    "source": "asset", "ref": r["id"],
                    "filename": r["filename"], "name": r.get("name") or r["filename"],
                    "category": r.get("category") or "file", "size": int(r.get("size") or 0),
                    "origin_workspace_name": r.get("origin_workspace_name") or "",
                    "created_at": str(r.get("created_at") or ""),
                })
                if len(assets) >= _MENTION_LIMIT:
                    break
    finally:
        conn.close()

    session_files = []
    if conversation_id and workspace_id:
        try:
            rows = list_session_files(int(workspace_id), int(conversation_id), uid)
        except Exception as exc:  # noqa: BLE001 — 会话还没有产物(新会话)不该让 @ 面板报错
            logger.info("@ 候选跳过会话文件(conversation=%s): %s", conversation_id, exc)
            rows = []
        for f in rows:
            rel = f.get("path") or ""
            name = os.path.basename(rel)
            if not _mention_usable(name, int(f.get("size") or 0)):
                continue
            session_files.append({
                "source": "session", "ref": rel, "filename": name, "name": name,
                "category": classify_extension(os.path.splitext(name)[1]) or "document",
                "size": int(f.get("size") or 0),
            })
            if len(session_files) >= _MENTION_LIMIT:
                break

    return {"assets": assets, "session_files": session_files}


# ── Chat Feedback ────────────────────────────────────────

class FeedbackRequest(BaseModel):
    question: str = ""
    tables_used: str = ""
    datasource_id: int = 0
    satisfied: bool
    # expected_table 已冻结：它让业务用户手输**物理表名**，同时违反
    # ui-resource-display §2（不得依赖人填内部标识）与护栏 §7（物理表名不得
    # 面向客户端）。新口径走 expected_ref（业务对象/指标/维度名）。
    expected_table: str = ""
    expected_ref: str = ""
    dissatisfaction_reason: str = ""
    reason: str = ""
    trace_id: str = ""
    message_uuid: str = ""
    conversation_id: int = 0
    workspace_id: int = 0


@router.post("/feedback")
def save_message_feedback(req: FeedbackRequest, user: UserInfo = Depends(get_current_user)):
    """消息赞踩反馈 → adh_message_feedback（自进化闭环的采集口）。

    按 message_uuid 幂等 upsert(唯一键 uk_msg);携带 trace 关联键时
    可观测页(Trace 列表/满意率 KPI)能直接联表命中该回合。
    无 message_uuid 的旧消息前端不传,此处兼容生成,仅计入满意度不关联 trace。

    踩 + 期望业务名/说明会**立即**生成进化待办（2026-12-04 用户拍板：不再自动收集
    聊天里的词，只认用户主动提单；点踩必须选类别并写内容）。分流口径：

    * 缺指标 / 缺维度 → 语义待办（``adh_evolution_candidates``）；
    * 结果不对 / 没理解 / 数据不全 → 知识更新提议（``adh_knowledge_update_proposals``，
      只做记录，写入仍去目标页面用目标域权限完成）。

    生成待办失败不吞：反馈已保存，响应带 ``warning`` 并保留 ``digest_status='new'``，
    可经归纳作业补录（不允许把“没生成待办”静默成“已受理”）。
    """
    import uuid as _uuid

    from backend.common.db import execute_query, execute_write
    from backend.modules.catalog.services.evolution_service import FEEDBACK_REASONS

    reason_key = (req.dissatisfaction_reason or "").strip()
    if reason_key and reason_key not in FEEDBACK_REASONS:
        raise HTTPException(
            status_code=400,
            detail=f"不满意的归因取值不合法: {reason_key!r}，应为 {list(FEEDBACK_REASONS)}")
    content = (req.reason or "").strip()
    if req.satisfied:
        # 点赞不该带"缺哪个指标"这类归因；默默收下会让后面的归纳读到脏信号
        reason_key, expected_ref, content = "", "", ""
    else:
        expected_ref = (req.expected_ref or "").strip()[:128]
        # 类别 + 内容必填：否则“记录了一条不满”对审核人毫无可操作性，
        # 也会让无效反馈占着待办位置（用户 2026-12-04 口径）。
        if not reason_key:
            raise HTTPException(
                status_code=400,
                detail="请选择反馈类别（缺指标 / 缺维度 / 结果不对 / 没理解问题 / 数据不全）")
        if not (content or expected_ref):
            raise HTTPException(
                status_code=400,
                detail="请填写反馈内容：哪里不对，或期望的指标/维度叫什么")

    message_uuid = req.message_uuid or _uuid.uuid4().hex

    # 改主意 / 重填：旧负反馈派生的待办必须同时作废，否则“用户已改成点赞”，
    # 待办队列里还挂着一条他本人不认的诉求（审核人会去处理一个已被否掉的问题）。
    # 内容未变的重复提交不撤——那是幂等重试，不是改判。
    from backend.modules.catalog.services.evolution_service import withdraw_feedback_signals

    old = execute_query(
        "SELECT id, satisfied, dissatisfaction_reason, expected_ref, reason "
        "FROM adh_message_feedback WHERE message_uuid = %s",
        (message_uuid,), fetchone=True)
    # satisfied 缺省用 -1 而不是 0：只有“明确是旧点踩（0）”才需要作废旧信号，
    # 读不到该字段时不得当作点踩去误撤。
    if old and int(old.get("satisfied") if old.get("satisfied") is not None else -1) == 0:
        changed = (
            req.satisfied
            or (old.get("dissatisfaction_reason") or "") != reason_key
            or (old.get("expected_ref") or "") != expected_ref
            or (old.get("reason") or "") != content
        )
        if changed:
            withdraw_feedback_signals(message_uuid, note="用户重新提交反馈，旧信号作废")

    tags = {"tables_used": req.tables_used, "datasource_id": req.datasource_id} if req.tables_used else None
    execute_write(
        """INSERT INTO adh_message_feedback
           (trace_id, conversation_id, message_uuid, user_id, workspace_id,
            satisfied, expected_table, expected_ref, dissatisfaction_reason, reason,
            tags, digest_status)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'new')
           ON DUPLICATE KEY UPDATE
             digest_status=IF(VALUES(reason) <=> reason
                              AND VALUES(dissatisfaction_reason) <=> dissatisfaction_reason
                              AND VALUES(expected_ref) <=> expected_ref,
                              digest_status, 'new'),
             satisfied=VALUES(satisfied), expected_table=VALUES(expected_table),
             expected_ref=VALUES(expected_ref),
             dissatisfaction_reason=VALUES(dissatisfaction_reason),
             reason=VALUES(reason), tags=VALUES(tags),
             trace_id=IF(VALUES(trace_id)='', trace_id, VALUES(trace_id))""",
        (
            req.trace_id or "", req.conversation_id or 0, message_uuid,
            user["user_id"], req.workspace_id or 0,
            1 if req.satisfied else 0, req.expected_table or "", expected_ref,
            reason_key, content,
            json.dumps(tags, ensure_ascii=False) if tags else None,
        ),
    )

    result: dict = {"ok": True, "message_uuid": message_uuid,
                    "ticket": {"action": "none", "label": ""}}
    if not req.satisfied:
        try:
            from backend.modules.catalog.services.evolution_service import ingest_feedback

            # 幂等：同一消息重复提交且内容未变时 digest_status 仍是旧值（SQL 里条件保留），
            # 不再重复生成待办——否则一次点踩重试会在待办列表里堆多条同一诉求。
            row = execute_query(
                "SELECT id, digest_status FROM adh_message_feedback WHERE message_uuid = %s",
                (message_uuid,), fetchone=True)
            fid = int((row or {}).get("id") or 0)
            if (row or {}).get("digest_status") == "new":
                result["ticket"] = ingest_feedback(fid)
            else:
                result["ticket"] = {"action": "duplicate", "label": "该反馈已在待办中"}
        except Exception as exc:  # noqa: BLE001 — 反馈已保存，但待办未生成必须显式告知
            logger.warning("[chat.feedback] 反馈已保存但生成待办失败 message_uuid=%s: %s: %s",
                           message_uuid, type(exc).__name__, exc)
            result["warning"] = f"反馈已保存，但生成待办失败：{exc}"
    return result


@router.delete("/feedback")
def withdraw_message_feedback(message_uuid: str, user: UserInfo = Depends(get_current_user)):
    """撤回自己的一条赞/踩反馈（按 message_uuid 定位，幂等可重试）。

    撤回必须连**未处理**的派生待办一起作废（否则进化中心会留下用户已不认的
    幽灵诉求）；已被人处置过（采纳/驳回/已执行）的待办不回滚——那是当资产做过的
    决定，由响应 ``warning`` 如实告知，不静默成“全都撤了”。
    """
    from backend.common.db import execute_query, execute_write
    from backend.modules.catalog.services.evolution_service import withdraw_feedback_signals

    uuid_ = (message_uuid or "").strip()
    if not uuid_:
        raise HTTPException(status_code=400, detail="message_uuid 必填")
    row = execute_query(
        "SELECT id, user_id, satisfied FROM adh_message_feedback WHERE message_uuid = %s",
        (uuid_,), fetchone=True)
    if not row:
        raise HTTPException(status_code=404, detail="该消息没有可撤回的反馈")
    if int(row.get("user_id") or 0) != int(user["user_id"]):
        raise HTTPException(status_code=403, detail="只能撤回自己提交的反馈")

    result: dict = {"ok": True, "removed": 0, "withdrawn": {}}
    if int(row.get("satisfied") or 0) == 0:
        result["withdrawn"] = withdraw_feedback_signals(uuid_, note="用户撤回反馈")
    result["removed"] = execute_write(
        "DELETE FROM adh_message_feedback WHERE message_uuid=%s AND user_id=%s",
        (uuid_, user["user_id"]))
    handled = int((result["withdrawn"] or {}).get("already_handled") or 0)
    if handled:
        result["warning"] = (f"反馈已撤回；另有 {handled} 条派生待办已被处理，不会随撤回回滚"
                             "（如已采纳的字典/知识变更）")
    return result


# ── Conversation Management ──────────────────────────────────────




@router.get("/session-file")
def get_session_file(
    conversation_id: int = Query(..., description="会话 ID"),
    path: str = Query(..., description="工作区相对路径(可带 /workspace/ 前缀)"),
    download: int = Query(0, description="1=作为附件下载, 0=内联预览"),
    user: UserInfo = Depends(get_file_user),
):
    """下载/预览 Agent 写入本会话工作区的产物文件(仅属主, 防目录穿越).

    会话产物镜像在云空间（对象存储）：本地目录不在（换节点/卷被清理）时先按云端
    副本回落再伺服，而不是把“文件其实在云上”显示成 404。
    """
    from backend.modules.mind.execution import session_workspace as sw

    try:
        root = sw.conversation_workspace_root(conversation_id, int(user["user_id"]))
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail=str(exc) or "会话不存在或无权访问") from None
    except FileNotFoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    ws_dir = (root / "workspace").resolve()

    from backend.modules.mind.multimodal.loader import normalize_rel_path, resolve_workspace_file

    if not normalize_rel_path(path):
        raise HTTPException(status_code=400, detail="缺少文件路径")
    try:
        # 防目录穿越/符号链接逃逸(与附件引用共用同一守卫)
        target = resolve_workspace_file(ws_dir, path)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e) or "非法文件路径")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    disposition = "attachment" if download else "inline"
    quoted = quote(target.name)
    headers = {"Content-Disposition": f"{disposition}; filename=\"{quoted}\"; filename*=UTF-8''{quoted}"}
    return FileResponse(str(target), media_type=media_type, headers=headers)


@router.get("/render-document/{doc_id}")
def get_render_document(doc_id: str, user: UserInfo = Depends(get_current_user)):
    """按引用取渲染机交付对象（整份报告/图表数据）。

    为什么需要它：交付形态渲染机把正文存成受管文档对象、消息里只留 `{"doc_id": ...}`
    引用（正文不进消息 content：会话存储的容量闸门不覆盖 content，整份 HTML 落消息会
    把会话表体量改坏）。前端渲染时按引用取回。

    归属只校验属主本人（与会话/设计草稿同口径）：不存在与无权访问**分开返**，
    前端才能给“已被清理”和“无权访问”两种不同文案（而不是一律“加载失败”）。
    """
    from backend.modules.viz.services import report_document_service as docs

    try:
        return docs.load_document(doc_id, user_id=int(user["user_id"] or 0))
    except docs.RenderDocumentError as exc:
        status = {"not_found": 404, "forbidden": 403, "no_identity": 401}.get(exc.code, 400)
        raise HTTPException(status_code=status, detail=exc.message) from None


@router.get("/conversations")
def list_conversations(
    workspace_id: int = Query(0, description="Filter by workspace"),
    as_bot_key: str = Query("", description="按归属 AS-BOT 过滤"),
    limit: Annotated[int, Query(ge=0, le=200,
                                description="分页窗口大小；0=旧行为（一次回最近 50 条的裸数组）")] = 0,
    offset: Annotated[int, Query(ge=0, description="分页起点，仅在传了 limit 时生效")] = 0,
    # 默认值必须是普通 bool（不能写 `= Query(False, ...)`）：Query 实例恒为真，
    # 直接调用本函数时（测试/内部调用）会把「不传」当成「传了 True」。
    exclude_studio_surface: Annotated[bool, Query(
        description="问数侧历史：排除 Studio 表面（chat_surface='studio'）的 AS-BOT 会话")] = False,
    user: UserInfo = Depends(get_current_user),
):
    """List user's conversations, optionally filtered by workspace and AS-BOT.

    会话历史合并共用（AS-BOT 面板与智能问数同一载体、不同入口），不再按入口区分。

    双模契约（消费方各取所需，不互相牵连）：
    - 不传 ``limit``（AS-BOT 面板等旧客户端）：返回裸数组，一次取最近 50 条 —— 行为零变化。
    - 传 ``limit``（Chat 会话历史滚动加载）：返回信封
      ``{items, total, limit, offset, has_more}``，前端据此决定是否继续往下滚。

    历史作用域（Query 问数 / Studio 系统能力开发各看各的）：
    - ``as_bot_key``：精确过滤某个 AS-BOT 的会话（Studio 侧用它）。
    - ``exclude_studio_surface=True``：排除 **Studio 表面**的 AS-BOT 的会话（判据是
      ``adh_as_bots.chat_surface`` 这个显式字段，不是「只能靠额外授权拿到」—— 后者是可达性，
      授了第二个域助手就会把它的会话从问数历史里抽走）。
      **未绑定 as_bot_key 的老会话（NULL/空串）必须留在问数侧** —— 它们本来就不是
      Studio 的会话，按 key 精确过滤会让人换过角色后的历史凭空消失。
      默认 False：既有调用方（AS-BOT 面板等）的 SQL 与结果零变化。

    排序钉死 ``updated_at DESC, id DESC``：只按 updated_at 排时同秒并列的行序由引擎自定，
    OFFSET 翻页会跨页重行/漏行（会话列表恰好大量同秒写入）。
    """
    paged = limit > 0
    cache_key = _conv_list_key(user["user_id"], workspace_id, as_bot_key,
                               limit if paged else 0, offset if paged else 0,
                               exclude_studio_surface)
    cached = conversation_cache.get(cache_key)
    if cached is not None:
        return cached

    from backend.common.db.metadata_db import get_metadata_conn

    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cols = "id, title, datasource_id, workspace_id, as_bot_key, site_code, created_at, updated_at"
            where = ["user_id = %s"]
            params: list = [user["user_id"]]
            if workspace_id:
                where.append("workspace_id IN (%s, 0)")
                params.append(workspace_id)
            if as_bot_key:
                where.append("as_bot_key = %s")
                params.append(as_bot_key)
            elif exclude_studio_surface:
                # 问数侧历史：只把 Studio 表面的 AS-BOT 的会话排除掉。
                # key 清单由服务端解析（按 chat_surface），不让前端传 ——
                # 前端清单与列表首屏并发加载，传 key 会出现「先把 Studio 会话画进问数
                # 历史再抽走」的闪现。解析失败直接抛（fail-loud），不静默列全部。
                from backend.modules.mind.execution import as_bots as as_bot_resolver
                studio_keys = as_bot_resolver.surface_keys(user["user_id"], workspace_id, "studio")
                if studio_keys:
                    placeholders = ", ".join(["%s"] * len(studio_keys))
                    where.append(f"(as_bot_key IS NULL OR as_bot_key NOT IN ({placeholders}))")
                    params.extend(studio_keys)
            where_sql = " AND ".join(where)
            total = 0
            if paged:
                cur.execute(
                    f"SELECT COUNT(*) AS cnt FROM adh_conversations WHERE {where_sql}",
                    tuple(params),
                )
                count_row = cur.fetchone() or {}
                total = int(count_row.get("cnt") or 0)
                cur.execute(
                    f"SELECT {cols} FROM adh_conversations "
                    f"WHERE {where_sql} ORDER BY updated_at DESC, id DESC LIMIT %s OFFSET %s",
                    tuple(params + [limit, offset]),
                )
            else:
                cur.execute(
                    f"SELECT {cols} FROM adh_conversations "
                    f"WHERE {where_sql} ORDER BY updated_at DESC, id DESC LIMIT 50",
                    tuple(params),
                )
            rows = cur.fetchall()
            for r in rows:
                for k in ("created_at", "updated_at"):
                    if hasattr(r.get(k), "isoformat"):
                        r[k] = r[k].isoformat()
            # 本清单加载了哪些技能正文（常驻 / 模型主动取回的回合数）：会话侧栏徽标的来源。
            # 一次聚合查询覆盖整页，不按会话逐块查（50 块 = 50 次往返）。缺键的历史会话
            # 回 {}，前端据此显示"未记录"而不是"没加载"——两件事不能混为一谈。
            from backend.core import conversation_store
            usage = conversation_store.skill_usage_by_conversation([r.get("id") for r in rows])
            for r in rows:
                r["skill_usage"] = usage.get(int(r.get("id") or 0), {})
            if not paged:
                conversation_cache.set(cache_key, rows)
                return rows
            next_offset = offset + len(rows)
            result = {
                "items": rows,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": next_offset < total,
            }
            conversation_cache.set(cache_key, result)
            return result
    finally:
        conn.close()


@router.get("/conversations/{conv_id}")
def get_conversation(
    conv_id: int,
    msg_limit: int = Query(0, ge=0, description="只取最近 N 条消息（0=整份，旧客户端行为零变化）"),
    before_seq: int = Query(-1, ge=-1, description="往前翻页游标：只取 seq < before_seq 的消息"),
    user: UserInfo = Depends(get_current_user),
):
    """Get conversation with messages.

    长会话不再一次拉全部：传 ``msg_limit`` 只读最近几条，响应里的
    ``has_more_earlier``/``oldest_seq`` 就是往前翻的游标（读拆行表，不再整段 LONGTEXT）。
    """
    cache_key = _conv_detail_key(conv_id, msg_limit, before_seq)
    cached = conversation_cache.get(cache_key)
    if cached is not None:
        return cached

    from backend.common.db.metadata_db import get_metadata_conn
    from backend.core import conversation_store

    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, title, datasource_id, workspace_id, as_bot_key, site_code, "
                "created_at, updated_at "
                "FROM adh_conversations WHERE id = %s AND user_id = %s",
                (conv_id, user["user_id"]),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Conversation not found")
            for k in ("created_at", "updated_at"):
                if hasattr(row.get(k), "isoformat"):
                    row[k] = row[k].isoformat()
            # 历史正文走拆行表（messages 列已退役为迁移证据列，不再整段 LONGTEXT 载入）
            page = conversation_store.load_page(
                conv_id, limit=int(msg_limit or 0),
                before_seq=(int(before_seq) if int(before_seq) >= 0 else None))
            from backend.modules.viz.services.report_service import with_reportability
            row["messages"] = [
                with_reportability(m) if isinstance(m, dict) and m.get("role") == "assistant" else m
                for m in page["messages"]
            ]
            # 翻页契约：总数 + 本页最小 seq + 是否还有更早（前端据此渲染“加载更早消息”）
            row["message_total"] = page["total"]
            row["oldest_seq"] = page["oldest_seq"]
            row["has_more_earlier"] = page["has_more_earlier"]
            conversation_cache.set(cache_key, row)
            return row
    finally:
        conn.close()


class CreateConversationRequest(BaseModel):
    datasource_id: Optional[int] = 0
    workspace_id: Optional[int] = 0
    as_bot_key: Optional[str] = ""
    site_code: Optional[str] = ""
    # 初始标题（前端用首条提问截断）：空 = 新对话。
    # 为什么建会话时就收：旧形态统一先写死“新对话”、等整轮结束随 messages 一起改，
    # 中间这段时间列表面板只能显示“新对话”，用户分不清“记录还没建”与“建了没标题”。
    title: Optional[str] = ""


def _initial_conversation_title(raw: Optional[str]) -> str:
    """建会话时的初始标题：折叠空白、限长 60；空串回到“新对话”。

    标题只是展示文本（不参与路由/权限），但仍要归一：提问里的换行会直接进列表行。
    """
    title = " ".join(str(raw or "").split()).strip()
    return title[:60] if title else "新对话"


@router.post("/conversations")
def create_conversation(
    req: CreateConversationRequest,
    user: UserInfo = Depends(get_current_user),
):
    """Create a new conversation.

    workspace_id 未指定(0/缺省)时归属用户默认工作空间(个人空间, 随用户自动创建)。
    AS-BOT 与 Waker 统一后不再有全局/系统域会话(历史 ws=0 会话仅兼容保留)。
    """
    # 未指定工作空间 → 解析用户默认工作空间(唯一口径, 见 resolve_user_default_workspace_id)
    workspace_id = req.workspace_id or 0
    if not workspace_id:
        workspace_id = resolve_user_default_workspace_id(user["user_id"])
        if not workspace_id:
            raise HTTPException(status_code=422, detail="未找到您的默认工作空间，请先创建工作空间后再试")
    authorize_workspace(user, workspace_id)
    # AS-BOT 与角色强绑定(一对一)：会话归属直接取当前用户角色的 AS-BOT，
    # 不再依赖页面传标识；无授权 AS-BOT 则 fail-closed。
    as_bot_key = ""
    from backend.modules.mind.execution.models import ExecutionContext
    from backend.modules.mind.execution.tool_policy import resolve_policy
    ctx = ExecutionContext(user_id=user["user_id"], user_role=user.get("role", ""),
                           workspace_id=workspace_id, extra={"as_bot_key": req.as_bot_key or ""})
    try:
        as_bot_key = resolve_policy(ctx).as_bot["as_bot_key"]
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    from backend.common.db.metadata_db import get_metadata_conn

    # 会话站点校验：只接受启用且存在的站点（包含聚合态「全部站点」）；非法值显式报错不静默丢弃
    site_code = str(req.site_code or "").strip()
    if site_code:
        from backend.core.site_service import get_site
        site = get_site(site_code)
        if not site or not int(site.get("is_active") or 0):
            raise HTTPException(status_code=422, detail=f"站点「{site_code}」不可用，请重新选择查询站点")

    conn = get_metadata_conn()
    # 首轮标题随行落库（不等整轮结束再改）：列表现刻就能显示那句提问，
    # “新对话”只作为真正的缺省值保留。
    initial_title = _initial_conversation_title(req.title)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO adh_conversations (user_id, title, datasource_id, workspace_id, as_bot_key, site_code, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, NOW(), NOW())",
                (user["user_id"], initial_title, req.datasource_id or 0, workspace_id,
                 as_bot_key, site_code),
            )
            conn.commit()
            conv_id = cur.lastrowid
            _invalidate_conv_cache(user["user_id"])
            return {
                "id": conv_id,
                "title": initial_title,
                "datasource_id": req.datasource_id or 0,
                "workspace_id": workspace_id,
                "as_bot_key": as_bot_key,
                "site_code": site_code,
                "created_at": datetime.now().isoformat(),
            }
    finally:
        conn.close()


class UpdateConversationRequest(BaseModel):
    title: Optional[str] = None
    messages: Optional[list] = None
    executor_session_id: Optional[str] = None
    site_code: Optional[str] = None
    # 分页窗口起点：这份 messages 数组从哪个 seq 开始（0=整份历史，旧客户端不传行为不变）。
    # 只加载了最近 N 条时必须传 oldest_seq，否则 diff 会把没加载的更早消息当“数组变短”删掉。
    message_base_seq: Optional[int] = 0


@router.put("/conversations/{conv_id}")
def update_conversation(
    conv_id: int,
    req: UpdateConversationRequest,
    user: UserInfo = Depends(get_current_user),
):
    """Update conversation title and/or messages.

    消息不再整列覆盖：写入走 conversation_store.save_messages 的 **增量 diff**
    （新增追加 / 变更改写 / 截断删除），旧形态每轮重写整份 LONGTEXT 在 ROW binlog 下
    是 O(n²) 写放大，且会把工具原始返回体一并明文常驻。
    """
    if req.executor_session_id is not None:
        raise HTTPException(422, "SDK 会话标识只能由服务端维护")
    from backend.common.db.metadata_db import get_metadata_conn
    from backend.core import conversation_store

    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            # Verify ownership
            cur.execute(
                "SELECT id, workspace_id FROM adh_conversations WHERE id = %s AND user_id = %s",
                (conv_id, user["user_id"]),
            )
            owner = cur.fetchone()
            if not owner:
                raise HTTPException(status_code=404, detail="Conversation not found")

            if req.messages == []:
                # 清空 = 清理历史消息并重置模型上下文，不关闭会话：置空 sdk_session_id 后
                # 同一会话下一轮以零上下文继续；旧数据里被误判关闭的 closed 行一并重新开放。
                # backend_sessions 必须一起作废：只清单槽位会留下各后端的旧指针，换一次
                # Harness 就把"已清空"的转录接回来，等于清空失效。
                cur.execute("UPDATE adh_agent_sessions SET status='idle', sdk_session_id=NULL, "
                            "backend_sessions=NULL, execution_token=NULL, updated_at=UTC_TIMESTAMP(6) "
                            "WHERE conversation_id=%s AND user_id=%s AND status IN ('idle','interrupted','closed')",
                            (conv_id, user["user_id"]))
                cur.execute("SELECT status FROM adh_agent_sessions WHERE conversation_id=%s", (conv_id,))
                session = cur.fetchone()
                if session and session["status"] == "running":
                    raise HTTPException(409, "会话尚未停止，暂不能清空记录")
                if session and session["status"] == "deleting":
                    raise HTTPException(409, "会话正在删除中，暂不能清空")
            # Build dynamic update（只覆盖轻列：title / site_code；正文在拆行表）
            updates = ["updated_at = NOW()"]
            params = []
            if req.title is not None:
                updates.append("title = %s")
                params.append(req.title)
            if req.site_code is not None:
                site_code = str(req.site_code or "").strip()
                if site_code:
                    from backend.core.site_service import get_site
                    site = get_site(site_code)
                    if not site or not int(site.get("is_active") or 0):
                        raise HTTPException(status_code=422,
                                            detail=f"站点「{site_code}」不可用，请重新选择查询站点")
                updates.append("site_code = %s")
                params.append(site_code)

            stats: dict = {}
            if req.messages is not None:
                try:
                    stats = conversation_store.save_messages(
                        cur, conv_id, req.messages,
                        user_id=int(user["user_id"]),
                        workspace_id=int((owner or {}).get("workspace_id") or 0),
                        base_seq=int(req.message_base_seq or 0))
                except ValueError as exc:
                    # 窗口起点越界 = 本地与服务端对历史认知不一致（例如别处刚清空）：
                    # 不猜不静默对齐，回可诊断原因让客户端重新加载
                    conn.rollback()
                    raise HTTPException(status_code=422, detail=str(exc))

            params.append(conv_id)
            cur.execute(
                f"UPDATE adh_conversations SET {', '.join(updates)} WHERE id = %s",
                params,
            )
            conn.commit()
            _invalidate_conv_cache(user["user_id"], conv_id)
            return {"success": True, **({"messages": stats} if stats else {})}
    finally:
        conn.close()


class ReportDraftRequest(BaseModel):
    """报表草稿初稿的定位键。正文与标题一律由服务端从已落库会话读，
    不接受请求体传正文（护栏 §2：身份与内容都不信 body）。"""
    message_index: Optional[int] = None
    message_uuid: str = ""


@router.post("/conversations/{conv_id}/report-draft")
def create_report_draft(conv_id: int, req: ReportDraftRequest,
                        user: UserInfo = Depends(get_current_user)):
    """生成报表草稿初稿（留在会话里可反复调整，点「归档」才进报表中心）。

    与归档（``POST /api/reports`` 的 conversation 通道）共用同一套定位与治理判定：
    不可存的回合（纯问答/系统操作）给可解释原因，含基础设施信息的回答在这里就拦，
    不等用户改完稿才发现存不出去。
    """
    from backend.modules.viz.services import report_service
    try:
        return report_service.build_report_draft(
            user=user, conversation_id=conv_id,
            message_index=req.message_index, message_uuid=req.message_uuid)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


class SceneDraftRequest(BaseModel):
    """分析场景草稿的定位键。正文与标题一律由服务端从已落库会话读，
    不接受请求体传正文（护栏 §2：身份与内容都不信 body）。"""
    message_index: Optional[int] = None
    message_uuid: str = ""


@router.post("/conversations/{conv_id}/scene-draft")
async def create_scene_draft(conv_id: int, req: SceneDraftRequest,
                             user: UserInfo = Depends(get_current_user)):
    """把本轮分析总结成**分析场景草稿**（不写库；保存由用户确认可见范围后另行提交）。

    与 ``report-draft`` 共用同一套定位与属主校验；区别是这里要跑一次**无工具** SDK 回合，
    所以是 async 端点。失败一律显式暴露：模型没交稿 / 输出不是 JSON / 草稿带出 SQL 与
    基础设施信息 → 502 带原因，不做兜底草稿（no-silent-degradation §1）。
    """
    from backend.modules.mind.execution import scene_draft
    try:
        return await scene_draft.build_scene_draft(
            user=user, conversation_id=conv_id,
            message_index=req.message_index, message_uuid=req.message_uuid)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except scene_draft.SceneDraftFailed as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


def persist_turn_fallback(*, conversation_id: int, user_id: int, message: dict,
                          message_uuid: str = "", question: str = "") -> dict:
    """服务端兜底落库：把本回合已产出的 assistant 内容写进会话，不依赖前端那次 PUT。

    缺陷根因（会话 1783069459150）：消息持久化完全由前端在收到 done 后 PUT 整份消息数组。
    用户合上标签页/断网后，SSE 断开使服务端回合被取消，但模型这一轮跑满 126s、烧掉
    12 次模型请求的产出**一个字都没落库**（`messages=[]`），管理端 trace 还记成 success。
    服务端手里明明有正文与工具清单，就必须自己兜住这份用户资产。

    口径：
    - 身份只信服务端入参（由执行上下文传入），绝不从请求体取 user_id（护栏 §2）；
    - 幂等：按 `message_uuid` 判定该回合是否已被前端落库，已存在则**跳过**，
      不覆盖用户后续编辑/清空的结果（前端 PUT 的仍是整份数组，以其为准）；
    - 空回合（无正文、无工具调用、无错误）不写入，避免制造空气泡；
    - 失败不静默：返回带 reason 的结果并打 ERROR 日志，由调用方（收尾任务）标注到 trace。

    存储形态：走 conversation_store 拆行追加（不再读改写整份 LONGTEXT 列），
    工具原始返回体等大字段在写入前统一过入库投影。
    """
    from backend.common.db import DBConnection
    from backend.core import conversation_store

    cid = int(conversation_id or 0)
    uid = int(user_id or 0)
    if cid <= 0 or uid <= 0:
        return {"persisted": False, "reason": "no_conversation_or_identity"}
    content = str(message.get("content") or "").strip()
    if not content and not message.get("tool_calls") and not message.get("error"):
        return {"persisted": False, "reason": "empty_turn"}
    with DBConnection() as conn:
        conn.begin()
        try:
            with conn.cursor() as cur:
                out = conversation_store.append_message(
                    cur, cid, message, user_id=uid, message_uuid=message_uuid,
                    question=question, extra_fields={"fallback_persisted": True})
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    if not out.get("persisted"):
        logger.info("[persist_turn_fallback] 会话 %s 本回合无需兜底写入: %s", cid, out.get("reason"))
        return out
    _invalidate_conv_cache(uid, cid)
    return out


# ── MCP Tools ─────────────────────────────────────────────────────

@router.get("/mcp-tools")
def list_mcp_tools(
    workspace_id: int = Query(0, description="Workspace ID"),
    user: UserInfo = Depends(get_current_user),
):
    """List available MCP servers and their tools for the given workspace."""
    from backend.common.db.metadata_db import get_metadata_conn

    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            # Get workspace MCP servers
            cur.execute(
                "SELECT id, name, url, discovered_tools, tools_config, is_active "
                "FROM adh_mcp_servers WHERE is_active = 1 AND workspace_id = %s",
                (workspace_id,),
            )
            servers = []
            for row in cur.fetchall():
                # Parse discovered tools
                all_tools = []
                discovered = row.get("discovered_tools", "")
                if isinstance(discovered, str) and discovered:
                    try:
                        parsed = json.loads(discovered)
                        if isinstance(parsed, list):
                            all_tools = parsed
                    except json.JSONDecodeError:
                        pass

                # Apply whitelist filter
                tools_config = row.get("tools_config", "")
                whitelist = None
                if isinstance(tools_config, str) and tools_config:
                    try:
                        parsed = json.loads(tools_config)
                        if isinstance(parsed, list) and parsed:
                            whitelist = {t.get("name") for t in parsed if isinstance(t, dict)}
                    except json.JSONDecodeError:
                        pass

                if whitelist:
                    filtered = [t for t in all_tools if t.get("name") in whitelist]
                else:
                    filtered = all_tools

                servers.append({
                    "id": row["id"],
                    "server_name": row["name"],
                    "server_url": row["url"],
                    "tools": filtered,
                })

            return {"servers": servers}
    finally:
        conn.close()


#: 一次批量删除的上限：防误选把整个会话历史清空，也让一次请求里的逐条清理可控。
_MAX_BATCH_DELETE = 50


def _delete_one_conversation(conv_id: int, user_id: int) -> None:
    """删除会话的唯一实现（单条与批量共用，不新建第二套语义）。失败抛 HTTPException。

    对外文案不携带目录/会话内部标识，只说“记录仍保留 + 下一步”（护栏 §7）。
    """
    from backend.modules.mind.execution.session_workspace import delete_conversation_workspace

    try:
        delete_conversation_workspace(conv_id, user_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("会话及工作区删除未完成: conversation_id=%s", conv_id)
        raise HTTPException(
            status_code=503,
            detail="会话工作区清理未完成，记录仍保留；可能已清理部分文件，请重试删除或联系管理员",
        ) from exc
    _invalidate_conv_cache(user_id, conv_id)


@router.delete("/conversations/{conv_id}")
def delete_conversation(
    conv_id: int,
    user: UserInfo = Depends(get_current_user),
):
    """删除会话及其独立工作区；只有目录清理成功才移除数据库记录。"""
    _delete_one_conversation(int(conv_id), int(user["user_id"]))
    return {"success": True}


class BatchDeleteConversationsRequest(BaseModel):
    conversation_ids: list[int]


@router.post("/conversations/batch-delete")
def batch_delete_conversations(
    req: BatchDeleteConversationsRequest,
    user: UserInfo = Depends(get_current_user),
):
    """批量删除会话：逐条走与单条完全相同的删除路径，失败逐条给原因、不静默丢。

    归属预检是必要的：delete_conversation_workspace 对“不存在/不属于本人”的行执行
    DELETE ... AND user_id=%s，rowcount=0 也返回 success ——幂等对单条没问题，但批量里
    会把“根本没删掉”报成“已删除”，用户看到的清单与库里就不一致了。
    """
    from backend.common.db import execute_query

    uid = int(user["user_id"])
    ids = list(dict.fromkeys(int(i) for i in (req.conversation_ids or []) if int(i) > 0))
    if not ids:
        raise HTTPException(status_code=400, detail="请先勾选要删除的会话")
    if len(ids) > _MAX_BATCH_DELETE:
        raise HTTPException(
            status_code=400,
            detail=f"一次最多删除 {_MAX_BATCH_DELETE} 个会话（本次 {len(ids)} 个），请分批操作")

    placeholders = ",".join(["%s"] * len(ids))
    rows = execute_query(
        f"SELECT id, title FROM adh_conversations WHERE id IN ({placeholders}) AND user_id=%s",
        tuple(ids) + (uid,)) or []
    titles = {int(r["id"]): (r.get("title") or "未命名会话") for r in rows}

    deleted: list[int] = []
    failed: list[dict] = []
    for cid in ids:
        if cid not in titles:
            failed.append({"id": cid, "title": "", "reason": "会话不存在或不属于当前用户"})
            continue
        try:
            _delete_one_conversation(cid, uid)
            deleted.append(cid)
        except HTTPException as exc:
            # 原因文案来自删除路径本身（如“会话仍在执行”），原样转述不编造
            failed.append({"id": cid, "title": titles[cid], "reason": str(exc.detail)})
    return {"deleted": deleted, "failed": failed,
            "deleted_count": len(deleted), "failed_count": len(failed)}
