"""看板整板刷新：一看板一份配置、异步执行实例、缓存 TTL 与任务监控投影。

浏览器只负责展示缓存与发起管理动作；真正的整板取数由 Celery 专用队列执行。
图表内交互查询仍走 ChartService，但不得覆盖本模块管理的共享缓存。
"""
from __future__ import annotations
from backend.common.role_names import is_admin_role

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import pymysql

from backend.common.auth import resolve_execution_owner
from backend.common.db import execute_query, execute_write
from backend.common.db.metadata_db import get_metadata_conn

logger = logging.getLogger(__name__)

ALLOWED_INTERVALS = (30, 60, 300, 600, 1800, 3600, 86400, 604800, 2592000)
MIN_CACHE_TTL = 30
# 180 天：周期任务会把缓存一路续到下一次刷新，TTL 只需覆盖「两次任务之间」，
# 上限放宽到 180 天让 30 天周期的看板不必卡着边界配（2026-12-11 用户拍板）。
MAX_CACHE_TTL = 180 * 86400
DEFAULT_CACHE_TTL = 60
ACTIVE_STATUSES = ("queued", "running")
TERMINAL_STATUSES = ("success", "partial", "failed", "timeout", "cancelled")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


_LEAK_PATTERN = re.compile(
    r"(password|passwd|pwd|host|hostname|port|username|user=|账号|密码|连接串|jdbc|"
    r"mysql://|postgres(ql)?://|oracle://|\bTraceback\b|File \")", re.IGNORECASE)
_ID_PATTERN = re.compile(r"\b(kb|id|model|notebook|datasource)=\d+", re.IGNORECASE)


def _public_error(exc: BaseException | str, limit: int = 500) -> str:
    lines = [line.strip() for line in str(exc or "").splitlines()
             if line.strip() and not _LEAK_PATTERN.search(line)]
    text = _ID_PATTERN.sub(lambda match: f"{match.group(1).lower()}=?", "；".join(lines))
    return text[:limit] if text else "执行未完成，请在服务端日志排查"


def _default_config(dashboard_id: int, user_id: int) -> dict:
    return {
        "dashboard_id": int(dashboard_id),
        "schedule_type": "disabled",
        "interval_seconds": None,
        "cron_expression": None,
        "timezone": "Asia/Shanghai",
        "cache_ttl_seconds": DEFAULT_CACHE_TTL,
        "is_active": 0,
        "created_by": int(user_id),
        "updated_by": int(user_id),
        "version": 0,
        "last_run_at": None,
        "last_status": None,
        "last_error_code": None,
        "last_error_message": None,
        "run_count": 0,
    }


def _normalize_config(row: Optional[dict]) -> Optional[dict]:
    if not row:
        return None
    out = dict(row)
    for field in ("created_at", "updated_at", "last_run_at"):
        out[field] = _iso(out.get(field))
    out["is_active"] = bool(int(out.get("is_active") or 0))
    return out


def _normalize_run(row: Optional[dict]) -> Optional[dict]:
    if not row:
        return None
    out = dict(row)
    out["run_id"] = out.get("id")
    for field in ("queued_at", "started_at", "finished_at", "lease_expires_at", "created_at", "updated_at"):
        out[field] = _iso(out.get(field))
    return out


def _dashboard(dashboard_id: int) -> Optional[dict]:
    # filters 必须一起取：页面参数（filters.pageParams）是整板刷新下发口径的一部分，
    # 少了这一列 `_default_params` 就只能读 params 列（见该函数注释里的真实事故）
    rows = execute_query(
        "SELECT id, name, workspace_id, params, filters, owner_id FROM adh_dashboards WHERE id=%s",
        (int(dashboard_id),), fetchone=True)
    return rows


def assert_refresh_manageable(dashboard_id: int, user: dict) -> None:
    """整板刷新配置/执行的写权限：由**角色权限码**裁决（当前 = `dashboard:manage`）。

    判定与 HTTP 中间件同源（`check_api_permission`，admin 由它内建旁路放行），
    服务层不再另写一套角色名白名单 —— 谁能配/跑整板刷新完全由角色配置决定。
    """
    from backend.common.api_permission import check_api_permission

    uid = int((user or {}).get("user_id") or 0)
    role = str((user or {}).get("role") or "")
    if uid <= 0:
        raise PermissionError("缺少可信用户身份")
    if not check_api_permission(role, "POST", f"/api/dashboard/{int(dashboard_id)}/refresh-config"):
        raise PermissionError("当前角色没有看板刷新管理权限（需持有 dashboard:manage）")
    if not _dashboard(dashboard_id):
        raise ValueError("看板不存在")


def assert_manual_refresh_allowed(dashboard_id: int, user: dict) -> None:
    """手动整板刷新的写权限：由**角色权限码**裁决，不在代码里写死角色名。

    判定与 HTTP 中间件同源（`check_api_permission(role, "POST", .../refresh)`）：当前
    覆盖该路由的码是 `dashboard:manage`（admin 由该函数内建旁路放行），所以「谁能手动
    刷整板」完全由角色配置决定 —— 给数据开发/分析师角色勾上 `dashboard:manage` 即可
    刷新；只读角色没有该码，前端不渲染入口、调用回 403。
    另加看板可见性（fail-closed）：看不见的板不得触发共享缓存刷新。
    缓存失效时的系统自动刷新（`request_stale_refresh`）不受此限：看得见看板即可用，
    人不需要也不应该为「数据旧了」再点一次。
    """
    from backend.common.api_permission import check_api_permission

    uid = int((user or {}).get("user_id") or 0)
    role = str((user or {}).get("role") or "")
    if uid <= 0:
        raise PermissionError("缺少可信用户身份")
    if not check_api_permission(role, "POST", f"/api/dashboard/{int(dashboard_id)}/refresh"):
        raise PermissionError("当前角色没有整板刷新权限（需持有 dashboard:manage）；缓存失效时系统会自动刷新")
    assert_board_visible(dashboard_id, user)


def assert_board_visible(dashboard_id: int, user: dict) -> None:
    """看板可见性裁决（与 GET 详情同源，fail-closed）：看不见一律按「不存在」回。"""
    from backend.modules.viz.services.dashboard_service import check_dashboard_visible

    uid = int((user or {}).get("user_id") or 0)
    role = str((user or {}).get("role") or "")
    if uid <= 0:
        raise PermissionError("缺少可信用户身份")
    if not check_dashboard_visible(int(dashboard_id), uid, role):
        raise ValueError("看板不存在")


def get_config(dashboard_id: int) -> dict:
    row = execute_query(
        "SELECT * FROM adh_dashboard_refresh_configs WHERE dashboard_id=%s",
        (int(dashboard_id),), fetchone=True)
    return _normalize_config(row) or _default_config(dashboard_id, 0)


def _validate_config(data: dict, *, current: Optional[dict] = None) -> dict:
    schedule_type = str(data.get("schedule_type") or "disabled").strip().lower()
    if schedule_type not in ("disabled", "interval", "cron"):
        raise ValueError("刷新周期类型只能是 disabled、interval 或 cron")
    interval_seconds = data.get("interval_seconds")
    cron_expression = data.get("cron_expression")
    timezone_name = str(data.get("timezone") or "Asia/Shanghai").strip()
    try:
        ZoneInfo(timezone_name)
    except Exception as exc:
        raise ValueError("刷新时区无效") from exc
    if schedule_type == "interval":
        try:
            interval_seconds = int(interval_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("固定刷新周期无效") from exc
        if interval_seconds not in ALLOWED_INTERVALS:
            raise ValueError("固定刷新周期不在支持档位内")
        cron_expression = None
    elif schedule_type == "cron":
        cron_expression = str(cron_expression or "").strip()
        if not cron_expression:
            raise ValueError("请输入 Cron 表达式")
        from backend.core.task_runtime import call
        try:
            call("task.parse_cron", cron_expression)
        except ValueError as exc:
            raise ValueError(f"无效的 Cron 表达式: {exc}") from exc
        interval_seconds = None
    else:
        interval_seconds = None
        cron_expression = None

    raw_ttl = data.get("cache_ttl_seconds")
    if raw_ttl in (None, ""):
        if schedule_type == "interval":
            raw_ttl = interval_seconds
        elif current and current.get("cache_ttl_seconds"):
            raw_ttl = current["cache_ttl_seconds"]
        else:
            raw_ttl = DEFAULT_CACHE_TTL
    try:
        cache_ttl = int(raw_ttl)
    except (TypeError, ValueError) as exc:
        raise ValueError("缓存有效期必须是整数秒") from exc
    if not MIN_CACHE_TTL <= cache_ttl <= MAX_CACHE_TTL:
        raise ValueError(f"缓存有效期需在 {MIN_CACHE_TTL}~{MAX_CACHE_TTL} 秒之间")
    return {
        "schedule_type": schedule_type,
        "interval_seconds": interval_seconds,
        "cron_expression": cron_expression,
        "timezone": timezone_name,
        "cache_ttl_seconds": cache_ttl,
        "is_active": 1 if schedule_type != "disabled" else 0,
    }


def save_config(dashboard_id: int, data: dict, user: dict) -> dict:
    assert_refresh_manageable(dashboard_id, user)
    uid = int(user["user_id"])
    current = get_config(dashboard_id)
    clean = _validate_config(data, current=current)
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO adh_dashboard_refresh_configs "
                "(dashboard_id,schedule_type,interval_seconds,cron_expression,timezone,"
                " cache_ttl_seconds,is_active,created_by,updated_by,version) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1) "
                "ON DUPLICATE KEY UPDATE schedule_type=VALUES(schedule_type),"
                "interval_seconds=VALUES(interval_seconds),cron_expression=VALUES(cron_expression),"
                "timezone=VALUES(timezone),cache_ttl_seconds=VALUES(cache_ttl_seconds),"
                "is_active=VALUES(is_active),updated_by=VALUES(updated_by),version=version+1",
                (int(dashboard_id), clean["schedule_type"], clean["interval_seconds"],
                 clean["cron_expression"], clean["timezone"], clean["cache_ttl_seconds"],
                 clean["is_active"], uid, uid))
        conn.commit()
    finally:
        conn.close()
    return get_config(dashboard_id)


def toggle_config(dashboard_id: int, is_active: bool, user: dict) -> dict:
    assert_refresh_manageable(dashboard_id, user)
    config = get_config(dashboard_id)
    if config["schedule_type"] == "disabled":
        raise ValueError("请先选择刷新周期再启用")
    execute_write(
        "UPDATE adh_dashboard_refresh_configs SET is_active=%s, updated_by=%s, version=version+1 "
        "WHERE dashboard_id=%s",
        (1 if is_active else 0, int(user["user_id"]), int(dashboard_id)))
    return get_config(dashboard_id)


def _active_run(dashboard_id: int) -> Optional[dict]:
    return execute_query(
        "SELECT * FROM adh_dashboard_refresh_runs WHERE dashboard_id=%s "
        "AND status IN ('queued','running') ORDER BY id DESC LIMIT 1",
        (int(dashboard_id),), fetchone=True)


def _json_or(value, default):
    """pymysql 把 JSON/TEXT 列回读成字符串：统一按“已是对象 / 是 JSON 串 / 脏值”三档解析。"""
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return default
    return default


def _default_params(dashboard: dict) -> dict:
    """整板刷新下发给各图的参数：**必须与页面下发口径同源**。

    看板参数登记在两处（`dashboard_legacy_params_dedup_migration.sql` 已把同名项从
    `params` 剔除）：`params` 列（控件参数）与 `filters.pageParams`（页面参数，由画布
    控件 / 页签驱动，app_code 这类 readonly 维度值就住在这里）。

    只读 `params` 会让页面参数整批丢失 → 数据集正文按自身默认值出数：
    2026-12-07 App 单应用看板整板刷新后 23 张图全 0（app_code 丢 → 正文 `CASE WHEN
    appCode.keyword = ''` 分子归零），用户看到的是“原有值刷新后没了”，而 run 仍报
    23/23 成功 —— 取数确实成功，错的是下发的参数口径。

    页面参数优先于同名控件参数，与前端 `{...paramValues, ...pageParamValues}` 同序。
    """
    out: dict = {}
    params = _json_or(dashboard.get("params"), [])
    if isinstance(params, list):
        for item in params:
            if isinstance(item, dict) and item.get("name"):
                out[str(item["name"])] = item.get("default", "")
    filters = _json_or(dashboard.get("filters"), {})
    page_params = filters.get("pageParams") if isinstance(filters, dict) else None
    if isinstance(page_params, list):
        for item in page_params:
            if isinstance(item, dict) and item.get("name"):
                out[str(item["name"])] = item.get("default", "")
    return out


def _cache_key(dashboard_id: int, params: dict) -> str:
    raw = json.dumps({"dashboard_id": int(dashboard_id), "params": params or {}},
                     ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _security_scope_base(user_id: int, user_role: str, workspace_id: int) -> str:
    """角色/RLS/列策略/数据集 scope 的稳定指纹；同作用域才允许复用缓存。"""
    from backend.core.role_service import role_service

    role_ids: list[int] = []
    if not is_admin_role(user_role):
        role_ids = sorted(int(row.get("id") or 0) for row in role_service.get_user_roles(user_id) or [])
        if not role_ids:
            return hashlib.sha256(f"no-role:{int(user_id)}".encode()).hexdigest()
    placeholders = ",".join(["%s"] * len(role_ids)) if role_ids else "NULL"
    params = tuple(role_ids)
    policy_rows = execute_query(
        "SELECT 'perm' AS kind, perm_code AS a, '' AS b, '' AS c FROM adh_role_perms "
        f"WHERE role_id IN ({placeholders}) UNION ALL "
        "SELECT 'attr', attr_key, attr_value, CAST(workspace_id AS CHAR) FROM adh_role_attributes "
        f"WHERE role_id IN ({placeholders}) UNION ALL "
        "SELECT 'rls_bind', CAST(policy_id AS CHAR), '', '' FROM adh_role_rls_policies "
        f"WHERE role_id IN ({placeholders}) UNION ALL "
        "SELECT 'rls', CAST(p.id AS CHAR), JSON_OBJECT('datasource_id',p.datasource_id,"
        "'table_name',p.table_name,'policy_type',p.policy_type,'filter_type',p.filter_type,"
        "'filter_expr',p.filter_expr,'user_attribute',p.user_attribute,'is_active',p.is_active), '' "
        "FROM adh_rls_policies p "
        f"JOIN adh_role_rls_policies rp ON rp.policy_id=p.id WHERE rp.role_id IN ({placeholders}) UNION ALL "
        "SELECT 'rls_col', CAST(c.id AS CHAR), c.column_name, CONCAT(c.access_type, ':', c.mask_pattern) "
        "FROM adh_rls_column_policies c JOIN adh_role_rls_policies rp ON rp.policy_id=c.policy_id "
        f"WHERE rp.role_id IN ({placeholders}) UNION ALL "
        "SELECT 'datasource', CAST(datasource_id AS CHAR), '', '' FROM adh_role_datasource_access "
        f"WHERE role_id IN ({placeholders}) UNION ALL "
        "SELECT 'dataset', CAST(dataset_id AS CHAR), '', '' FROM adh_role_dataset_access "
        f"WHERE role_id IN ({placeholders})",
        params + params + params + params + params + params + params) or []
    policy_rows = sorted(policy_rows, key=lambda row: json.dumps(row, ensure_ascii=False, sort_keys=True, default=str))
    global_rows = execute_query(
        "SELECT 'sensitive' AS kind, CONCAT(CAST(workspace_id AS CHAR), ':', CAST(datasource_id AS CHAR)), "
        "table_name, column_name, "
        "sensitivity_level, mask_type, mask_config FROM adh_sensitive_fields UNION ALL "
        "SELECT 'dataset_scope', CAST(dataset_id AS CHAR), subject_type, CAST(subject_id AS CHAR), "
        "filters, '', '' FROM adh_dataset_scopes") or []
    global_rows = sorted(global_rows, key=lambda row: json.dumps(row, ensure_ascii=False, sort_keys=True, default=str))
    raw = json.dumps({"role": user_role, "role_ids": role_ids, "workspace": int(workspace_id or 0),
                      "policies": policy_rows, "global": global_rows},
                     ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _chart_scope(base_scope: str, chart: dict, dataset: dict | None = None) -> str:
    """private 数据集只有属主可复用；shared 数据集按角色策略作用域共享。"""
    if dataset and str(dataset.get("visibility") or "") == "private":
        return hashlib.sha256(f"{base_scope}:private:{int(dataset.get('owner_id') or 0)}".encode()).hexdigest()
    return base_scope


def _ensure_config(dashboard_id: int, user_id: int) -> dict:
    row = execute_query(
        "SELECT * FROM adh_dashboard_refresh_configs WHERE dashboard_id=%s",
        (int(dashboard_id),), fetchone=True)
    if row:
        return _normalize_config(row)
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT IGNORE INTO adh_dashboard_refresh_configs "
                "(dashboard_id,schedule_type,cache_ttl_seconds,is_active,created_by,updated_by,version) "
                "VALUES (%s,'disabled',%s,0,%s,%s,1)",
                (int(dashboard_id), DEFAULT_CACHE_TTL, int(user_id), int(user_id)))
        conn.commit()
    finally:
        conn.close()
    return get_config(dashboard_id)


def _create_run(dashboard_id: int, config: dict, trigger_type: str,
                run_key: str, requested_by: Optional[int]) -> Optional[dict]:
    """在配置行锁内创建活跃实例；同看板已有 queued/running 时返回它。"""
    conn = get_metadata_conn()
    try:
        conn.begin()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT dashboard_id FROM adh_dashboard_refresh_configs WHERE dashboard_id=%s FOR UPDATE",
                (int(dashboard_id),))
            if not cur.fetchone():
                conn.rollback()
                return None
            cur.execute(
                "SELECT * FROM adh_dashboard_refresh_runs WHERE dashboard_id=%s "
                "AND status IN ('queued','running') ORDER BY id DESC LIMIT 1",
                (int(dashboard_id),))
            active = cur.fetchone()
            if active:
                conn.commit()
                return active
            cur.execute(
                "SELECT * FROM adh_dashboard_refresh_runs WHERE run_key=%s",
                (run_key,))
            existing = cur.fetchone()
            if existing:
                conn.commit()
                return existing
            try:
                cur.execute(
                    "INSERT INTO adh_dashboard_refresh_runs "
                    "(dashboard_id,config_version,trigger_type,run_key,status,active_key,requested_by,lease_expires_at) "
                    "VALUES (%s,%s,%s,%s,'queued',%s,%s,DATE_ADD(UTC_TIMESTAMP(), INTERVAL 10 MINUTE))",
                    (int(dashboard_id), int(config.get("version") or 0), trigger_type,
                     run_key, f"dashboard:{int(dashboard_id)}", requested_by))
            except pymysql.IntegrityError:
                conn.rollback()
                return _active_run(dashboard_id)
            run_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    return execute_query("SELECT * FROM adh_dashboard_refresh_runs WHERE id=%s", (run_id,), fetchone=True)


def _dispatch(run: dict) -> None:
    from backend.core.task_runtime import send_task
    try:
        send_task("backend.modules.flow.tasks.dashboard_tasks.refresh_dashboard",
                  args=(int(run["id"]),), task_id=str(run["run_key"]),
                  queue="dashboard_refresh")
    except Exception as exc:
        _finish_run(int(run["id"]), "failed", error_code="DISPATCH_FAILED",
                    error_message=_public_error(exc))
        raise RuntimeError("看板刷新任务派发失败，请检查任务队列") from exc


def request_refresh(dashboard_id: int, user: dict) -> dict:
    """管理动作（需 `dashboard:manage`）：手动整板刷新**强制重查**，不受缓存有效期约束。

    旧口径在 TTL 内直接回 `cache_hit` 不派发，用户点「刷新数据」看到的是「点了没反应、
    还是旧数据」（2026-12-11 用户拍板改为强制刷新）。只读角色没有这个入口：缓存失效
    由系统自动刷新（`request_stale_refresh`），避免无权限的人反复刷取数据。
    """
    assert_manual_refresh_allowed(dashboard_id, user)
    config = _ensure_config(dashboard_id, int(user["user_id"]))
    active = _active_run(dashboard_id)
    if active:
        return {**_normalize_run(active), "cache_hit": False, "deduplicated": True}
    run_key = f"dashboard:{dashboard_id}:manual:{_now():%Y%m%d%H%M%S%f}"
    run = _create_run(dashboard_id, config, "manual", run_key, int(user["user_id"]))
    if not run:
        raise RuntimeError("看板刷新配置不存在")
    if run.get("status") in ACTIVE_STATUSES and int(run.get("requested_by") or 0) != int(user["user_id"]):
        return {**_normalize_run(run), "cache_hit": False, "deduplicated": True}
    _dispatch(run)
    return {**_normalize_run(run), "cache_hit": False, "deduplicated": False}


def claim_scheduled_run(dashboard_id: int, run_key: str, trigger_type: str) -> Optional[dict]:
    """Beat 派发前调用；返回 None 表示配置停用、看板已删除或已有活跃实例。

    **到点必跑**：不再因「缓存仍在有效期内」跳过。旧口径下 TTL ≥ 周期时定时任务必然被
    跳过（缓存正是上一次任务跑完写的，boundary 恰为上一 tick），用户看到的是
    「配了刷新任务、数据永远不更新」（2026-12-11 用户拍板改掉）。
    """
    config_row = execute_query(
        "SELECT * FROM adh_dashboard_refresh_configs WHERE dashboard_id=%s AND is_active=1",
        (int(dashboard_id),), fetchone=True)
    if not config_row:
        return None
    if _active_run(dashboard_id):
        return None
    config = _normalize_config(config_row)
    if not _dashboard(dashboard_id):
        return None
    return _create_run(dashboard_id, config, trigger_type, run_key, None)


def _stale_under_execution_owner(dashboard_id: int, dashboard: dict, config: dict) -> bool:
    """按**刷新执行身份**的口径判缓存是否失效：判定与写入同源，刷新才必然能修好。

    不按查看者判：整板刷新按配置创建者身份执行并写共享缓存，作用域不同的查看者
    （2026-12-11 实测 analyst/viewer 与 admin 的作用域指纹不同）会被永久判失效——
    按查看者判，每次进入都会白刷一整板。
    """
    import importlib

    dash = importlib.import_module("backend.modules.viz.services.dashboard_service")
    payload = dash.dashboard_service._fetch_dashboard_payload(int(dashboard_id))
    if not payload:
        raise ValueError("看板不存在")
    charts = [c for c in (payload.get("charts") or []) if _is_data_chart(c)]
    if not charts:
        return False
    owner = resolve_execution_owner(int(config.get("created_by") or 0),
                                    int(dashboard.get("workspace_id") or 0))
    base_scope = _security_scope_base(int(owner["user_id"]), str(owner.get("role") or ""),
                                      int(owner.get("workspace_id") or 0))
    board_key = _cache_key(int(dashboard_id), _default_params(dashboard))
    boundary = _now() - timedelta(seconds=int(config.get("cache_ttl_seconds") or DEFAULT_CACHE_TTL))
    for chart in charts:
        # dataset 一律传 None：写侧 `execute_run` → `refresh_all_charts(cache_scope=base)`
        # 从不按 private 数据集改写作用域，这里若按读侧口径判，私有数据集的图会被永久
        # 判失效、每次进入都白刷一整板。
        if not _chart_cache_valid(chart, None, board_key, base_scope, boundary)[0]:
            return True
    return False


def request_stale_refresh(dashboard_id: int, user: dict) -> dict:
    """系统能力：查看者进入看板发现缓存失效 → 触发一次整板刷新。

    与手动刷新的边界（2026-12-11 用户拍板）：
      - 手动整板刷新只给管理员，避免非管理员反复刷取数据；
      - 缓存失效时的自动刷新是系统能力，只要能看这块板就生效，不需要管理权限；
      - 只有失效才发起：未失效 / 未启用自动刷新 / 已有实例在跑都直接回，不派发。
    """
    assert_board_visible(dashboard_id, user)
    dashboard = _dashboard(dashboard_id)
    if not dashboard:
        raise ValueError("看板不存在")
    config_row = execute_query(
        "SELECT * FROM adh_dashboard_refresh_configs WHERE dashboard_id=%s AND is_active=1",
        (int(dashboard_id),), fetchone=True)
    if not config_row:
        return {"run_id": None, "status": "not_configured", "cache_hit": True,
                "deduplicated": False, "reason": "看板未启用自动刷新"}
    config = _normalize_config(config_row)
    if not _stale_under_execution_owner(int(dashboard_id), dashboard, config):
        return {"run_id": None, "status": "cache_hit", "cache_hit": True, "deduplicated": False}
    active = _active_run(dashboard_id)
    if active:
        return {**_normalize_run(active), "cache_hit": False, "deduplicated": True}
    run_key = f"dashboard:{dashboard_id}:auto_stale:{_now():%Y%m%d%H%M%S%f}"
    run = _create_run(dashboard_id, config, "auto_stale", run_key, None)
    if not run:
        raise RuntimeError("看板刷新配置不存在")
    if str(run.get("run_key") or "") != run_key:
        # 并发下实例已被别的触发建好：复用它，绝不重复派发
        return {**_normalize_run(run), "cache_hit": False, "deduplicated": True}
    _dispatch(run)
    return {**_normalize_run(run), "cache_hit": False, "deduplicated": False}


_VIEWER_RUN_FIELDS = (
    "id", "run_id", "dashboard_id", "trigger_type", "status", "queued_at", "started_at",
    "finished_at", "total_charts", "succeeded_charts", "failed_charts", "result_summary",
    "error_code", "error_message",
)


def _viewer_run(run: Optional[dict]) -> Optional[dict]:
    """查看者口径的实例投影：只给状态与成败原因，剥掉 worker/租约/发起人等内部字段。"""
    if not run:
        return None
    return {field: run.get(field) for field in _VIEWER_RUN_FIELDS}


def get_run(run_id: int, dashboard_id: Optional[int] = None,
            user: Optional[dict] = None, *, viewer_ok: bool = False) -> Optional[dict]:
    if dashboard_id is not None and user is not None:
        # viewer_ok：进入看板触发的系统刷新，查看者只看得到实例状态（不含数据行）
        (assert_board_visible if viewer_ok else assert_refresh_manageable)(int(dashboard_id), user)
    sql = "SELECT * FROM adh_dashboard_refresh_runs WHERE id=%s"
    params = [int(run_id)]
    if dashboard_id is not None:
        sql += " AND dashboard_id=%s"
        params.append(int(dashboard_id))
    run = _normalize_run(execute_query(sql, tuple(params), fetchone=True))
    return _viewer_run(run) if viewer_ok else run


def list_run_chart_caches(run_id: int, dashboard_id: int, user: dict,
                          since: str = "") -> dict:
    """整板刷新的**渐进式**取数：本实例启动后已写完缓存的图表（id + 缓存正文 + 时间）。

    为什么需要它：整板任务在 worker 里逐图取数、逐图写 `adh_charts.data_cache`
    （每次写都刷新 `data_cache_at`），但页面原先只在 run 终态重载一次详情载荷——
    一块板 24 图要 40~60 秒，用户看到的就是“等很久、所有图一起蹦出来”
    （2026-12-07 用户反馈）。轮询本接口把已完成的图先落到实时覆盖层，图面随取随到；
    终态与成败仍以 run 状态为唯一权威。

    `since` = 上一次拿到的最大 `data_cache_at`：只回该时刻及之后的图，
    省掉重复下发缓存正文（秒级精度，取 `>=` 宁可重发一图也不漏图）。

    权限口径：与看板详情**同一把门**（`assert_board_visible`）。进入看板触发的系统刷新
    对所有可见者发起，进度也必须对他们可见 —— 否则查看者的图面只能等整板跑完一起更新
    （2026-12-11 回归：自动路径一度只轮状态不拉进度，退化成“整体刷新”）。
    返回字段只有 `id` / `data_cache` / `data_cache_at`，与详情载荷里的图表缓存同源同字段，
    不含 SQL、数据源、缓存键等内部标识。
    """
    run = get_run(int(run_id), int(dashboard_id), user, viewer_ok=True)
    if not run:
        raise ValueError("刷新实例不存在")
    sql = ("SELECT c.id, c.data_cache, c.data_cache_at FROM adh_charts c "
           "JOIN adh_dashboard_refresh_runs r ON r.id=%s AND r.dashboard_id=%s "
           "WHERE c.dashboard_id=r.dashboard_id AND r.started_at IS NOT NULL "
           "AND c.data_cache IS NOT NULL AND c.data_cache_at IS NOT NULL "
           "AND c.data_cache_at >= r.started_at")
    params: list = [int(run_id), int(dashboard_id)]
    if since:
        # `_iso` 给的是 'T' 分隔，MySQL DATETIME 比较要空格（不能依赖引擎兼容写法）
        sql += " AND c.data_cache_at >= %s"
        params.append(str(since).replace("T", " "))
    sql += " ORDER BY c.data_cache_at, c.id"
    rows = execute_query(sql, tuple(params)) or []
    charts = [{"id": int(row["id"]), "data_cache": row.get("data_cache"),
               "data_cache_at": _iso(row.get("data_cache_at"))} for row in rows]
    return {"run_id": int(run_id), "status": run.get("status"), "charts": charts}


def list_runs(dashboard_id: Optional[int] = None, page: int = 1, size: int = 20) -> dict:
    page = max(1, int(page or 1))
    size = max(1, min(100, int(size or 20)))
    where = "WHERE dashboard_id=%s" if dashboard_id is not None else ""
    params = (int(dashboard_id),) if dashboard_id is not None else ()
    total = int((execute_query(f"SELECT COUNT(*) AS total FROM adh_dashboard_refresh_runs {where}",
                               params, fetchone=True) or {}).get("total") or 0)
    rows = execute_query(
        f"SELECT * FROM adh_dashboard_refresh_runs {where} ORDER BY id DESC LIMIT %s OFFSET %s",
        params + (size, (page - 1) * size)) or []
    return {"items": [_normalize_run(row) for row in rows], "total": total,
            "page": page, "page_size": size}


def _finish_run(run_id: int, status: str, *, error_code: str = "",
                error_message: str = "", total: int = 0, succeeded: int = 0,
                failed: int = 0, summary: str = "") -> bool:
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE adh_dashboard_refresh_runs SET status=%s, finished_at=UTC_TIMESTAMP(),"
                "active_key=NULL,lease_expires_at=NULL,total_charts=%s,succeeded_charts=%s,"
                "failed_charts=%s,result_summary=%s,error_code=%s,error_message=%s "
                "WHERE id=%s AND status IN ('queued','running')",
                (status, total, succeeded, failed, summary, error_code,
                 error_message, int(run_id)))
            changed = cur.rowcount
            if changed:
                cur.execute(
                    "UPDATE adh_dashboard_refresh_configs c JOIN adh_dashboard_refresh_runs r "
                    "ON r.dashboard_id=c.dashboard_id SET c.last_run_at=UTC_TIMESTAMP(),"
                    "c.last_status=%s,c.last_error_code=%s,c.last_error_message=%s,c.run_count=c.run_count+1 "
                    "WHERE r.id=%s",
                    (status, error_code, error_message, int(run_id)))
        conn.commit()
        return bool(changed)
    finally:
        conn.close()


def _failure_reasons(payloads: dict, *, limit: int = 3, max_chars: int = 260) -> str:
    """把逐图错因去重汇总成一句可读文案（失败不得只报数量）。

    线上无 SSH 时，`result_summary` 是用户与运维**唯一**能看到的错因载体：过去只写
    「N 张失败，详见看板卡片提示」，而失败图不写缓存、卡片上并不显示原因——
    等于把缺陷藏进计数里（`no-silent-degradation.md`）。这里把同类错因合并计数，
    并过 `_public_error` 剥掉连接信息，保证对外可读且不泄露。
    """
    counts: dict[str, int] = {}
    for item in payloads.values():
        if not isinstance(item, dict) or not item.get("error"):
            continue
        reason = re.sub(r"\s+", " ", _public_error(item["error"], 120)).strip()
        reason = reason or "未返回具体原因"
        counts[reason] = counts.get(reason, 0) + 1
    if not counts:
        return ""
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    text = "；".join(f"{reason}×{n}" for reason, n in ranked)
    if len(counts) > limit:
        text += f"（另有 {len(counts) - limit} 类错因，详见服务端日志）"
    return text[:max_chars]


def execute_run(run_id: int, worker_id: str = "") -> dict:
    """Celery 入口：默认参数整板重查，逐图结果落共享缓存。"""
    from backend.modules.viz.services.dashboard_service import chart_service

    run = get_run(int(run_id))
    if not run:
        raise ValueError("看板刷新实例不存在")
    if run["status"] not in ACTIVE_STATUSES:
        return run
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE adh_dashboard_refresh_runs SET status='running',started_at=UTC_TIMESTAMP(),"
                "worker_id=%s,lease_expires_at=DATE_ADD(UTC_TIMESTAMP(), INTERVAL 10 MINUTE) "
                "WHERE id=%s AND status='queued'",
                (worker_id, int(run_id)))
            claimed = cur.rowcount == 1
        conn.commit()
    finally:
        conn.close()
    if not claimed:
        return get_run(int(run_id))

    try:
        dashboard = _dashboard(int(run["dashboard_id"]))
        config = get_config(int(run["dashboard_id"]))
        if not dashboard:
            raise ValueError("看板不存在或已删除")
        owner = resolve_execution_owner(int(config.get("created_by") or 0),
                                        int(dashboard.get("workspace_id") or 0))
        assert_refresh_manageable(int(run["dashboard_id"]), owner)
        params = _default_params(dashboard)
        scope = _security_scope_base(int(owner["user_id"]), str(owner.get("role") or ""),
                                     int(owner.get("workspace_id") or 0))
        result = chart_service.refresh_all_charts(
            int(run["dashboard_id"]), params=params,
            user_id=int(owner["user_id"]), workspace_id=int(owner.get("workspace_id") or 0),
            username=owner.get("username") or "", persist_cache=True,
            cache_key=_cache_key(int(run["dashboard_id"]), params),
            cache_scope=scope, refresh_run_id=int(run_id))
        payloads = result.get("charts") or {}
        total = len(payloads)
        failed = sum(1 for item in payloads.values() if not isinstance(item, dict) or item.get("error"))
        succeeded = total - failed
        status = "success" if failed == 0 else ("partial" if succeeded else "failed")
        summary = f"图表刷新 {succeeded}/{total} 成功"
        if failed:
            # 错因必须随计数一起上报：只给“几张失败”让人无从判断是取数坏了还是排队被取消
            reasons = _failure_reasons(payloads)
            summary += f"，{failed} 张失败" + (f"：{reasons}" if reasons else "")
        # 取数成功 ≠ 口径正确：有图存在“数据集声明了入参、看板没给值”时，它正按数据集
        # 自身默认值出数（看着正常其实没筛）。整板刷新在 worker 里跑、浏览器拿不到当次
        # 响应，诊断只能随 data_cache 落库 + 在这里汇总成可见文案（no-silent-degradation）
        unbound_charts = sum(1 for item in payloads.values()
                             if isinstance(item, dict) and item.get("unbound_params"))
        if unbound_charts:
            summary += f"；{unbound_charts} 张图有参数未绑定（正按数据集默认口径出数）"
        _finish_run(int(run_id), status, total=total, succeeded=succeeded, failed=failed,
                    summary=summary,
                    error_code="CHART_FAILED" if failed else "",
                    error_message=("部分图表刷新失败，错因见本次刷新结果摘要" if failed else ""))
        return get_run(int(run_id))
    except Exception as exc:  # noqa: BLE001 - 失败必须落实例，不能静默消失
        logger.exception("看板刷新执行失败 run=%s", run_id)
        _finish_run(int(run_id), "failed", error_code="EXECUTION_FAILED",
                    error_message=_public_error(exc))
        return get_run(int(run_id))


def fail_dispatch(run_id: int, error: BaseException | str) -> bool:
    return _finish_run(int(run_id), "failed", error_code="DISPATCH_FAILED",
                       error_message=_public_error(error))


def cancel_run(run_id: int) -> bool:
    return _finish_run(int(run_id), "cancelled", error_code="CANCELLED",
                       error_message="任务已被停止")


def stop_config(dashboard_id: int) -> int:
    execute_write("UPDATE adh_dashboard_refresh_configs SET is_active=0,version=version+1 WHERE dashboard_id=%s",
                  (int(dashboard_id),))
    rows = execute_query(
        "SELECT id FROM adh_dashboard_refresh_runs WHERE dashboard_id=%s AND status IN ('queued','running')",
        (int(dashboard_id),)) or []
    count = 0
    for row in rows:
        count += int(cancel_run(int(row["id"])))
    return count


def cleanup_stale(timeout_minutes: int = 10) -> int:
    rows = execute_query(
        "SELECT id FROM adh_dashboard_refresh_runs WHERE status IN ('queued','running') "
        "AND lease_expires_at IS NOT NULL AND lease_expires_at<=UTC_TIMESTAMP()") or []
    count = 0
    for row in rows:
        count += int(_finish_run(int(row["id"]), "timeout", error_code="TIMEOUT",
                                 error_message="执行超过租约未完成，已按超时清理"))
    return count


def list_configs_for_monitor() -> list:
    rows = execute_query(
        "SELECT c.*, d.name AS dashboard_name, d.workspace_id, u.username AS owner_name,"
        "(SELECT COUNT(*) FROM adh_dashboard_refresh_runs r WHERE r.dashboard_id=c.dashboard_id "
        " AND r.status IN ('queued','running')) AS active_runs,"
        "(SELECT COUNT(*) FROM adh_dashboard_refresh_runs r WHERE r.dashboard_id=c.dashboard_id "
        " AND r.status IN ('queued','running') AND r.lease_expires_at IS NOT NULL "
        " AND r.lease_expires_at<=UTC_TIMESTAMP()) AS stuck_runs "
        "FROM adh_dashboard_refresh_configs c JOIN adh_dashboards d ON d.id=c.dashboard_id "
        "LEFT JOIN adh_users u ON u.id=c.created_by ORDER BY c.updated_at DESC") or []
    out = []
    for row in rows:
        cfg = _normalize_config(row)
        cfg["name"] = f"看板刷新：{row.get('dashboard_name') or '看板已删除'}"
        cfg["schedule"] = cfg.get("cron_expression") if cfg["schedule_type"] == "cron" else (
            f"每 {cfg.get('interval_seconds')} 秒" if cfg["schedule_type"] == "interval" else "关闭")
        cfg["owner_name"] = row.get("owner_name") or "未知"
        cfg["active_runs"] = int(row.get("active_runs") or 0)
        cfg["stuck_runs"] = int(row.get("stuck_runs") or 0)
        out.append(cfg)
    return out


def _is_data_chart(chart: dict) -> bool:
    """控件与 AS-BOT 设计图不取数、不进整板缓存口径（decorate 与自动刷新同判据）。"""
    chart_type = str(chart.get("chart_type") or "")
    return not (chart_type.startswith("widget_") or (chart.get("config") or {}).get("as_bot_design"))


def _chart_cache_valid(chart: dict, dataset: dict | None, board_key: str,
                       base_scope: str, boundary: datetime) -> tuple[bool, Optional[str]]:
    """单图缓存是否有效（读侧判定唯一口径）→ (valid, cache_at ISO)。

    `decorate_dashboard_payload`（按查看者判新鲜）与「进入失效自动刷新」（按刷新执行
    身份判）共用这一份：两份各写一遍必然漂移，漂移的方向就是「刷新了还是被判失效」。
    """
    import importlib

    dash = importlib.import_module("backend.modules.viz.services.dashboard_service")
    cache_at = chart.get("data_cache_at")
    if hasattr(cache_at, "isoformat"):
        cache_at = cache_at.isoformat()
    chart_scope = _chart_scope(base_scope, chart, dataset)
    expected_key = dash._expected_cache_key(chart, board_key, chart_scope)
    valid = bool(chart.get("data_cache") and cache_at
                 and chart.get("data_cache_key") == expected_key
                 and chart.get("data_cache_scope") == chart_scope)
    try:
        valid = valid and datetime.fromisoformat(str(cache_at).replace("Z", "+00:00")).replace(tzinfo=None) >= boundary
    except (TypeError, ValueError):
        valid = False
    return valid, cache_at


def decorate_dashboard_payload(payload: dict, user_id: int, user_role: str = "",
                               workspace_id: Optional[int] = None) -> None:
    """给详情载荷附加管理能力、刷新配置与缓存 TTL；按查看者剥离越权缓存。"""
    import importlib
    dash = importlib.import_module("backend.modules.viz.services.dashboard_service")
    from backend.modules.viz.services import dataset_service
    from backend.core.role_service import role_service

    dashboard_id = int(payload.get("id") or 0)
    config = get_config(dashboard_id)
    manageable = False
    try:
        assert_refresh_manageable(dashboard_id, {"user_id": user_id, "role": user_role})
        manageable = True
    except (PermissionError, ValueError):
        manageable = False
    dashboard = _dashboard(dashboard_id) or {}
    default_params = _default_params(dashboard)
    board_key = _cache_key(dashboard_id, default_params)
    ttl = int(config.get("cache_ttl_seconds") or DEFAULT_CACHE_TTL)
    boundary = _now() - timedelta(seconds=ttl)
    base_scope = _security_scope_base(int(user_id), str(user_role or ""),
                                      int(workspace_id or dashboard.get("workspace_id") or 0))
    allowed_sources = None
    if not is_admin_role(user_role):
        allowed_sources = {int(v) for v in role_service.get_user_allowed_datasources(
            int(user_id), int(workspace_id or dashboard.get("workspace_id") or 0)) or []}
    stale = False
    has_data_chart = False
    for chart in payload.get("charts") or []:
        if not _is_data_chart(chart):
            continue
        has_data_chart = True
        cached = chart.get("data_cache")
        if not cached:
            chart["cache_stale"] = True
            stale = True
            continue
        accessible = True
        dataset = None
        if not is_admin_role(user_role):
            if chart.get("source_type") == "dataset" and chart.get("source_id"):
                dataset = dataset_service.get_dataset(int(chart["source_id"])) or {}
                accessible = dataset_service.dataset_visible_to(
                    dataset, {"user_id": int(user_id), "role": user_role})
            else:
                source_id = int(dash._get_chart_datasource_id(chart) or 0)
                if source_id > 0:
                    accessible = source_id in (allowed_sources or set())
        if not accessible:
            chart["data_cache"] = None
            chart["cache_access_denied"] = True
            chart["cache_stale"] = True
            stale = True
            continue
        valid, cache_at = _chart_cache_valid(chart, dataset, board_key, base_scope, boundary)
        chart["data_cache_at"] = cache_at
        chart["cache_stale"] = not valid
        chart["cache_expires_at"] = (
            (datetime.fromisoformat(str(cache_at).replace("Z", "+00:00")).replace(tzinfo=None)
             + timedelta(seconds=ttl)).isoformat() if cache_at and valid else None)
        stale = stale or not valid
    payload["refresh_manageable"] = manageable
    payload["refresh_config"] = config if manageable else {
        "schedule_type": config.get("schedule_type"),
        "is_active": bool(config.get("is_active")),
        "cache_ttl_seconds": ttl,
    }
    payload["cache_stale"] = bool(stale or (has_data_chart and not any(
        c.get("data_cache") for c in payload.get("charts") or [])))
    payload["cache_ttl_seconds"] = ttl


class DashboardRefreshService:
    get_config = staticmethod(get_config)
    save_config = staticmethod(save_config)
    toggle_config = staticmethod(toggle_config)
    request_refresh = staticmethod(request_refresh)
    request_stale_refresh = staticmethod(request_stale_refresh)
    claim_scheduled_run = staticmethod(claim_scheduled_run)
    get_run = staticmethod(get_run)
    list_run_chart_caches = staticmethod(list_run_chart_caches)
    list_runs = staticmethod(list_runs)
    execute_run = staticmethod(execute_run)
    cancel_run = staticmethod(cancel_run)
    fail_dispatch = staticmethod(fail_dispatch)
    stop_config = staticmethod(stop_config)
    cleanup_stale = staticmethod(cleanup_stale)
    list_configs_for_monitor = staticmethod(list_configs_for_monitor)
    decorate_dashboard_payload = staticmethod(decorate_dashboard_payload)


dashboard_refresh_service = DashboardRefreshService()
