"""Scheduled Task Service — CRUD for scheduled tasks, logs, and notification channels.

All operations are workspace-scoped for multi-tenant isolation.
"""

import json
import logging
import time as _time
from datetime import datetime
from typing import Optional

from backend.common.db import get_metadata_conn

logger = logging.getLogger(__name__)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _generate_id():
    return int(_time.time() * 1000000)


#: 任务配置里不再被消费的内部键：AS-BOT 与数据源每次执行按属主角色实时继承，
#: 旧形态（Agent 名称 / MCP 服务绑定）已随 multi-agent 退役。写入方（API、报表建任务、
#: Chat 指令）若还带这些字段，一律在落库前剥掉——落进库只会变成"配了但没人读"的空承诺。
TASK_CONFIG_INTERNAL_KEYS = ("as_bot_key", "waker_key", "datasource_id", "datasource_ids",
                             "agent_name", "agent_names", "mcp_server_id", "mcp_server_ids")
# 补充（本批）：`as_bot_key` 现在**另有独立列**（adh_scheduled_tasks.as_bot_key，任务选定的
# 智能体）。它是执行配置，必须走列而不是 task_config：塞进配置会被上面这份清单剥掉，
# 表现为"保存成功但配置被吞"。列值同样每次执行按属主角色可达性 fail-closed 复验。


def _clean_as_bot_key(value) -> str:
    """归一任务选定的智能体 key：非字符串/首尾空白/None 一律收成串，空串=沿用属主角色默认。"""
    if value is not None and not isinstance(value, str):
        raise ValueError("任务选定的智能体标识必须是字符串")
    return str(value or "").strip()


def sanitize_task_config(config) -> dict:
    """任务配置只保留无人值守真正消费的字段：questions / context / site_code / process。

    剥掉的键记 info 日志（可诊断，不静默改数据语义）；`site_code` 是唯一保留的
    范围提示，因为它取的是业务站点名（用户可理解、可点名），不是数据源标识（护栏 §7）。
    `process` 是个人 AI 分析过程的固化内容，形状由 `core.analysis_process` 唯一裁决。
    """
    if not isinstance(config, dict):
        raise ValueError("task_config 必须是对象")
    dropped = [key for key in TASK_CONFIG_INTERNAL_KEYS if key in config]
    if dropped:
        logger.info("定时任务配置剥除内部键（能力与可查范围按属主角色继承）: %s", ",".join(dropped))
    clean = {k: v for k, v in config.items() if k not in TASK_CONFIG_INTERNAL_KEYS}
    if not (clean.get("questions") or []):
        raise ValueError("任务至少要有一个分析问题")
    # 既定执行过程（个人 AI 分析过程的固化）：形状必须过唯一真值源校验 —— 白名单字段、
    # 禁键即拒（护栏 §7：SQL / 内部标识 / 物理结构不得进提示词）。空过程直接不带，
    # 消费侧走 chat 口径的渐进披露，不往提示词里塞一个空标题。
    if "process" in clean:
        from backend.core.analysis_process import sanitize_process
        try:
            process = sanitize_process(clean.get("process"))
        except ValueError as exc:
            raise ValueError(f"任务固化的执行过程不可用：{exc}") from exc
        if process:
            clean["process"] = process
        else:
            clean.pop("process", None)
    return clean


class ScheduledTaskService:
    """Service for managing scheduled tasks, execution logs, and notification channels."""

    # ── Scheduled Tasks CRUD ────────────────────────────────────────

    def list_tasks(self, owner_id: int, workspace_id: int = 0, page: int = 1, size: int = 20) -> dict:
        """List scheduled tasks with pagination, scoped by creator (never by role).

        owner_id 必填且 fail-closed：定时任务跟随创建者（用户），不再提供「不过滤属主」的
        全量读口（历史缺陷：admin 旁路让同一角色的多人共享任务清单）。
        """
        uid = int(owner_id or 0)
        if uid <= 0:
            raise PermissionError("任务清单缺少可信身份")
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                conditions = ["owner_id = %s"]
                params = [uid]
                if workspace_id:
                    conditions.append("workspace_id = %s")
                    params.append(workspace_id)
                where = f"WHERE {' AND '.join(conditions)}"

                cur.execute(f"SELECT COUNT(*) AS total FROM adh_scheduled_tasks {where}", params)
                total = cur.fetchone()["total"]

                offset = (page - 1) * size
                cur.execute(
                    f"SELECT * FROM adh_scheduled_tasks {where} "
                    f"ORDER BY created_at DESC LIMIT %s OFFSET %s",
                    params + [size, offset],
                )
                rows = cur.fetchall()
                for r in rows:
                    self._normalize_task(r)
                return {"items": rows, "total": total}
        finally:
            conn.close()

    def get_task(self, task_id: int) -> Optional[dict]:
        """Get a single scheduled task by ID."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM adh_scheduled_tasks WHERE id = %s", (task_id,))
                row = cur.fetchone()
                if row:
                    self._normalize_task(row)
                return row
        finally:
            conn.close()

    def create_task(self, data: dict, owner_id: int, workspace_id: int = 0) -> int:
        """Create a new scheduled task. Returns the new task ID."""
        if int(owner_id or 0) <= 0:
            raise PermissionError("创建任务必须有可信创建者")
        # 先归一再校验：validate 里会按属主角色复核这个 key（越权即 PermissionError→API 422）
        data = {**data, "task_config": sanitize_task_config(data.get("task_config")),
                "as_bot_key": _clean_as_bot_key(data.get("as_bot_key"))}
        from backend.core.task_runtime import call
        call("mind.validate_task_as_bot", {**data, "owner_id": owner_id, "workspace_id": workspace_id})
        task_id = _generate_id()
        now = _now()
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO adh_scheduled_tasks "
                    "(id, name, description, task_type, as_bot_key, task_config, report_template_key, "
                    "cron_expression, timezone, channel_id, notify_on_success, notify_on_failure, "
                    "is_active, workspace_id, owner_id, timeout_seconds, max_retries, "
                    "created_at, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        task_id,
                        data["name"],
                        data.get("description", ""),
                        data["task_type"],
                        data.get("as_bot_key") or None,
                        json.dumps(data["task_config"]),
                        data.get("report_template_key"),
                        data["cron_expression"],
                        data.get("timezone", "Asia/Shanghai"),
                        data.get("channel_id"),
                        1 if data.get("notify_on_success", True) else 0,
                        1 if data.get("notify_on_failure", True) else 0,
                        1 if data.get("is_active", True) else 0,
                        workspace_id,
                        owner_id,
                        data.get("timeout_seconds", 300),
                        data.get("max_retries", 0),
                        now,
                        now,
                    ),
                )
            conn.commit()
            return task_id
        finally:
            conn.close()

    def claim_owner(self, task_id: int, owner_id: int) -> dict:
        """仅供 AS-BOT 已审批动作调用，不提供直接认领 API。"""
        from backend.common.auth import resolve_execution_owner
        from backend.common.db import execute_write
        task = self.get_task(task_id)
        if not task:
            raise ValueError("任务不存在")
        resolve_execution_owner(owner_id, task.get("workspace_id") or 0)
        changed = execute_write("UPDATE adh_scheduled_tasks SET owner_id=%s, updated_at=NOW() "
            "WHERE id=%s AND (owner_id IS NULL OR owner_id<=0)", (owner_id, task_id))
        return {"success": changed == 1, "message": "任务已认领" if changed else "任务已有创建者"}

    def update_task(self, task_id: int, data: dict) -> bool:
        """Update a scheduled task."""
        if not data:
            return False
        conn = get_metadata_conn()
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM adh_scheduled_tasks WHERE id=%s FOR UPDATE", (task_id,))
                existing = cur.fetchone()
                if not existing:
                    return False
                self._normalize_task(existing)
                if isinstance(data.get("task_config"), dict):
                    data = {**data, "task_config": sanitize_task_config(data["task_config"])}
                # as_bot_key 走"键存在即显式赋值"：显式 null/空 = 改回「沿用属主角色默认」，
                # 与「不传这个字段 = 不改」不是一回事（否则界面清不掉已选的智能体）。
                if "as_bot_key" in data:
                    data = {**data, "as_bot_key": _clean_as_bot_key(data.get("as_bot_key"))}
                merged = {**existing, **{k: v for k, v in data.items() if v is not None},
                          "owner_id": existing.get("owner_id"), "workspace_id": existing.get("workspace_id") or 0}
                from backend.core.task_runtime import call
                if data != {"is_active": False}:
                    call("mind.validate_task_as_bot", merged)
                updates = ["updated_at = %s"]
                params = [_now()]

                field_map = {
                    "name": "name",
                    "description": "description",
                    "task_type": "task_type",
                    "report_template_key": "report_template_key",
                    "cron_expression": "cron_expression",
                    "timezone": "timezone",
                    "timeout_seconds": "timeout_seconds",
                    "max_retries": "max_retries",
                }
                for key, col in field_map.items():
                    if key in data and data[key] is not None:
                        updates.append(f"`{col}` = %s")
                        params.append(data[key])

                if "task_config" in data and data["task_config"] is not None:
                    updates.append("task_config = %s")
                    params.append(json.dumps(data["task_config"]))

                if "as_bot_key" in data:
                    updates.append("as_bot_key = %s")
                    params.append(data["as_bot_key"] or None)

                if "channel_id" in data:
                    updates.append("channel_id = %s")
                    params.append(data["channel_id"])

                for flag in ("notify_on_success", "notify_on_failure", "is_active"):
                    if flag in data and data[flag] is not None:
                        updates.append(f"`{flag}` = %s")
                        params.append(1 if data[flag] else 0)

                params.append(task_id)
                cur.execute(
                    f"UPDATE adh_scheduled_tasks SET {', '.join(updates)} WHERE id = %s",
                    params,
                )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def delete_task(self, task_id: int) -> bool:
        """Delete a scheduled task and its logs."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM adh_scheduled_logs WHERE scheduled_task_id = %s", (task_id,))
                cur.execute("DELETE FROM adh_scheduled_tasks WHERE id = %s", (task_id,))
            conn.commit()
            return True
        finally:
            conn.close()

    def toggle_task(self, task_id: int, is_active: int) -> bool:
        """启用同样校验 AS-BOT；停用始终允许，不阻挡旧任务下线。"""
        return self.update_task(task_id, {"is_active": bool(is_active)})

    def update_task_status(self, task_id: int, status: str, error: str = None):
        """Update task runtime status after execution."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE adh_scheduled_tasks SET last_run_at = %s, last_status = %s, "
                    "last_error = %s, run_count = run_count + 1, updated_at = %s WHERE id = %s",
                    (_now(), status, error, _now(), task_id),
                )
            conn.commit()
        finally:
            conn.close()

    def list_active_tasks(self) -> list:
        """List all active tasks (for Beat schedule loading)."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM adh_scheduled_tasks WHERE is_active = 1")
                rows = cur.fetchall()
                for r in rows:
                    self._normalize_task(r)
                return rows
        finally:
            conn.close()

    def _normalize_task(self, row: dict):
        """Normalize task row for JSON serialization."""
        row["ownership_status"] = "owned" if int(row.get("owner_id") or 0) > 0 else "unclaimed"
        for field in ("task_config",):
            if isinstance(row.get(field), str):
                row[field] = json.loads(row[field])
        for ts in ("created_at", "updated_at", "last_run_at"):
            if hasattr(row.get(ts), "isoformat"):
                row[ts] = row[ts].isoformat()

    # ── Scheduled Logs ──────────────────────────────────────────────

    def create_log(self, task_id: int, trigger_type: str, status: str,
                   celery_task_id: str = None, workspace_id: int = 0, run_key: str = None) -> int:
        """运行键在派发前生成；重投只取得已有日志，不覆盖状态。"""
        from uuid import uuid4
        run_key = run_key or celery_task_id or uuid4().hex
        now = _now()
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO adh_scheduled_logs "
                    "(id, scheduled_task_id, workspace_id, status, trigger_type, "
                    "celery_task_id, started_at, created_at, run_key, lease_expires_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,DATE_ADD(NOW(), INTERVAL 10 MINUTE)) "
                    "ON DUPLICATE KEY UPDATE id=id",
                    (_generate_id(), task_id, workspace_id, status, trigger_type,
                     celery_task_id, now, now, run_key),
                )
                cur.execute("SELECT id, scheduled_task_id FROM adh_scheduled_logs WHERE run_key=%s", (run_key,))
                row = cur.fetchone()
                if not row or int(row["scheduled_task_id"]) != int(task_id):
                    raise ValueError("运行键与任务不匹配")
            conn.commit()
            return row["id"]
        finally:
            conn.close()

    def claim_log(self, log_id: int, worker_id: str, timeout: int) -> bool:
        from backend.common.db import execute_write
        return execute_write(
            "UPDATE adh_scheduled_logs SET status='running', worker_id=%s, started_at=NOW(), "
            "lease_expires_at=DATE_ADD(NOW(), INTERVAL %s SECOND) "
            "WHERE id=%s AND status='queued' AND lease_expires_at > NOW()",
            (worker_id[:50], timeout, log_id),
        ) == 1

    def finish_log(self, log_id: int, **values) -> bool:
        """日志与任务终态原子提交；取消/超时后的迟到结果不可覆盖终态。"""
        allowed = {"status", "questions_succeeded", "questions_failed", "result_summary",
                   "stage_error_code", "error_message", "elapsed_ms", "finished_at"}
        if set(values) - allowed or values.get("status") not in ("success", "partial", "failed", "timeout", "cancelled"):
            raise ValueError("日志字段或终态不合法")
        conn = get_metadata_conn()
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("SELECT scheduled_task_id, status, lease_expires_at<=NOW() AS lease_expired "
                                            "FROM adh_scheduled_logs WHERE id=%s FOR UPDATE", (log_id,))
                row = cur.fetchone()
                if not row or row["status"] not in ("queued", "running"):
                    conn.rollback()
                    return False
                if row.get("lease_expired"):
                    values.update(status="timeout", stage_error_code="TIMEOUT")
                updates = ", ".join(f"`{key}`=%s" for key in values)
                cur.execute(f"UPDATE adh_scheduled_logs SET {updates} WHERE id=%s",
                            tuple(values.values()) + (log_id,))
                cur.execute(
                    "UPDATE adh_scheduled_tasks SET last_run_at=NOW(), last_status=%s, last_error=%s, "
                    "run_count=run_count+1, updated_at=NOW() WHERE id=%s",
                    (values["status"], values.get("error_message") or "", row["scheduled_task_id"]),
                )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def claim_notification(self, log_id: int) -> bool:
        """最多发送一次；发送后崩溃保留 sending 供人工核对，不盲目重发。"""
        from backend.common.db import execute_write
        return execute_write(
            "UPDATE adh_scheduled_logs SET notify_status='sending' WHERE id=%s "
            "AND status NOT IN ('queued','running') AND (notify_status IS NULL OR notify_status='skipped')",
            (log_id,),
        ) == 1

    def update_log(self, log_id: int, **kwargs):
        """Update an execution log entry."""
        if not kwargs:
            return
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                updates = []
                params = []
                for key, val in kwargs.items():
                    if val is not None:
                        if isinstance(val, (dict, list)):
                            val = json.dumps(val)
                        updates.append(f"`{key}` = %s")
                        params.append(val)
                if not updates:
                    return
                params.append(log_id)
                cur.execute(
                    f"UPDATE adh_scheduled_logs SET {', '.join(updates)} WHERE id = %s",
                    params,
                )
            conn.commit()
        finally:
            conn.close()

    def update_progress(self, log_id: int, succeeded: int, failed: int) -> bool:
        """逐题进度落库（仅未结束的实例生效，终态由 finish_log 保护）。"""
        from backend.common.db import execute_write
        return execute_write(
            "UPDATE adh_scheduled_logs SET questions_succeeded=%s, questions_failed=%s "
            "WHERE id=%s AND status IN ('queued','running')",
            (int(succeeded or 0), int(failed or 0), log_id),
        ) == 1

    def list_logs(self, task_id: int = 0, workspace_id: int = 0,
                  page: int = 1, size: int = 20, status: str = None) -> dict:
        """List execution logs with pagination and filters."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                conditions = []
                params = []
                if task_id:
                    conditions.append("scheduled_task_id = %s")
                    params.append(task_id)
                if workspace_id:
                    conditions.append("workspace_id = %s")
                    params.append(workspace_id)
                if status:
                    conditions.append("status = %s")
                    params.append(status)
                where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

                cur.execute(f"SELECT COUNT(*) AS total FROM adh_scheduled_logs {where}", params)
                total = cur.fetchone()["total"]

                offset = (page - 1) * size
                cur.execute(
                    f"SELECT * FROM adh_scheduled_logs {where} "
                    f"ORDER BY started_at DESC LIMIT %s OFFSET %s",
                    params + [size, offset],
                )
                rows = cur.fetchall()
                for r in rows:
                    self._normalize_log(r)
                return {"items": rows, "total": total}
        finally:
            conn.close()

    def get_log(self, log_id: int) -> Optional[dict]:
        """Get a single execution log by ID."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM adh_scheduled_logs WHERE id = %s", (log_id,))
                row = cur.fetchone()
                if row:
                    self._normalize_log(row)
                return row
        finally:
            conn.close()

    def get_log_stats(self, task_id: int) -> dict:
        """Get execution statistics for a task."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT "
                    "COUNT(*) AS total_runs, "
                    "SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success_runs, "
                    "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_runs, "
                    "AVG(CASE WHEN status = 'success' THEN elapsed_ms ELSE NULL END) AS avg_elapsed_ms "
                    "FROM adh_scheduled_logs WHERE scheduled_task_id = %s",
                    (task_id,),
                )
                row = cur.fetchone() or {}
                total = row.get("total_runs", 0) or 0
                success = row.get("success_runs", 0) or 0
                return {
                    "total_runs": total,
                    "success_runs": success,
                    "failed_runs": row.get("failed_runs", 0) or 0,
                    "success_rate": round(success / total * 100, 1) if total else 0,
                    "avg_elapsed_ms": int(row.get("avg_elapsed_ms") or 0),
                }
        finally:
            conn.close()

    def cleanup_logs(self, days: int = 30):
        """Delete logs older than N days."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM adh_scheduled_logs WHERE created_at < DATE_SUB(NOW(), INTERVAL %s DAY)",
                    (days,),
                )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    def _normalize_log(self, row: dict):
        """Normalize log row for JSON serialization."""
        for field in ("questions_executed", "result_data", "token_usage"):
            if isinstance(row.get(field), str):
                try:
                    row[field] = json.loads(row[field])
                except (json.JSONDecodeError, TypeError):
                    pass
        for ts in ("started_at", "finished_at", "created_at"):
            if hasattr(row.get(ts), "isoformat"):
                row[ts] = row[ts].isoformat()
        # Attach report link if report exists for this log
        if row.get("id"):
            report = self._get_report_by_log_id(row["id"])
            if report:
                row["report_id"] = report["id"]
                row.pop("report_access_token", None)

    def _get_report_by_log_id(self, log_id: int) -> Optional[dict]:
        """Get report by execution log ID."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM adh_reports WHERE log_id = %s LIMIT 1", (log_id,))
                return cur.fetchone()
        finally:
            conn.close()

    # ── Notification Channels CRUD ──────────────────────────────────

    def list_channels(self, workspace_id: int = 0, owner_id: int = None) -> list:
        """List notification channels, scoped by workspace.

        owner_id 给定时（非 admin 全局视图）只返回自建 + 无主内置渠道——
        config 含 webhook/密钥，不得泄露他人渠道（fail-closed）。
        """
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                if workspace_id:
                    cur.execute(
                        "SELECT * FROM adh_notification_channels WHERE workspace_id = %s ORDER BY created_at DESC",
                        (workspace_id,),
                    )
                elif owner_id is not None:
                    cur.execute(
                        "SELECT * FROM adh_notification_channels "
                        "WHERE owner_id = %s OR (workspace_id = 0 AND (owner_id = 0 OR owner_id IS NULL)) "
                        "ORDER BY created_at DESC",
                        (owner_id,),
                    )
                else:
                    cur.execute("SELECT * FROM adh_notification_channels ORDER BY created_at DESC")
                rows = cur.fetchall()
                for r in rows:
                    self._normalize_channel(r)
                return rows
        finally:
            conn.close()

    def get_channel(self, channel_id: int) -> Optional[dict]:
        """Get a single notification channel by ID."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM adh_notification_channels WHERE id = %s", (channel_id,))
                row = cur.fetchone()
                if row:
                    self._normalize_channel(row)
                return row
        finally:
            conn.close()

    def create_channel(self, data: dict, owner_id: int, workspace_id: int = 0) -> int:
        """Create a new notification channel. Returns the new channel ID."""
        channel_id = _generate_id()
        now = _now()
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO adh_notification_channels "
                    "(id, name, channel_type, config, is_active, workspace_id, owner_id, "
                    "created_at, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        channel_id,
                        data["name"],
                        data["channel_type"],
                        json.dumps(data["config"]),
                        1 if data.get("is_active", True) else 0,
                        workspace_id,
                        owner_id,
                        now,
                        now,
                    ),
                )
            conn.commit()
            return channel_id
        finally:
            conn.close()

    def update_channel(self, channel_id: int, data: dict) -> bool:
        """Update a notification channel."""
        if not data:
            return False
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                updates = ["updated_at = %s"]
                params = [_now()]

                if "name" in data and data["name"] is not None:
                    updates.append("name = %s")
                    params.append(data["name"])
                if "channel_type" in data and data["channel_type"] is not None:
                    updates.append("channel_type = %s")
                    params.append(data["channel_type"])
                if "config" in data and data["config"] is not None:
                    updates.append("config = %s")
                    params.append(json.dumps(data["config"]))
                if "is_active" in data and data["is_active"] is not None:
                    updates.append("is_active = %s")
                    params.append(1 if data["is_active"] else 0)

                params.append(channel_id)
                cur.execute(
                    f"UPDATE adh_notification_channels SET {', '.join(updates)} WHERE id = %s",
                    params,
                )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def delete_channel(self, channel_id: int) -> bool:
        """Delete a notification channel."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM adh_notification_channels WHERE id = %s", (channel_id,))
            conn.commit()
            return True
        finally:
            conn.close()

    def update_channel_test_status(self, channel_id: int, status: str):
        """Update channel test status."""
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE adh_notification_channels SET last_test_at = %s, last_test_status = %s, "
                    "updated_at = %s WHERE id = %s",
                    (_now(), status, _now(), channel_id),
                )
            conn.commit()
        finally:
            conn.close()

    def _normalize_channel(self, row: dict):
        """Normalize channel row for JSON serialization."""
        if isinstance(row.get("config"), str):
            try:
                row["config"] = json.loads(row["config"])
            except (json.JSONDecodeError, TypeError):
                pass
        for ts in ("created_at", "updated_at", "last_test_at"):
            if hasattr(row.get(ts), "isoformat"):
                row[ts] = row[ts].isoformat()

    # ── 报告模板：唯一事实源已收敛到字模库 report_template
    # （见 viz.services.report_service.resolve_report_template）。遗留表 adh_report_templates
    # 退役为冻结表：保留结构与存量行，任何读/写路径不得再消费它——
    # 历史缺陷是这里的 CRUD 与字模库模板并存，配置页改的一套、生成读的另一套。

    # ── Generated Reports ───────────────────────────────────────────

    def create_report(self, task_id: int, log_id: int, title: str, content: str,
                      format: str = "markdown", access_mode: str = "private",
                      workspace_id: int = 0, owner_id: int = 0, **metadata) -> dict:
        from backend.core.task_runtime import call
        return call("report.create", task_id=task_id, log_id=log_id, title=title, content=content,
                    format=format, workspace_id=workspace_id, owner_id=owner_id, **metadata)

    def get_report(self, report_id: int, access_token: str = None, user: dict = None) -> Optional[dict]:
        from backend.core.task_runtime import call
        return call("report.get", report_id, access_token=access_token, user=user)

    def _normalize_report(self, row):
        """Normalize report row."""
        if hasattr(row.get("created_at"), "isoformat"):
            row["created_at"] = row["created_at"].isoformat()

    def list_reports(self, workspace_id: int = 0, user: dict = None) -> list:
        from backend.core.task_runtime import call
        return call("report.list", (user or {}).get("user_id", 0), workspace_id, size=100, user=user)["items"]

    def get_report_detail(self, report_id: int, user: dict = None) -> Optional[dict]:
        return self.get_report(report_id, user=user)

    # ── Stale Task Detection ────────────────────────────────────────

    def cleanup_stale_running_logs(self, timeout_minutes: int = 10) -> int:
        """Mark 'running' logs older than N minutes as 'timeout'.

        Returns the number of logs cleaned up.
        """
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM adh_scheduled_logs WHERE status IN ('queued','running') AND "
                    "((lease_expires_at IS NOT NULL AND lease_expires_at<=NOW()) OR "
                    "(lease_expires_at IS NULL AND started_at<DATE_SUB(NOW(), INTERVAL %s MINUTE)))",
                    (timeout_minutes,),
                )
                stale = cur.fetchall()
            count = sum(self.finish_log(row["id"], status="timeout", stage_error_code="TIMEOUT",
                                       error_message="执行租约已过期", finished_at=_now()) for row in stale)
            if count:
                logger.info("[Service] Cleaned up %d stale running logs (timeout=%dmin)", count, timeout_minutes)
            return count
        finally:
            conn.close()


# Singleton
scheduled_task_service = ScheduledTaskService()
