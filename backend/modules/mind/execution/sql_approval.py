"""SOLO SQL 审批闸门 —— 挂起 / 预览 / 决定（执行或拒绝）。

为什么需要它
------------
SOLO 模式允许自由写只读 SQL，但执行前要不要人工确认由**用户自选**
（``sql_approval=auto|ask``，随请求上送、落审计）。``ask`` 档下 ``execute_sql``
**不执行**，而是把 SQL 与治理预检结论落成一条 pending，等用户在审批卡上看过后决定 ——
与 ``ask_user`` 同一范式：不做同流挂起、不建 resume 队列、不占执行权，
用户决定后作为**新的一轮普通消息**回到对话。

审批必须落库（``adh_sql_approvals``）而不是只放进程内 ``ctx.extra``：
回合结束（``ExecutionContext`` 销毁）之后用户才点「执行」，进程内上下文活不到那一刻。

职责边界
--------
- 本模块只管**挂起与决定的状态机**，不自己取数：批准后仍走
  ``backend.semantics.execute.execute_sql``（护栏 §1 全平台唯一取数执行口，内部经
  ``execute_query_with_permission`` 治理 + 审计）。**审批不替代治理**。
- 预览面（专用 REST）只回 **base SQL + 治理结论**，**不回改写后的 secured SQL 与连接凭据**
  （护栏 §7）；SQL 不进 SSE / 聊天历史 / 普通图表响应 —— 事件里只带 ``approval_id``。
- 批准对象是 **sql_digest**：决定时比对客户端回传的 digest 与库里 SQL 的 digest，
  不一致即拒 —— 防“用户看预览后模型换一条 SQL”（TOCTOU）。
- 决定时**重新校验**（``validate_sql`` + 同一份治理预检 + 数据源授权复验），
  不信任挂起时的结论，也不信任前端。
- 权限：按会话属主 + pending 归属校验（个人自助面，不新增权限码）。
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# 事件与“本轮已挂起”标记放 ctx.extra：ExecutionContext 每回合新建，天然回合级，
# 与 ask_tools / _tool_rounds 用的是同一套共享方式。
APPROVAL_EVENTS_KEY = "_sql_approval_events"
APPROVAL_PENDING_KEY = "_sql_approval_pending"

#: 给模型的收尾指令（secure_sdk.before_tool 在本轮已挂起之后 deny 任何工具时也用它）。
APPROVAL_DENY_REASON = (
    "本轮已有一条 SQL 挂起待用户审批：用户决定前不要再调用任何工具。"
    "请直接收尾并告诉用户“有一条 SQL 待你确认”；不要重试同一条 SQL，也不要改用别的通道取数。"
)

#: 成功挂起后回给模型的固定文案（**不回显** SQL：用户看的是审批卡，模型不必再抄一遍）。
PENDING_RESULT_TEXT = (
    "这条 SQL 已提交给用户审批，本轮到此为止：不要再调用任何工具、不要重试同一条 SQL，"
    "也不要在正文里贴出 SQL（用户会在审批卡上看到它与治理预检结论）。"
    "用户批准或拒绝后，结果会作为**系统事件**进来（系统产生的内容，不是用户说的话，"
    "也不占「用户问题」槽位），届时按结果继续。"
)

MAX_SQL_CHARS = 20000
MAX_RESULT_ROWS = 200
APPROVAL_TTL_HOURS = 24

#: 回灌事件正文里最多带多少行预览 / 多少字符：审批结果**不整表**塞进事件正文
#: （数据量大的会话会把模型上下文撑爆），完整结果写会话工作区文件，
#: 消息只带摘要 + 文件引用 + 有上限的预览。
MAX_FOLLOWUP_ROWS = 20
MAX_FOLLOWUP_CHARS = 3000
RESULT_DIR = "sql-approvals"

#: 预览面白名单：只放治理结论，**不放** 改写后的 SQL、凭据、数据源 id。
_PREVIEW_KEYS = ("verdict", "security", "limit", "target", "permission", "warnings", "guidance")


def sql_digest(sql: str) -> str:
    """审批对象指纹：对**将要执行的那条 SQL**（已补 LIMIT、已过校验）取 sha256。"""
    return hashlib.sha256(str(sql or "").strip().encode("utf-8")).hexdigest()


def sql_pending(ctx) -> bool:
    """本回合是否已挂起一条待审批 SQL（挂起后本轮不再放行任何工具）。"""
    extra = getattr(ctx, "extra", None)
    return bool(extra.get(APPROVAL_PENDING_KEY)) if isinstance(extra, dict) else False


def drain_approval_events(extra: dict) -> list:
    """取走本回合登记的待下发审批事件（按发生顺序），取完即清空。

    与 ``ask_tools.drain_ask_events`` 同口径：不清就会在重试回合把旧事件再发一遍。
    事件**只带 approval_id / digest / verdict**，SQL 由前端走专用 REST 取。
    """
    events = (extra or {}).get(APPROVAL_EVENTS_KEY)
    if not events:
        return []
    drained = list(events)
    events.clear()
    return drained


def _preview_payload(check_payload: dict | None) -> dict:
    """治理预检结论收敛到预览面白名单（多余键一律不带）。"""
    src = check_payload if isinstance(check_payload, dict) else {}
    return {k: src.get(k) for k in _PREVIEW_KEYS if k in src}


def create_pending(ctx, sql: str, datasource_id, check_payload: dict) -> tuple[int, str]:
    """落一条 pending 审批单，返回 (approval_id, digest)。"""
    text = str(sql or "").strip()
    if not text:
        raise ValueError("SQL 为空，无法提交审批")
    if len(text) > MAX_SQL_CHARS:
        raise ValueError(f"SQL 超过 {MAX_SQL_CHARS} 字符，无法提交审批")
    digest = sql_digest(text)
    verdict = str((check_payload or {}).get("verdict") or "")
    extra = getattr(ctx, "extra", None) or {}
    from backend.common.db import execute_insert

    approval_id = execute_insert(
        "INSERT INTO adh_sql_approvals "
        "(conversation_id, user_id, workspace_id, as_bot_key, chat_mode, sql_text, "
        " sql_digest, datasource_id, check_verdict, check_payload, status) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')",
        (int(extra.get("conversation_id") or 0), int(getattr(ctx, "user_id", 0) or 0),
         int(getattr(ctx, "workspace_id", 0) or 0), str(extra.get("as_bot_key") or ""),
         str(extra.get("chat_mode") or ""), text, digest, int(datasource_id or 0), verdict,
         json.dumps(_preview_payload(check_payload), ensure_ascii=False, default=str)))
    return int(approval_id), digest


def register_event(extra: dict, approval_id: int, digest: str, verdict: str) -> None:
    """登记待下发事件 + 置“本轮已挂起”标记。"""
    if not isinstance(extra, dict):
        return
    event = {"type": "sql_approval", "approval_id": int(approval_id),
             "digest": str(digest or ""), "verdict": str(verdict or "")}
    events = extra.get(APPROVAL_EVENTS_KEY)
    if isinstance(events, list):
        events.append(event)
    else:
        extra[APPROVAL_EVENTS_KEY] = [event]
    extra[APPROVAL_PENDING_KEY] = True


def _write_result_file(conversation_id: int, user_id: int, approval_id: int,
                       columns: list, rows: list) -> tuple[str, str]:
    """把执行结果写进会话工作区，返回 (工作区相对路径, 错误原因)。

    写不进去**不静默**：返回错误原因，由调用方写进回灌消息，让模型如实说明
    “完整结果没能落盘，只有预览可用”（no-silent-degradation）。
    """
    if not conversation_id or not user_id:
        return "", "本审批单没有会话归属，结果无法写入会话工作区"
    try:
        from backend.modules.mind.execution.session_workspace import conversation_workspace_root

        root = conversation_workspace_root(int(conversation_id), int(user_id))
        target_dir = root / "workspace" / RESULT_DIR
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / f"approval-{int(approval_id)}.csv"
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow([str(c) for c in (columns or [])])
            for row in rows or []:
                writer.writerow(["" if v is None else str(v) for v in row])
    except Exception as exc:  # noqa: BLE001 — 落盘失败必须显式回报，不静默丢结果
        logger.error("sql approval result write failed: id=%s err=%s", approval_id, exc)
        return "", f"结果写入会话工作区失败：{exc}"
    return f"{RESULT_DIR}/approval-{int(approval_id)}.csv", ""


def _followup_text(*, approval_id: int, decision: str, verdict: str = "",
                   row_count: int = 0, columns: list | None = None,
                   preview: list | None = None, truncated: bool = False,
                   result_file: str = "", result_file_error: str = "") -> str:
    """服务端生成回灌给模型的**系统事件**正文（前端原样上送，不自己编措辞）。

    审批结果是系统产生的内容、**不是用户说的话**：前端把它放进请求体的 ``system_event``，
    由服务端注入回合提示词的「系统事件」段，不占「用户问题」槽位、不渲染成用户气泡。
    不做同流 resume。
    """
    head = f"〔SQL 审批结果〕审批单 #{int(approval_id)} "
    if decision == "rejected":
        return (head + "已被用户**拒绝执行**。\n"
                "请如实告知用户该 SQL 未执行，并换一条路（改用语义层 run_semantic_query、"
                "或换一种不越权的写法）；**不得原样重试同一条 SQL**，"
                "也不要改用别的通道冒充已取数。")
    lines = [head + f"已由用户批准并执行完成（治理预检结论：{verdict or 'ok'}）。"]
    lines.append(f"- 返回 {int(row_count)} 行，列：{'、'.join(str(c) for c in (columns or [])) or '（无）'}"
                 + ("（结果已按行数上限截断）" if truncated else ""))
    if result_file:
        lines.append(f"- 完整结果已写入会话工作区文件 `{result_file}`，需要明细时读取该文件。")
    elif result_file_error:
        lines.append(f"- **完整结果未能落盘**：{result_file_error}；只有下面的预览可用，请如实说明这一点。")
    if preview:
        lines.append(f"- 前 {len(preview)} 行预览（仅供继续分析，不得当成全量）：")
        lines.append("```json")
        lines.append(json.dumps(preview, ensure_ascii=False, default=str)[:MAX_FOLLOWUP_CHARS])
        lines.append("```")
    lines.append("请基于上述结果继续回答用户本轮的问题；不要重跑同一条 SQL。")
    return "\n".join(lines)


def _row(approval_id: int) -> dict | None:
    from backend.common.db import execute_query

    return execute_query("SELECT * FROM adh_sql_approvals WHERE id = %s",
                         (int(approval_id),), fetchone=True)


def _load_owned(approval_id: int, *, user_id: int, conversation_id: int = 0) -> dict:
    """取审批单并做属主校验。

    不存在与不属本人**统一报同一条**（LookupError）：区分开等于泄露他人审批单存在性。
    """
    row = _row(approval_id)
    if not row or int(row.get("user_id") or 0) != int(user_id or 0):
        raise LookupError("审批单不存在或无权访问")
    if conversation_id and int(row.get("conversation_id") or 0) != int(conversation_id):
        raise LookupError("审批单不属于当前会话")
    return row


def _loads(raw) -> dict:
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else (raw or {})
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def preview(approval_id: int, *, user_id: int, conversation_id: int = 0) -> dict:
    """审批卡预览面：base SQL + 治理结论（**不含**改写后 SQL、凭据、数据源 id）。"""
    row = _load_owned(approval_id, user_id=user_id, conversation_id=conversation_id)
    return {
        "id": int(row.get("id") or 0),
        "status": str(row.get("status") or ""),
        "chat_mode": str(row.get("chat_mode") or ""),
        "sql": str(row.get("sql_text") or ""),
        "digest": str(row.get("sql_digest") or ""),
        "verdict": str(row.get("check_verdict") or ""),
        "check": _loads(row.get("check_payload")),
        "created_at": str(row.get("created_at") or ""),
    }


def _mark(approval_id: int, status: str, *, decided_by: int, summary: str = "") -> None:
    from backend.common.db import execute_write

    execute_write(
        "UPDATE adh_sql_approvals SET status = %s, decided_by = %s, decided_at = NOW(), "
        "result_summary = %s WHERE id = %s",
        (str(status), int(decided_by or 0), str(summary or "")[:2000], int(approval_id)))


def _expired(row: dict) -> bool:
    created = row.get("created_at")
    if not isinstance(created, datetime):
        return False
    return datetime.now() - created > timedelta(hours=APPROVAL_TTL_HOURS)


def decide(approval_id: int, *, user_id: int, username: str = "", user_role: str = "",
           decision: str, digest: str, conversation_id: int = 0) -> dict:
    """用户决定：approve → 复验后执行；reject → 记账拒绝。

    返回 ``{"status": ..., ...}``；硬阻断（digest 不一致 / 复验不通过 / 执行失败）
    一律显式回错因，不静默改成“已拒绝”或“空结果”。
    """
    row = _load_owned(approval_id, user_id=user_id, conversation_id=conversation_id)
    status = str(row.get("status") or "")
    if status != "pending":
        raise ValueError(f"该审批单已处理（当前状态：{status}）")
    if _expired(row):
        _mark(approval_id, "expired", decided_by=user_id, summary="超过有效期未处理")
        raise ValueError("审批单已过期，请重新发起")

    sql = str(row.get("sql_text") or "")
    if str(digest or "") != sql_digest(sql):
        # 批准对象变了：宁可拒，不可执行一条用户没看过的 SQL。
        raise ValueError("审批对象与预览不一致（SQL 已变化），请重新确认")

    act = str(decision or "").strip().lower()
    if act == "reject":
        _mark(approval_id, "rejected", decided_by=user_id, summary="用户拒绝执行")
        return {"status": "rejected", "id": int(approval_id),
                "followup": _followup_text(approval_id=approval_id, decision="rejected")}
    if act != "approve":
        raise ValueError(f"未知的审批动作「{decision}」（可选：approve / reject）")

    # ── 复验（不信任挂起时的结论，也不信任前端）────────────────────────────
    from backend.core.query_executor import validate_sql

    ok, msg = validate_sql(sql, require_limit=True)
    if not ok:
        _mark(approval_id, "failed", decided_by=user_id, summary=f"复验未通过：{msg}")
        raise ValueError(f"复验未通过：{msg}")

    ds_id = int(row.get("datasource_id") or 0)
    from backend.core.role_service import role_service

    allowed = set(role_service.get_user_allowed_datasources(int(user_id or 0),
                                                           int(row.get("workspace_id") or 0)))
    if ds_id not in allowed:
        _mark(approval_id, "failed", decided_by=user_id, summary="数据源授权已变化")
        raise ValueError("当前用户已无权使用该数据源，审批单作废")

    from backend.modules.mind.execution.models import ExecutionContext

    ctx = ExecutionContext(
        workspace_id=int(row.get("workspace_id") or 0), datasource_id=ds_id,
        user_id=int(user_id or 0), username=str(username or ""), user_role=str(user_role or ""),
        extra={"conversation_id": int(row.get("conversation_id") or 0),
               "as_bot_key": str(row.get("as_bot_key") or ""),
               "chat_mode": str(row.get("chat_mode") or "")})
    from backend.modules.mind.execution.sdk_tools.query_tools import _check_sql_payload

    payload, is_error = _check_sql_payload({"sql": sql}, ctx)
    if is_error:
        _mark(approval_id, "failed", decided_by=user_id,
              summary=f"复验未通过：{payload.get('error')}")
        raise ValueError(f"复验未通过：{payload.get('error')}")
    verdict = str(payload.get("verdict") or "")
    if verdict == "blocked":
        # blocked 不可批（护栏 §6）：即使挂起时是 warn，策略也可能已变。
        _mark(approval_id, "failed", decided_by=user_id, summary="复验被护栏拒绝")
        raise ValueError("复验被护栏拒绝（越权表 / 非只读语句 / 点名被屏蔽列），不得执行")

    # ── 执行：仍走全平台唯一取数执行口（审批不替代治理）────────────────────
    from backend.semantics.execute import PolicyContext, execute_sql

    try:
        result = execute_sql(sql, PolicyContext(
            user_id=int(user_id or 0), username=str(username or ""), role=str(user_role or ""),
            workspace_id=int(row.get("workspace_id") or 0), datasource_id=ds_id,
            question=f"[sql-approval:{int(approval_id)}]"))
    except Exception as exc:  # noqa: BLE001 — 原始细节只进日志，对外回类别
        logger.error("sql approval execute failed: id=%s err=%s", approval_id, exc)
        _mark(approval_id, "failed", decided_by=user_id, summary="执行失败（详见服务端日志）")
        raise ValueError("执行失败，详情见服务端日志") from None

    names = [c.name for c in result.columns]
    row_count = int(result.row_count)
    truncated = row_count > MAX_RESULT_ROWS
    raw_rows = [list(r) for r in result.rows[:MAX_RESULT_ROWS]]
    records = [dict(zip(names, r)) for r in raw_rows]
    result_file, result_file_error = _write_result_file(
        int(row.get("conversation_id") or 0), int(user_id or 0), approval_id, names, raw_rows)
    _mark(approval_id, "executed", decided_by=user_id,
          summary=f"行数 {row_count}，列 {len(names)}，截断={truncated}"
                  + (f"，结果文件 {result_file}" if result_file else f"，结果未落盘：{result_file_error}"))
    return {"status": "executed", "id": int(approval_id), "verdict": verdict,
            "row_count": row_count, "columns": names, "truncated": truncated,
            "result_file": result_file, "result_file_error": result_file_error,
            "followup": _followup_text(
                approval_id=approval_id, decision="approved", verdict=verdict,
                row_count=row_count, columns=names, preview=records[:MAX_FOLLOWUP_ROWS],
                truncated=truncated, result_file=result_file,
                result_file_error=result_file_error)}
