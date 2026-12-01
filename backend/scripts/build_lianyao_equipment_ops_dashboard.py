#!/usr/bin/env python3
"""联耀：设备运营域（影子快照/报警/售后工单）—— 语义数据集 + 中国站运营看板。

## 由来

2026-11-28 B组+C组本体落地后（build_lianyao_equipment_domain_ontology.py，
10 对象 + 39 指标 + 39 维度），新对象的口径在看板上零覆盖——《设备台账分析》
12 张卡全部钉在 equipment 台账本身。用户拍板：台账/运营分板，新建
《设备运营分析 · 中国站》，首批只做快表三主题（工单 19k 行 / 报警 2.7M 行 /
影子快照 6.8 万行）；超大明细表（口扫作业/操作事件/权限同步）暂缓，
待带时间窗或物化方案再上（避免全表聚合超时把卡片打成"取数未完成"）。

## 口径纪律

- 卡片 measures/dimensions 一律引用字典权威名（adh_metrics.name / adh_dimensions.name），
  不在前端/脚本另起别名；对象由每卡 `obj` 字段声明（区别于台账脚本的 object 硬编码）。
- 报警趋势走 time_window='30d'（滚动 30 天，planner render_time_window）压大表扫描；
  工单月度趋势走 time_range='this_year'（日历区间，TimeRange 枚举）。
- 影子在线口径（实时在线设备数 #324 等）来自本体对象 device_realtime_status，
  与台账板「在线设备数」（影子表治理 SQL 数据集）同表同语义，两板并存不冲突；
  本板不再写裸 SQL。

## 写入通道（全部服务层，不裸 INSERT）

- 数据集：`dataset_service.create_dataset / update_dataset`（语义意图定义）；
- 看板/图表：`dashboard_service.create_dashboard` + `chart_service.create_chart /
  update_chart`（图卡禁止自带 SQL，口径钉在数据集；执行源业务名 prd-cn 钉定）。
- 权限：owner=管理员、workspace 0、status enabled，与台账板同口径（先只 admin 可见）。

## 用法

    venv/bin/python -m backend.scripts.build_lianyao_equipment_ops_dashboard            # dry-run
    venv/bin/python -m backend.scripts.build_lianyao_equipment_ops_dashboard --apply    # 真写

## 幂等 / 边界

- 数据集/看板按 name 判存在，图表按 dashboard_id + name 判存在（对齐更新，不重插）；
- 前置校验：每卡 obj 必须有 prd-cn active 绑定、measures/dimensions 必须在字典且
  bound_object_key=obj 且 is_active=1 —— 校验不过直接 fail-loud，不落半套卡；
- --apply 收尾逐图 `chart_service.refresh_chart`（治理口真取数）核验：
  零行/失败显式列名，不静默当成功。
"""

from __future__ import annotations

import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

OWNER_ID = 1778154925
IDENTITY = {"user_id": OWNER_ID, "username": "admin", "role": "admin", "workspace_id": 0}

BASE_DATASOURCE_ID = 1780478236183   # prd-cn（设备域对象绑定源）
SITE_SOURCE = "prd-cn"

DASH_NAME = "设备运营分析 · 中国站"
DASH_DESC = ("设备运行与售后服务视角：实时在线状态（影子快照）、设备报警、售后工单。"
             "口径全部来自「数据集」页，本板不写 SQL；执行源 prd-cn（中国站）；先只授管理员。"
             "口扫作业/操作事件/权限同步等超大明细表暂未上图（防全表聚合超时）。")

# 16 张卡 × 3 对象。槽位 (x, y, w, h)，1920 栅格；按主题分行。
CHARTS = [
    # ── Row1 核心规模 KPI ──
    dict(title="实时在线设备数", obj="device_realtime_status", chart_type="big_number",
         measures=["实时在线设备数"]),
    dict(title="在册影子设备数", obj="device_realtime_status", chart_type="big_number",
         measures=["在册影子设备数"]),
    dict(title="报警事件数", obj="device_alarm", chart_type="big_number",
         measures=["报警事件数"]),
    dict(title="售后工单数", obj="service_ticket", chart_type="big_number",
         measures=["售后工单数"]),
    # ── Row2 二级 KPI ──
    dict(title="报警设备数", obj="device_alarm", chart_type="big_number",
         measures=["报警设备数"]),
    dict(title="待维修工单数", obj="service_ticket", chart_type="big_number",
         measures=["待维修工单数"]),
    dict(title="服役总扫描案例数", obj="device_realtime_status", chart_type="big_number",
         measures=["服役总扫描案例数"]),
    dict(title="工单关闭率", obj="service_ticket", chart_type="gauge",
         measures=["工单关闭率"], extra={"maxValue": 1, "thresholds": [0.5, 0.9]}),
    # ── Row3 构成饼图 ──
    dict(title="在线状态构成", obj="device_realtime_status", chart_type="pie",
         measures=["在册影子设备数"], dimensions=["影子在线状态"], order_by=None),
    dict(title="报警级别构成", obj="device_alarm", chart_type="pie",
         measures=["报警事件数"], dimensions=["报警级别"], order_by=None),
    dict(title="工单维修状态构成", obj="service_ticket", chart_type="pie",
         measures=["售后工单数"], dimensions=["工单维修状态"], order_by=None),
    dict(title="充电模式构成", obj="device_realtime_status", chart_type="pie",
         measures=["在册影子设备数"], dimensions=["影子充电模式"], order_by=None),
    # ── Row4 分类排行 ──
    dict(title="报警硬件模块Top8", obj="device_alarm", chart_type="bar",
         measures=["报警事件数"], dimensions=["报警硬件模块"], limit=8,
         order_by=[{"by": "报警事件数", "desc": True}]),
    dict(title="工单问题分类Top10", obj="service_ticket", chart_type="bar",
         measures=["售后工单数"], dimensions=["工单问题分类"], limit=10,
         order_by=[{"by": "售后工单数", "desc": True}]),
    # ── Row5 趋势 ──
    dict(title="报警日趋势(近30天)", obj="device_alarm", chart_type="timeseries_line",
         measures=["报警事件数"], dimensions=["报警日期"],
         time_column="报警日期", time_grain="day", time_window="30d"),
    dict(title="月度新增工单数", obj="service_ticket", chart_type="timeseries_line",
         measures=["售后工单数"], dimensions=["工单创建日期"],
         time_column="工单创建日期", time_grain="month", time_range="this_year"),
]

SLOTS = [
    (0, 0, 480, 190), (480, 0, 480, 190), (960, 0, 480, 190), (1440, 0, 480, 190),
    (0, 200, 480, 190), (480, 200, 480, 190), (960, 200, 480, 190), (1440, 200, 480, 190),
    (0, 400, 480, 430), (480, 400, 480, 430), (960, 400, 480, 430), (1440, 400, 480, 430),
    (0, 840, 960, 430), (960, 840, 960, 430),
    (0, 1280, 960, 430), (960, 1280, 960, 430),
]
assert len(SLOTS) == len(CHARTS)

# ── 字典修正（2026-11-28 建板核验发现）───────────────────────────────────────
# 实库探针：t_equipment_warning_log.type_name 2,769,415 行全 NULL（写入端从不填，
# 非空计数=0）→ 「报警分类」维度 #380 是死口径，按其分组只能出一个空饼块，
# 显式退役并提醒（no-silent-degradation）；同表 hardware 列有值（msp430/i2c/
# config/fpga 等 2.77M/2.77M 非空）→ 登记为「报警硬件模块」维度接替分析位。
DIM_CREATE = [
    dict(name="报警硬件模块", patch=dict(
        display_name="报警硬件模块", name_en="warning_hardware",
        target_table="t_equipment_warning_log", target_column="hardware",
        bound_object_key="device_alarm", category="分类", is_active=1,
        aliases=["hardware", "硬件模块", "报警硬件"],
        description="报警发生的硬件模块（msp430/i2c/config/fpga/dlpc 等）；"
                    "接替全 NULL 的报警分类维度作为报警构成分析轴")),
]
DIM_RETIRE = [
    dict(id=380, name="报警分类",
         reason="target_column type_name 实库 2.77M 行全 NULL（写入端不填），"
                "分组只能得空值；分析位由「报警硬件模块」接替"),
]
# 首轮 apply 遗留死卡（指向已退役维度，饼图只有一个空块）：同批删除；其专属数据集
# 「联耀设备运营 · 报警分类构成」保留不删（无消费方，删除走数据集页由人裁决）。
CHARTS_DELETE = ["报警分类构成"]

_TIME_KEYS = ("time_column", "time_grain", "time_range", "time_window")


_DIM_TYPE_CACHE: dict[str, str] = {}


def _dim_col_family(dim: str) -> str:
    """维度物理列的类型族（查 cn 元数据镜像）：str / num / unknown。

    决定 ne '' 能不能下：MySQL 里 int 列 <> '' 会把 '' 转成 0 比较，
    对值域含 0 的列（影子充电模式 0=快充、在线状态 0=未激活）会整组误删；
    空串只存在于字符串列，故 ne '' 只对 str 族下发，num 族只加 is_not_null。"""
    if dim in _DIM_TYPE_CACHE:
        return _DIM_TYPE_CACHE[dim]
    from backend.common.db import execute_query
    # 两步查不 JOIN：adh_dimensions 与 adh_column_metadata collation 不同，列间 '=' 报 1267
    drow = execute_query(
        "SELECT target_table, target_column FROM adh_dimensions "
        "WHERE name = %s AND is_active = 1", (dim,), fetchone=True)
    ct = ""
    if drow and drow.get("target_table"):
        mrow = execute_query(
            "SELECT data_type FROM adh_column_metadata "
            "WHERE datasource_id = %s AND table_name = %s "
            "AND LOWER(column_name) = LOWER(%s) LIMIT 1",
            (BASE_DATASOURCE_ID, drow["target_table"], drow["target_column"]),
            fetchone=True)
        ct = str((mrow or {}).get("data_type") or "").lower()
    fam = "str" if any(k in ct for k in ("char", "text")) else ("num" if ct else "unknown")
    _DIM_TYPE_CACHE[dim] = fam
    return fam


def _null_guard(chart: dict) -> list[dict]:
    """构成/排行类卡剔除 NULL/空串分组（用户拍板 2026-11-30：null 值不展示）。

    背景：充电模式/维修状态 92%+/96%+ 行为 NULL，报警级别含 '' 空串行，
    饼图里出现无意义的空块。is_not_null 全维度下发（无副作用）；ne '' 仅
    字符串列下发（见 _dim_col_family 的数值列误删说明）；时序卡不加
    （datetime 列与 '' 比较报错风险，time_window/time_range 谓词已排空）。"""
    if chart["chart_type"] not in ("pie", "bar"):
        return []
    fs: list[dict] = []
    for d in chart.get("dimensions") or []:
        fs.append({"dim": d, "op": "is_not_null"})
        if _dim_col_family(d) == "str":
            fs.append({"dim": d, "op": "ne", "value": ""})
    return fs


def _log(msg: str = "") -> None:
    print(msg, flush=True)


def _intent(chart: dict) -> dict:
    intent = {"object": chart["obj"], "metrics": list(chart["measures"])}
    if chart.get("dimensions"):
        intent["dimensions"] = list(chart["dimensions"])
    for key in _TIME_KEYS:
        if chart.get(key):
            intent[key] = chart[key]
    if fs := _null_guard(chart):
        intent["filters"] = fs
    return intent


def _xy(chart: dict) -> tuple[str, str]:
    dims = chart.get("dimensions") or []
    return (dims[0] if dims else chart["measures"][0]), chart["measures"][0]


def _dataset_name(chart: dict) -> str:
    return f"联耀设备运营 · {chart['title']}"


def _dataset_payload(chart: dict) -> dict:
    x, y = _xy(chart)
    return {
        "name": _dataset_name(chart),
        "datasource_id": BASE_DATASOURCE_ID,
        "available_datasources": [SITE_SOURCE],
        "chart_type": chart["chart_type"],
        "paginable": 0,
        "status": "active",
        "description": (f"「{DASH_NAME}」{chart['title']} 的口径集："
                        f"对象 {chart['obj']}；指标 {'、'.join(chart['measures'])}"
                        + (f"；维度 {'、'.join(chart['dimensions'])}" if chart.get("dimensions") else "")
                        + "。执行源由图卡 config.datasource 钉定 prd-cn。"),
        "object_key": chart["obj"],
        "chart_preset": {"xCol": x, "yCol": y, "intent": _intent(chart)},
    }


def _chart_config(chart: dict, dataset_name: str) -> dict:
    x, y = _xy(chart)
    cfg = {
        "measures": list(chart["measures"]),
        "dimensions": list(chart.get("dimensions") or []),
        "xCol": x,
        "yCol": y,
        "dataset_name": dataset_name,
        "datasource": SITE_SOURCE,   # 钉执行源（业务名），服务端不猜
        "limit": int(chart.get("limit") or 500),
    }
    for key in _TIME_KEYS:
        if chart.get(key):
            cfg[key] = chart[key]
    if fs := _null_guard(chart):
        cfg["filters"] = fs   # 取数生效位：_refresh_dataset_chart 从 config 回落 filters
    if chart.get("order_by"):
        cfg["order"] = chart["order_by"]
    cfg.update(chart.get("extra") or {})
    return cfg


def _json_of(value, default):
    if value in (None, ""):
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _dataset_stale(current: dict, wanted: dict) -> dict:
    """已存在数据集与期望口径的差异（只比语义定义字段）。"""
    patch: dict = {}
    if str(current.get("object_key") or "") != wanted["object_key"]:
        patch["object_key"] = wanted["object_key"]
    if int(current.get("datasource_id") or 0) != int(wanted["datasource_id"]):
        patch["datasource_id"] = wanted["datasource_id"]
    have_avail = [str(t) for t in _json_of(current.get("available_datasources"), [])]
    if sorted(have_avail) != sorted(wanted["available_datasources"]):
        patch["available_datasources"] = wanted["available_datasources"]
    if str(current.get("chart_type") or "") != wanted["chart_type"]:
        patch["chart_type"] = wanted["chart_type"]
    have_preset = _json_of(current.get("chart_preset"), {})
    if json.dumps(have_preset, sort_keys=True, ensure_ascii=False) != \
            json.dumps(wanted["chart_preset"], sort_keys=True, ensure_ascii=False):
        patch["chart_preset"] = wanted["chart_preset"]
    if str(current.get("status") or "") != "active":
        patch["status"] = "active"
    return patch


def _preflight(execute_query) -> list[str]:
    """卡片口径全部对字典/绑定核验：对象 active 绑定在 prd-cn、指标/维度存在且归属正确。

    dry-run 视图：把 DIM_CREATE 待新建维度算作生效、DIM_RETIRE 待退役维度算作不存在，
    保证计划中的卡在任何模式下都校验同一份最终口径。"""
    problems: list[str] = []
    objs = sorted({c["obj"] for c in CHARTS})
    bound = {str(r["object_key"]) for r in execute_query(
        "SELECT DISTINCT object_key FROM adh_ontology_bindings "
        "WHERE datasource_id=%s AND status='active'", (BASE_DATASOURCE_ID,))}
    for o in objs:
        if o not in bound:
            problems.append(f"对象 {o} 在 prd-cn 无 active 绑定")
    m_names = {str(r["name"]): str(r["bound_object_key"] or "") for r in execute_query(
        "SELECT name, bound_object_key FROM adh_metrics WHERE is_active=1")}
    d_names = {str(r["name"]): str(r["bound_object_key"] or "") for r in execute_query(
        "SELECT name, bound_object_key FROM adh_dimensions WHERE is_active=1")}
    for item in DIM_RETIRE:
        d_names.pop(item["name"], None)
    for item in DIM_CREATE:
        d_names.setdefault(item["name"], item["patch"]["bound_object_key"])
    for c in CHARTS:
        for m in c["measures"]:
            if m not in m_names:
                problems.append(f"《{c['title']}》指标「{m}」不在激活字典")
            elif m_names[m] != c["obj"]:
                problems.append(f"《{c['title']}》指标「{m}」归属 {m_names[m]} ≠ 卡对象 {c['obj']}")
        for d in c.get("dimensions") or []:
            if d not in d_names:
                problems.append(f"《{c['title']}》维度「{d}」不在激活字典")
            elif d_names[d] != c["obj"]:
                problems.append(f"《{c['title']}》维度「{d}」归属 {d_names[d]} ≠ 卡对象 {c['obj']}")
        for key in ("time_column",):
            if c.get(key) and c[key] not in d_names and c[key] != "date_time":
                problems.append(f"《{c['title']}》时间列「{c[key]}」不在激活维度字典")
    return problems


def main() -> None:
    apply = "--apply" in sys.argv
    _log(f"=== 联耀设备运营 数据集+看板（{'APPLY' if apply else 'DRY-RUN'}）")

    from backend.common.db import execute_query
    from backend.modules.catalog.services import metrics_service as ms
    from backend.modules.viz.services import dataset_service
    from backend.modules.viz.services.dashboard_service import (
        chart_service, dashboard_service)

    # ── 0. 前置校验（口径悬空 = fail-loud，不落半套卡） ──
    problems = _preflight(execute_query)
    for p in problems:
        _log(f"[preflight][FAIL] {p}")
    if problems:
        _log("[FATAL] 卡片口径校验未过，未写入任何内容")
        raise SystemExit(2)
    _log(f"[preflight] {len(CHARTS)} 张卡口径全部命中字典与 prd-cn active 绑定")

    # ── 1. 现状 ──
    _log(f"\n[1] 字典修正：新增 {len(DIM_CREATE)} / 退役 {len(DIM_RETIRE)}")
    for item in DIM_CREATE:
        got = execute_query("SELECT id FROM adh_dimensions WHERE name=%s",
                            (item["name"],), fetchone=True)
        _log(f"    {'=' if got else '+'} 维度「{item['name']}」→ {item['patch']['target_column']}"
             + (f"（已存在 #{got['id']}）" if got else ""))
    for item in DIM_RETIRE:
        got = execute_query("SELECT id, is_active FROM adh_dimensions WHERE id=%s",
                            (item["id"],), fetchone=True)
        state = "已退役" if got and int(got["is_active"]) == 0 else (
            f"待退役 #{got['id']}" if got else "行不存在")
        _log(f"    - 维度「{item['name']}」{state} — {item['reason']}")

    ds_ids = {str(r["name"]): int(r["id"]) for r in
              execute_query("SELECT id, name FROM adh_datasets")}
    dash_ids = {str(r["name"]): int(r["id"]) for r in
                execute_query("SELECT id, name FROM adh_dashboards")}
    did = dash_ids.get(DASH_NAME)
    have_charts = ({str(r["name"]): int(r["id"]) for r in execute_query(
        "SELECT id, name FROM adh_charts WHERE dashboard_id = %s", (did,))} if did else {})

    _log(f"\n[2] 数据集 {len(CHARTS)} 个（全语义，可用源 [{SITE_SOURCE}]）")
    for c in CHARTS:
        _log(f"    [{'=' if ds_ids.get(_dataset_name(c)) else '+'}] {_dataset_name(c)}"
             f"  <- {c['obj']} / {'×'.join(c['measures'] + (c.get('dimensions') or []))}")
    _log(f"\n[3] 看板：{'已存在 #' + str(did) if did else '+ 新建'} 《{DASH_NAME}》；"
         f"图表 {len(CHARTS)} 张（同名 {len([c for c in CHARTS if c['title'] in have_charts])} 张将对齐更新）")

    if not apply:
        _log("\n=== DRY-RUN 结束（未写任何一行）。加 --apply 落库。")
        return

    # ── APPLY：字典修正（字典写入口，先于数据集保证口径一致） ──
    _log("\n=== APPLY：字典修正")
    for item in DIM_CREATE:
        got = execute_query("SELECT id FROM adh_dimensions WHERE name=%s",
                            (item["name"],), fetchone=True)
        if got:
            ms.update_dimension(int(got["id"]), dict(item["patch"]))
            _log(f"    ~ 维度「{item['name']}」#{got['id']} 对齐")
        else:
            saved = ms.create_dimension(dict(item["patch"]))
            _log(f"    + 新建维度「{item['name']}」#{saved['id']}")
    for item in DIM_RETIRE:
        got = execute_query("SELECT id, is_active FROM adh_dimensions WHERE id=%s",
                            (item["id"],), fetchone=True)
        if got and int(got["is_active"]) == 1:
            ms.update_dimension(int(item["id"]), {"is_active": 0})
            _log(f"    - 维度 #{item['id']}「{item['name']}」is_active=0")
        else:
            _log(f"    = 维度 #{item['id']}「{item['name']}」已退役/不存在，跳过")

    # ── APPLY：数据集 ──
    _log("\n=== APPLY：数据集")
    dataset_ids: dict[str, int] = {}
    for c in CHARTS:
        name = _dataset_name(c)
        wanted = _dataset_payload(c)
        eid = ds_ids.get(name)
        if eid:
            patch = _dataset_stale(dataset_service.get_dataset(eid) or {}, wanted)
            if patch:
                dataset_service.update_dataset(eid, patch, IDENTITY)
                _log(f"    ~ 更新 #{eid} {name}: {sorted(patch)}")
            else:
                _log(f"    = 无变化 #{eid} {name}")
            dataset_ids[name] = eid
        else:
            saved = dataset_service.create_dataset(dict(wanted), IDENTITY, origin="manual")
            dataset_ids[name] = int(saved["id"])
            _log(f"    + 新建 #{saved['id']} {name}")

    # ── APPLY：看板 ──
    _log("\n=== APPLY：看板")
    if did:
        dashboard_service.update_dashboard(
            did, {"description": DASH_DESC, "status": "enabled"}, OWNER_ID)
        _log(f"    = 已存在 #{did} 《{DASH_NAME}》")
    else:
        did = dashboard_service.create_dashboard({
            "name": DASH_NAME,
            "description": DASH_DESC,
            "layout": [],
            "workspace_id": 0,
            "status": "enabled",
        }, OWNER_ID)
        _log(f"    + 新建 #{did} 《{DASH_NAME}》")

    # ── APPLY：图表 ──
    _log("\n=== APPLY：图表")
    created = updated = 0
    for idx, c in enumerate(CHARTS):
        x, y, w, h = SLOTS[idx]
        ds_name = _dataset_name(c)
        payload = {
            "name": c["title"],
            "chart_type": c["chart_type"],
            "source_type": "dataset",
            "source_id": dataset_ids[ds_name],
            "query_source": "dataset",
            "config": _chart_config(c, ds_name),
            "position": {"x": x, "y": y, "w": w, "h": h},
        }
        cid = have_charts.get(c["title"])
        if cid:
            chart_service.update_chart(did, cid, payload, IDENTITY)
            updated += 1
        else:
            chart_service.create_chart(did, payload, IDENTITY)
            created += 1
    _log(f"    新建 {created} 张，对齐更新 {updated} 张")
    for nm in CHARTS_DELETE:
        cid = have_charts.get(nm)
        if cid:
            chart_service.delete_chart(did, cid)
            _log(f"    - 删除死卡《{nm}》#{cid}（指向已退役维度）")

    # ── 收尾核对：结构 + 逐图治理口真取数 ──
    _log("\n=== 落库后核对")
    for item in DIM_CREATE:
        if not execute_query("SELECT id FROM adh_dimensions WHERE name=%s AND is_active=1",
                             (item["name"],), fetchone=True):
            raise SystemExit(f"[fail] 维度「{item['name']}」未落库")
    for item in DIM_RETIRE:
        got = execute_query("SELECT is_active FROM adh_dimensions WHERE id=%s",
                            (item["id"],), fetchone=True)
        if got and int(got["is_active"]) == 1:
            raise SystemExit(f"[fail] 维度 #{item['id']}「{item['name']}」未退役")
    have_titles = {str(r["name"]) for r in execute_query(
        "SELECT name FROM adh_charts WHERE dashboard_id=%s", (did,))}
    missing = [c["title"] for c in CHARTS if c["title"] not in have_titles]
    leftover = [nm for nm in CHARTS_DELETE if nm in have_titles]
    extras = sorted(have_titles - {c["title"] for c in CHARTS} - set(CHARTS_DELETE))
    if missing:
        raise SystemExit(f"[fail] 缺卡: {missing}")
    if leftover:
        raise SystemExit(f"[fail] 死卡未删除: {leftover}")
    if extras:
        _log(f"    [note] 另有脚本外卡片 {extras}（手动添加，不计失败）")
    empty: list[str] = []
    failed: list[str] = []
    for c in CHARTS:
        r = execute_query("SELECT id FROM adh_charts WHERE dashboard_id=%s AND name=%s",
                          (did, c["title"]), fetchone=True)
        try:
            res = chart_service.refresh_chart(did, int(r["id"]), params={}, user_id=OWNER_ID,
                                              workspace_id=0, username="admin")
            n = int(res.get("row_count") or len(res.get("rows") or []))
            first = (res.get("rows") or [[]])[0]
            _log(f"    ✓ 《{c['title']}》 取数 {n} 行 {str(first)[:80]}")
            if n == 0:
                empty.append(c["title"])
        except Exception as e:  # noqa: BLE001 — 单图失败不阻断核验，但必须显式列名
            failed.append(c["title"])
            _log(f"    ✗ 《{c['title']}》 取数失败: {str(e)[:160]}")
    if failed:
        _log(f"[fail] {len(failed)} 张卡取数失败: {failed}")
        raise SystemExit(1)
    if empty:
        _log(f"    [warn] 以下卡取到 0 行（确认站内确无匹配数据，非静默放过）: {empty}")
    _log(f"\n=== 完成：看板 #{did} 《{DASH_NAME}》，访问路径 /screen/{did}")


if __name__ == "__main__":
    main()
