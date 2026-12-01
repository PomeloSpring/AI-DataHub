#!/usr/bin/env python3
"""联耀：设备台账域（equipment）—— 字典修正 + 语义数据集 + 中国站看板。

## 由来

Equipment 对象（主表 t_product_equipment）已有 15 条指标、19 条维度，但早期由
AS-BOT 建的 6 条是英文内部名（无单位/分类），其中 `total_devices` 与「设备总数」
同公式重复、`is_online`/`is_warranty_expired` 是布尔谓词（target_table 为空，
planner 加载不到，本就不该占指标行）。2026-11-28 用户拍板：
1. 改名复用 + 退役重复；2. 在线设备数放进看板；3. 不做月度激活趋势（不新增时间维度）；
4. 先只做中国站 + 管理员可见。

## 在线设备数改挂影子表（2026-11-28 二次拍板）

实库核查：台账主表 `t_product_equipment`（cn，72 列）**无 online_status 列**，
「在线」状态实际记在设备影子表 `t_product_device_shadow`（cn 实库有该表，
online_status 0未激活/1在线/2离线；68998 行、569 台在线）。而该影子表既不在本体、
cn 元数据镜像（adh_column_metadata）也未同步它 → 语义编译解析不到物理列。
故在线口径不走 equipment 语义对象（会永远取数失败），而是走**治理 SQL 数据集**
（与既有设备看板 #43「设备使用·活跃与平均耗时」/ #55 同一形态：source_type='sql'，
仍经 dataset_service → governed_execute 七闸门，护城河不旁路）。
据此把早期误建、绑到 equipment 的语义指标 #54（在线设备数）与维度 #36（online_status）
一并退役（列不在台账主表 = 建模落点错），在线数由影子表 SQL 数据集承载。

## 设备型号升级为正式维度（2026-11-28 三次拍板）

台账列 `model`（设备型号）此前仅作为 equipment 对象的属性/`column_map` 映射存在，
未登记进维度字典 → 智能问数/语义数据集无法「按设备型号分组」（各型号设备数、型号构成）。
model 在台账主表且已在 cn 元数据镜像（72 列含 model），故直接登记成正式维度（is_active=1），
进语义层可检索、可分组。

## 写入通道（全部服务层，不裸 INSERT 业务/派生表）

- 指标改名/退役：`metrics_service.update_metric`；维度退役：`update_dimension`；
  新增维度（设备型号）：`metrics_service.create_dimension`（内含物理列实存裁决）；
- 数据集：`dataset_service.create_dataset / update_dataset`（语义意图 / SQL 双定义）；
- 看板/图表：`dashboard_service.create_dashboard` + `chart_service.create_chart /
  update_chart`（图卡禁止自带 SQL，口径钉在数据集；执行源用业务名 prd-cn）。
- 权限：owner=管理员、is_public=0，不再授其他角色（admin 旁路即可见）；要开放
  运营/销售需另补 `adh_role_dashboard_access` + `adh_role_dataset_access`。

## 用法

    venv/bin/python -m backend.scripts.build_lianyao_equipment_dashboard            # dry-run
    venv/bin/python -m backend.scripts.build_lianyao_equipment_dashboard --apply    # 真写

## 幂等 / 边界

- 字典修正按 `id` 匹配、patch 恒定，二次执行写同一份值（已对齐则跳过）；
- 数据集/看板按 name 判存在，图表按 dashboard_id + name 判存在（对齐更新，不重插）；
  「在线设备数」存量语义数据集会被 update_dataset 转成 SQL 型（object_key 置空 + 写正文）；
- --apply 收尾逐图走 `chart_service.refresh_chart`（治理口真取数）核验：零行/失败显式列名，
  不静默当成功。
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

BASE_DATASOURCE_ID = 1780478236183   # prd-cn（equipment 对象绑定源）
SITE_SOURCE = "prd-cn"

OBJECT_KEY = "equipment"
SHADOW_TABLE = "t_product_device_shadow"
TIME_DIM = "Equipment创建日期"        # 维度 #182（create_time），域内唯一时间轴

DASH_NAME = "设备台账分析 · 中国站"
DASH_DESC = ("口扫设备台账的生命周期与结构：规模、激活、在线、状态构成、经销商/出售区域分布、"
             "保修与云空间。口径全部来自「数据集」页，本板不写 SQL；在线数取自设备影子表 "
             f"{SHADOW_TABLE}（治理 SQL 数据集）。执行源 prd-cn（中国站）；先只授管理员。")

# 在线口径（影子表，实时状态快照）：COUNT 去重序列号避免影子表少量重复行双计；
# 不按 del_flag 过滤——online_status=1 本身即"当前在线的在用设备"，且影子表 del_flag
# 列注释语义存疑（0=是,1=否 反直觉），拿不准的过滤条件宁可不加也不猜。
ONLINE_SQL = (f"SELECT COUNT(DISTINCT CASE WHEN online_status = 1 THEN serial_number END) "
              f"AS online_count FROM {SHADOW_TABLE}")

# 13 张卡：mode 缺省=语义（object=equipment）；mode='sql'=挂影子表。
# 槽位 (x, y, w, h)，1920 栅格。
CHARTS = [
    dict(title="设备总数（本年新增）", chart_type="big_number_trend",
         measures=["设备总数"], dimensions=[TIME_DIM],
         time_column=TIME_DIM, time_grain="month", time_range="this_year"),
    dict(title="已激活设备数", chart_type="big_number", measures=["已激活设备数"]),
    dict(title="在线设备数", chart_type="big_number", mode="sql",
         sql=ONLINE_SQL, y_col="online_count",
         fields=[{"role": "measure", "agg": "NONE", "field": "online_count",
                  "label": "在线设备数", "unit": "台"}]),
    dict(title="设备激活率", chart_type="gauge", measures=["设备激活率"],
         extra={"maxValue": 1, "thresholds": [0.5, 0.8]}),
    dict(title="月度新增设备数", chart_type="timeseries_line",
         measures=["设备总数"], dimensions=[TIME_DIM],
         time_column=TIME_DIM, time_grain="month", time_range="this_year"),
    dict(title="设备状态构成", chart_type="pie",
         measures=["设备总数"], dimensions=["设备状态"], order_by=None),
    dict(title="经销商Top10", chart_type="bar",
         measures=["设备总数"], dimensions=["经销商"], limit=10,
         order_by=[{"by": "设备总数", "desc": True}]),
    dict(title="出售区域Top10", chart_type="bar",
         measures=["设备总数"], dimensions=["出售区域"], limit=10,
         order_by=[{"by": "设备总数", "desc": True}]),
    dict(title="出库类型构成", chart_type="pie",
         measures=["设备总数"], dimensions=["出库类型"], order_by=None),
    dict(title="保修期内设备数", chart_type="big_number", measures=["保修期内设备数"]),
    dict(title="未激活设备数", chart_type="big_number", measures=["未激活设备数"]),
    dict(title="赠送云空间总量GB", chart_type="big_number", measures=["赠送云空间总量GB"]),
    # 2026-11-28：设备型号维度 #363 升级后首个消费卡（此前看板从未按型号出图）
    dict(title="设备型号Top10", chart_type="bar",
         measures=["设备总数"], dimensions=["设备型号"], limit=10,
         order_by=[{"by": "设备总数", "desc": True}]),
]

SLOTS = [
    (0, 0, 480, 190), (480, 0, 480, 190), (960, 0, 480, 190), (1440, 0, 480, 190),
    (0, 200, 960, 430), (960, 200, 960, 430),
    (0, 640, 960, 430), (960, 640, 960, 430),
    (0, 1080, 960, 430),
    (0, 1520, 480, 190), (480, 1520, 480, 190), (960, 1520, 480, 190),
    (0, 1720, 960, 430),
]
assert len(SLOTS) == len(CHARTS)

# ── 字典修正（2026-11-28 拍板） ──────────────────────────────────────────────
# 改名复用：英文内部行 → 中文业务名（update_metric 前端键 display_name=业务名）
METRIC_FIXES = [
    dict(id=53, expect="activated_devices", patch=dict(
        display_name="已激活设备数", name_en="activated_devices",
        unit="台", category="设备", aliases=["activated_devices", "激活设备数"],
        description="状态∈[已激活,数据迁移中,数据已迁移](status 1~4) 的设备数")),
    dict(id=55, expect="activation_rate", patch=dict(
        display_name="设备激活率", name_en="activation_rate",
        unit="%", category="设备", aliases=["activation_rate", "激活率"],
        description="已激活(status 1~4)设备 / 全部设备，比值口径 0~1")),
]
# 退役：重复口径 + 布尔谓词 + 绑错表的在线口径（在线改由影子表 SQL 数据集承载）
METRIC_RETIRE = [
    dict(id=52, expect="total_devices", reason="与 #13「设备总数」同公式 COUNT(*)，退役去重"),
    dict(id=48, expect="is_online", reason="布尔谓词非指标；在线口径改由影子表 SQL 数据集承载"),
    dict(id=49, expect="is_warranty_expired", reason="布尔谓词非指标；保修口径由「保修期内设备数」承载"),
    dict(id=54, expect=None, reason="online_status 不在台账主表，绑 equipment 取数必失败；在线数改挂影子表"),
]
DIM_RETIRE = [
    dict(id=36, expect=None, reason="online_status 不在台账主表；在线维度随语义指标退役，改由影子表口径"),
]
# 新增维度：设备型号（原仅对象属性，升级为正式维度，可按型号分组统计）
DIM_CREATE = [
    dict(name="设备型号", patch=dict(
        display_name="设备型号", name_en="model",
        target_table="t_product_equipment", target_column="model",
        bound_object_key=OBJECT_KEY, category="属性", is_active=1,
        aliases=["model", "型号", "设备型号"],
        description="设备型号（台账 model 列）；按型号分组统计设备规模/构成/激活率")),
]

# 2026-11-30 用户拍板：设计模式手加的控件卡（搜索/重置）从看板移除。
CHARTS_DELETE = ["搜索", "重置"]

_DIM_TYPE_CACHE: dict[str, str] = {}


def _dim_col_family(dim: str) -> str:
    """维度物理列类型族（查 cn 元数据镜像）：str / num / unknown。

    ne '' 只对 str 族下发：MySQL int 列 <> '' 会把 '' 转成 0，对值域含 0 的
    列（如设备状态）会整组误删；空串只存在于字符串列。"""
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

    is_not_null 全维度下发（无副作用）；ne '' 仅字符串列下发；时序卡不加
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


def _is_sql(chart: dict) -> bool:
    return chart.get("mode") == "sql"


def _intent(chart: dict) -> dict:
    intent = {"object": OBJECT_KEY, "metrics": list(chart["measures"])}
    if chart.get("dimensions"):
        intent["dimensions"] = list(chart["dimensions"])
    for key in ("time_column", "time_grain", "time_range"):
        if chart.get(key):
            intent[key] = chart[key]
    if fs := _null_guard(chart):
        intent["filters"] = fs
    return intent


def _xy(chart: dict) -> tuple[str, str]:
    if _is_sql(chart):
        return "", chart["y_col"]
    dims = chart.get("dimensions") or []
    return (dims[0] if dims else chart["measures"][0]), chart["measures"][0]


def _dataset_name(chart: dict) -> str:
    return f"联耀设备台账 · {chart['title']}"


def _dataset_payload(chart: dict) -> dict:
    base = {
        "name": _dataset_name(chart),
        "datasource_id": BASE_DATASOURCE_ID,
        "available_datasources": [SITE_SOURCE],
        "chart_type": chart["chart_type"],
        "paginable": 0,
        "status": "active",
    }
    if _is_sql(chart):
        base.update({
            "description": (f"「{DASH_NAME}」{chart['title']} 的口径集：设备影子表 "
                            f"{SHADOW_TABLE} 实时在线设备数（治理 SQL 数据集，非本体对象）。"),
            "object_key": "",
            "sql_query": chart["sql"],
            "field_config": chart["fields"],
            "chart_preset": {},
        })
    else:
        x, y = _xy(chart)
        base.update({
            "description": (f"「{DASH_NAME}」{chart['title']} 的口径集："
                            f"指标 {'、'.join(chart['measures'])}"
                            + (f"；维度 {'、'.join(chart['dimensions'])}" if chart.get("dimensions") else "")
                            + "。执行源由中国站图卡 config.datasource 钉定。"),
            "object_key": OBJECT_KEY,
            "chart_preset": {"xCol": x, "yCol": y, "intent": _intent(chart)},
        })
    return base


def _chart_config(chart: dict, dataset_name: str) -> dict:
    if _is_sql(chart):
        # SQL 数据集图卡只映射输出列（口径在数据集正文里）
        return {"yCol": chart["y_col"], "dataset_name": dataset_name, "limit": 1}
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
    for key in ("time_column", "time_grain", "time_range"):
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


def _dataset_stale(current: dict, wanted: dict, chart: dict) -> dict:
    """已存在数据集与期望口径的差异（语义/SQL 两档各比各的定义字段）。"""
    patch: dict = {}
    want_obj = wanted.get("object_key", "")
    if str(current.get("object_key") or "") != want_obj:
        patch["object_key"] = want_obj
    if int(current.get("datasource_id") or 0) != int(wanted["datasource_id"]):
        patch["datasource_id"] = wanted["datasource_id"]
    have_avail = [str(t) for t in _json_of(current.get("available_datasources"), [])]
    if sorted(have_avail) != sorted(wanted["available_datasources"]):
        patch["available_datasources"] = wanted["available_datasources"]
    if str(current.get("chart_type") or "") != wanted["chart_type"]:
        patch["chart_type"] = wanted["chart_type"]
    if _is_sql(chart):
        if str(current.get("sql_query") or "").strip() != wanted["sql_query"].strip():
            patch["sql_query"] = wanted["sql_query"]
        have_fc = _json_of(current.get("field_config"), [])
        if json.dumps(have_fc, sort_keys=True, ensure_ascii=False) != \
                json.dumps(wanted["field_config"], sort_keys=True, ensure_ascii=False):
            patch["field_config"] = wanted["field_config"]
    else:
        have_preset = _json_of(current.get("chart_preset"), {})
        if json.dumps(have_preset, sort_keys=True, ensure_ascii=False) != \
                json.dumps(wanted["chart_preset"], sort_keys=True, ensure_ascii=False):
            patch["chart_preset"] = wanted["chart_preset"]
    if str(current.get("status") or "") != "active":
        patch["status"] = "active"
    return patch


def _state_of(row: dict, want_name: str) -> str:
    """改名/退役的当前态描述（幂等：已对齐则不重复写）。"""
    if want_name is not None:
        return "已对齐" if str(row.get("name") or "") == want_name else \
            f"{row.get('name')} → {want_name}"
    return "已退役" if int(row.get("is_active") or 0) == 0 else f"待退役（现 {row.get('name')}）"


def main() -> None:
    apply = "--apply" in sys.argv
    _log(f"=== 联耀设备台账 字典修正+数据集+看板（{'APPLY' if apply else 'DRY-RUN'}）")

    from backend.common.db import execute_query
    from backend.modules.viz.services import dataset_service
    from backend.modules.viz.services.dashboard_service import (
        chart_service, dashboard_service)

    # ── 0. 现状核对 ──
    m_ids = sorted({x["id"] for x in METRIC_FIXES + METRIC_RETIRE})
    metric_rows = {int(r["id"]): r for r in execute_query(
        "SELECT id, name, is_active FROM adh_metrics WHERE id IN (%s)"
        % ",".join(str(i) for i in m_ids))}
    dim_rows = {int(r["id"]): r for r in execute_query(
        "SELECT id, name, is_active FROM adh_dimensions WHERE id = 36")}
    existing_dim_by_name = {str(r["name"]): int(r["id"]) for r in
                            execute_query("SELECT id, name FROM adh_dimensions")}
    for item in METRIC_FIXES + METRIC_RETIRE:
        if item["id"] not in metric_rows:
            raise SystemExit(f"[fail] 指标 id={item['id']} 不存在")
    for item in DIM_RETIRE:
        if item["id"] not in dim_rows:
            raise SystemExit(f"[fail] 维度 id={item['id']} 不存在")

    ds_ids = {str(r["name"]): int(r["id"]) for r in
              execute_query("SELECT id, name FROM adh_datasets")}
    dash_ids = {str(r["name"]): int(r["id"]) for r in
                execute_query("SELECT id, name FROM adh_dashboards")}
    did = dash_ids.get(DASH_NAME)
    have_charts = ({str(r["name"]): int(r["id"]) for r in execute_query(
        "SELECT id, name FROM adh_charts WHERE dashboard_id = %s", (did,))} if did else {})

    # ── 1. 字典修正计划 ──
    _log(f"\n[1] 指标改名复用 {len(METRIC_FIXES)} 条 / 退役 {len(METRIC_RETIRE)} 条；"
         f"维度退役 {len(DIM_RETIRE)} 条 / 新增 {len(DIM_CREATE)} 条")
    for item in METRIC_FIXES:
        row = metric_rows[item["id"]]
        _log(f"    ~ 指标 #{item['id']} {_state_of(row, item['patch']['display_name'])}"
             f"（unit={item['patch']['unit']}）")
    for item in METRIC_RETIRE:
        _log(f"    - 指标 #{item['id']} {_state_of(metric_rows[item['id']], None)} — {item['reason']}")
    for item in DIM_RETIRE:
        _log(f"    - 维度 #{item['id']} {_state_of(dim_rows[item['id']], None)} — {item['reason']}")
    for item in DIM_CREATE:
        _log(f"    {'=' if item['name'] in existing_dim_by_name else '+'} 新增维度「{item['name']}」"
             f"→ {item['patch']['target_column']}（bound={item['patch']['bound_object_key']}）")

    # ── 2. 数据集 / 看板 / 图表计划 ──
    _log(f"\n[2] 数据集 {len(CHARTS)} 个（语义 {sum(1 for c in CHARTS if not _is_sql(c))} "
         f"+ SQL {sum(1 for c in CHARTS if _is_sql(c))}，可用源 [{SITE_SOURCE}]）")
    for c in CHARTS:
        eid = ds_ids.get(_dataset_name(c))
        tag = "SQL" if _is_sql(c) else "语义"
        _log(f"    [{'=' if eid else '+'}][{tag}] {(_dataset_name(c))}")
    _log(f"\n[3] 看板：{'已存在 #' + str(did) if did else '+ 新建'} 《{DASH_NAME}》；"
         f"图表 {len(CHARTS)} 张（同名 {len([c for c in CHARTS if c['title'] in have_charts])} 张将对齐更新）")

    if not apply:
        _log("\n=== DRY-RUN 结束（未写任何一行）。加 --apply 落库。")
        return

    # ── APPLY：字典修正（字典写入口） ──
    from backend.modules.catalog.services import metrics_service as ms
    _log("\n=== APPLY：字典修正")
    for item in METRIC_FIXES:
        if _state_of(metric_rows[item["id"]], item["patch"]["display_name"]) != "已对齐":
            ms.update_metric(int(item["id"]), dict(item["patch"]))
        _log(f"    ~ #{item['id']} → {item['patch']['display_name']}")
    for item in METRIC_RETIRE:
        if int(metric_rows[item["id"]]["is_active"]) == 0:
            _log(f"    = 指标 #{item['id']} 已退役，跳过")
            continue
        ms.update_metric(int(item["id"]), {"is_active": 0})
        _log(f"    - 指标 #{item['id']} {metric_rows[item['id']]['name']} is_active=0")
    for item in DIM_RETIRE:
        if int(dim_rows[item["id"]]["is_active"]) == 0:
            _log(f"    = 维度 #{item['id']} 已退役，跳过")
            continue
        ms.update_dimension(int(item["id"]), {"is_active": 0})
        _log(f"    - 维度 #{item['id']} {dim_rows[item['id']]['name']} is_active=0")
    for item in DIM_CREATE:
        if item["name"] in existing_dim_by_name:
            _log(f"    = 维度「{item['name']}」已存在 #{existing_dim_by_name[item['name']]}，跳过")
            continue
        saved = ms.create_dimension(dict(item["patch"]))
        _log(f"    + 新建维度「{item['name']}」#{saved['id']}")

    # ── APPLY：数据集 ──
    _log("\n=== APPLY：数据集")
    dataset_ids: dict[str, int] = {}
    for c in CHARTS:
        name = _dataset_name(c)
        wanted = _dataset_payload(c)
        eid = ds_ids.get(name)
        if eid:
            patch = _dataset_stale(dataset_service.get_dataset(eid) or {}, wanted, c)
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
            _log(f"    - 删除控件卡《{nm}》#{cid}")

    # ── 收尾核对：字典 + 结构 + 逐图治理口真取数 ──
    _log("\n=== 落库后核对")
    after_m = {int(r["id"]): r for r in execute_query(
        "SELECT id, name, is_active FROM adh_metrics WHERE id IN (52,48,49,53,54,55)")}
    after_d = {int(r["id"]): r for r in execute_query(
        "SELECT id, name, is_active FROM adh_dimensions WHERE id = 36")}
    bad = []
    for item in METRIC_FIXES:
        want = item["patch"]["display_name"]
        if str(after_m[item["id"]]["name"]) != want:
            bad.append(f"#{item['id']}≠{want}")
    for item in METRIC_RETIRE:
        if int(after_m[item["id"]]["is_active"]) == 1:
            bad.append(f"#{item['id']}未退役")
    for item in DIM_RETIRE:
        if int(after_d[item["id"]]["is_active"]) == 1:
            bad.append(f"dim#{item['id']}未退役")
    for item in DIM_CREATE:
        got = execute_query(
            "SELECT id FROM adh_dimensions WHERE name=%s AND is_active=1",
            (item["name"],), fetchone=True)
        if not got:
            bad.append(f"维度「{item['name']}」未落库")
    _log(f"    字典：{bad or '全部对齐'}")
    have_titles = {str(r["name"]) for r in execute_query(
        "SELECT name FROM adh_charts WHERE dashboard_id=%s", (did,))}
    missing = [c["title"] for c in CHARTS if c["title"] not in have_titles]
    leftover = [nm for nm in CHARTS_DELETE if nm in have_titles]
    extras = sorted(have_titles - {c["title"] for c in CHARTS} - set(CHARTS_DELETE))
    _log(f"    结构：本脚本 {len(CHARTS) - len(missing)}/{len(CHARTS)} 张在位"
         + (f"；另有脚本外卡片 {extras}（设计模式手动添加，不计失败）" if extras else ""))
    if missing:
        bad += [f"缺卡《{t}》" for t in missing]
    if leftover:
        bad += [f"控件卡未删除《{t}》" for t in leftover]
    empty: list[str] = []
    failed: list[str] = []
    for r in execute_query("SELECT id, name FROM adh_charts WHERE dashboard_id=%s ORDER BY id", (did,)):
        try:
            res = chart_service.refresh_chart(did, int(r["id"]), params={}, user_id=OWNER_ID,
                                              workspace_id=0, username="admin")
            n = int(res.get("row_count") or len(res.get("rows") or []))
            _log(f"    ✓ 《{r['name']}》 取数 {n} 行")
            if n == 0:
                empty.append(r["name"])
        except Exception as e:  # noqa: BLE001 — 单图失败不阻断核验，但必须显式列名
            failed.append(r["name"])
            _log(f"    ✗ 《{r['name']}》 取数失败: {str(e)[:160]}")
    if bad or failed:
        raise SystemExit("[fail] 收尾核对不通过，见上")
    if empty:
        _log(f"    [warn] 以下卡取到 0 行（确认站内确无匹配数据，非静默放过）: {empty}")
    _log(f"\n=== 完成：看板 #{did} 《{DASH_NAME}》，访问路径 /screen/{did}")


if __name__ == "__main__":
    main()
