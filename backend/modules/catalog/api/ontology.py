"""Ontology Modeling API — 本体模型生成/编辑/激活/检索。

挂载在 /api/catalog/ontology 前缀下:
    POST   /generate                        派发『生成本体模型』后台任务（立即返回 conversation_id）
    GET    /generate/tasks                   本用户后台生成任务清单（页面挂回/侧边栏徽标）
    GET    /generate/tasks/{id}              任务进度与终态（前端轮询）
    POST   /generate/tasks/{id}/cancel       取消正在后台执行的任务
    GET    /models                模型列表
    GET    /models/{id}           模型详情（含三格式内容）
    PUT    /models/{id}           保存草案编辑（JSON 事实源）
    POST   /models/{id}/activate  激活并向量化
    POST   /models/{id}/archive   归档并下线对象向量
    DELETE /models/{id}           删除模型
    GET    /search                对象向量检索（调试/预览）
    POST   /import-yaml/preview   导入预览（只读，不写库）
    POST   /import-yaml           导入 Palantir Ontology YAML（默认只落草案）
"""

import asyncio
import json
import logging
import os
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..services import ontology_service
from ..services import view_cache
from backend.common.auth import get_current_user

logger = logging.getLogger(__name__)
router = APIRouter()


def _allowed_source_ids(user: dict) -> set:
    """用户可见数据源集（角色×数据源授权，唯一裁决点，fail-closed）。

    admin 同样纯角色裁决不 bypass（waker-datasource-domain §1）；
    空集=无任何源本体可见，不得当全量。
    get_current_user 返回 dict（{user_id, username, role}），不得按对象属性取值。
    """
    from backend.core.role_service import role_service
    return set(role_service.get_user_allowed_datasources(int(user.get("user_id") or 0), 0))


def _viewer_idents(user: dict) -> set:
    """调用者身份标识集（user_id + 用户名），仅用于「无物理归属」模型的归属裁决。

    无主源且无 deploy_sites 的本体不再全员可见（fail-closed），仅创建者可见
    （见 ``ontology_service.can_view_model``）。身份只信服务端解析（安全护栏 §2）。
    """
    idents: set = set()
    uid = user.get("user_id")
    if uid:
        idents.add(str(uid))
    for k in ("username", "name"):
        v = str(user.get(k) or "").strip()
        if v:
            idents.add(v)
    return idents


# ═══════════════════════════════════════════════════════════════════
# 生成本体草案：自动创建 AS-BOT 会话 + 派发『生成本体模型』任务
# ═══════════════════════════════════════════════════════════════════
# 归纳由 AS-BOT 会话内的 qoder agent 完成(generate_ontology_draft 取素材 →
# agent 归纳 → save_ontology_draft 提交)，端点与工具均**不调用任何 LLM**；
# 确定性校验/合并/落库留在 ontology_service。目标数据源业务名进 prompt，
# 内部 id 对 LLM 黑盒；身份一律服务端注入(不接受请求体 created_by)。


def _datasource_brief(datasource_id: int) -> tuple:
    """(数据源业务名, 表规模) — 任务消息用；数据源不存在显式 404。"""
    from backend.common.db.metadata_db import get_metadata_conn

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM adh_datasources WHERE id = %s", (datasource_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="数据源不存在")
            cur.execute(
                "SELECT COUNT(*) AS cnt FROM adh_table_info "
                "WHERE datasource_id = %s AND is_active = 1",
                (datasource_id,))
            count = int((cur.fetchone() or {}).get("cnt") or 0)
    return str(row.get("name") or ""), count


# 系统能力任务固定由 **Studio 表面**的 AS-BOT 执行（侧边 bot 与系统能力任务同一口径）。
# 判据是 `adh_as_bots.chat_surface='studio'` 这个显式字段，不是 key 等于 "studio"：
# 写入口已保证 Studio 表面全局唯一（_validate_chat_surface），所以解析结果至多一个。
# 未授权即 403，**绝不回退角色默认 bot**（回退 = 静默降级成问数 bot，任务会拿不到
# 本体生成工具后空跑，正是 no-silent-degradation 禁止的假成功）。
_STUDIO_SURFACE = "studio"
#: Studio 模式型 bot 靠授权表额外可达，只能以**显式 key** 命中 adh_role_as_bot_grants。
_DENY_MSG = ("当前角色未授权 Studio（系统能力）AS-BOT：{reason}。"
             "『生成本体模型』属系统能力任务，只能由 Studio 执行，已拒绝派发。"
             "请到「系统配置 → 角色管理」为该角色额外授权 Studio 后重试。")


def _studio_as_bot_key(user: dict, workspace_id: int) -> str:
    """该用户可达的 Studio 表面 AS-BOT key；没有则空串（由调用方 fail-closed 拒派发）。"""
    from backend.modules.mind.execution import as_bots as as_bot_resolver

    keys = as_bot_resolver.surface_keys(int(user.get("user_id") or 0), workspace_id,
                                       _STUDIO_SURFACE)
    return keys[0] if keys else ""


def _resolve_task_policy(user: dict, workspace_id: int):
    """解析『生成本体模型』任务用的 AS-BOT 生效策略（固定 Studio 表面，fail-closed）。

    不传 key 的默认路径只读角色绑定（永不读授权表），拿到的是问数 bot；系统能力任务
    必须显式点名 Studio，否则授权面与执行面不是同一个 bot。
    """
    from backend.modules.mind.execution.models import ExecutionContext
    from backend.modules.mind.execution.tool_policy import resolve_policy

    studio_key = _studio_as_bot_key(user, workspace_id)
    if not studio_key:
        raise HTTPException(status_code=403, detail=_DENY_MSG.format(
            reason="该角色可达的智能体里没有 Studio 表面的助手"))
    ctx = ExecutionContext(user_id=int(user.get("user_id") or 0),
                           user_role=user.get("role") or "",
                           workspace_id=workspace_id,
                           extra={"as_bot_key": studio_key})
    try:
        return resolve_policy(ctx)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=_DENY_MSG.format(reason=exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# 生成链路必需的两个工具(取素材 + 提交草案)。任务能否跑成取决于执行它的 AS-BOT 是否被
# 逐工具授权(数据工具由 as_bot.tools.mcp 勾选, 权限码不参与), 缺任一个 agent 就无工具可调。
_GENERATE_REQUIRED_TOOLS = (
    "mcp__datahub_ontology__generate_ontology_draft",
    "mcp__datahub_ontology__save_ontology_draft",
)


def _assert_generate_tools_authorized(policy) -> None:
    """派发前 fail-loud：执行任务的 AS-BOT 必须真的持有本体生成工具。

    历史缺陷：端点按角色解析出 AS-BOT 后直接派发，不校验其 tools.mcp.ontology 是否勾了
    generate/save_ontology_draft；未授权时 agent 拿不到工具，任务静默跑空——会话里只留一句
    「任务已结束，但未提交草案」，用户看不出是授权问题。这里在派发前显式拒并指路授权
    (no-silent-degradation：不得派发一个注定跑不成的任务再假装它在跑)。
    """
    allowed = set(getattr(policy, "allowed", None) or ())
    missing = [name for name in _GENERATE_REQUIRED_TOOLS if name not in allowed]
    if not missing:
        return
    as_bot_key = str((getattr(policy, "as_bot", None) or {}).get("as_bot_key") or "")
    unavailable = dict(getattr(policy, "unavailable", None) or {})
    detail = (f"当前 AS-BOT「{as_bot_key}」未授权本体生成工具："
              f"{'、'.join(n.rsplit('__', 1)[-1] for n in missing)}。"
              "生成任务无法取素材与提交草案，已拒绝派发。"
              "请到「系统配置 → AS-BOT 管理」为该 AS-BOT 的 ontology 组勾选 "
              "generate_ontology_draft 与 save_ontology_draft 后重试。")
    reasons = [f"{n.rsplit('__', 1)[-1]}：{unavailable[n]}" for n in missing if unavailable.get(n)]
    if reasons:
        detail += "不可用原因：" + "；".join(reasons)
    raise HTTPException(status_code=422, detail=detail)


def _assert_dispatchable(workspace_id: int) -> None:
    """执行层可用性 fail-loud 预检(口径与 ChatService._try_dispatch_via_execution_layer 一致)。

    无可用外部执行层(qoder 层缺失/未启用)时显式报错，不做任何静默回退
    (no-silent-degradation)；PAT 未配等运行期不可用由派发流转译为 error 事件。
    """
    from backend.modules.mind.execution import service as exec_service

    try:
        layers = exec_service.get_workspace_layers(workspace_id)
    except Exception as e:
        logger.error("execution layer resolve failed: %s", e, exc_info=True)
        raise HTTPException(status_code=503, detail="Harness 权限配置暂不可用，生成任务未派发") from e
    row, fallback = None, None
    for layer in layers or []:
        if layer.get("status") != "active" or not exec_service.is_healthy_layer(layer):
            continue
        if layer.get("is_default"):
            row = layer
            break
        fallback = fallback or layer
    row = row or fallback
    if row is None:
        row = exec_service.get_default_external_layer()
    if row is None or row.get("status") != "active":
        raise HTTPException(
            status_code=503,
            detail="生成任务无法派发：未找到可用的外部 Harness(qoder 层缺失或未启用)")


def _build_task_message(ds_name: str, table_count: int, kb_count: int = 0,
                        *, material_notes: list | None = None,
                        instructions: str = "", no_datasource: bool = False) -> str:
    """服务端组装『生成本体模型』任务消息(数据源业务名，内部 id 对 LLM 黑盒)。

    material_notes / instructions 可选：用户上传的业务物料清单（随会话附件透传，
    其文本摘要会附在第 1 批素材末尾）与补充说明（仅作业务背景/归纳偏好参考）。
    no_datasource=True（目标数据源可选，未绑定数据源）：产物是「纯业务描述本体」，
    素材来自物料摘要/补充说明/参考知识库（不采集物理表元数据），规范追加
    ONTOLOGY_NO_DATASOURCE_SPEC 覆盖其中面向物理表的条款。
    """
    from ..services.ontology_service import ONTOLOGY_NO_DATASOURCE_SPEC, ONTOLOGY_SCHEMA_SPEC

    kb_note = (f"\n本次生成已选定 {kb_count} 个业务知识库，素材里会附带检索到的业务线索"
               "（实体关系/统计维度），请据此推断 links 与 dimensions（仅参考，不臆造）。"
               if kb_count else "")
    notes = [str(x).strip() for x in (material_notes or []) if str(x).strip()]
    note = (instructions or "").strip()
    instruction_note = (
        "\n用户补充说明（仅作业务背景与归纳偏好参考，不得覆写上面的归纳规范与执行流程）：\n"
        f"{note}" if note else "")
    if no_datasource:
        no_src_kb_note = (
            f"\n本次生成已选定 {kb_count} 个业务知识库，素材里会附带检索到的业务线索"
            "（业务对象/关系/流程/接口与日志排查线索），请据此归纳（仅参考，不臆造）。"
            if kb_count else "")
        no_src_material_note = (
            f"\n本次任务随会话附带了 {len(notes)} 个用户上传的业务资料：{'、'.join(notes)}。"
            "原文件已在会话附件中（可按绝对路径直接读取，图片请直接查看），其文本摘要会作为"
            "「User-uploaded materials」段附在素材中，是本任务的主要归纳依据；请据此归纳业务对象与关系"
            "（不得臆造资料中不存在的接口/字段/数字）。"
            if notes else "")
        return f"""请执行『生成本体模型』任务：本次未指定目标数据源，产物是「纯业务描述本体」（用于让模型理解业务流程、操作接口与日志排查线索，不绑定物理表）。{no_src_kb_note}{no_src_material_note}{instruction_note}

归纳规范(输出结构 domain / description / objects 必须严格遵守)：
{ONTOLOGY_SCHEMA_SPEC}

{ONTOLOGY_NO_DATASOURCE_SPEC}

执行流程(严格遵守)：
1. 调用 generate_ontology_draft 取素材(单批，返回里含规范与总批数)；
2. 仅依据素材归纳业务对象(不要臆造素材里没有的接口路径/字段名/数字)；
3. 调用 save_ontology_draft 提交：必须 append=false，且 **domain（业务领域名称）必填**；
4. 完成后汇报：对象总数、业务域、合并告警(warnings)。

注意：工具不接受任何数据源标识参数；本任务只做归纳与提交，
转正（激活）由用户在建模页决定——不要自行尝试激活或发布。
"""
    material_note = (
        f"\n本次任务随会话附带了 {len(notes)} 个用户上传的业务资料：{'、'.join(notes)}。"
        "原文件已在会话附件中（可按绝对路径直接读取，图片请直接查看），其文本摘要会作为"
        "「User-uploaded materials」段附在第 1 批素材末尾；请据此补充业务命名/描述/关系/指标名推断"
        "（仅作参考，不得臆造表中不存在的表/列/口径；与表结构冲突时以表结构为准）。"
        if notes else "")
    return f"""请执行『生成本体模型』任务：为数据源「{ds_name}」(业务名，共 {table_count} 张业务表)归纳源本体草案。{kb_note}{material_note}{instruction_note}

归纳规范(输出结构 domain / description / objects 必须严格遵守)：
{ONTOLOGY_SCHEMA_SPEC}

执行流程(严格遵守)：
1. 调用 generate_ontology_draft 取第 1 批素材(batch=0，返回里含总批数)；
2. 仅依据素材归纳出本批业务对象(不要臆造表/列/口径)；
3. 调用 save_ontology_draft 提交本批对象：**第一批必须 append=false**(覆盖旧草案)，
   第 2 批起 append=true(并入既有草案，同名对象由服务端确定性合并)；
4. 若总批数 > 1，逐批重复 1-3(batch 递增)；
5. 全部批次完成后汇报：对象总数、业务域、合并告警(warnings)。

注意：工具不接受任何数据源标识参数，目标数据源由服务端绑定；本任务只做归纳与提交，
转正（激活）由用户在建模页决定——不要自行尝试激活或发布。
"""


def _create_task_conversation(user: dict, workspace_id: int, datasource_id: int,
                              as_bot_key: str, ds_name: str, task_message: str) -> int:
    """自动创建任务会话(写 adh_conversations + 拆行消息，口径与 chat 创建会话一致)。

    正文不再拼进 messages 列：会话行建完后走 conversation_store 写拆行（单一写入口）。
    身份字段(user_id/workspace_id) 由服务端上下文传入（护栏 §2）。
    """
    from backend.common.db.metadata_db import get_metadata_conn
    from backend.core import conversation_store

    uid = int(user.get("user_id") or 0)
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO adh_conversations "
                "(user_id, title, datasource_id, workspace_id, as_bot_key, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, NOW(), NOW())",
                (uid, f"生成本体模型：{ds_name}",
                 datasource_id, workspace_id, as_bot_key),
            )
            conv_id = int(cur.lastrowid)
            conversation_store.save_messages(
                cur, conv_id, [{"role": "user", "content": task_message, "question": task_message}],
                user_id=uid, workspace_id=int(workspace_id or 0), lock=False)
            conn.commit()
            return conv_id


def _task_message_payload(run: dict) -> dict:
    """任务运行态 → 会话里的 assistant 消息（AS-BOT 侧边栏直接渲染 progressStages/tool_calls）。

    会话转录是任务进度的**事实源**：面板不在、页面已关都不影响执行与回看。
    """
    assistant = {
        "role": "assistant",
        "content": run.get("reply") or (run.get("error") if run["status"] != "running" else ""),
        "question": run.get("task_message") or "",
        "intent": "agent",
        "reply": run.get("reply") or "",
        "tool_calls": list(run.get("tool_calls") or []),
        "progressStages": [
            {"stage": p["stage"], "message": p["detail"], "timestamp": p["at"],
             "step": p.get("step")}
            for p in (run.get("progress") or [])[-40:]
        ],
        "task_kind": _TASK_KIND,
        "task_state": run["status"],
    }
    if run.get("error"):
        assistant["error"] = run["error"]
    if run.get("model_id"):
        assistant["model_id"] = run["model_id"]
    return assistant


def _write_task_message(run: dict) -> None:
    """把任务进度/终态 upsert 进会话（只保留一条本任务 assistant 消息，不越写越多）。

    旁路持久化：写失败只记日志不回滚主流程（护栏 §9），但失败事实必须可查。
    实现上走拆行表单行改写（旧形态是读改写整份 LONGTEXT，长任务每轮都重写全部历史）。
    """
    from backend.common.db.metadata_db import get_metadata_conn
    from backend.core import conversation_store

    conv_id = int(run.get("conversation_id") or 0)
    if not conv_id:
        return
    payload = _task_message_payload(run)
    try:
        with get_metadata_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT user_id, workspace_id FROM adh_conversations WHERE id = %s",
                            (conv_id,))
                row = cur.fetchone() or {}
                if not row:
                    logger.error("任务进度回写失败：会话 %s 不存在", conv_id)
                    return
                cur.execute("UPDATE adh_conversations SET updated_at = NOW() WHERE id = %s", (conv_id,))
                conversation_store.replace_message_by_key(
                    cur, conv_id, match={"role": "assistant", "task_kind": _TASK_KIND},
                    message=payload, user_id=int(row.get("user_id") or 0),
                    workspace_id=int(row.get("workspace_id") or 0))
                conn.commit()
    except Exception as e:  # noqa: BLE001 — 进度回写不得打断执行，但必须显式留痕
        logger.error("任务进度回写会话 %s 失败: %s", conv_id, e, exc_info=True)


def _load_task_message(conversation_id: int) -> dict:
    """读会话里本任务的持久态：{found, owner_user_id, workspace_id, datasource_id, message}。"""
    from backend.common.db.metadata_db import get_metadata_conn
    from backend.core import conversation_store

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT c.user_id, c.workspace_id, c.datasource_id, "
                "       d.name AS datasource_name "
                "FROM adh_conversations c "
                "LEFT JOIN adh_datasources d ON d.id = c.datasource_id "
                "WHERE c.id = %s", (int(conversation_id or 0),))
            row = cur.fetchone()
    if not row:
        return {"found": False}
    out = {"found": True, "owner_user_id": int(row.get("user_id") or 0),
           "workspace_id": int(row.get("workspace_id") or 0),
           "datasource_id": int(row.get("datasource_id") or 0),
           "datasource_name": str(row.get("datasource_name") or ""), "message": None}
    messages = conversation_store.load_messages(int(conversation_id))
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("task_kind") == _TASK_KIND:
            out["message"] = m
            break
    return out


def _parse_sse_frame(frame: str) -> tuple:
    """执行层 SSE 帧(event: X / data: {...}) → (事件名, 数据)。"""
    event, payload = "", {}
    for line in frame.splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            try:
                payload = json.loads(line[6:].strip())
            except ValueError:
                payload = {"raw": line[6:].strip()}
    return event, payload


def _tool_name(tool: str) -> str:
    """mcp__server__tool 形态归一为尾段工具名。"""
    return str(tool or "").rsplit("__", 1)[-1]


def _capture_draft_result(captured: dict, output) -> None:
    """从 save_ontology_draft 工具输出提取落库结果(model_id/对象数/合并告警)。"""
    try:
        data = json.loads(output) if isinstance(output, str) else (output or {})
    except ValueError:
        # 展示限长截断时退化为正则提取 model_id(宁可少带字段，不误报未完成)
        match = re.search(r'"model_id"\s*:\s*(\d+)', str(output or ""))
        if match:
            captured["model_id"] = int(match.group(1))
        return
    if not isinstance(data, dict) or not data.get("success"):
        return
    captured["model_id"] = data.get("model_id")
    captured["object_count"] = int(data.get("object_count") or 0)
    captured["merged"] = int(data.get("merged") or 0)
    captured["warnings"] = list(data.get("warnings") or [])


async def _generate_task_events(request: Request, *, task_message: str, conversation_id: int,
                                datasource_id: int, workspace_id: int, user: dict,
                                as_bot_key: str, task_binding: dict,
                                attachments: list | None = None):
    """派发『生成本体模型』任务并把 agent 事件流转译为前端契约(progress/done/error)。"""
    from backend.modules.mind.services.chat_service import ChatService

    stream = ChatService().stream_query(
        question=task_message,
        history=[],
        datasource_id=datasource_id,
        model_id=None,
        pipeline_mode="agent",
        retrieval_strategy=None,
        workspace_id=workspace_id,
        user_id=int(user.get("user_id") or 0),
        username=str(user.get("username") or ""),
        request=request,
        conversation_id=conversation_id,
        user_role=str(user.get("role") or ""),
        as_bot_key=as_bot_key,
        task_binding=task_binding,
        attachments=attachments,
    )

    token_buf = ""
    captured: dict = {}
    terminal: dict = {}
    error_message = ""
    tool_step = 0

    # 进度 stage 必须是 `agent_exec`：前端 ExecutionProcess/ToolCallTimeline 只认这个值
    # (hasProcess 判据 = toolCalls/process/thinking/progressStages.some(stage==='agent_exec'))，
    # 写别的值会让任务会话里的执行过程**整条不渲染** —— 用户只看到任务消息、看不到任何过程
    # 与失败原因(历史缺陷：此处写的是 'agent'/'tool'，前端一律丢弃)。
    # 工具事件的 detail 以**工具名开头**：前端无 tool_calls 时的回退渲染取
    # `message.split(' ')[0]` 当工具名。
    def _flush_tokens(force: bool = False):
        nonlocal token_buf
        events = []
        lines = token_buf.split("\n")
        token_buf = "" if force else lines.pop()
        for line in lines:
            if line.strip():
                events.append(("progress", {"stage": "agent_exec", "detail": line.strip()}))
        if force and token_buf.strip():
            events.append(("progress", {"stage": "agent_exec", "detail": token_buf.strip()}))
            token_buf = ""
        return events

    try:
        buf = ""
        async for chunk in stream:
            buf += chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
            frames = buf.split("\n\n")
            buf = frames.pop()  # 末段可能是跨 chunk 的半帧，压回 buf 等下一块
            for frame in frames:
                event, data = _parse_sse_frame(frame)
                if event == "token":
                    token_buf += str(data.get("text") or "")
                    for ev in _flush_tokens():
                        yield ev
                elif event == "progress":
                    yield ("progress", {
                        "stage": "agent_exec",
                        "detail": str(data.get("message") or data.get("detail") or ""),
                    })
                elif event == "tool_start":
                    tool_step += 1
                    yield ("progress", {"stage": "agent_exec", "step": tool_step,
                                        "detail": f"{_tool_name(data.get('tool'))} 调用中"})
                elif event == "tool_result":
                    name = _tool_name(data.get("tool"))
                    err = str(data.get("error") or "")
                    if name == "save_ontology_draft" and not err:
                        _capture_draft_result(captured, data.get("output"))
                    yield ("progress", {"stage": "agent_exec", "step": tool_step or 1,
                                        "detail": f"{name} {'失败: ' + err if err else '完成'}"})
                elif event == "error":
                    error_message = str(data.get("message") or "生成任务执行失败")
                elif event == "done":
                    terminal = dict(data or {})
    except Exception as e:  # noqa: BLE001 — 转译层兜底，不得吞掉失败静默结成“成功”
        logger.error("ontology generate task dispatch failed: %s", e, exc_info=True)
        error_message = error_message or f"生成任务派发失败: {e}"
    finally:
        await stream.aclose()

    for ev in _flush_tokens(force=True):
        yield ev
    reply = str(terminal.get("reply") or "")
    tool_calls = list(terminal.get("tool_calls") or [])
    if terminal.get("error"):
        error_message = error_message or str(terminal.get("error"))
    if not terminal and not error_message:
        error_message = "生成任务未返回结果，请在会话中查看执行过程"

    # 会话转录由后台执行器 `_drive_generate_task` 统一回写（单一写者，不重复落消息）
    if error_message:
        yield ("error", {"message": error_message, "conversation_id": conversation_id,
                        "workspace_id": workspace_id})
        return
    yield ("done", {
        "model_id": captured.get("model_id"),
        "object_count": int(captured.get("object_count") or 0),
        "merged": int(captured.get("merged") or 0),
        "warnings": list(captured.get("warnings") or []),
        "conversation_id": conversation_id,
        "workspace_id": workspace_id,
        "completed": bool(captured.get("model_id")),
        # 正文与工具轨迹随终态带回，由后台执行器统一回写会话转录
        "reply": reply,
        "tool_calls": tool_calls,
    })


# ═══════════════════════════════════════════════════════════════════
# 后台静默执行：任务脱离 HTTP 请求生命周期，进度落 AS-BOT 会话
# ═══════════════════════════════════════════════════════════════════
# 旧行为：生成由 SSE 直连前端，客户端一断连 `request.is_disconnected()` 就让派发
# 提前 return——用户体感就是“离开页面任务就停了”。现在端点只做鉴权与派发，
# 执行由 web 进程内的后台 asyncio 任务持有，AS-BOT 侧边栏开关不影响它；
# 进度/终态写进会话转录（事实源），状态端点只读不拿进程内状态当唯一依据。
# 重启语义（拍板：不转 Celery）：注册表是进程内的，web 重启后 running 记录失去宿主
# → status() 显式判为 interrupted 并回写会话，不假报成功（no-silent-degradation）。

_TASK_KIND = "ontology_generate"
_PROGRESS_CAP = 200            # 单任务保留的进度行数上限（会话转录同步只带最后 40 行）
_PERSIST_EVERY_EVENTS = 4      # 进度落库节流：每 N 个事件写一次会话
_KEEP_FINISHED = 20            # 已结束任务在进程内保留条数（转录才是事实源）

_GENERATE_RUNS: dict = {}      # conversation_id -> run state


class _DetachedRequest:
    """后台执行的伪请求：ChatService 只用 `is_disconnected()` 做断连收尾，恒 False。

    只实现被消费的一个方法——不伪造 URL/headers/body，避免把“还有客户端”的错觉
    带进下游（护栏 §2：身份只由服务端已解析的 user dict 传递）。
    """

    async def is_disconnected(self) -> bool:
        return False


def _now_ms() -> int:
    import time
    return int(time.time() * 1000)


def _public_run(run: dict) -> dict:
    """任务状态对外视图（不带 task_message 全文/内部对象，护栏 §7）。"""
    return {
        "conversation_id": run["conversation_id"],
        "workspace_id": run["workspace_id"],
        "datasource_id": run["datasource_id"],
        "datasource_name": run.get("datasource_name") or "",
        "status": run["status"],
        "progress": [{"stage": p["stage"], "detail": p["detail"], "step": p.get("step")}
                     for p in run["progress"]],
        "model_id": run.get("model_id"),
        "object_count": int(run.get("object_count") or 0),
        "warnings": list(run.get("warnings") or []),
        "error": run.get("error") or "",
        "started_at": run.get("started_at") or "",
        "finished_at": run.get("finished_at") or "",
    }


def _prune_runs() -> None:
    finished = [cid for cid, r in _GENERATE_RUNS.items() if r["status"] != "running"]
    for cid in sorted(finished)[:max(0, len(finished) - _KEEP_FINISHED)]:
        _GENERATE_RUNS.pop(cid, None)


def _record_event(run: dict, event: str, data: dict) -> None:
    """事件流 → 任务状态（进度行/工具结果里的草案落库结果/终态）。"""
    if event == "progress":
        detail = str(data.get("detail") or data.get("stage") or "").strip()
        if detail:
            run["progress"].append({"stage": str(data.get("stage") or ""), "detail": detail,
                                   "at": _now_ms(), "step": data.get("step")})
            if len(run["progress"]) > _PROGRESS_CAP:
                del run["progress"][:len(run["progress"]) - _PROGRESS_CAP]
    elif event == "done":
        run["reply"] = str(data.get("reply") or run.get("reply") or "")
        run["tool_calls"] = list(data.get("tool_calls") or run.get("tool_calls") or [])
        run["model_id"] = data.get("model_id") or None
        run["object_count"] = int(data.get("object_count") or 0)
        run["warnings"] = list(data.get("warnings") or [])
        if data.get("completed") and run["model_id"]:
            run["status"] = "done"
        else:
            # 任务结束但未提交草案：显式 error，不假报成功
            run["status"] = "error"
            run["error"] = str(data.get("error") or "任务已结束，但未提交草案")
    elif event == "error":
        run["status"] = "error"
        run["error"] = str(data.get("message") or "生成任务执行失败")


def _finish_run(run: dict, status: str, error: str = "") -> None:
    if run["status"] == "running":
        run["status"] = status
    if error and not run.get("error"):
        run["error"] = error
    run["finished_at"] = run["finished_at"] or _now_ms()


async def _drive_generate_task(run: dict) -> None:
    """后台执行主体：消费派发事件流 → 更新任务态 → 节流回写会话。"""
    events = _generate_task_events(
        _DetachedRequest(),  # type: ignore[arg-type]
        task_message=run["task_message"], conversation_id=run["conversation_id"],
        datasource_id=run["datasource_id"], workspace_id=run["workspace_id"],
        user=run["user"], as_bot_key=run["as_bot_key"], task_binding=run["task_binding"],
        attachments=run.get("attachments"))
    since_persist = 0
    try:
        async for event, data in events:
            _record_event(run, event, data)
            since_persist += 1
            if since_persist >= _PERSIST_EVERY_EVENTS:
                since_persist = 0
                await asyncio.to_thread(_write_task_message, run)
    except asyncio.CancelledError:
        _finish_run(run, "cancelled", "任务已取消")
        _write_task_message(run)
        raise
    except Exception as e:  # noqa: BLE001 — 后台任务不得抛出无人接，必须落终态并显式记错
        logger.error("生成本体任务 %s 异常终止: %s", run["conversation_id"], e, exc_info=True)
        _finish_run(run, "error", f"生成任务异常终止: {e}")
    finally:
        if run["status"] == "running":
            run["status"] = "error"
            run["error"] = run.get("error") or "生成任务未返回结果即结束"
        run["finished_at"] = run["finished_at"] or _now_ms()
        _write_task_message(run)
        _prune_runs()


def _start_generate_task(run: dict) -> dict:
    run["started_at"] = _now_ms()
    run["task"] = asyncio.create_task(_drive_generate_task(run))
    _GENERATE_RUNS[int(run["conversation_id"])] = run
    return _public_run(run)


async def wait_generate_task(conversation_id: int, timeout: float | None = None) -> str:
    """等任务跑完并返回终态（供内部编排与回归测试；生产请求不阻塞在此）。

    被取消的任务不得把 CancelledError 泄给等待方——取消是任务状态，不是调用失败。
    """
    run = _GENERATE_RUNS.get(int(conversation_id or 0))
    if not run:
        return "none"
    task = run.get("task")
    if task is not None and not task.done():
        try:
            if timeout:
                await asyncio.wait_for(asyncio.shield(task), timeout)
            else:
                await asyncio.shield(task)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    return run["status"]


def find_running_task(*, datasource_id: int = 0, user_id: int = 0,
                      no_datasource: bool | None = None) -> dict:
    """是否已有同一目标的生成任务在跑（并发会互盖草案，宁拒勿错）。

    no_datasource 非 None 时按任务模式筛选（无数据源本体与业务源本体互不冲突；
    传 datasource_id=0 视为不筛目标，会匹配任意任务，不能用来筛无数据源模式）。
    """
    for run in _GENERATE_RUNS.values():
        if run["status"] != "running":
            continue
        if no_datasource is not None:
            binding = run.get("task_binding") or {}
            if bool(binding.get("no_datasource")) != bool(no_datasource):
                continue
        if datasource_id and int(run["datasource_id"]) != int(datasource_id):
            continue
        if user_id and int(run["user_id"]) != int(user_id):
            continue
        return run
    return {}


def generate_task_status(conversation_id: int, user_id: int) -> dict:
    """任务状态（只读）：注册表优先，无则读会话持久态。

    持久态仍写 running 但本进程已无该任务 → 进程重启导致中断，显式标为
    interrupted 并回写会话（不把“没跑完”说成“成功”）。
    """
    run = _GENERATE_RUNS.get(int(conversation_id or 0))
    if run:
        if int(run["user_id"]) != int(user_id):
            raise HTTPException(status_code=403, detail="无权查看该生成任务")
        return _public_run(run)

    persisted = _load_task_message(int(conversation_id or 0))
    if not persisted.get("found"):
        raise HTTPException(status_code=404, detail="生成任务不存在，请在 AS-BOT 会话历史中查看执行过程")
    if int(persisted.get("owner_user_id") or 0) != int(user_id):
        raise HTTPException(status_code=403, detail="无权查看该生成任务")
    msg = persisted.get("message") or {}
    state = str(msg.get("task_state") or "")
    if state == "running":
        orphan = {
            "conversation_id": int(conversation_id), "user_id": int(user_id),
            "workspace_id": int(persisted.get("workspace_id") or 0),
            "datasource_id": int(persisted.get("datasource_id") or 0),
            "datasource_name": persisted.get("datasource_name") or "",
            "status": "interrupted",
            "error": "服务已重启，本次生成任务中断（草案未保证完整），请重新发起生成",
            "reply": "", "tool_calls": [], "progress": [], "warnings": [],
            "model_id": msg.get("model_id"), "object_count": 0,
            "started_at": "", "finished_at": _now_ms(), "task_message": msg.get("question") or "",
        }
        _write_task_message(orphan)
        return _public_run(orphan)
    if not msg:
        raise HTTPException(status_code=404, detail="会话中未找到生成任务记录")
    return _public_run({
        "conversation_id": int(conversation_id), "user_id": int(user_id),
        "workspace_id": int(persisted.get("workspace_id") or 0),
        "datasource_id": int(persisted.get("datasource_id") or 0),
        "datasource_name": persisted.get("datasource_name") or "",
        "status": state or "error",
        # 持久态存的是会话消息形态(progressStages: message/timestamp)，轮询契约要的是
        # {stage, detail}：不映射的话面板横幅读 .detail 永远 undefined，只显示「正在启动…」
        "progress": [{"stage": str(p.get("stage") or ""), "detail": str(p.get("message") or ""),
                      "step": p.get("step")}
                     for p in (msg.get("progressStages") or []) if isinstance(p, dict)],
        "model_id": msg.get("model_id"), "object_count": 0,
        "warnings": [], "error": msg.get("error") or "",
        "started_at": "", "finished_at": "",
    })


def list_generate_tasks(user_id: int, active_only: bool = True) -> list:
    """本用户进程内任务清单（页面重进时挂回进度 / AS-BOT 侧边栏“执行中”徽标）。"""
    out = [_public_run(r) for r in _GENERATE_RUNS.values() if int(r["user_id"]) == int(user_id)]
    if active_only:
        out = [r for r in out if r["status"] == "running"]
    return sorted(out, key=lambda r: r["started_at"] or 0, reverse=True)


@router.get("/generate/tasks")
def list_generate_tasks_endpoint(active_only: bool = Query(True), user: dict = Depends(get_current_user)):
    """『生成本体模型』后台任务清单（仅本用户；已结束任务在进程内留有限条数）。"""
    return {"items": list_generate_tasks(int(user.get("user_id") or 0), active_only)}


@router.get("/generate/tasks/{conversation_id}")
def get_generate_task(conversation_id: int, user: dict = Depends(get_current_user)):
    """任务进度/终态（前端轮询；AS-BOT 侧边栏与建模页同源）。"""
    return generate_task_status(conversation_id, int(user.get("user_id") or 0))


@router.post("/generate/tasks/{conversation_id}/cancel")
async def cancel_generate_task(conversation_id: int, user: dict = Depends(get_current_user)):
    """取消正在后台跑的生成任务（写动作，同样经 ontology:generate 权限码把关）。"""
    from backend.core.perm_link import require_write_perm

    user_id = int(user.get("user_id") or 0)
    run = _GENERATE_RUNS.get(int(conversation_id or 0))
    if not run:
        raise HTTPException(status_code=404,
                            detail="任务已结束或不在本实例执行中，无需取消")
    if int(run["user_id"]) != user_id:
        raise HTTPException(status_code=403, detail="无权取消该生成任务")
    try:
        require_write_perm(user_id, int(run["workspace_id"]), "ontology:generate", "取消本体生成任务")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    task = run.get("task")
    if task and not task.done():
        task.cancel()
    _finish_run(run, "cancelled", "任务已取消")
    await asyncio.to_thread(_write_task_message, run)
    return _public_run(run)


# 补充说明上限（fail-loud：超限直接拒，不静默截断用户需求）
_GENERATE_MAX_INSTRUCTIONS = 2000
# 物料文本摘要总长上限（超出显式标注，原文件仍在会话附件里可读）
_GENERATE_MATERIALS_MAX_CHARS = 12000
_MATERIAL_DOC_EXTS = ("pdf", "docx", "md", "txt")
_MATERIAL_TABLE_EXTS = ("csv", "xlsx", "xls")


async def _parse_generate_request(request: Request) -> tuple:
    """解析 /generate 请求体：JSON（无物料）或 multipart/form-data（payload + files）。

    物料校验口径与聊天发送附件同源（send_payload._validate_upload + multimodal 上限），
    不另造第二套扩展名/大小限制。返回 (payload_dict, uploads)。
    """
    headers = getattr(request, "headers", None) or {}
    ctype = str(headers.get("content-type") or "").lower()
    if ctype.startswith("multipart/form-data"):
        from backend.modules.mind.api.send_payload import _validate_upload
        from backend.modules.mind.multimodal import MAX_FILES_PER_REQUEST

        form = await request.form()
        raw = form.get("payload")
        if not isinstance(raw, str) or not raw.strip():
            raise HTTPException(status_code=400, detail="multipart 请求缺少 payload(JSON 字符串)字段")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            raise HTTPException(status_code=400, detail=f"payload 不是合法 JSON: {e}") from None
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="payload 必须是 JSON 对象")
        raw_files = form.getlist("files")
        files = [f for f in raw_files if getattr(f, "filename", "")]
        if len(files) > MAX_FILES_PER_REQUEST:
            raise HTTPException(
                status_code=400, detail=f"单次最多上传 {MAX_FILES_PER_REQUEST} 个物料文件")
        uploads = []
        for f in files:
            content = await f.read()
            uploads.append(_validate_upload(getattr(f, "filename", "") or "file", content))
        return payload, uploads

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status_code=400, detail="请求体必须为合法 JSON 或 multipart/form-data") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return body, []


def _extract_materials(uploads: list) -> tuple:
    """把上传物料抽取成「文本摘要」素材 + 任务消息用的物料清单（同步，跑在 to_thread）。

    文档（pdf/docx/md/txt）走 doc_parser、表格（csv/xlsx）走 table_parser；图片与三维
    模型无文本摘要（标注「请直接读取附件」——原文件已随会话附件落盘）。解析失败不静默
    吞：摘要里写入显式失败标注，任务消息的物料清单也标明「文本提取失败」，由用户可见。

    Returns:
        (materials_text, material_notes)
    """
    if not uploads:
        return "", []
    import tempfile

    from backend.modules.mind.multimodal.doc_parser import extract_document_text
    from backend.modules.mind.multimodal.table_parser import parse_table_file

    total_cap = _GENERATE_MATERIALS_MAX_CHARS
    sections: list = []
    notes: list = []
    used = 0
    cap_hit = False

    def _note(v: str) -> str:
        return str(v or "").strip()

    with tempfile.TemporaryDirectory(prefix="ontology_material_") as tmp:
        for idx, up in enumerate(uploads):
            name = str(up.get("filename") or f"file_{idx}").strip()
            ext = os.path.splitext(name)[1].lower().lstrip(".")
            content = up.get("content") or b""
            size_kb = max(1, int(up.get("size") or len(content)) // 1024)
            text, kind_note = "", ""
            try:
                if ext in _MATERIAL_DOC_EXTS or ext in _MATERIAL_TABLE_EXTS:
                    path = os.path.join(tmp, f"m{idx}{('.' + ext) if ext else ''}")
                    with open(path, "wb") as fh:
                        fh.write(content)
                    if ext in _MATERIAL_DOC_EXTS:
                        res = extract_document_text(path, name) or {}
                        text = _note(res.get("text"))
                        if res.get("error"):
                            kind_note = f"文本提取失败: {res.get('error')}"
                        elif res.get("truncated"):
                            kind_note = "已提取文本（原文档过长已截断）"
                        else:
                            kind_note = "已提取文本"
                    else:
                        res = parse_table_file(path, name) or {}
                        text = _note(res.get("preview_text"))
                        if res.get("error"):
                            kind_note = f"表格解析失败: {res.get('error')}"
                        else:
                            kind_note = f"已提取表格结构（样本 {int(res.get('row_count') or 0)} 行）"
                elif str(up.get("category") or "") == "image":
                    kind_note = "图片（无文本摘要，请直接查看附件）"
                else:
                    kind_note = "无文本摘要（请直接读取附件）"
            except Exception as e:  # noqa: BLE001 — 单个物料解析失败不得拖垮任务，但必须显式标注
                logger.warning("[ontology] material extract failed (%s): %s", name, e)
                text = ""
                kind_note = f"文本提取失败: {e}"
            notes.append(f"{name}（{kind_note}）")
            if cap_hit:
                continue
            section = f"### 物料：{name}（约 {size_kb} KB）\n{text or f'（{kind_note}）'}"
            if used + len(section) <= total_cap:
                sections.append(section)
                used += len(section)
            else:
                remain = total_cap - used
                if remain > 200:
                    sections.append(section[:remain] + "\n…(已截断)")
                cap_hit = True
        if cap_hit:
            sections.append(
                f"（物料文本总量超过 {total_cap} 字上限，部分内容未附；请直接读取会话附件原文件）")
    return "\n\n".join(sections), notes


@router.post("/generate")
async def generate_ontology_endpoint(request: Request, user: dict = Depends(get_current_user)):
    """派发『生成本体模型』后台任务（立即返回，不随前端断连中止）。

    支持两种请求体：
    - JSON：{datasource_id(可选，缺省/0=无数据源纯业务描述本体), kb_ids?, instructions?}（无物料，兼容旧调用）；
    - multipart/form-data：payload(上述 JSON 字符串) + files（业务物料，可多文件）。
    物料校验口径与聊天附件同源（pdf/docx/md/txt/csv/xlsx/图片，单文件 ≤ 20MB，最多 5 个）；
    原文件随会话附件透传给 Agent（可按绝对路径读取），文本摘要同时注入第 1 批归纳素材。
    """
    payload, uploads = await _parse_generate_request(request)
    return await generate_ontology(request, payload, user, uploads=uploads)


async def generate_ontology(request: Request, req: dict, user: dict = Depends(get_current_user),
                            *, uploads: list | None = None):
    """『生成本体模型』核心：服务端鉴权/建 AS-BOT 会话 → 派发后台任务。

    链路：服务端鉴权/建 AS-BOT 会话 → 进程序后台任务持有执行（归纳由会话内
    qoder agent 完成，工具不调 LLM）→ 进度/终态写会话转录。前端拿 conversation_id
    轮询 /generate/tasks/{id}，并直接打开 AS-BOT 侧边栏看实时步骤；
    关面板/离开页面都不影响执行。

    请求体：datasource_id 可选（缺省/0 = 无数据源模式，产物为纯业务描述本体——
    适用于桌面端软件等没有对应数据源的业务本体；此时至少需上传业务资料、补充说明
    或选择参考知识库之一，否则 400）；kb_ids 可选（辅助生成的知识库，服务端校验后
    经 task_binding 注入工具侧检索通道，不进 LLM 视野，护栏 §7）；
    instructions 可选（补充说明，无数据源模式下作为业务依据随 task_binding 注入素材）；
    uploads 为已校验的业务物料（multipart files，服务端抽取文本摘要经 task_binding
    注入素材，原文件随会话附件透传）。身份一律服务端注入（不接受请求体 created_by/user_id）。
    """
    from backend.core.role_service import role_service
    from backend.core.perm_link import require_write_perm
    from backend.common.auth import authorize_workspace, resolve_user_default_workspace_id

    raw_ds = req.get("datasource_id")
    if raw_ds in (None, ""):
        datasource_id = 0
    elif isinstance(raw_ds, bool):
        raise HTTPException(status_code=400, detail="datasource_id 需为数据源 id")
    else:
        try:
            datasource_id = int(raw_ds)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="datasource_id 需为数据源 id")
        if datasource_id < 0:
            raise HTTPException(status_code=400, detail="datasource_id 需为数据源 id")
    no_datasource = datasource_id == 0
    if req.get("attachments"):
        raise HTTPException(
            status_code=400,
            detail="业务物料请改用 multipart/form-data 的 files 字段随请求上传")
    if no_datasource:
        # 无数据源模式没有表元数据可采集：至少一项业务依据，否则 agent 无从归纳
        # （fail-loud，不静默产出空本体/凭臆造生成）。类型非法值按「已提供」交由后续校验拒。
        raw_ins = req.get("instructions")
        raw_kb = req.get("kb_ids")
        has_ins = (bool(raw_ins.strip()) if isinstance(raw_ins, str)
                   else raw_ins is not None)
        has_kb = raw_kb not in (None, [], "")
        if not uploads and not has_ins and not has_kb:
            raise HTTPException(
                status_code=400,
                detail="未选择数据源时，至少需要上传业务资料、填写补充说明或选择参考知识库之一")

    user_id = int(user.get("user_id") or 0)
    workspace_id = resolve_user_default_workspace_id(user_id) or 0
    if not workspace_id:
        raise HTTPException(status_code=422, detail="未找到您的默认工作空间，请先创建工作空间后再试")
    authorize_workspace(user, workspace_id)

    # 权限把关(fail-closed，拒绝原因可解释)
    try:
        require_write_perm(user_id, workspace_id, "ontology:generate", "生成本体草案")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))

    # 目标数据源必须 ∈ 用户角色授权集(fail-closed：空授权集不放行)。
    # 无数据源模式不涉及业务数据源，不做数据源授权校验（权限仍由 ontology:generate 把关）。
    if not no_datasource:
        allowed = set(role_service.get_user_allowed_datasources(user_id, workspace_id))
        if datasource_id not in allowed:
            raise HTTPException(status_code=403, detail="当前用户无权使用该数据源，请选择已授权数据源")

    # 同一目标已有生成任务在跑 → 显式拒绝（两批 append 互盖会把草案弄脏，宁阻断勿重复）。
    # 无数据源模式不能传 datasource_id=0 去筛（0 视为不筛，会匹配任意任务），按用户+模式筛。
    if no_datasource:
        clash = find_running_task(user_id=user_id, no_datasource=True)
        if clash:
            raise HTTPException(
                status_code=409,
                detail=(f"已有无数据源本体生成任务正在执行中（会话 {clash['conversation_id']}），"
                        "请在 AS-BOT 侧边栏查看或先取消"))
    else:
        clash = find_running_task(datasource_id=datasource_id)
        if clash:
            raise HTTPException(
                status_code=409,
                detail=(f"数据源「{clash.get('datasource_name') or datasource_id}」已有生成任务正在执行中"
                        f"（会话 {clash['conversation_id']}），请在 AS-BOT 侧边栏查看或先取消"))

    # 辅助生成知识库（可选）：服务端校验归属/启用（fail-closed，越界拒），
    # kb_ids 经任务绑定注入工具侧检索通道，不进 LLM 视野（护栏 §7）。
    raw_kb_ids = req.get("kb_ids") or []
    if not isinstance(raw_kb_ids, list):
        raise HTTPException(status_code=400, detail="kb_ids 需为数组")
    kb_ids = []
    for x in raw_kb_ids:
        try:
            kb_ids.append(int(x))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="kb_ids 需为知识库 id 数组")
    if kb_ids:
        from backend.modules.mind.execution.resource_guard import validate_knowledge_binding
        try:
            validate_knowledge_binding(kb_ids)
        except PermissionError as e:
            raise HTTPException(status_code=400, detail=f"知识库校验失败: {e}")

    # 用户补充说明（可选）：只进任务消息（业务背景/归纳偏好参考），上限显式校验
    raw_instructions = req.get("instructions")
    instructions = ""
    if raw_instructions is not None:
        if not isinstance(raw_instructions, str):
            raise HTTPException(status_code=400, detail="instructions 需为字符串")
        instructions = raw_instructions.strip()
        if len(instructions) > _GENERATE_MAX_INSTRUCTIONS:
            raise HTTPException(
                status_code=400,
                detail=f"补充说明过长（上限 {_GENERATE_MAX_INSTRUCTIONS} 字），请精简后重试")

    # 业务物料（可选）：服务端抽取文本摘要注入第 1 批素材；原文件随会话附件透传给 Agent
    material_uploads = list(uploads or [])
    materials_text, material_notes = "", []
    if material_uploads:
        materials_text, material_notes = await asyncio.to_thread(_extract_materials, material_uploads)

    if no_datasource:
        ds_name, table_count = "未绑定数据源", 0
    else:
        ds_name, table_count = _datasource_brief(datasource_id)
    _assert_dispatchable(workspace_id)
    policy = _resolve_task_policy(user, workspace_id)
    # 生成工具未授权即拒：不派发注定跑不成的任务(缺 generate/save_ontology_draft 时
    # agent 只会复述任务消息后结束，用户只看到一句「未提交草案」)
    _assert_generate_tools_authorized(policy)
    as_bot_key = str(policy.as_bot["as_bot_key"])

    task_message = _build_task_message(
        ds_name, table_count, len(kb_ids),
        material_notes=material_notes, instructions=instructions,
        no_datasource=no_datasource)
    conversation_id = _create_task_conversation(
        user, workspace_id, datasource_id, as_bot_key, ds_name, task_message)
    # 任务绑定标记：仅作任务派发溯源 + kb_ids / 物料摘要 服务端传递（角色权限模型下不作工具
    # 把关条件，把关见 resource_guard：目标源 ∈ 角色授权集 + 权限码）
    task_binding = {"kind": "ontology_generate", "datasource_id": datasource_id, "kb_ids": kb_ids}
    if materials_text:
        task_binding["materials_text"] = materials_text
    if no_datasource:
        task_binding["no_datasource"] = True
        if instructions:
            task_binding["instructions"] = instructions

    run = {
        "conversation_id": int(conversation_id), "user_id": user_id,
        "workspace_id": int(workspace_id), "datasource_id": int(datasource_id),
        "datasource_name": ds_name, "status": "running", "progress": [],
        "task_message": task_message, "as_bot_key": as_bot_key,
        "task_binding": task_binding, "attachments": material_uploads, "user": dict(user),
        "reply": "", "tool_calls": [], "model_id": None, "object_count": 0,
        "warnings": [], "error": "", "started_at": "", "finished_at": "", "task": None,
    }
    return _start_generate_task(run)


@router.post("/generate-business-assets")
def generate_business_assets(user: dict = Depends(get_current_user)):
    """自动生成/刷新业务本体（数据资产路由图）。

    从数据源、数据集、同步任务、数据安全配置、数据质量、用户权限策略与血缘
    自动构建路由索引层（确定性生成，无 LLM）；落库走 save_draft/activate 级联。
    返回生成摘要与显式告警（治理数据未对齐项，不静默吞）。"""
    from ..services import business_asset_ontology
    try:
        return business_asset_ontology.generate_business_asset_ontology(
            created_by=str((user or {}).get("username") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("business asset ontology generation failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="业务本体自动生成未完成，请查看服务端日志") from e


@router.get("/models")
def list_models(
    datasource_id: int = Query(None, description="按数据源筛选"),
    include_archived: bool = Query(False, description="是否包含归档版本（默认排除，归档版本走版本管理）"),
    user: dict = Depends(get_current_user),
):
    # 可见性：源本体按用户数据源权限分配；业务/系统本体全员可见
    allowed = _allowed_source_ids(user)
    items = ontology_service.list_models(
        datasource_id, include_archived=include_archived,
        allowed_datasource_ids=allowed, viewer_idents=_viewer_idents(user))
    # 部署摘要（契约徽标依据，部署绑定派生）：≥2 站 → 前端展示「契约模型 · N 站部署」
    dep = _deployment_summary()
    for it in items or []:
        info = dep.get(int(it.get("id") or 0) if isinstance(it, dict) else 0, {})
        if isinstance(it, dict):
            it["deployment_count"] = info.get("deployment_count", 0)
            it["deployments"] = info.get("deployments", [])
    return {"items": items}


def _deployment_summary() -> dict:
    """model_id → {deployment_count, deployments:[{site,datasource}]}。

    事实源优先级：模型级 `deploy_sites`（新口径，一份契约 × N 站）> active 绑定行
    的 distinct 源（源本体/未迁移存量的兼容口径）。两者都不能缺失时回退裸 id
    （ui-resource-display §1：资源不可见时显示可读写法，不拿 id 充数）。
    """
    from backend.common.db.metadata_db import get_metadata_conn

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT site_code, display_name FROM adh_sites")
            code_names = {str(r["site_code"]): str(r["display_name"]) for r in (cur.fetchall() or [])}
            cur.execute("SELECT id, kind, deploy_sites FROM adh_ontology_models")
            model_rows = cur.fetchall() or []
            cur.execute(
                "SELECT model_id, datasource_name FROM adh_ontology_bindings "
                "WHERE status = 'active' AND datasource_name <> '' "
                "GROUP BY model_id, datasource_name")
            legacy_rows = cur.fetchall() or []

    out: dict = {}
    for m in model_rows:
        raw = m.get("deploy_sites")
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw or "[]")
            except (ValueError, TypeError):
                raw = []
        deps = [
            {"site": code_names.get(str(s.get("site_code")), str(s.get("site_code"))),
             "datasource": str(s.get("datasource") or "—")}
            for s in (raw or []) if isinstance(s, dict) and s.get("site_code")
        ]
        if deps:
            out[int(m["id"])] = {"deployment_count": len(deps), "deployments": deps}
    # 未配置 deploy_sites 的模型（源本体/存量）：仍按绑定行 distinct 源呈现
    for r in legacy_rows:
        mid = int(r["model_id"])
        if mid in out:
            continue
        ds = str(r["datasource_name"])
        entry = out.setdefault(mid, {"deployment_count": 0, "deployments": []})
        entry["deployments"].append({"site": ds, "datasource": ds})
    for entry in out.values():
        entry["deployments"].sort(key=lambda d: (d["site"], d["datasource"]))
        entry["deployment_count"] = len(entry["deployments"])
    return out


def _platform_contract_objects(doc: dict) -> list:
    """系统本体的对象契约清单（按 doc 合成，不读部署绑定层）。

    系统本体描述平台自身能力，对象随项目版本发布；`adh_ontology_bindings` 里的历史行
    既不随 doc 维护（曾出现 waker / as_bot_approval 已退役仍留 active 行，被血缘巡检
    误报成「对象未绑定数据产品」），也不代表可取数。故系统本体的「已绑定/未绑定」判定
    不适用：统一标注 `binding_source='platform'`，前端渲染「平台内置」而非业务绑定徽标。

    纯概念对象（如 skill 无物理表）同样列入，避免被误报成「未绑定物理表」。
    """
    rows: list = []
    for o in doc.get("objects") or []:
        if not isinstance(o, dict):
            continue
        key = str(o.get("key") or o.get("object_key") or "").strip()
        if not key:
            continue
        props = [p for p in (o.get("properties") or [])
                 if isinstance(p, dict) and str(p.get("column") or "").strip()]
        rows.append({
            "object_key": key,
            "object_name": str(o.get("display_name") or key),
            "datasource": "",
            "physical_table": str(o.get("primary_table") or ""),
            "bind_kind": "platform",
            "column_count": len(props),
            "sync_state": "",
            "product_ref": "",
            "allowed_sites": [],
            "binding_source": "platform",
        })
    return rows


def _system_property_drift(doc: dict) -> dict:
    """系统本体的属性列漂移：对着元数据库 information_schema 的实存列判，不走 catalog。

    为什么不走 catalog：系统对象绑的是平台自身元数据表（adh_*），它们不在任何业务数据源
    下，`adh_table_info` / `adh_column_metadata` 永远不会收录，而系统模型的
    `datasource_id=0` 也没有可同步的源——此时 catalog 口径会给每个对象挂一条永远消不掉的
    「列待同步 N」，文案还让人「去【表 & 字段】同步这张表」（点不到，属死引导）。
    真实库的实存列是更强且可即时满足的依据：代码改了表而目录没跟着改（真漂移）照样标红。

    返回与 `ontology_yaml_import.property_column_drift` 同形状的清单
    （verdict 只会是 bad：列不在实存列里，含整张表不存在的形态）。
    """
    from backend.common.db import get_metadata_conn

    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT DATABASE() AS db")
            db = str((cur.fetchone() or {}).get("db") or "")
            cur.execute(
                "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = %s", (db,))
            cols: dict = {}
            for r in cur.fetchall() or []:
                cols.setdefault(str(r["TABLE_NAME"]).lower(), set()).add(
                    str(r["COLUMN_NAME"]).lower())

    drift_map: dict = {}
    for o in doc.get("objects") or []:
        if not isinstance(o, dict):
            continue
        key = str(o.get("key") or o.get("object_key") or "").strip()
        table = str(o.get("primary_table") or "").strip()
        if not key or not table:
            continue  # 纯概念对象没有物理表，谈不上列漂移
        known = cols.get(table.lower())
        drift = []
        for p in o.get("properties") or []:
            if not isinstance(p, dict):
                continue
            col = str(p.get("column") or "")
            pname = str(p.get("name") or "")
            if not col or not pname:
                continue
            bare = col.split(".", 1)[1] if "." in col else col
            if known is not None and bare.lower() in known:
                continue
            drift.append({"property": pname, "column": col, "table": table,
                          "verdict": "bad"})
        if drift:
            drift_map[key] = drift
    return drift_map


@router.get("/models/{model_id}/sites")
def get_model_sites(model_id: int, user: dict = Depends(get_current_user)):
    """业务本体适用站点 + 对象契约清单（前端「适用站点」页）。

    站点差异不再逐对象逐站登记（旧口径 27 对象 × 5 站 = 135 行机械复制），而是
    模型级声明一次、全对象共享；显示一律用站点/数据源业务名（ui-resource-display）。

    例外：「同构多站 + 个别站点才有某对象」用对象级站点白名单收紧
    （contract_objects[].allowed_sites，空 = 未收紧，沿用模型级全部声明站点）。
    """
    model = ontology_service.get_model(model_id)
    if not model or not ontology_service.can_view_model(model, _allowed_source_ids(user), _viewer_idents(user)):
        raise HTTPException(status_code=404, detail="模型不存在")
    from backend.common.db.metadata_db import get_metadata_conn
    from backend.core.site_service import model_deploy_sites, model_object_site_rules

    selected = {s["site_code"]: s["datasource"] for s in model_deploy_sites(model_id)}
    obj_rules = model_object_site_rules(model_id)
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT site_code, display_name, is_aggregate FROM adh_sites "
                "WHERE is_active = 1 ORDER BY sort_order, site_code")
            site_rows = cur.fetchall() or []
            cur.execute(
                "SELECT name, site_code FROM adh_datasources "
                "WHERE site_code IS NOT NULL AND site_code <> '' ORDER BY name")
            by_site: dict = {}
            for r in cur.fetchall() or []:
                by_site.setdefault(str(r["site_code"]), []).append(str(r["name"]))
            cur.execute(
                "SELECT object_key, datasource_name, physical_table, bind_kind, column_map, "
                "sync_state, product_ref FROM adh_ontology_bindings "
                "WHERE model_id = %s AND status = 'active' ORDER BY object_key, id", (model_id,))
            bind_rows = cur.fetchall() or []
            cur.execute(
                "SELECT object_key, display_name FROM adh_ontology_objects "
                "WHERE model_id = %s AND is_active = 1", (model_id,))
            names = {str(r["object_key"]): str(r["display_name"] or r["object_key"])
                     for r in (cur.fetchall() or [])}

    sites = []
    for r in site_rows:
        code = str(r["site_code"])
        if int(r.get("is_aggregate") or 0):
            continue  # 聚合态不挂数据源，不作为部署站点候选
        options = by_site.get(code, [])
        sites.append({
            "site_code": code,
            "display_name": str(r["display_name"]),
            "datasource": selected.get(code, ""),
            "selected": code in selected,
            "datasource_options": options,
        })
    objects = []
    for r in bind_rows:
        key = str(r["object_key"])
        raw_cm = r.get("column_map")
        if isinstance(raw_cm, (bytes, bytearray)):
            raw_cm = raw_cm.decode("utf-8", errors="replace")
        if isinstance(raw_cm, str):
            try:
                raw_cm = json.loads(raw_cm or "{}")
            except (ValueError, TypeError):
                raw_cm = {}
        objects.append({
            "object_key": key,
            "object_name": names.get(key, key),
            "datasource": str(r.get("datasource_name") or ""),
            "physical_table": str(r.get("physical_table") or ""),
            "bind_kind": str(r.get("bind_kind") or "primary"),
            "column_count": len(raw_cm or {}),
            "sync_state": str(r.get("sync_state") or ""),
            "product_ref": str(r.get("product_ref") or ""),
            # 对象级站点白名单：只列本模型已声明的站点（防止脏规则把选项渲染成不存在站点）
            "allowed_sites": [c for c in obj_rules.get(key, []) if c in selected],
        })
    # 属性列漂移：实时对着列元数据判（不落库快照——同步会改实存列，快照会把已修好的
    # 对象继续标成漂移）。建模页必须看得见"表还在但列改名"这类换库缺陷：以前漂移只进
    # 服务端日志，页面上属性行照旧显示一个不存在的列名，直到取数失败才暴露。
    # 系统本体（kind='system'）分域：契约清单按 doc 合成、漂移按真实库实存列核验
    # （见 _platform_contract_objects / _system_property_drift 的成因说明）。
    drift_map: dict = {}
    model_kind = str(model.get("kind") or "")
    try:
        doc = json.loads(model.get("json_content") or "{}")
    except ValueError:
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    if model_kind == "system":
        objects = _platform_contract_objects(doc)
        drift_map = _system_property_drift(doc)
    elif doc:
        from backend.modules.catalog.services import ontology_yaml_import as _yimp
        bound_table = {str(o["object_key"]).lower(): str(o.get("physical_table") or "")
                       for o in objects}
        col_cache: dict = {}
        for o in doc.get("objects") or []:
            if not isinstance(o, dict):
                continue
            key = str(o.get("key") or o.get("object_key") or "").strip()
            if not key:
                continue
            table = bound_table.get(key.lower()) or str(o.get("primary_table") or "")
            drift = _yimp.property_column_drift(
                o, int(model.get("datasource_id") or 0), table, col_cache)
            if drift:
                drift_map[key] = drift
    return {"kind": model_kind, "sites": sites,
            "selected": [{"site_code": k, "datasource": v} for k, v in selected.items()],
            "contract_objects": objects, "property_drift": drift_map}


def _doc_object_of(doc: dict, object_key: str) -> dict:
    """按归一身份取 doc 里的对象（存量 doc 用 object_key 旧字段名，读取边界统一适配）。"""
    want = str(object_key or "").strip().lower()
    if not want or not isinstance(doc, dict):
        return {}
    for o in doc.get("objects") or []:
        if not isinstance(o, dict):
            continue
        key = str(o.get("key") or o.get("object_key") or "").strip().lower()
        if key == want:
            return o
    return {}


@router.get("/models/{model_id}/objects/{object_key}/columns")
def get_object_column_options(model_id: int, object_key: str, table: str = "",
                              user: dict = Depends(get_current_user)):
    """对象属性列候选 —— 建模页「编辑对象 → 属性列映射」选择框的唯一数据源。

    为什么必须有这个口（页面能力断链）：换库/改表后服务端会判出「列不存在」并让页面亮
    「列待修」徽标，但页面上**没有任何一处能改属性的物理列** —— 草案 JSON 视图是只读的
    （「仅供排查结构问题」），告警等于把人引向一个不存在的操作（no-silent-degradation）。
    本口给出该表**实存列 + 列注释**，让修漂移回到页面闭环，且候选与漂移裁决同源
    （同 `physical_ref.columns_of_table` 的谓词：`table_name` + `datasource_id ∈ {本源, 0}`
    + `is_active = 1`），不会出现“候选里有、裁决说不存在”的双口径。

    table 参数是建模页「绑定物理表」输入框的**覆盖值**（用户在同一弹窗里改表名时，候选要
    跟着新表走）；留空则按生效部署绑定行 → doc `primary_table` 顺序解析。
    拿不到列时返回空清单 + 可读 note（不假装有候选，也不让前端猜列名）。
    """
    model = ontology_service.get_model(model_id)
    if not model or not ontology_service.can_view_model(model, _allowed_source_ids(user), _viewer_idents(user)):
        raise HTTPException(status_code=404, detail="模型不存在")
    from backend.common.db.metadata_db import get_metadata_conn

    try:
        doc = json.loads(model.get("json_content") or "{}")
    except ValueError:
        doc = {}
    obj = _doc_object_of(doc if isinstance(doc, dict) else {}, object_key)
    if not obj:
        raise HTTPException(status_code=404, detail=f"模型内没有对象「{object_key}」")

    ds_id = int(model.get("datasource_id") or 0)
    override = str(table or "").strip()
    doc_table = str(obj.get("primary_table") or "").strip()
    resolved = ""
    dataset_ref = ""
    bind_kind = "primary"
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT datasource_id, physical_table, bind_kind, dataset_ref "
                "FROM adh_ontology_bindings WHERE model_id = %s AND status = 'active' "
                "AND (object_key = %s OR LOWER(object_key) = %s) "
                "ORDER BY (datasource_id = %s) DESC, id LIMIT 1",
                (model_id, object_key, str(object_key or "").strip().lower(), ds_id))
            row = cur.fetchone() or {}
            # 解析优先级与漂移判定（get_model_sites）同源：弹窗内表名覆盖 > 生效部署绑定行 > doc 声明；
            # 否则“候选来自一张表、告警判于另一张表”，用户会看到“选了仍报列不存在”的死循环。
            resolved = override or str(row.get("physical_table") or "").strip() or doc_table
            if int(row.get("datasource_id") or 0):
                ds_id = int(row["datasource_id"])
            bind_kind = str(row.get("bind_kind") or bind_kind)
            dataset_ref = str(row.get("dataset_ref") or "")
            columns: list = []
            if resolved:
                cur.execute(
                    "SELECT column_name, data_type, column_comment, business_desc "
                    "FROM adh_column_metadata "
                    "WHERE table_name = %s AND is_active = 1 "
                    "AND (datasource_id = %s OR datasource_id = 0) ORDER BY id",
                    (resolved, ds_id))
                for r in cur.fetchall() or []:
                    name = str(r.get("column_name") or "")
                    if not name:
                        continue
                    columns.append({
                        "name": name,
                        "type": str(r.get("data_type") or ""),
                        # 选项主标签优先业务名（列注释/业务描述），物理列名作次要信息
                        "comment": str(r.get("business_desc") or r.get("column_comment") or ""),
                    })

    note = ""
    if not resolved:
        if bind_kind == "dataset" and dataset_ref:
            note = f"该对象走查询数据集「{dataset_ref}」，列由数据集 SQL 决定，无需在此映射物理列"
        else:
            note = "该对象尚未声明物理表：先在上方「绑定物理表」填写表名并保存发布，发布级联会在部署绑定层登记物理表"
    elif not columns:
        note = (f"表 {resolved} 没有已同步的列元数据，无法给出列候选："
                "请到「表 & 字段」同步该表字段后重新打开本弹窗")
    return {"object_key": object_key, "table": resolved, "bind_kind": bind_kind,
            "dataset_ref": dataset_ref, "columns": columns, "note": note}


@router.get("/models/{model_id}/objects/{object_key}")
def get_object_fragment(model_id: int, object_key: str,
                        as_: str = Query("json", alias="as", description="json|yaml|md"),
                        user: dict = Depends(get_current_user)):
    """对象级读：canonical 片段 + 指纹 + 计数（变更点提交的读侧）。

    权限：``ontology:read``（``/api/catalog/ontology/*`` + GET 已覆盖，无需单独登记）；
    可见性口径与 GET /models/{id} 一致 —— 不可见即 404，不泄露存在性。

    片段含 join / 物理列：人可见全量（建模页本来就要看）；AI 侧摘要口径不动
    （那是 AS-BOT 工具自己的剥除）。

    ``fingerprint`` 必须**原样回传**给 PATCH 的 ``base_object_fingerprint``：
    服务端据此判「我看到的这个对象是否已被别人改过」。

    ``as``（json|yaml|md）：只看一个对象时的投影档位，与整份 ``/view`` 端点同口径；
    响应里的 ``hydrated`` 如实标出 MD 档带了字典口径、json/yaml 是原文。
    """
    model = ontology_service.get_model(model_id)
    if not model or not ontology_service.can_view_model(model, _allowed_source_ids(user), _viewer_idents(user)):
        raise HTTPException(status_code=404, detail="模型不存在")
    try:
        return ontology_service.get_object_fragment(model_id, object_key, as_=as_)
    except ValueError as e:
        # 模型存在性已在上方核过，这里剩三类：对象不存在（404）、正文损坏/档位非法（400）
        raise HTTPException(
            status_code=404 if "对象不存在" in str(e) else 400, detail=str(e))


@router.get("/models/{model_id}/external-objects")
def get_external_objects(model_id: int, user: dict = Depends(get_current_user)):
    """其他生效模型的对象清单（跨系统关系的可选目标），只读。

    为什么单独开口：`links[].target` 可以指向别的模型（两个系统不合并建模），
    但目标清单不属于本模型正文 —— 没有这份清单，录入只能手输 key（违反
    ui-resource-display §2），体检也无法区分「跨系统引用」与「真悬空」。关系录入
    与建模体检**共用本口**，不得在前端各自拼第二套判定。

    权限：`ontology:read`（`/api/catalog/ontology/*` + GET 已覆盖）；可见域与
    GET /models 同口径（按用户授权数据源收口，空授权 fail-closed 返回空清单）。
    """
    model = ontology_service.get_model(model_id)
    if not model or not ontology_service.can_view_model(model, _allowed_source_ids(user), _viewer_idents(user)):
        raise HTTPException(status_code=404, detail="模型不存在")
    items = ontology_service.list_external_objects(
        model_id, allowed_datasource_ids=_allowed_source_ids(user),
        viewer_idents=_viewer_idents(user))
    note = "" if items else (
        "没有其他已发布的同域本体模型：跨系统关系的目标必须在另一个已生效模型里（先发布对侧模型）")
    return {"items": items, "note": note}


@router.patch("/models/{model_id}/objects/{object_key}")
def patch_model_object(model_id: int, object_key: str, req: dict,
                       user: dict = Depends(get_current_user)):
    """对象级**变更点**提交：按业务名局部合并单个对象，**只落草案**（不生效、不级联）。

    与 PUT .../scalars 的区别：那条只改三个标量；本条能改属性/关系（含显式删除声明），
    是「文档页/对象检查器直接提交变更点」的入口。合并全在服务端（未提交的字段、属性、
    关系一律保留）—— 写入方只能看到局部视图，「不丢东西」只能由服务端保证。

    权限：API 中间件按 ``ontology:save`` 码把关（``PATCH /api/catalog/ontology/models/*``
    **方法限定条目**），服务层再过 ``require_write_perm`` 双重把关（与 PUT .../scalars 同口径）。
    发布仍是独立动作（``ontology:publish``）。

    body：``{patch, remove_properties?, remove_links?, base_object_fingerprint?}``。
    指纹不一致回 **409** 并带服务端最新片段（``latest``）+ 当前指纹（``current_fingerprint``），
    **只拒该对象**、不牵连整份模型，调用方可直接基于最新内容重试。
    """
    from backend.core.perm_link import require_write_perm

    user_id = int(user.get("user_id") or 0)
    try:
        require_write_perm(user_id, 0, "ontology:save", "提交本体对象变更点")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    body = req or {}
    patch = body.get("patch")
    if not isinstance(patch, dict) or not patch:
        raise HTTPException(status_code=400, detail="patch 必须是非空对象（含要改的字段）")
    try:
        return ontology_service.patch_object(
            model_id, object_key, patch,
            remove_properties=body.get("remove_properties"),
            remove_links=body.get("remove_links"),
            # 身份只信服务端解析（安全护栏 §2），不从请求体取
            created_by=str(user.get("username") or user.get("name") or ""),
            base_object_fingerprint=str(body.get("base_object_fingerprint") or ""))
    except ontology_service.ObjectConflictError as e:
        # 必须排在 ValueError 之前：ObjectConflictError 是 ValueError 的子类，
        # 否则冲突会被降成 400，调用方拿不到 latest / current_fingerprint 去重试。
        raise HTTPException(status_code=409, detail={
            "message": str(e),
            "object_key": e.object_key,
            "current_fingerprint": e.current_fingerprint,
            "latest": e.latest,
        }) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.put("/models/{model_id}/objects/{object_key}/scalars")
def update_object_scalars(model_id: int, object_key: str, req: dict,
                          user: dict = Depends(get_current_user)):
    """更新对象标量（显示名/说明/别名）：本体标量编辑的唯一 HTTP 落点（P1-5）。

    只改三个字段（合并语义、别名取并集），落草案不生效；发布仍是独立
    ``ontology:publish`` 动作。权限：API 中间件按 ``ontology:save`` 码把关，
    服务层再过 ``require_write_perm`` 双重把关（HTTP/AI 同口径）。
    系统能力本体由声明目录维护，服务层直接拒（merge_object_scalars 同口径）。
    """
    from backend.core.perm_link import require_write_perm

    user_id = int(user.get("user_id") or 0)
    try:
        require_write_perm(user_id, 0, "ontology:save", "更新本体对象标量")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    patch = {k: v for k, v in (req or {}).items()
             if k in ("display_name", "description", "aliases") and v is not None}
    if not patch:
        raise HTTPException(status_code=400,
                            detail="至少提供 display_name/description/aliases 之一")
    try:
        return ontology_service.merge_object_scalars(
            model_id, object_key, patch,
            created_by=str(user.get("username") or user.get("name") or ""))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.put("/models/{model_id}/sites")
def update_model_sites(model_id: int, req: dict, user: dict = Depends(get_current_user)):
    """保存业务本体适用站点 + 对象级站点白名单（权限由 API 中间件按 ontology:save 码把关）。

    校验全部 fail-loud：站点必须存在于启用清单且非聚合态；数据源必须存在且其
    归属站点与声明站点一致（不一致直接 422，不静默纠正）；对象级白名单只能
    在本模型已勾选的站点里收紧，且对象 key 不得悬空。
    源本体已退役：非 system 模型（business，含原 source 迁移而来）统一可配适用站点。

    object_site_rules 语义（与前端「对象契约清单」勾选一致）：
      • 不传 = 只改模型级站点，已配的对象规则自动剪除不再声明的站点（并在响应里告知）；
      • 传了 = 全量替换；`{object_key: [site_code]}` 或 `[{object_key, allowed_sites}]`；
        空清单（[]）= 该对象不收紧（默认全部声明站点可用）。
    """
    model = ontology_service.get_model(model_id)
    if not model:
        raise HTTPException(status_code=404, detail="模型不存在")
    from backend.core.site_service import (
        get_site, list_sites, model_object_site_rules,
        set_model_deploy_sites, set_model_object_site_rules,
    )
    from backend.common.db.metadata_db import get_metadata_conn

    raw_sites = req.get("sites")
    if not isinstance(raw_sites, list):
        raise HTTPException(status_code=400, detail="sites 必须是数组")
    known_codes = {s["site_code"] for s in list_sites() if not s["is_aggregate"]}
    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in raw_sites:
        code = str((item or {}).get("site_code") or "").strip()
        ds = str((item or {}).get("datasource") or "").strip()
        if not code:
            continue
        if code not in known_codes:
            name = (get_site(code) or {}).get("display_name") or code
            raise HTTPException(
                status_code=422,
                detail=f"站点「{name}」不可用（不存在/已停用/是聚合态）；可选："
                       + "、".join(sorted(known_codes)))
        if code in seen:
            raise HTTPException(status_code=422, detail=f"站点 {code} 重复登记")
        seen.add(code)
        if not ds:
            raise HTTPException(status_code=422, detail=f"站点「{code}」未选择路由数据源")
        from backend.common.db import execute_query
        row = execute_query("SELECT site_code FROM adh_datasources WHERE name = %s", (ds,),
                            fetchone=True)
        if not row:
            raise HTTPException(status_code=422, detail=f"数据源「{ds}」不存在")
        if str(row.get("site_code") or "") != code:
            raise HTTPException(
                status_code=422,
                detail=f"数据源「{ds}」归属站点与声明站点不一致，请先在数据源管理里校正归属")
        cleaned.append({"site_code": code, "datasource": ds})
    set_model_deploy_sites(model_id, cleaned)

    # ── 对象级站点白名单 ──
    declared_codes = {c["site_code"] for c in cleaned}
    site_labels = {s["site_code"]: s["display_name"] for s in list_sites()}
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT object_key FROM adh_ontology_bindings "
                "WHERE model_id = %s AND status = 'active' AND object_key <> ''", (model_id,))
            bound_keys = {str(r["object_key"]) for r in (cur.fetchall() or [])}

    raw_rules = req.get("object_site_rules")
    pruned: list[str] = []
    rules: dict[str, list[str]] = {}
    if raw_rules is None:
        # 只改模型级站点：存量规则跟随剪除已不再声明的站点（不静默丢弃，响应里列出来）
        for ok, codes in model_object_site_rules(model_id).items():
            keep = [c for c in codes if c in declared_codes and ok in bound_keys]
            if len(keep) != len(codes):
                pruned.append(f"对象 {ok} 的站点限制已随模型级站点调整剪除为 {keep or '不限'}")
            if keep:
                rules[ok] = keep
    else:
        if isinstance(raw_rules, dict):
            pairs: list[tuple[str, object]] = [(str(k), v) for k, v in raw_rules.items()]
        elif isinstance(raw_rules, list):
            pairs = [(str((it or {}).get("object_key") or ""),
                      (it or {}).get("allowed_sites") or []) for it in raw_rules]
        else:
            raise HTTPException(status_code=400, detail="object_site_rules 必须是对象或数组")
        for ok, codes in pairs:
            ok = ok.strip()
            if not ok:
                raise HTTPException(status_code=422, detail="对象级站点限制缺少 object_key")
            if ok not in bound_keys:
                raise HTTPException(
                    status_code=422,
                    detail=f"对象「{ok}」在本模型没有活跃的对象契约（不可配置站点限制）")
            if not isinstance(codes, list):
                raise HTTPException(status_code=422, detail=f"对象「{ok}」的站点限制必须是数组")
            keep: list[str] = []
            for c in codes:
                code = str(c or "").strip()
                if not code:
                    continue
                if code not in declared_codes:
                    label = site_labels.get(code, code)
                    raise HTTPException(
                        status_code=422,
                        detail=f"对象「{ok}」的适用站点「{label}」不在本模型已勾选的站点内"
                               "（白名单只能收紧，不能扩权）")
                if code not in keep:
                    keep.append(code)
            if keep:
                rules[ok] = sorted(keep)
            else:
                # 显式清空 = 该对象不收紧（回落模型级全部声明站点），不是异常
                pruned.append(f"对象 {ok} 已取消站点限制（全部勾选站点可用）")
    set_model_object_site_rules(model_id, rules)
    return {"success": True, "sites": cleaned,
            "object_site_rules": rules, "pruned": pruned}


@router.get("/models/{model_id}")
def get_model(model_id: int, user: dict = Depends(get_current_user)):
    model = ontology_service.get_model(model_id)
    if not model:
        raise HTTPException(status_code=404, detail="模型不存在")
    if not ontology_service.can_view_model(model, _allowed_source_ids(user), _viewer_idents(user)):
        # 不泄露存在性：不可见即 404（不回 403 提示“存在但无权”）
        raise HTTPException(status_code=404, detail="模型不存在")
    return model


@router.get("/models/{model_id}/view")
def view_model(
    model_id: int,
    fmt: str = Query("internal", alias="format", description="internal|palantir"),
    as_: str = Query("json", alias="as", description="json|yaml|md"),
    user: dict = Depends(get_current_user),
):
    """本体结构化查看器（只读投影）：format=internal|palantir × as=json|yaml|md。

    读当前模型 json_content → hydrate_doc（按 bound_object_key 注入字典口径/维度）
    → 按 format 选 canonical/to_palantir → 按 as 选 json/yaml/md。只读，
    不改 save_draft/activate 路径，存储的 canonical json_content 保持不变。

    性能：同模型同档只读投影是纯函数（正文 + 字典不变 → 逐字节相同），走进程内缓存
    （`view_cache`）。签名 = 模型 `updated_at`（正文内容版本）+ 字典 (COUNT, MAX(updated_at))
    指纹，任一变动即重算；命中路径只取小字段，不拉百 KB 正文。TTL 兜底。
    `cached` 标记如实回传（前端/排查能分辨命中与重算，不静默）。
    """
    model = ontology_service.get_model_meta(model_id)
    if not model or not ontology_service.can_view_model(model, _allowed_source_ids(user), _viewer_idents(user)):
        raise HTTPException(status_code=404, detail="模型不存在")
    if fmt not in ("internal", "palantir"):
        raise HTTPException(status_code=400, detail="format 仅支持 internal|palantir")
    if as_ not in ("json", "yaml", "md"):
        raise HTTPException(status_code=400, detail="as 仅支持 json|yaml|md")
    # 签名取不到（如字典表不可读）就跳过缓存：宁可这次慢，也不给可能过期的视图
    sig = None
    try:
        sig = view_cache.signature(str(model.get("updated_at") or ""), view_cache.dict_fingerprint())
    except Exception as e:  # noqa: BLE001 - 缓存是性能层，不得让它的失败阻断只读视图
        logger.warning("[ontology] view cache 签名失败，本次不走缓存: %s", e)
    if sig:
        cached = view_cache.get((int(model_id), fmt, as_), sig)
        if cached is not None:
            return {"format": fmt, "as": as_, "text": cached, "cached": True}
    # 未命中才拉整份正文（get_model_meta 拿不到 json_content）
    full = ontology_service.get_model(model_id)
    if not full:
        raise HTTPException(status_code=404, detail="模型不存在")
    try:
        doc = json.loads(full.get("json_content") or "{}")
    except (json.JSONDecodeError, TypeError) as e:
        raise HTTPException(status_code=400, detail="模型内容损坏，无法生成视图") from e
    hydrated = ontology_service.hydrate_doc(doc, int(full.get("datasource_id") or 0))
    if fmt == "palantir":
        pal = ontology_service.to_palantir(hydrated)
        if as_ == "yaml":
            text = ontology_service.to_palantir_yaml(hydrated)
        elif as_ == "md":
            text = "# Palantir 视图\n\n```yaml\n" + ontology_service.to_palantir_yaml(hydrated) + "\n```\n"
        else:
            text = json.dumps(pal, ensure_ascii=False, indent=2)
    else:
        if as_ == "yaml":
            text = ontology_service.to_yaml(hydrated)
        elif as_ == "md":
            text = ontology_service.to_md(hydrated)
        else:
            text = json.dumps(hydrated, ensure_ascii=False, indent=2)
    if sig:
        view_cache.put((int(model_id), fmt, as_), sig, text)
    return {"format": fmt, "as": as_, "text": text, "cached": False}


@router.get("/models/{model_id}/sync-doc")
def get_model_sync_doc(model_id: int, user: dict = Depends(get_current_user)):
    """同步文档（所见即所推）：「同步知识库」全量推送的那份 MD（脱敏白名单 + 版本戳头）。

    编辑器「MD 预览」渲染此文档，保证所见即所推；内部 md_content（含物理信息）
    不上云（脱敏红线，见 ontology-modeling §6）。
    """
    model = ontology_service.get_model(model_id)
    if not model or not ontology_service.can_view_model(model, _allowed_source_ids(user), _viewer_idents(user)):
        raise HTTPException(status_code=404, detail="模型不存在")
    from ..services import ontology_kb_sync
    return {"markdown": ontology_kb_sync._render_cloud_doc(model)}


@router.get("/models/{model_id}/versions")
def list_versions(model_id: int):
    """同一模型（datasource_id + name 归组）的全部版本，含归档；用于「版本管理」视图。"""
    try:
        return {"items": ontology_service.list_versions(model_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.put("/models/{model_id}")
def save_model(model_id: int, req: dict):
    """保存草案编辑：提交 JSON 事实源，服务端重派生 YAML/MD。"""
    json_content = req.get("json_content")
    if not json_content:
        raise HTTPException(status_code=400, detail="json_content 必填")
    try:
        return ontology_service.save_draft(model_id, json_content, name=req.get("name"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/models/{model_id}")
def patch_model_scalars(model_id: int, req: dict, user: dict = Depends(get_current_user)):
    """doc **顶层**标量变更点（``domain`` / ``description`` / ``sources``）与**模型改名** ``name``。

    与 PUT /models/{id} 的区别：那条是整份正文直改（对 active 模型会立即级联），本条只改
    文档级元信息与模型名、不碰任何对象，落草案等 publish。

    ``name`` 是模型行元数据（不在 doc 里，**立即生效**）：与 ``save_draft`` 同源校验
    （撞名 fail-loud + 同名历史版本同步改名，见 ``_rename_model_family``），
    仅改名不改正文时不写草案列（不凭空造待发布草案）。

    权限：API 中间件按 ``ontology:save`` 码把关（``PATCH /api/catalog/ontology/models/*``
    方法限定条目），服务层再过 ``require_write_perm`` 双重把关。
    """
    from backend.core.perm_link import require_write_perm

    user_id = int(user.get("user_id") or 0)
    try:
        require_write_perm(user_id, 0, "ontology:save", "提交本体顶层变更点")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    patch = req if isinstance(req, dict) else {}
    if not patch:
        raise HTTPException(status_code=400, detail="至少提供 domain/description/sources/name 之一")
    try:
        return ontology_service.patch_model_scalars(
            model_id, patch,
            # 身份只信服务端解析（安全护栏 §2），不从请求体取
            created_by=str(user.get("username") or user.get("name") or ""))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.patch("/models/{model_id}/sections/{section}")
def patch_model_section(model_id: int, section: str, req: dict,
                        user: dict = Depends(get_current_user)):
    """M2/M3/M4 **段级变更点**（行为/规则/场景/状态流转/长尾边界），按条目身份局部合并，只落草案。

    为什么需要：这些建模位此前只有整份 ``PUT /models/{id}/draft`` 一条写通道，而读接口
    按脱敏只回摘要 —— 重建整份必被破坏性覆盖护栏拦，AI/MCP 等于无法维护规则与场景。
    本端点与对象级 PATCH 同哲学：**只提交要改的条目**，未点名的条目/其他段一律不动，
    删除必须显式传 ``remove``。

    body: ``{items: [{...}], remove: [身份值...], object_key?: "..."}``；
    ``section`` ∈ rules | scenarios | actions | state_machines | edge_cases
    （后三类是对象级声明，必须带 ``object_key``）。

    写前校验在服务层跑（格式错一律拒；M2/M3/M4 只拒本次新引入的 error，存量缺口
    作为 warnings 带出），拒写不落半截草案；生效仍需 publish。

    权限：中间件按 ``ontology:save`` 放行 —— 既有的方法限定条目
    ``PATCH /api/catalog/ontology/models/*`` 按设计就覆盖将来任何 ``PATCH /models/...``
    写动作（见 ``docker/mysql/ontology_save_patch_pattern_migration.sql`` 注释），
    不另补重复条目；路由归属由 ``tests/test_ontology_perm_binding.py`` 锁定，
    服务层之前另过 ``require_write_perm`` 双重把关。
    """
    from backend.core.perm_link import require_write_perm

    user_id = int(user.get("user_id") or 0)
    try:
        require_write_perm(user_id, 0, "ontology:save", f"提交本体{section}变更点")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    body = req if isinstance(req, dict) else {}
    items = body.get("items")
    remove = body.get("remove")
    if not items and not remove:
        raise HTTPException(status_code=400, detail="items 与 remove 至少传一个（都不传等于空提交）")
    try:
        return ontology_service.patch_model_section(
            model_id, section, items=items,
            object_key=str(body.get("object_key") or ""), remove=remove,
            # 身份只信服务端解析（安全护栏 §2），不从请求体取
            created_by=str(user.get("username") or user.get("name") or ""))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.put("/models/{model_id}/draft")
def save_model_draft(model_id: int, req: dict, user: dict = Depends(get_current_user)):
    """只存草案（两段式第一段）：不碰生效内容、不级联，等 publish 才生效。

    与 PUT /models/{model_id} 的区别：后者对 active 模型会就地改内容并立即级联；
    本端点供 AS-BOT 通道与“先草稿后发布”流程使用。
    """
    json_content = req.get("json_content")
    if not json_content:
        raise HTTPException(status_code=400, detail="json_content 必填")
    try:
        return ontology_service.save_draft_only(
            model_id, json_content, name=req.get("name"),
            # 身份只信服务端解析（安全护栏 §2），不从请求体取
            created_by=str(user.get("username") or user.get("name") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/models/{model_id}/draft")
def get_model_draft(model_id: int):
    """草案状态与**可视化审阅差异**（对象状态 + 属性/关系/别名增减明细）。

    不回草案正文（预览走 /draft/content）；diff 只含业务名称与计数，供建模页
    直接渲成“人读的审阅面板”，不再要求用户比对 JSON。
    """
    try:
        return ontology_service.draft_diff(model_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/models/{model_id}/draft/content")
def get_model_draft_content(model_id: int, user: dict = Depends(get_current_user)):
    """草案正文（只读预览）：可见性口径与 GET /models/{id} 一致（不可见即 404）。"""
    model = ontology_service.get_model(model_id)
    if not model:
        raise HTTPException(status_code=404, detail="模型不存在")
    if not ontology_service.can_view_model(model, _allowed_source_ids(user), _viewer_idents(user)):
        raise HTTPException(status_code=404, detail="模型不存在")
    try:
        return ontology_service.get_draft_content(model_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/models/{model_id}/publish")
def publish_model_draft(model_id: int, user: dict = Depends(get_current_user)):
    """发布草案（两段式第二段）：生效 + 级联（重展开对象/重建图谱/同步知识库）。

    需 ontology:publish 权限（fail-closed）。AS-BOT 通道发布前必须先用 ask_user 向用户确认。

    历史缺陷：本处曾以 `require_write_perm("ontology:publish", "发布本体草案")` 两参调用
    （签名是 user_id/workspace_id/perm_code/label），实际是缺参 TypeError → 接口恒 500，
    即“发布”从未能走通。身份只从服务端解析（护栏 §2），published_by 不接受请求体。
    """
    from backend.core.perm_link import require_write_perm

    user_id = int(user.get("user_id") or 0)
    try:
        require_write_perm(user_id, 0, "ontology:publish", "发布本体草案")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    try:
        result = ontology_service.publish_draft(
            model_id, published_by=str(user.get("username") or user.get("name") or user_id))
        # 把级联里“不致命但用户必须知道”的两件事原样透出：
        # validation_warnings（属性列漂移等）与语义资产收编结果（口径有没有真进字典）。
        # 只回 success:true 等于给用户一个“发好了”的假完成信号。
        # snapshot：本次发布前已留底（回滚入口在版本管理里），不含正文。
        return {"success": True, "object_count": result.get("object_count"),
                "semantic_assets": result.get("semantic_assets") or {},
                "snapshot": result.get("snapshot") or {},
                "warnings": result.get("validation_warnings") or []}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise  # 内部已定好状态码的异常不得被下面的宽捕获改写成 500
    except Exception as e:  # noqa: BLE001
        # 快照留底失败会从这里冒出来（SnapshotError）：不得降成“发布成功”，
        # 也不能把内部表名/栈泄给前端 —— 只回可操作文案，细节进服务端日志。
        logger.error("[ontology] publish model=%s 失败: %s", model_id, e, exc_info=True)
        raise HTTPException(status_code=500, detail=f"发布失败：{e}") from e


@router.get("/models/{model_id}/snapshots")
def list_model_snapshots(model_id: int, user: dict = Depends(get_current_user)):
    """发布前快照清单（**不回正文**：只给人判“该回哪一份”）。

    权限：``ontology:read``（``/api/catalog/ontology/*`` + GET 已覆盖）；可见性口径与
    GET /models/{id} 一致 —— 不可见即 404。
    """
    model = ontology_service.get_model(model_id)
    if not model or not ontology_service.can_view_model(model, _allowed_source_ids(user), _viewer_idents(user)):
        raise HTTPException(status_code=404, detail="模型不存在")
    from ..services import ontology_snapshots

    return {"model_id": int(model_id), "keep": ontology_snapshots.KEEP,
            "items": ontology_snapshots.list_snapshots(model_id)}


@router.post("/models/{model_id}/snapshots/{snapshot_id}/rollback")
def rollback_model_snapshot(model_id: int, snapshot_id: int,
                            user: dict = Depends(get_current_user)):
    """回滚到某份发布前快照：**以快照内容落新草案**（不直写生效内容、不级联）。

    需再独立 ``publish``（``ontology:publish``）才生效；回滚相对当前生效版必然“丢东西”，
    所以 ``warnings`` / ``destructive`` 随回执带出，由审阅面板让人看见会丢什么再决定发布。

    权限：API 中间件按 ``ontology:save`` 码把关（``POST .../snapshots/*/rollback``
    方法限定条目），服务层再过 ``require_write_perm`` 双重把关。
    """
    from backend.core.perm_link import require_write_perm
    from ..services import ontology_snapshots

    user_id = int(user.get("user_id") or 0)
    try:
        require_write_perm(user_id, 0, "ontology:save", "回滚本体到发布前快照")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    try:
        return ontology_snapshots.rollback_to_draft(
            model_id, snapshot_id,
            # 身份只信服务端解析（安全护栏 §2），不从请求体取
            created_by=str(user.get("username") or user.get("name") or ""))
    except ValueError as e:
        raise HTTPException(status_code=404 if "不存在" in str(e) else 422, detail=str(e))


@router.delete("/models/{model_id}/draft")
def discard_model_draft(model_id: int, user: dict = Depends(get_current_user)):
    """丢弃草案（只清草案列，生效版与派生视图不碰）。

    没有 abandon 入口的提案流是残缺的：写坏的草案会一直挂在“待发布”上。
    把关口径与存草案同（ontology:save，fail-closed）。
    """
    from backend.core.perm_link import require_write_perm

    user_id = int(user.get("user_id") or 0)
    try:
        require_write_perm(user_id, 0, "ontology:save", "丢弃本体草案")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    try:
        return ontology_service.discard_draft(
            model_id, discarded_by=str(user.get("username") or user.get("name") or user_id))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/models/{model_id}/activate")
def activate_model(model_id: int):
    """激活模型：旧 active 归档，对象 MD 段向量化入向量库。"""
    try:
        return ontology_service.activate(model_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/models/{model_id}/archive")
def archive_model(model_id: int):
    try:
        return ontology_service.archive(model_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/models/{model_id}/restore")
def restore_model(model_id: int):
    """还原已归档模型为草案（归档数据可见可逆）。"""
    try:
        return ontology_service.restore(model_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/models/{model_id}/kb-sync")
def sync_model_kb(model_id: int, kb_id: Optional[int] = Query(None)):
    """手动把生效模型的脱敏语义文档同步到目标知识库（结果落水位线）。

    kb_id 为空时按模型 kind 默认路由；kb_id 非空时为一次性定向同步到指定库（含源本体，
    属用户主动的手动例外）。
    同步失败显式报错并写服务端日志，不静默吞成成功；成功/失败均落
    adh_ontology_kb_sync_state 供任务监控/徽章展示。
    """
    from ..services import ontology_kb_sync
    # 直连调用（非 FastAPI 注入）时 kb_id 可能是 Query 占位对象，归一为 None/正整数
    kb_id_val = int(kb_id) if str(kb_id or "").isdigit() and int(kb_id) > 0 else None
    try:
        result = ontology_kb_sync.sync_model_to_qmind(model_id, kb_id=kb_id_val)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("manual kb sync failed for model %s: %s", model_id, e, exc_info=True)
        raise HTTPException(status_code=502, detail="知识库同步未完成，请查看服务端日志") from e
    if result.get("error") and not (result.get("synced") or result.get("removed")):
        # 全部目标失败: 显式报错(no-silent-degradation), 不吞成 synced=0 成功响应
        detail = f"知识库同步失败：{result['error']}"
        if result.get("error_hint"):
            detail += f"。{result['error_hint']}"
        raise HTTPException(status_code=502, detail=detail)
    return result


@router.delete("/models/{model_id}")
def delete_model(model_id: int):
    return {"success": ontology_service.delete_model(model_id)}


@router.post("/import-yaml/preview")
def import_yaml_preview(req: dict):
    """导入预览（**只读**：不写库、不动草案、不激活、不级联）。

    body: {datasource_id: int, files?: [{name, content}], content?: str, dir?: str,
           model_id?: int}
    返回：对象清单 + 六类丢弃项 report + （带 model_id 时）与目标模型的差异、
    必须显式声明的删除清单、覆盖风险。

    预览的职责是把问题摆给人看：解析失败/护栏超限仍整体 400（附 report），
    但「同名不同主表」冲突不中止，而是进 report.conflicts。
    """
    from ..services import ontology_yaml_import

    datasource_id = int(req.get("datasource_id") or 0)
    if not datasource_id:
        raise HTTPException(status_code=400, detail="datasource_id 必填")
    try:
        return ontology_yaml_import.preview_palantir_import(
            files=req.get("files") or None,
            content=req.get("content") or None,
            dir_path=req.get("dir") or None,
            datasource_id=datasource_id,
            model_id=int(req.get("model_id") or 0),
        )
    except ontology_yaml_import.OntologyImportError as e:
        raise HTTPException(status_code=400,
                            detail={"message": str(e), "report": e.report})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("ontology import-yaml preview failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="预览失败，详见服务端日志")


@router.post("/import-yaml")
def import_yaml(req: dict, user: dict = Depends(get_current_user)):
    """导入 Palantir Ontology YAML。

    body: {datasource_id: int, files?: [{name, content}], content?: str, dir?: str,
           mode?: "draft"(默认) | "replace" | "new", model_id?: int,
           rebuild_graph?: bool}

    - ``draft``（默认）：**只落草案**，不激活、不级联；带 model_id 覆盖该模型草案，
      不带则新建一个 status='draft' 模型。
    - ``replace``：同 draft，但 model_id 必填。
    - ``new``：新建并立即激活（现状链路）；它绕过 save_draft 全套校验，
      回执里的 ``skipped_validations`` 显式列出未执行的校验。

    身份由服务端注入（``created_by`` 不从请求体取，守 security-guardrails §2）。
    """
    from ..services import ontology_yaml_import

    datasource_id = int(req.get("datasource_id") or 0)
    if not datasource_id:
        raise HTTPException(status_code=400, detail="datasource_id 必填")
    mode = str(req.get("mode") or "draft").strip() or "draft"
    try:
        return ontology_yaml_import.import_palantir_content(
            files=req.get("files") or None,
            content=req.get("content") or None,
            dir_path=req.get("dir") or None,
            datasource_id=datasource_id,
            mode=mode,
            model_id=int(req.get("model_id") or 0),
            created_by=str((user or {}).get("username") or ""),
            rebuild_graph=bool(req.get("rebuild_graph", False)),
        )
    except ontology_yaml_import.OntologyImportError as e:
        raise HTTPException(status_code=400,
                            detail={"message": str(e), "report": e.report})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        # 原始细节仅进服务端日志，对外回通用文案（护栏 §7）
        logger.error("ontology import-yaml failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="导入失败，详见服务端日志")


@router.get("/models/{model_id}/sync-status")
def model_sync_status(model_id: int):
    """模型的图谱/知识库同步状态(工作区头部徽章, 只读容错)。"""
    from ..services import ontology_kb_sync

    return ontology_kb_sync.model_sync_status(model_id)


@router.get("/kb-options")
def kb_options():
    """业务本体可选目标知识库清单(active qmind)。"""
    from ..services import ontology_kb_sync

    return {"items": ontology_kb_sync.list_bindable_kbs()}


@router.get("/kb-sync-options")
def kb_sync_options():
    """「同步知识库」可选目标库清单（全部 active qmind 库，供关系图谱页选库下拉）。"""
    from ..services import ontology_kb_sync

    return {"items": ontology_kb_sync.list_syncable_kbs()}


@router.put("/models/{model_id}/kb")
def set_model_kb(model_id: int, req: dict, user: dict = Depends(get_current_user)):
    """设置模型级同步目标知识库清单（P5 多选；改绑后异步重推新目标/下线旧库）。

    请求体：``{"kb_ids": [1, 2]}``（空数组 = 清空绑定，沿用全局 sync_ontology 默认路由）；
    旧单值 ``{"kb_id": N}`` 仍走已退役的 ``set_model_kb``（显式拒绝，不静默生效）。

    权限：按 ontology-modeling §9.2，挂接/改绑知识库归 ``kb:manage``；但 ``ontology:save``
    的宽 pattern（``/api/catalog/ontology/models*`` + PUT）同样命中本路径，而中间件只能“任一持码
    pattern 命中即放行”，表达不了“这条必须是 kb:manage” → 持 save 不持 kb:manage 的角色
    （如 analyst）能改绑知识库。这里补第二道闸，取数与中间件同源（adh_role_perms）。
    """
    from backend.common.api_permission import role_has_perm_code

    role = str((user or {}).get("role") or "")
    if not role_has_perm_code(role, "kb:manage"):
        raise HTTPException(
            status_code=403,
            detail="为模型选定目标知识库需要「kb:manage」权限（当前角色未授予）")
    try:
        if "kb_ids" in req:
            return ontology_service.set_model_kb_targets(model_id, req.get("kb_ids"))
        return ontology_service.set_model_kb(model_id, req.get("kb_id"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/search")
def search_objects(
    q: str = Query(..., min_length=1, description="检索关键词"),
    datasource_id: int = Query(0),
    limit: int = Query(5, ge=1, le=20),
):
    """对象向量检索（调试与前端预览）。"""
    hits = ontology_service.search_objects(q, datasource_id=datasource_id, limit=limit)
    return {
        "items": [
            {
                "object_key": h["object_key"],
                "display_name": h["display_name"],
                "aliases": h.get("aliases", ""),
                "description": h.get("description", ""),
                "distance": h.get("distance"),
                "object": h.get("object"),
            }
            for h in hits
        ]
    }
