"""看板刷新服务端化：配置、TTL、单板互斥、异步执行与监控投影。"""
from __future__ import annotations

from datetime import datetime

import pytest

from backend.modules.viz.services import dashboard_refresh_service as svc


@pytest.mark.parametrize("seconds", [5, 10, 31, 86461])
def test_fixed_interval_rejects_removed_or_unknown_slots(seconds):
    with pytest.raises(ValueError):
        svc._validate_config({"schedule_type": "interval", "interval_seconds": seconds})


@pytest.mark.parametrize("seconds", [30, 60, 300, 600, 1800, 3600, 86400, 604800, 2592000])
def test_fixed_interval_accepts_supported_slots(seconds):
    out = svc._validate_config({"schedule_type": "interval", "interval_seconds": seconds})
    assert out["interval_seconds"] == seconds
    assert out["cache_ttl_seconds"] == seconds
    assert out["is_active"] == 1


def test_cron_validation_reuses_platform_parser(monkeypatch):
    calls = []
    monkeypatch.setattr("backend.core.task_runtime.call", lambda name, expr: calls.append((name, expr)))
    out = svc._validate_config({"schedule_type": "cron", "cron_expression": "0 9 * * 1-5"})
    assert out["cron_expression"] == "0 9 * * 1-5"
    assert calls == [("task.parse_cron", "0 9 * * 1-5")]


def test_cache_ttl_has_explicit_bounds():
    with pytest.raises(ValueError):
        svc._validate_config({"schedule_type": "disabled", "cache_ttl_seconds": 5})
    # 上限 180 天：30 天周期的看板要把缓存续到下一次任务刷新，不能被 30 天卡死
    assert svc._validate_config({"schedule_type": "disabled", "cache_ttl_seconds": 180 * 86400})[
        "cache_ttl_seconds"] == 15552000
    with pytest.raises(ValueError):
        svc._validate_config({"schedule_type": "disabled", "cache_ttl_seconds": 180 * 86400 + 1})


def test_default_params_must_include_page_params():
    """整板刷新下发的参数必须与页面口径同源：`filters.pageParams` 不能丢。

    缺陷回归锁（2026-12-07）：只看 `params` 列时，App 单应用看板的 app_code（住在
    filters.pageParams）整批丢失 → 数据集正文按自身默认值出数，23 张图全 0，
    而 run 仍报 23/23 成功（取数确实成功，错的是下发口径）。
    """
    out = svc._default_params({
        "params": [{"name": "site", "default": "cn"}],
        "filters": {"pageParams": [
            {"name": "app_code", "default": "ASSCANPRO", "readonly": True},
            # 同名时页面参数优先，与前端 `{...paramValues, ...pageParamValues}` 同序
            {"name": "site", "default": "global"},
        ]},
    })
    assert out["app_code"] == "ASSCANPRO"
    assert out["site"] == "global"


def test_default_params_reads_json_text_columns_and_survives_dirty_values():
    """pymysql 把 params/filters 回读成 JSON 字符串：两种形态都要解析出页面参数。"""
    out = svc._default_params({
        "params": '[{"name": "site", "default": "cn"}]',
        "filters": '{"pageParams": [{"name": "app_code", "default": "ASSCANPRO"}]}',
    })
    assert out == {"site": "cn", "app_code": "ASSCANPRO"}
    # 脏值不得让整板刷新崩在取参这一步（也不得编出参数来）
    assert svc._default_params({"params": "not-json", "filters": "{"}) == {}


def test_paging_extra_carries_param_diagnostics_into_cache():
    """参数落地诊断必须随首屏缓存落库。

    整板刷新在 worker 里跑、浏览器拿不到当次响应，只能从 data_cache 读回“哪些入参没给值
    （正按数据集默认口径出数）”；不落库就是静默按默认值出数（no-silent-degradation）。
    """
    # 包里导出的 `dashboard_service` 是**实例**，模块级私有函数要按模块路径取
    # （与 `dashboard_refresh_service` 同一类坑：测实例会 AttributeError）
    import importlib

    ds = importlib.import_module("backend.modules.viz.services.dashboard_service")

    out = ds._paging_extra({
        "columns": [], "rows": [], "total": 12,
        "unbound_params": [{"key": "app_code", "label": "应用编码"}],
        "param_notes": ["「站点」按站点代码原样下发"],
        "default_window": {"days": 7},
    })
    assert out["unbound_params"] == [{"key": "app_code", "label": "应用编码"}]
    assert out["param_notes"] == ["「站点」按站点代码原样下发"]
    assert out["default_window"] == {"days": 7}
    # 没有诊断时不写空键：免得把“没有未绑定参数”写成空数组让前端误判
    assert "unbound_params" not in ds._paging_extra({"columns": [], "rows": []})

def test_request_refresh_forces_refresh_even_when_cache_is_fresh(monkeypatch):
    """手动「刷新数据」= 强制重查：缓存再新鲜也要派发（2026-12-11 用户拍板）。

    旧口径 TTL 内直接回 cache_hit 不派发，用户看到的是「点了没反应、还是旧数据」。
    """
    run = {"id": 8, "status": "queued", "requested_by": 1}
    monkeypatch.setattr(svc, "assert_manual_refresh_allowed", lambda *_: None)
    monkeypatch.setattr(svc, "_ensure_config", lambda *_: {"cache_ttl_seconds": 60, "version": 1})
    monkeypatch.setattr(svc, "_active_run", lambda *_: None)
    monkeypatch.setattr(svc, "_create_run", lambda *_: run)
    dispatched = []
    monkeypatch.setattr(svc, "_dispatch", lambda item: dispatched.append(item))
    out = svc.request_refresh(10, {"user_id": 1, "role": "admin"})
    assert out["run_id"] == 8 and out["cache_hit"] is False
    assert dispatched == [run]


def test_request_refresh_deduplicates_existing_active_run(monkeypatch):
    active = {"id": 7, "status": "running", "requested_by": 2}
    monkeypatch.setattr(svc, "assert_manual_refresh_allowed", lambda *_: None)
    monkeypatch.setattr(svc, "_ensure_config", lambda *_: {"cache_ttl_seconds": 60})
    monkeypatch.setattr(svc, "_active_run", lambda *_: active)
    dispatched = []
    monkeypatch.setattr(svc, "_dispatch", lambda run: dispatched.append(run))
    out = svc.request_refresh(10, {"user_id": 1, "role": "admin"})
    assert out["run_id"] == 7 and out["deduplicated"] is True
    assert dispatched == []


def test_request_refresh_creates_and_dispatches_once(monkeypatch):
    run = {"id": 8, "status": "queued", "requested_by": 1}
    monkeypatch.setattr(svc, "assert_manual_refresh_allowed", lambda *_: None)
    monkeypatch.setattr(svc, "_ensure_config", lambda *_: {"cache_ttl_seconds": 60, "version": 1})
    monkeypatch.setattr(svc, "_active_run", lambda *_: None)
    monkeypatch.setattr(svc, "_create_run", lambda *_: run)
    dispatched = []
    monkeypatch.setattr(svc, "_dispatch", lambda item: dispatched.append(item))
    out = svc.request_refresh(10, {"user_id": 1, "role": "admin"})
    assert out["run_id"] == 8 and out["deduplicated"] is False
    assert dispatched == [run]


def test_claim_scheduled_run_skips_when_board_is_busy(monkeypatch):
    monkeypatch.setattr(svc, "execute_query", lambda *a, **k: {"dashboard_id": 10, "version": 1})
    monkeypatch.setattr(svc, "_active_run", lambda *_: {"id": 1, "status": "running"})
    assert svc.claim_scheduled_run(10, "cron-key", "cron") is None


class _Cursor:
    def __init__(self):
        self.rowcount = 1

    def execute(self, *args):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _Conn:
    def cursor(self):
        return _Cursor()

    def commit(self):
        return None

    def close(self):
        return None


def test_execute_run_records_partial_and_never_claims_success(monkeypatch):
    run = {"id": 3, "dashboard_id": 10, "status": "queued"}
    monkeypatch.setattr(svc, "get_run", lambda *a, **k: run)
    monkeypatch.setattr(svc, "get_metadata_conn", lambda: _Conn())
    monkeypatch.setattr(svc, "_dashboard", lambda *_: {"id": 10, "workspace_id": 1, "params": []})
    monkeypatch.setattr(svc, "get_config", lambda *_: {"created_by": 1})
    monkeypatch.setattr(svc, "resolve_execution_owner", lambda *_: {"user_id": 1, "username": "u", "workspace_id": 1})
    monkeypatch.setattr(svc, "assert_refresh_manageable", lambda *_: None)
    monkeypatch.setattr(svc, "_security_scope_base", lambda *_: "scope")
    from backend.modules.viz.services.dashboard_service import chart_service
    monkeypatch.setattr(chart_service, "refresh_all_charts",
                        lambda *a, **k: {"charts": {1: {"rows": []}, 2: {"error": "失败"}}})
    finished = []
    monkeypatch.setattr(svc, "_finish_run", lambda *a, **k: finished.append((a, k)) or True)
    svc.execute_run(3, "worker-1")
    args, kwargs = finished[0]
    assert args[1] == "partial"
    assert kwargs["succeeded"] == 1 and kwargs["failed"] == 1
    # 错因必须随计数上报（线上无 SSH 时 result_summary 是唯一载体），且不得再许诺“卡片里看”
    assert kwargs["summary"].endswith("1 张失败：失败×1")
    assert "卡片" not in kwargs["error_message"]


def test_failure_reasons_merge_counts_and_strip_leaks():
    """逐图错因汇总：同类合并计数、最多 3 类、带连接信息的行必须被剔掉。"""
    payloads = {
        1: {"error": "看板取数排队超过 60 秒仍未轮到"},
        2: {"error": "看板取数排队超过 60 秒仍未轮到"},
        3: {"error": "数据集不存在 host=10.0.0.9 password=x"},
        4: {"rows": []},
    }
    out = svc._failure_reasons(payloads)
    assert "看板取数排队超过 60 秒仍未轮到×2" in out
    assert "10.0.0.9" not in out and "password" not in out, "脱敏行不得进对外文案"
    assert svc._failure_reasons({1: {"rows": []}}) == ""


class _ChartCursor:
    """只认 refresh_all_charts 的那一条 SELECT，其余语句回空。"""

    def __init__(self, rows):
        self._rows = rows
        self.rowcount = 1
        self._result = []

    def execute(self, sql, params=None):
        self._result = self._rows if "FROM adh_charts" in str(sql) else []
        return None

    def fetchall(self):
        return self._result

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _ChartConn:
    def __init__(self, rows):
        self._rows = rows

    def cursor(self):
        return _ChartCursor(self._rows)

    def commit(self):
        return None

    def close(self):
        return None


def test_board_refresh_uses_batch_queue_budget(monkeypatch):
    """整板刷新（带 refresh_run_id）必须走批处理排队预算，不沿用交互式 60s。

    2026-12-15 线上 App·ScanPro（23 图）取证：失败集合恒为按 id 排序的后缀，
    而这几张逐张重查 1~13s 全部成功——4 路通道 + 60s 交互预算把批处理尾部掐死了。
    """
    from concurrent.futures import Future

    import backend.core.viz_query_pool as pool
    import importlib
    dash = importlib.import_module("backend.modules.viz.services.dashboard_service")

    charts = [{"id": 1, "name": "a", "chart_type": "bar", "dashboard_id": 10, "workspace_id": 1,
               "source_type": "dataset", "source_id": 9, "semantic_query": None,
               "query_source": "raw_sql", "sql_query": None, "config": "{}", "data_cache": None}]
    monkeypatch.setenv("VIZ_BOARD_REFRESH_QUEUE_WAIT_SEC", "473")
    monkeypatch.setattr(dash, "check_dashboard_visible", lambda *a, **k: True)
    monkeypatch.setattr(dash, "get_metadata_conn", lambda: _ChartConn(charts))
    monkeypatch.setattr(dash, "execute_query", lambda *a, **k: {"id": 5})
    monkeypatch.setattr(dash, "_invalidate_dashboard_payload", lambda *a, **k: None)
    monkeypatch.setattr(dash.ChartService, "_refresh_by_channel",
                        lambda *a, **k: {"columns": [], "rows": []})

    seen = []

    def fake_submit(fn, *args, wait_budget=None, **kwargs):
        seen.append(wait_budget)
        fut = Future()
        fut.set_result(fn(*args, **kwargs))
        return fut

    monkeypatch.setattr(pool, "submit", fake_submit)
    dash.chart_service.refresh_all_charts(10, user_id=1, refresh_run_id=5)
    assert seen == [473.0], "批处理必须拿到自己的排队预算"

    seen.clear()
    dash.chart_service.refresh_all_charts(10, user_id=1)
    assert seen == [None], "单图交互式重查仍走交互式预算（不被批处理放宽）"


def test_decorate_payload_strips_cache_without_dataset_access(monkeypatch):
    payload = {"id": 10, "workspace_id": 1, "charts": [{
        "id": 1, "chart_type": "bar", "source_type": "dataset", "source_id": 9,
        "data_cache": {"columns": ["x"], "rows": [{"x": 1}]},
        "data_cache_at": datetime.now(), "data_cache_key": "expected",
    }]}
    monkeypatch.setattr(svc, "get_config", lambda *_: {"cache_ttl_seconds": 60})
    monkeypatch.setattr(svc, "assert_refresh_manageable", lambda *_: None)
    monkeypatch.setattr(svc, "_dashboard", lambda *_: {"workspace_id": 1, "params": []})
    monkeypatch.setattr(svc, "_cache_key", lambda *_: "expected")
    monkeypatch.setattr(svc, "_security_scope_base", lambda *_: "scope")
    import importlib
    dash_module = importlib.import_module("backend.modules.viz.services.dashboard_service")
    monkeypatch.setattr(dash_module, "_expected_cache_key", lambda *_: "expected")
    monkeypatch.setattr("backend.core.role_service.role_service.get_user_allowed_datasources", lambda *_: [])
    monkeypatch.setattr("backend.modules.viz.services.dataset_service.get_dataset", lambda *_: {"id": 9, "owner_id": 2, "visibility": "workspace"})
    monkeypatch.setattr("backend.modules.viz.services.dataset_service.dataset_visible_to", lambda *_: False)
    svc.decorate_dashboard_payload(payload, 1, "viewer", 1)
    assert payload["charts"][0]["data_cache"] is None
    assert payload["charts"][0]["cache_access_denied"] is True


def test_claim_scheduled_run_always_claims_when_cache_is_fresh(monkeypatch):
    """定时任务到点必跑：TTL 内也不跳过（2026-12-11 用户拍板）。

    旧口径下 TTL ≥ 周期时定时任务必然被跳过（缓存正是上一次任务跑完写的，
    boundary 恰为上一 tick），用户看到的是「配了刷新任务、数据永远不更新」。
    """
    monkeypatch.setattr(svc, "execute_query", lambda *a, **k: {"dashboard_id": 10, "version": 1, "created_by": 1})
    monkeypatch.setattr(svc, "_active_run", lambda *_: None)
    monkeypatch.setattr(svc, "_dashboard", lambda *_: {"id": 10, "workspace_id": 0, "params": []})
    run = {"id": 21, "status": "queued"}
    monkeypatch.setattr(svc, "_create_run", lambda *_: run)
    assert svc.claim_scheduled_run(10, "cron-key", "cron") is run


def test_claim_scheduled_run_skips_when_board_deleted(monkeypatch):
    monkeypatch.setattr(svc, "execute_query", lambda *a, **k: {"dashboard_id": 10, "version": 1, "created_by": 1})
    monkeypatch.setattr(svc, "_active_run", lambda *_: None)
    monkeypatch.setattr(svc, "_dashboard", lambda *_: None)
    assert svc.claim_scheduled_run(10, "cron-key", "cron") is None


def test_cancelled_run_fences_cache_write(monkeypatch):
    import importlib
    dash = importlib.import_module("backend.modules.viz.services.dashboard_service")

    class CancelledCursor:
        rowcount = 0
        def execute(self, *args):
            return None
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    class CancelledConn:
        def cursor(self):
            return CancelledCursor()
        def commit(self):
            return None
        def close(self):
            return None

    monkeypatch.setattr(dash, "get_metadata_conn", lambda: CancelledConn())
    with pytest.raises(dash.ChartRefreshCancelled):
        dash._write_chart_cache({"id": 1, "name": "图", "chart_type": "bar", "config": {}},
                                ["x"], [{"x": 1}], cache_key="board", cache_scope="scope",
                                refresh_run_id=9)


def test_security_scope_changes_with_role_policy(monkeypatch):
    monkeypatch.setattr("backend.core.role_service.role_service.get_user_roles",
                        lambda *_: [{"id": 1}])
    rows = [{"kind": "perm", "a": "dashboard:read", "b": "", "c": ""}]
    monkeypatch.setattr(svc, "execute_query", lambda *a, **k: rows)
    first = svc._security_scope_base(1, "viewer", 1)
    rows[0]["a"] = "dashboard:manage"
    second = svc._security_scope_base(1, "viewer", 1)
    assert first != second


def test_dashboard_task_accepts_beat_trigger_kwarg():
    import inspect
    from backend.modules.flow.tasks.dashboard_tasks import refresh_dashboard
    assert "trigger_type" in inspect.signature(refresh_dashboard.run).parameters


def test_beat_schedule_contains_dashboard_refresh(monkeypatch):
    from backend.modules.flow.tasks import beat_schedule as beat
    from backend.modules.flow.services.scheduled_task_service import scheduled_task_service
    from backend.modules.flow.dag.dag_service import dag_service

    monkeypatch.setattr(scheduled_task_service, "list_active_tasks", lambda: [])
    monkeypatch.setattr(dag_service, "list_active_scheduled", lambda: [])
    monkeypatch.setattr("backend.common.db.execute_query", lambda *a, **k: [])

    def fake_call(name, *args):
        if name == "dashboard_refresh.configs":
            return [{"dashboard_id": 10, "is_active": True, "schedule_type": "cron",
                     "cron_expression": "0 9 * * *", "timezone": "Asia/Shanghai"}]
        return []

    monkeypatch.setattr("backend.core.task_runtime.call", fake_call)
    schedule = beat.build_beat_schedule()
    entry = schedule["dashboard_refresh_10"]
    assert entry["task"] == "backend.modules.flow.tasks.dashboard_tasks.refresh_dashboard"
    assert entry["options"]["queue"] == "dashboard_refresh"
    assert isinstance(entry["schedule"], beat.WallClockCrontab)


def test_detail_payload_exposes_latest_data_cache_time(monkeypatch):
    """页头「更新于」取各图 data_cache_at 最新值：刷新只重查数据，不动看板 updated_at。"""
    import importlib

    # `services` 包把 dashboard_service 导出成了实例，取模块必须走 importlib
    ds = importlib.import_module("backend.modules.viz.services.dashboard_service")

    class _Cursor:
        def __init__(self):
            self._n = 0

        def execute(self, *args, **kwargs):
            self._n += 1

        def fetchone(self):
            return {
                "id": 10, "name": "板", "description": "", "layout": "[]", "filters": "{}",
                "params": "[]", "tags": "[]", "status": "enabled", "i18n": "{}",
                "owner_id": 1, "workspace_id": 0, "is_public": 1, "is_default": 0,
                "carousel_interval": 0,
                "created_at": datetime(2026, 11, 1, 9, 0, 0),
                "updated_at": datetime(2026, 11, 1, 10, 0, 0),  # 配置时间早于数据缓存
            }

        def fetchall(self):
            return [
                {"id": 1, "name": "趋势", "chart_type": "line", "config": "{}",
                 "position": "{}", "data_cache_at": datetime(2026, 12, 7, 3, 0, 0)},
                {"id": 2, "name": "明细", "chart_type": "table_value", "config": "{}",
                 "position": "{}", "data_cache_at": datetime(2026, 12, 7, 5, 30, 0)},
                {"id": 3, "name": "控件", "chart_type": "widget_text", "config": "{}",
                 "position": "{}", "data_cache_at": None},
            ]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def close(self):
            return None

    monkeypatch.setattr(ds, "get_metadata_conn", lambda: _Conn())
    payload = ds.DashboardService()._fetch_dashboard_payload(10)
    assert payload["data_updated_at"] == "2026-12-07T05:30:00"
    assert payload["updated_at"] == "2026-11-01T10:00:00"  # 配置时间不得被当成数据时间


def test_chart_cache_write_invalidates_detail_payload(monkeypatch):
    """刷新写 data_cache 后详情载荷必须同批失效，否则「更新于」与图面 120s 内仍是旧值。"""
    import importlib

    ds = importlib.import_module("backend.modules.viz.services.dashboard_service")

    invalidated = []
    monkeypatch.setattr(ds, "_invalidate_dashboard_payload",
                        lambda dashboard_id=None, **kw: invalidated.append((dashboard_id, kw.get("structural"))))
    conns = []

    class _Cursor:
        rowcount = 1

        def execute(self, *args):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def commit(self):
            return None

        def close(self):
            return None

    monkeypatch.setattr(ds, "get_metadata_conn", lambda: (conns.append(1), _Conn())[1])
    ds._write_chart_cache({"id": 11, "dashboard_id": 10, "name": "图",
                           "chart_type": "table_value", "config": "{}"},
                          ["c"], [{"c": 1}])
    assert invalidated == [(10, False)]


def test_run_chart_caches_only_returns_charts_written_after_run_start(monkeypatch):
    """渐进式刷新：只回本实例启动后写过缓存的图，since 之后的不重复下发正文。

    必须走 **API 实际调用的那个实例**（`dashboard_refresh_service`）：模块级函数
    忘了挂到 `DashboardRefreshService` 上时接口直接 500，而只测模块函数的用例照样绿
    （2026-12-07 线上就是这么漏的，表现为“刷新还是一起蹦出来”）。
    """
    import importlib

    drs = importlib.import_module("backend.modules.viz.services.dashboard_refresh_service")
    svc = drs.dashboard_refresh_service  # 与 api/dashboard.py 用的是同一个对象

    # 函数体里 get_run/execute_query 读的是模块全局；调用必须经实例（接线在实例上）
    monkeypatch.setattr(drs, "get_run",
                        lambda run_id, dashboard_id=None, user=None, **kw:
                        {"id": run_id, "status": "running", "started_at": "2026-12-07T06:21:00"})
    captured = {}

    def fake_execute_query(sql, params=(), **kwargs):
        captured["sql"] = sql
        captured["params"] = list(params)
        return [
            {"id": 3, "data_cache": '{"columns":["a"],"rows":[[1]]}',
             "data_cache_at": datetime(2026, 12, 7, 6, 21, 30)},
            {"id": 4, "data_cache": '{"columns":["b"],"rows":[[2]]}',
             "data_cache_at": datetime(2026, 12, 7, 6, 22, 1)},
        ]

    monkeypatch.setattr(drs, "execute_query", fake_execute_query)
    out = svc.list_run_chart_caches(9, 10, {"user_id": 1, "role": "admin"},
                                    since="2026-12-07T06:21:30")

    assert out["run_id"] == 9 and out["status"] == "running"
    assert [c["id"] for c in out["charts"]] == [3, 4]
    assert out["charts"][0]["data_cache_at"] == "2026-12-07T06:21:30"
    # 只认“本次实例启动后写入”的缓存：否则会把上一次刷新的旧图当成进度下发
    assert "c.data_cache_at >= r.started_at" in captured["sql"]
    # 'T' 分隔必须转空格，不能靠 MySQL 兼容写法
    assert captured["params"] == [9, 10, "2026-12-07 06:21:30"]


def test_run_chart_caches_open_to_viewers(monkeypatch):
    """进度端点与看板详情同一把门（可见即可看）：自动刷新对所有可见者发起。

    回归锁（2026-12-11）：一度只有管理者能看逐图进度，查看者的自动刷新退化成
    “整板跑完才一起更新”；必须走 `viewer_ok`（看板可见性）而不是管理门。
    """
    import importlib

    drs = importlib.import_module("backend.modules.viz.services.dashboard_refresh_service")
    svc = drs.dashboard_refresh_service
    captured = {}

    def fake_get_run(run_id, dashboard_id=None, user=None, **kw):
        captured.update(kw)
        return {"id": run_id, "status": "running", "started_at": "2026-12-07T06:21:00"}

    monkeypatch.setattr(drs, "get_run", fake_get_run)
    monkeypatch.setattr(drs, "execute_query", lambda *a, **k: [])
    svc.list_run_chart_caches(9, 10, {"user_id": 3, "role": "viewer"})
    assert captured.get("viewer_ok") is True


def test_run_chart_caches_rejects_unknown_run(monkeypatch):
    import importlib

    import pytest

    drs = importlib.import_module("backend.modules.viz.services.dashboard_refresh_service")
    svc = drs.dashboard_refresh_service
    monkeypatch.setattr(drs, "get_run", lambda *a, **kw: None)
    with pytest.raises(ValueError):
        svc.list_run_chart_caches(99, 10, {"user_id": 1, "role": "admin"})


def test_api_only_calls_exported_refresh_service_methods():
    """API 里 `dashboard_refresh_service.xxx(...)` 的每个 xxx 都必须在实例上可调用。

    漏挂 `staticmethod` = 接口 500；前端“提前可见”分支一旦静默吞错，用户只会看到
    “刷新没反应 / 还是一起蹦出来”，查不到真因 —— 所以把这条接线锁成用例。
    """
    import inspect
    import re

    from backend.modules.viz.api import dashboard as dash_api
    from backend.modules.viz.services.dashboard_refresh_service import dashboard_refresh_service

    names = set(re.findall(r"dashboard_refresh_service\.(\w+)", inspect.getsource(dash_api)))
    assert "list_run_chart_caches" in names, "渐进式端点没有走 service 实例"
    missing = sorted(n for n in names
                     if not callable(getattr(dashboard_refresh_service, n, None)))
    assert not missing, f"API 调用了实例上不存在/不可调用的方法: {missing}"


def test_user_temp_query_never_persists_chart_cache():
    """参数栏/控件上的「查询」是用户临时查询：单图 refresh 两条端点都不得写 data_cache。

    写了就会把「更新于」（= max(data_cache_at)）与首屏缓存挪到临时参数口径上，
    用户的临时查询被当成看板数据的新鲜度（2026-12-07 用户拍板）。
    """
    import inspect

    from backend.modules.viz.api import chart as chart_api
    from backend.modules.viz.api import dashboard as dash_api

    assert "persist_cache=False" in inspect.getsource(dash_api.refresh_chart_endpoint)
    assert "persist_cache=False" in inspect.getsource(chart_api.refresh_chart)


def test_manual_refresh_follows_role_permission_code(monkeypatch):
    """手动整板刷新由**角色权限码**裁决，不在代码里写死角色名（2026-12-11 用户拍板）。

    服务层判定与 HTTP 中间件同源（`check_api_permission`）：当前覆盖该路由的码是
    `dashboard:manage`，所以持码角色（admin 旁路、analyst 等）都能刷，只读角色回 403；
    角色页勾选即生效，代码里不得再出现「仅 admin」这类角色名白名单。
    """
    import backend.common.api_permission as api_perm

    monkeypatch.setattr(api_perm, "check_api_permission",
                        lambda role, method, path: role == "analyst" and method == "POST"
                        and path.endswith("/refresh"))
    monkeypatch.setattr(svc, "assert_board_visible", lambda *_: None)

    svc.assert_manual_refresh_allowed(10, {"user_id": 2, "role": "analyst"})
    with pytest.raises(PermissionError):
        svc.assert_manual_refresh_allowed(10, {"user_id": 3, "role": "viewer"})
    with pytest.raises(PermissionError):
        svc.assert_manual_refresh_allowed(10, {"user_id": 0, "role": ""})


def test_manual_refresh_requires_visible_board(monkeypatch):
    """持码也必须看得见这块板：看不见的板不得触发共享缓存刷新（fail-closed）。"""
    import backend.common.api_permission as api_perm

    def _invisible(*_):
        raise ValueError("看板不存在")

    monkeypatch.setattr(api_perm, "check_api_permission", lambda *a, **k: True)
    monkeypatch.setattr(svc, "assert_board_visible", _invisible)
    with pytest.raises(ValueError):
        svc.assert_manual_refresh_allowed(10, {"user_id": 2, "role": "analyst"})


def _stale_env(monkeypatch, *, stale=None, config_row="default", active=None, created=None):
    """进入失效自动刷新的公共桩：只桩外部依赖，判定与派发逻辑走真码。"""
    dispatched = []
    monkeypatch.setattr(svc, "assert_board_visible", lambda *_: None)
    monkeypatch.setattr(svc, "_dashboard", lambda *_: {"id": 10, "workspace_id": 1, "params": []})
    row = None if config_row is None else {
        "dashboard_id": 10, "is_active": 1, "cache_ttl_seconds": 60, "created_by": 1}
    monkeypatch.setattr(svc, "execute_query", lambda *a, **k: row)
    if stale is not None:
        monkeypatch.setattr(svc, "_stale_under_execution_owner", lambda *_: stale)
    monkeypatch.setattr(svc, "_active_run", lambda *_: active)
    if created is not None:
        monkeypatch.setattr(svc, "_create_run", created)
    monkeypatch.setattr(svc, "_dispatch", lambda item: dispatched.append(item))
    return dispatched


def test_request_stale_refresh_dispatches_once_when_cache_is_stale(monkeypatch):
    """进入看板发现缓存失效 → 系统触发一次整板刷新（可见即可用，不需要管理权限）。"""
    dispatched = _stale_env(
        monkeypatch, stale=True,
        created=lambda *a, **k: {"id": 12, "status": "queued", "run_key": a[3]})
    out = svc.request_stale_refresh(10, {"user_id": 3, "role": "viewer"})
    assert out["run_id"] == 12 and out["deduplicated"] is False
    assert len(dispatched) == 1


def test_request_stale_refresh_skips_when_cache_is_fresh(monkeypatch):
    """缓存没失效就不派发：否则每次进入看板都白刷一整板。"""
    dispatched = _stale_env(monkeypatch, stale=False)
    out = svc.request_stale_refresh(10, {"user_id": 3, "role": "viewer"})
    assert out["status"] == "cache_hit" and out["run_id"] is None
    assert dispatched == []


def test_request_stale_refresh_reports_not_configured(monkeypatch):
    """没启用自动刷新的看板不派发（也不假装成功）：回 `not_configured` 供前端识别。"""
    dispatched = _stale_env(monkeypatch, config_row=None)
    out = svc.request_stale_refresh(10, {"user_id": 3, "role": "viewer"})
    assert out["status"] == "not_configured" and out["run_id"] is None
    assert dispatched == []


def test_request_stale_refresh_reuses_active_run(monkeypatch):
    """已有实例在跑：复用它，绝不重复派发。"""
    dispatched = _stale_env(monkeypatch, stale=True,
                            active={"id": 7, "status": "running"})
    out = svc.request_stale_refresh(10, {"user_id": 3, "role": "viewer"})
    assert out["run_id"] == 7 and out["deduplicated"] is True
    assert dispatched == []


def test_request_stale_refresh_reuses_run_created_by_concurrent_trigger(monkeypatch):
    """并发进入：`_create_run` 抢到的是别人建好的实例时同样复用，不重复派发。"""
    dispatched = _stale_env(
        monkeypatch, stale=True,
        created=lambda *a, **k: {"id": 13, "status": "queued", "run_key": "别人的 run_key"})
    out = svc.request_stale_refresh(10, {"user_id": 3, "role": "viewer"})
    assert out["run_id"] == 13 and out["deduplicated"] is True
    assert dispatched == []


def test_request_stale_refresh_requires_board_visibility(monkeypatch):
    """看不见的板一律按「不存在」回（与 GET 详情同一把门，fail-closed）。"""
    import importlib

    ds = importlib.import_module("backend.modules.viz.services.dashboard_service")
    monkeypatch.setattr(ds, "check_dashboard_visible", lambda *a, **k: False)
    with pytest.raises(ValueError):
        svc.request_stale_refresh(10, {"user_id": 3, "role": "viewer"})


def test_stale_under_execution_owner_uses_write_side_scope(monkeypatch):
    """判失效必须按**写侧**口径（base scope），不按查看者、也不按 private 数据集。

    整板刷新按配置创建者身份执行并写 `data_cache_scope = base`；若按读侧口径判，
    作用域不同的查看者 / 私有数据集的图会被永久判失效，每次进入都白刷一整板。
    """
    import importlib

    ds = importlib.import_module("backend.modules.viz.services.dashboard_service")
    monkeypatch.setattr(ds.dashboard_service, "_fetch_dashboard_payload",
                        lambda *_: {"id": 10, "charts": [
                            {"id": 1, "chart_type": "bar", "source_type": "dataset", "source_id": 9},
                            {"id": 2, "chart_type": "widget_text"},
                        ]})
    monkeypatch.setattr(svc, "resolve_execution_owner",
                        lambda *_: {"user_id": 1, "role": "admin", "workspace_id": 1})
    monkeypatch.setattr(svc, "_security_scope_base", lambda *_: "base")
    monkeypatch.setattr(svc, "_cache_key", lambda *_: "board")
    monkeypatch.setattr(svc, "_default_params", lambda *_: {})
    captured = {}

    def fake_valid(chart, dataset, board_key, base_scope, boundary):
        captured.setdefault("charts", []).append(chart["id"])
        captured["dataset"] = dataset
        captured["base_scope"] = base_scope
        return True, None

    monkeypatch.setattr(svc, "_chart_cache_valid", fake_valid)
    stale = svc._stale_under_execution_owner(
        10, {"id": 10, "workspace_id": 1}, {"created_by": 1, "cache_ttl_seconds": 60})
    assert stale is False
    assert captured["charts"] == [1]  # 控件不进整板缓存口径
    assert captured["dataset"] is None and captured["base_scope"] == "base"


def test_stale_under_execution_owner_flags_board_without_any_cache(monkeypatch):
    """连缓存都没有的板算失效：进入就该刷一次，而不是把空图当成「数据没变」。"""
    import importlib

    ds = importlib.import_module("backend.modules.viz.services.dashboard_service")
    monkeypatch.setattr(ds.dashboard_service, "_fetch_dashboard_payload",
                        lambda *_: {"id": 10, "charts": [{"id": 1, "chart_type": "bar"}]})
    monkeypatch.setattr(svc, "resolve_execution_owner",
                        lambda *_: {"user_id": 1, "role": "admin", "workspace_id": 1})
    monkeypatch.setattr(svc, "_security_scope_base", lambda *_: "base")
    monkeypatch.setattr(svc, "_cache_key", lambda *_: "board")
    monkeypatch.setattr(svc, "_default_params", lambda *_: {})
    assert svc._stale_under_execution_owner(
        10, {"id": 10, "workspace_id": 1}, {"created_by": 1, "cache_ttl_seconds": 60}) is True


def test_get_run_viewer_ok_strips_internal_fields(monkeypatch):
    """查看者只看得到状态与成败原因：worker/租约/发起人等内部字段不下发。"""
    row = {"id": 5, "dashboard_id": 10, "run_key": "dashboard:10:auto_stale:x",
           "trigger_type": "auto_stale", "requested_by": 1, "status": "running",
           "queued_at": datetime(2026, 12, 11, 1, 0, 0),
           "started_at": datetime(2026, 12, 11, 1, 0, 5), "finished_at": None,
           "worker_id": "celery@host-1",
           "lease_expires_at": datetime(2026, 12, 11, 1, 10, 0), "active_key": "10",
           "total_charts": 3, "succeeded_charts": 1, "failed_charts": 0,
           "result_summary": "", "error_code": "", "error_message": ""}
    monkeypatch.setattr(svc, "assert_board_visible", lambda *_: None)
    monkeypatch.setattr(svc, "execute_query", lambda *a, **k: row)
    out = svc.get_run(5, 10, {"user_id": 3, "role": "viewer"}, viewer_ok=True)
    assert out["status"] == "running" and out["succeeded_charts"] == 1
    for leaked in ("worker_id", "lease_expires_at", "active_key", "requested_by", "run_key"):
        assert leaked not in out, f"查看者口径泄露内部字段 {leaked}"


def test_get_run_keeps_manager_gate_by_default(monkeypatch):
    """默认口径不变：管理面（`/charts` 渐进式进度等）仍走管理权限门。"""
    called = []
    monkeypatch.setattr(svc, "assert_refresh_manageable", lambda *a: called.append(a))
    monkeypatch.setattr(svc, "execute_query", lambda *a, **k: {"id": 5, "status": "success"})
    out = svc.get_run(5, 10, {"user_id": 1, "role": "admin"})
    assert called and out["status"] == "success"
