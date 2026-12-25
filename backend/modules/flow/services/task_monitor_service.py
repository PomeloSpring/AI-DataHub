"""任务监控服务 — 定时任务 / 队列任务 / 同步任务的统一运维视图。

覆盖三类任务对象（系统配置「任务监控」页消费）：
1. 定时任务定义：系统内置任务（`backend/common/system_jobs`，可暂停不可移除）
   + 用户创建的定时任务（`adh_scheduled_tasks`，可停止/移除）；
2. 队列任务＝执行实例：定时任务执行（`adh_scheduled_logs`）、报表生成（`adh_reports`）、
   数据同步执行（`adh_sync_logs`）三类队列实例统一视图，带进度/结果/卡死标记，可停止；
3. 同步任务：数据同步任务定义（`adh_sync_tasks`）+ 本体知识库同步水位线（`adh_ontology_kb_sync_state`）。

安全口径：
- 停止/删除一律条件更新（终态保护 + 幂等），重复投递不产生重复副作用（distributed-first §3）；
- 执行失败细节按护栏 §7 脱敏后回显，原始报错只留服务端日志。
"""

import logging
import re
from typing import Optional

from backend.common.db import execute_query, execute_write

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = ("queued", "running")
RUN_KINDS = ("scheduled", "report", "sync", "dashboard_refresh")

# 定时任务清单的筛选取值（未知取值一律 fail-loud，不静默当"全部"）
TASK_STATUS_FILTERS = ("enabled", "disabled", "stuck")
TASK_TYPE_FILTERS = ("system_job", "dashboard_refresh", "query", "agent")
# 同步任务清单的状态筛选
SYNC_STATUS_FILTERS = ("active", "inactive", "running")
# 队列实例列表的排序：started_at 之外必须带唯一 tiebreaker，否则 LIMIT/OFFSET 相邻页会重行/漏行
_RUN_ORDER_BY = "ORDER BY started_at DESC, kind ASC, run_id DESC"

# 报表生成态 → 统一运行态
_REPORT_STATUS_MAP = {"ready": "success", "degraded": "partial", "legacy": "success",
                      "queued": "queued", "running": "running", "failed": "failed",
                      "timeout": "timeout", "cancelled": "cancelled"}

# 护栏 §7: 失败细节脱敏——含连接信息/报错栈的行直接丢弃
_LEAK_PATTERN = re.compile(
    r"(password|passwd|pwd|host|hostname|port|username|user=|账号|密码|连接串|jdbc|"
    r"mysql://|postgres(ql)?://|oracle://|\bTraceback\b|File \")", re.IGNORECASE)
# UI 规范: 内部数值 id 不得当作展示内容，提示文本里的 kb=/id= 等一律抹值
_ID_PATTERN = re.compile(r"\b(kb|id|model|notebook|datasource)=\d+", re.IGNORECASE)
_HINT_BY_CODE = {
    "DISPATCH_FAILED": "任务队列暂不可用，派发未完成",
    "TIMEOUT": "执行超时，已被对账标记为超时",
    "CANCELLED": "任务已被停止",
    "OWNER_REQUIRED": "任务缺少可信创建者，未执行",
    "QUERY_FAILED": "查询未完成，请检查配置或权限",
    "REPORT_FAILED": "报告阶段未完成",
    "EXECUTION_FAILED": "执行未完成，请检查配置、权限或执行日志",
}


def _now_expr(alias: str = "") -> str:
    return f"{alias}.finished_at" if alias else "finished_at"


def _error_hint(stage_error_code, message) -> str:
    """失败提示：优先阶段错误码的标准文案，其次过滤后的错误行；绝不回显连接信息/报错栈。"""
    code = str(stage_error_code or "")
    lines = [ln.strip() for ln in str(message or "").splitlines()
             if ln.strip() and not _LEAK_PATTERN.search(ln)]
    text = _ID_PATTERN.sub(lambda m: f"{m.group(1).lower()}=?", "；".join(lines))[:200]
    if text:
        return text
    return _HINT_BY_CODE.get(code, "执行未完成，请在服务端日志排查") if code else "执行未完成，请在服务端日志排查"


def _iso(row: dict, *fields):
    for field in fields:
        if hasattr(row.get(field), "isoformat"):
            row[field] = row[field].isoformat()
    return row


def _task_matches(item: dict, keyword: str = None, status: str = None, task_type: str = None) -> bool:
    """定时任务清单的唯一过滤口径（系统分支与用户分支共用，避免两套谓词漂移）。"""
    if keyword:
        key = str(keyword).strip().lower()
        if key and key not in str(item.get("name") or "").lower() \
                and key not in str(item.get("description") or "").lower():
            return False
    if status == "enabled" and not item.get("enabled"):
        return False
    if status == "disabled" and item.get("enabled"):
        return False
    if status == "stuck" and int(item.get("stuck_runs") or 0) <= 0:
        return False
    if task_type:
        # 内置任务/看板刷新任务按 kind 区分，用户定时任务按 task_type（query / agent）区分
        if task_type in ("system_job", "dashboard_refresh"):
            if item.get("kind") != task_type:
                return False
        elif str(item.get("task_type") or "") != task_type:
            return False
    return True


class TaskMonitorService:
    """任务监控查询与运维操作（全部走共享元库，可多实例并发）。"""

    # ── 总览 ────────────────────────────────────────────────────────

    def summary(self) -> dict:
        sched = execute_query(
            "SELECT COUNT(*) AS total, SUM(is_active=1) AS active, "
            "SUM(owner_id IS NULL OR owner_id<=0) AS unclaimed FROM adh_scheduled_tasks")[0] or {}
        sched_runs = execute_query(
            "SELECT SUM(status IN ('queued','running')) AS active, "
            "SUM(status IN ('queued','running') AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at<=NOW()) AS stuck, "
            "SUM(status='failed') AS failed_total, SUM(status='timeout') AS timeout_total "
            "FROM adh_scheduled_logs")[0] or {}
        report_runs = execute_query(
            "SELECT SUM(generation_status IN ('queued','running')) AS active, "
            "SUM(generation_status IN ('queued','running') AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at<=NOW()) AS stuck, "
            "SUM(generation_status='failed') AS failed_total "
            "FROM adh_reports")[0] or {}
        sync_runs = execute_query(
            "SELECT SUM(status IN ('running')) AS active, "
            "SUM(status='running' AND started_at<=NOW()-INTERVAL 10 MINUTE) AS stuck, "
            "SUM(status='failed') AS failed_total FROM adh_sync_logs")[0] or {}
        dashboard_runs = execute_query(
            "SELECT SUM(status IN ('queued','running')) AS active, "
            "SUM(status IN ('queued','running') AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at<=UTC_TIMESTAMP()) AS stuck, "
            "SUM(status='failed') AS failed_total, SUM(status='timeout') AS timeout_total "
            "FROM adh_dashboard_refresh_runs")[0] or {}
        dashboard_tasks = execute_query(
            "SELECT COUNT(*) AS total, SUM(is_active=1) AS active FROM adh_dashboard_refresh_configs")[0] or {}
        sync_tasks = execute_query(
            "SELECT COUNT(*) AS total, SUM(is_active=1) AS active FROM adh_sync_tasks")[0] or {}
        from backend.common import system_jobs
        jobs = system_jobs.list_jobs()
        return {
            "scheduled_tasks": {"total": int(sched.get("total") or 0),
                                "active": int(sched.get("active") or 0),
                                "unclaimed": int(sched.get("unclaimed") or 0)},
            "system_jobs": {"total": len(jobs),
                            "paused": sum(1 for j in jobs if not int(j.get("is_active") or 0))},
            "runs": {
                "active": sum(int(r.get("active") or 0) for r in (sched_runs, report_runs, sync_runs, dashboard_runs)),
                "stuck": sum(int(r.get("stuck") or 0) for r in (sched_runs, report_runs, sync_runs, dashboard_runs)),
                "failed_total": sum(int(r.get("failed_total") or 0) for r in (sched_runs, report_runs, sync_runs, dashboard_runs)),
                "timeout_total": sum(int(r.get("timeout_total") or 0) for r in (sched_runs, dashboard_runs)),
                "by_kind": {
                    "scheduled": {k: int(sched_runs.get(k) or 0) for k in ("active", "stuck", "failed_total")},
                    "report": {k: int(report_runs.get(k) or 0) for k in ("active", "stuck", "failed_total")},
                    "sync": {k: int(sync_runs.get(k) or 0) for k in ("active", "stuck", "failed_total")},
                    "dashboard_refresh": {k: int(dashboard_runs.get(k) or 0) for k in ("active", "stuck", "failed_total")},
                },
            },
            "dashboard_refresh_tasks": {"total": int(dashboard_tasks.get("total") or 0),
                                        "active": int(dashboard_tasks.get("active") or 0)},
            "sync_tasks": {"total": int(sync_tasks.get("total") or 0),
                           "active": int(sync_tasks.get("active") or 0)},
        }

    # ── 定时任务（内置 + 用户）────────────────────────────────────────

    def list_tasks(self, source: str = None, keyword: str = None, status: str = None,
                   task_type: str = None, page: int = 1, page_size: int = None) -> dict:
        """统一任务清单：source=system(内置) / user(用户创建)。

        过滤口径只有一份（`_task_matches`）：本清单是**三源合并视图**——看板刷新配置与系统内置
        任务来自代码注册表/运行态表，用户定时任务来自 adh_scheduled_tasks——系统分支的同口径
        谓词无法用一条 SQL 表达，因此过滤与分页统一在服务层完成（total 为过滤后的全量计数，
        前端不做 filter/slice，避免假分页）。

        status: enabled / disabled / stuck；task_type: system_job / dashboard_refresh / query / agent。
        """
        if status and status not in TASK_STATUS_FILTERS:
            raise ValueError(f"未知任务状态筛选: {status}")
        if task_type and task_type not in TASK_TYPE_FILTERS:
            raise ValueError(f"未知任务类型筛选: {task_type}")
        system_items, user_items = [], []
        if source in (None, "", "system"):
            from backend.core.task_runtime import call
            for cfg in call("dashboard_refresh.configs") or []:
                system_items.append({
                    "kind": "dashboard_refresh", "task_id": cfg["dashboard_id"],
                    "name": cfg["name"], "description": "看板默认参数整板重查",
                    "schedule": cfg.get("schedule") or "关闭", "timezone": cfg.get("timezone"),
                    "task_type": "dashboard_refresh", "source": "system", "removable": False,
                    "enabled": bool(cfg.get("is_active")), "workspace_id": int(cfg.get("workspace_id") or 0),
                    "ownership": "system", "owner_name": cfg.get("owner_name") or "系统",
                    "last_run_at": cfg.get("last_run_at"), "last_status": cfg.get("last_status"),
                    "last_result": cfg.get("last_error_message") or "",
                    "run_count": int(cfg.get("run_count") or 0),
                    "active_runs": int(cfg.get("active_runs") or 0),
                    "stuck_runs": int(cfg.get("stuck_runs") or 0),
                })
            for job in self.list_system_jobs():
                system_items.append({
                    "kind": "system_job", "task_id": job["job_key"], "name": job["name"],
                    "description": job.get("description", ""), "schedule": job.get("schedule_desc", ""),
                    "task_type": "system", "source": "system", "removable": False,
                    "enabled": bool(job.get("is_active")), "ownership": "system",
                    "workspace_id": 0, "owner_name": "系统",
                    "last_run_at": job.get("last_run_at"), "last_status": job.get("last_status"),
                    "last_result": job.get("last_result"), "run_count": int(job.get("run_count") or 0),
                    "active_runs": 0, "stuck_runs": 0, "paused_at": job.get("paused_at"),
                    "paused_by": job.get("paused_by") or "",
                })
        if source in (None, "", "user"):
            rows = execute_query(
                "SELECT t.*, JSON_LENGTH(t.task_config, '$.questions') AS questions_total, "
                "(SELECT COUNT(*) FROM adh_scheduled_logs l WHERE l.scheduled_task_id=t.id "
                " AND l.status IN ('queued','running')) AS active_runs, "
                "(SELECT COUNT(*) FROM adh_scheduled_logs l WHERE l.scheduled_task_id=t.id "
                " AND l.status IN ('queued','running') AND l.lease_expires_at IS NOT NULL "
                " AND l.lease_expires_at<=NOW()) AS stuck_runs, "
                "u.username AS owner_name "
                "FROM adh_scheduled_tasks t LEFT JOIN adh_users u ON u.id=t.owner_id "
                "ORDER BY t.created_at DESC, t.id DESC")
            for row in rows or []:
                _iso(row, "created_at", "updated_at", "last_run_at")
                unclaimed = int(row.get("owner_id") or 0) <= 0
                user_items.append({
                    "kind": "scheduled_task", "task_id": row["id"], "name": row.get("name", ""),
                    "description": row.get("description") or "", "schedule": row.get("cron_expression", ""),
                    "timezone": row.get("timezone") or "Asia/Shanghai",
                    "task_type": row.get("task_type") or "query", "source": "user", "removable": True,
                    "enabled": bool(row.get("is_active")), "workspace_id": int(row.get("workspace_id") or 0),
                    "ownership": "unclaimed" if unclaimed else "owned",
                    "owner_name": row.get("owner_name") or ("待认领" if unclaimed else "未知"),
                    "questions_total": row.get("questions_total"),
                    "last_run_at": row.get("last_run_at"), "last_status": row.get("last_status"),
                    "run_count": int(row.get("run_count") or 0),
                    "active_runs": int(row.get("active_runs") or 0),
                    "stuck_runs": int(row.get("stuck_runs") or 0),
                    "timeout_seconds": row.get("timeout_seconds"),
                })
        # 确定性排序：系统分支按 (kind, 标识) 升序；用户分支沿用 SQL 的 created_at DESC + id DESC
        # （唯一 tiebreaker），保证分页窗口稳定、相邻页不重行/漏行。
        system_items.sort(key=lambda i: (str(i.get("kind") or ""), str(i.get("task_id") or "")))
        items = system_items + user_items
        filtered = [i for i in items if _task_matches(i, keyword, status, task_type)]
        total = len(filtered)
        if page_size:
            offset = max(0, (page - 1) * page_size)
            filtered = filtered[offset:offset + page_size]
        return {"items": filtered, "total": total, "page": page, "page_size": page_size}

    def get_task(self, task_id: int) -> Optional[dict]:
        rows = execute_query("SELECT * FROM adh_scheduled_tasks WHERE id=%s", (task_id,))
        return rows[0] if rows else None

    def stop_task(self, task_id: int) -> dict:
        """停止任务：停用定义 + 取消其全部排队/运行中的实例（条件更新，幂等）。"""
        task = self.get_task(task_id)
        if not task:
            raise ValueError("定时任务不存在")
        execute_write("UPDATE adh_scheduled_tasks SET is_active=0, updated_at=NOW() WHERE id=%s", (task_id,))
        cancelled = self._cancel_task_runs(task_id)
        return {"task_id": task_id, "disabled": True, "cancelled_runs": cancelled}

    def remove_task(self, task_id: int) -> dict:
        """移除用户创建的任务（级联执行记录）；系统内置任务显式拒绝。"""
        task = self.get_task(task_id)
        if not task:
            raise ValueError("定时任务不存在")
        cancelled = self._cancel_task_runs(task_id)
        execute_write("DELETE FROM adh_scheduled_logs WHERE scheduled_task_id=%s", (task_id,))
        execute_write("DELETE FROM adh_scheduled_tasks WHERE id=%s", (task_id,))
        return {"task_id": task_id, "removed": True, "cancelled_runs": cancelled}

    def _cancel_task_runs(self, task_id: int) -> int:
        rows = execute_query(
            "SELECT id FROM adh_scheduled_logs WHERE scheduled_task_id=%s AND status IN ('queued','running')",
            (task_id,))
        count = 0
        for row in rows or []:
            if self._cancel_scheduled_run(row["id"]):
                count += 1
        return count

    # ── 系统内置任务 ─────────────────────────────────────────────────

    def list_system_jobs(self) -> list:
        from backend.common import system_jobs
        return system_jobs.list_jobs()

    def pause_system_job(self, job_key: str, paused: bool, actor: str = "") -> dict:
        """内置任务支持暂停/恢复；不支持移除（注册表由代码维护）。"""
        from backend.common import system_jobs
        return system_jobs.set_paused(job_key, paused, actor)

    # ── 队列任务（执行实例）───────────────────────────────────────────

    def list_runs(self, kind: str = None, status: str = None, task_id: int = None,
                  keyword: str = None, page: int = 1, size: int = 20) -> dict:
        """跨队列执行实例统一列表。status: active / stuck / success / partial / failed / timeout / cancelled。
        task_id: 按任务过滤其执行历史（任务详情弹窗消费）；keyword: 按任务名下推 SQL 过滤。
        """
        conditions, params = [], []
        if kind:
            if kind not in RUN_KINDS:
                raise ValueError(f"未知队列类型: {kind}")
            conditions.append("kind = %s")
            params.append(kind)
        if task_id:
            conditions.append("task_id = %s")
            params.append(int(task_id))
        if keyword and str(keyword).strip():
            conditions.append("task_name LIKE %s")
            params.append(f"%{str(keyword).strip()}%")
        if status == "active":
            conditions.append("raw_status IN ('queued','running')")
        elif status == "stuck":
            conditions.append("is_stuck = 1")
        elif status:
            conditions.append("normalized_status = %s")
            params.append(status)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        union = self._runs_union()
        total_rows = execute_query(f"SELECT COUNT(*) AS total FROM ({union}) runs {where}", tuple(params))
        total = int((total_rows[0] or {}).get("total") or 0)
        offset = (page - 1) * size
        rows = execute_query(
            f"SELECT * FROM ({union}) runs {where} {_RUN_ORDER_BY} LIMIT %s OFFSET %s",
            tuple(params) + (size, offset))
        items = []
        for row in rows or []:
            row["error_hint"] = _error_hint(row.get("stage_error_code"), row.get("error_message"))
            row.pop("error_message", None)
            row["stuck"] = bool(row.get("is_stuck"))
            _iso(row, "started_at", "finished_at")
            items.append(row)
        return {"items": items, "total": total, "page": page, "page_size": size}

    @staticmethod
    def _runs_union() -> str:
        """三类队列实例 UNION（列名对齐运行时元库 schema）。

        输出列固定为: kind, run_id, task_id, task_name, workspace_id, raw_status,
        normalized_status, trigger_type, started_at, finished_at, elapsed_ms, worker_id,
        result_summary, stage_error_code, error_message, done_count, fail_count,
        total_count, rows_read, rows_written, is_stuck。
        """
        report_status = ("CASE r.generation_status WHEN 'ready' THEN 'success' "
                         "WHEN 'degraded' THEN 'partial' WHEN 'legacy' THEN 'success' "
                         "ELSE r.generation_status END")
        return (
            "SELECT 'scheduled' AS kind, l.id AS run_id, l.scheduled_task_id AS task_id, "
            "t.name AS task_name, l.workspace_id, l.status AS raw_status, "
            "CASE l.status WHEN 'success' THEN 'success' WHEN 'partial' THEN 'partial' "
            " WHEN 'failed' THEN 'failed' WHEN 'timeout' THEN 'timeout' WHEN 'cancelled' THEN 'cancelled' "
            " ELSE l.status END AS normalized_status, l.trigger_type, l.started_at, l.finished_at, "
            "l.elapsed_ms, l.worker_id, l.result_summary, l.stage_error_code, l.error_message, "
            "l.questions_succeeded AS done_count, l.questions_failed AS fail_count, "
            "JSON_LENGTH(t.task_config, '$.questions') AS total_count, "
            "NULL AS rows_read, NULL AS rows_written, "
            "(l.status IN ('queued','running') AND l.lease_expires_at IS NOT NULL "
            " AND l.lease_expires_at<=NOW()) AS is_stuck "
            "FROM adh_scheduled_logs l JOIN adh_scheduled_tasks t ON t.id=l.scheduled_task_id "
            "UNION ALL "
            f"SELECT 'report', r.id, r.task_id, r.title, r.workspace_id, r.generation_status, "
            f"{report_status}, '', r.created_at, NULL, NULL, NULL, NULL, r.stage_error_code, NULL, "
            "NULL, NULL, NULL, NULL, NULL, "
            "(r.generation_status IN ('queued','running') AND r.lease_expires_at IS NOT NULL "
            " AND r.lease_expires_at<=NOW()) AS is_stuck "
            "FROM adh_reports r "
            "UNION ALL "
            "SELECT 'sync', sl.id, sl.sync_task_id, st.name, sl.workspace_id, sl.status, sl.status, "
            "sl.trigger_type, sl.started_at, sl.finished_at, sl.elapsed_ms, NULL, "
            "CONCAT('读取 ', COALESCE(sl.rows_read,0), ' 行，写入 ', COALESCE(sl.rows_written,0), ' 行'), "
            "NULL, sl.error_message, NULL, NULL, NULL, sl.rows_read, sl.rows_written, "
            "(sl.status='running' AND sl.started_at<=NOW()-INTERVAL 10 MINUTE) AS is_stuck "
            "FROM adh_sync_logs sl LEFT JOIN adh_sync_tasks st ON st.id=sl.sync_task_id "
            "UNION ALL "
            "SELECT CONVERT('dashboard_refresh' USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, "
            "r.id, r.dashboard_id, CONVERT(COALESCE(d.name,'') USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, "
            "d.workspace_id, CONVERT(r.status USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, "
            "CONVERT(r.status USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, "
            "CONVERT(r.trigger_type USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, r.queued_at, r.finished_at, "
            "CASE WHEN r.started_at IS NULL THEN NULL ELSE TIMESTAMPDIFF(MICROSECOND, r.started_at, "
            "COALESCE(r.finished_at, UTC_TIMESTAMP())) / 1000 END, "
            "CONVERT(COALESCE(r.worker_id,'') USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, "
            "CONVERT(COALESCE(r.result_summary,'') USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, "
            "CONVERT(COALESCE(r.error_code,'') USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, "
            "CONVERT(COALESCE(r.error_message,'') USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, "
            "r.succeeded_charts, r.failed_charts, r.total_charts, "
            "NULL, NULL, "
            "(r.status IN ('queued','running') AND r.lease_expires_at IS NOT NULL "
            " AND r.lease_expires_at<=UTC_TIMESTAMP()) "
            "FROM adh_dashboard_refresh_runs r LEFT JOIN adh_dashboards d ON d.id=r.dashboard_id"
        )

    def stop_run(self, kind: str, run_id: int) -> dict:
        """停止一个队列实例（终态保护：已结束的实例拒绝二次停止，幂等可重放）。"""
        if kind == "scheduled":
            if not self._cancel_scheduled_run(run_id):
                raise ValueError("任务已结束，不能停止")
            return {"kind": kind, "run_id": run_id, "status": "cancelled"}
        if kind == "report":
            # 只动 queued/running —— 正文只在终态写入，这两态没有对象可收，
            # 所以这里不需要跟着清 content_object_key（终态清理走 report_service）。
            changed = execute_write(
                "UPDATE adh_reports SET generation_status='cancelled', stage_error_code='CANCELLED', "
                "content='' WHERE id=%s AND generation_status IN ('queued','running')", (run_id,))
            if not changed:
                raise ValueError("任务已结束，不能停止")
            return {"kind": kind, "run_id": run_id, "status": "cancelled"}
        if kind == "sync":
            changed = execute_write(
                "UPDATE adh_sync_logs SET status='cancelled', finished_at=NOW(), "
                "error_message='任务已被停止' WHERE id=%s AND status='running'", (run_id,))
            if not changed:
                raise ValueError("任务已结束，不能停止")
            return {"kind": kind, "run_id": run_id, "status": "cancelled"}
        if kind == "dashboard_refresh":
            from backend.core.task_runtime import call
            if not call("dashboard_refresh.cancel", int(run_id)):
                raise ValueError("任务已结束，不能停止")
            return {"kind": kind, "run_id": run_id, "status": "cancelled"}
        raise ValueError(f"未知队列类型: {kind}")

    @staticmethod
    def _cancel_scheduled_run(log_id: int) -> bool:
        from backend.modules.flow.services.scheduled_task_service import scheduled_task_service
        from backend.modules.flow.tasks.executor import _now_iso
        return bool(scheduled_task_service.finish_log(
            log_id, status="cancelled", stage_error_code="CANCELLED", finished_at=_now_iso()))

    def cleanup_stale(self, timeout_minutes: int = 10) -> dict:
        """手动卡死清理：定时执行实例 + 报表生成 + 同步执行 + DAG run/节点。

        DAG 部分必须走 ``dag_service.cleanup_stale_runs``（租约判据 + 孤儿节点收口），
        否则页面上的“运行中”节点没有任何回收点。
        """
        from backend.modules.flow.services.scheduled_task_service import scheduled_task_service
        from backend.modules.flow.dag.dag_service import dag_service
        from backend.core.task_runtime import call
        sched = scheduled_task_service.cleanup_stale_running_logs(timeout_minutes)
        reports = call("report.cleanup_stale")
        sync = execute_write(
            "UPDATE adh_sync_logs SET status='failed', finished_at=NOW(), "
            "error_message='执行超过租约未完成，已按超时清理' "
            "WHERE status='running' AND started_at<=NOW()-INTERVAL %s MINUTE", (timeout_minutes,))
        dashboard = call("dashboard_refresh.cleanup", timeout_minutes)
        dag = dag_service.cleanup_stale_runs(timeout_minutes)
        return {"scheduled_runs": sched, "report_runs": reports, "sync_runs": sync,
                "dashboard_refresh_runs": dashboard, "dag": dag}

    # ── 看板刷新任务 ───────────────────────────────────────────────────

    def toggle_dashboard_refresh(self, dashboard_id: int, is_active: bool, user: dict) -> dict:
        from backend.core.task_runtime import call
        return call("dashboard_refresh.toggle", int(dashboard_id), bool(is_active), user)

    def trigger_dashboard_refresh(self, dashboard_id: int, user: dict) -> dict:
        from backend.core.task_runtime import call
        return call("dashboard_refresh.trigger", int(dashboard_id), user)

    # ── 同步任务 ─────────────────────────────────────────────────────

    def list_sync_tasks(self, keyword: str = None, status: str = None, sync_mode: str = None,
                        page: int = 1, page_size: int = None) -> dict:
        """数据同步任务清单（含运行中实例计数）。

        过滤/搜索全部下推 SQL，total 来自 COUNT(*)，分页用 LIMIT/OFFSET（服务端算偏移）；
        page_size 缺省时返回全量（供不需要分页的调用方），传入则返回分页信封。
        status: active(启用) / inactive(已停用) / running(有运行中实例)。
        """
        if status and status not in SYNC_STATUS_FILTERS:
            raise ValueError(f"未知同步任务状态筛选: {status}")
        conditions, params = [], []
        if keyword and str(keyword).strip():
            like = f"%{str(keyword).strip()}%"
            conditions.append("(name LIKE %s OR COALESCE(description,'') LIKE %s)")
            params += [like, like]
        if status == "active":
            conditions.append("is_active = 1")
        elif status == "inactive":
            conditions.append("is_active = 0")
        elif status == "running":
            conditions.append("active_runs > 0")
        if sync_mode:
            conditions.append("sync_mode = %s")
            params.append(sync_mode)
        base = (
            "SELECT t.*, (SELECT COUNT(*) FROM adh_sync_logs l WHERE l.sync_task_id=t.id "
            " AND l.status='running') AS active_runs FROM adh_sync_tasks t"
        )
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        total_rows = execute_query(f"SELECT COUNT(*) AS total FROM ({base}) s{where}", tuple(params))
        total = int((total_rows[0] or {}).get("total") or 0)
        order = " ORDER BY created_at DESC, id DESC"
        if page_size:
            offset = max(0, (page - 1) * page_size)
            rows = execute_query(f"SELECT * FROM ({base}) s{where}{order} LIMIT %s OFFSET %s",
                                 tuple(params) + (page_size, offset))
        else:
            rows = execute_query(f"SELECT * FROM ({base}) s{where}{order}", tuple(params))
        items = []
        for row in rows or []:
            _iso(row, "created_at", "updated_at", "last_run_at")
            row["source"] = "user"
            row["removable"] = True
            row["active_runs"] = int(row.get("active_runs") or 0)
            items.append(row)
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    def toggle_sync_task(self, task_id: int, is_active: bool) -> dict:
        changed = execute_write("UPDATE adh_sync_tasks SET is_active=%s, updated_at=NOW() WHERE id=%s",
                                (1 if is_active else 0, task_id))
        if not changed:
            raise ValueError("同步任务不存在")
        return {"task_id": task_id, "is_active": bool(is_active)}

    def stop_sync_task(self, task_id: int) -> dict:
        execute_write("UPDATE adh_sync_tasks SET is_active=0, updated_at=NOW() WHERE id=%s", (task_id,))
        cancelled = execute_write(
            "UPDATE adh_sync_logs SET status='cancelled', finished_at=NOW(), "
            "error_message='任务已被停止' WHERE sync_task_id=%s AND status='running'", (task_id,))
        return {"task_id": task_id, "disabled": True, "cancelled_runs": cancelled}

    def remove_sync_task(self, task_id: int) -> dict:
        exists = execute_query("SELECT id FROM adh_sync_tasks WHERE id=%s", (task_id,))
        if not exists:
            raise ValueError("同步任务不存在")
        self.stop_sync_task(task_id)
        execute_write("DELETE FROM adh_sync_logs WHERE sync_task_id=%s", (task_id,))
        execute_write("DELETE FROM adh_sync_tasks WHERE id=%s", (task_id,))
        return {"task_id": task_id, "removed": True}

    def kb_sync_state(self) -> list:
        """本体知识库同步水位线（模型名 + 目标库 + 同步版本/状态/错误）。

        列名对齐运行时 schema：水位线表用 synced_at（无 updated_at）。
        P0-3 起水位线按 (model_id, kb_id) 逐目标各一行：返回 kb_id + kb_name
        （非裸 id），kb_id=0 的迁移前旧行没有可读库名时由前端按占位呈现。
        """
        rows = execute_query(
            "SELECT s.model_id, m.name AS model_name, s.kb_id, k.name AS kb_name, "
            "s.notebook_id, s.synced_version, s.status, s.error, s.synced_at "
            "FROM adh_ontology_kb_sync_state s "
            "LEFT JOIN adh_ontology_models m ON m.id=s.model_id "
            "LEFT JOIN adh_knowledge_bases k ON k.id=s.kb_id "
            "ORDER BY s.synced_at DESC LIMIT 200")
        items = []
        for row in rows or []:
            _iso(row, "synced_at")
            if not row.get("model_name"):
                row["model_name"] = "模型已删除"
            if not row.get("kb_name"):
                row["kb_name"] = "未关联知识库" if not int(row.get("kb_id") or 0) else "知识库已删除"
            row["error_hint"] = _error_hint("", row.get("error"))
            row.pop("error", None)
            items.append(row)
        return items


task_monitor_service = TaskMonitorService()
