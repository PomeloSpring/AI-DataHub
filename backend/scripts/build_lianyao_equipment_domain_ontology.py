#!/usr/bin/env python3
"""联耀：设备域扩展本体（B 组 1:1 伴随对象 + C 组 1:N 事件/事实对象）→ equipment 模型。

## 由来（2026-11-28 拍板）

台账主表 t_product_equipment 之外还有 14 张设备相关表（已排除扫描杆）。按"一行代表什么
（粒度/身份）"判据分两类落地到已发布的 equipment 业务模型（model_id=1789467214865307）：

- **B 组（1:1 设备状态快照）**：t_product_device_shadow / t_equipment_operation_environment /
  t_product_equipment_test —— 每设备一行的实时画像。平台「一对象一主表」硬约束下，把它们
  的字面并入 equipment 主表需把 equipment.primary_table 改成 SQL 视图，会牵动 15 条已发布指标
  与跨站路由（风险大、不可逆，且与已上线看板 #1795832688613 冲突）。故按安全等价方案：
  建成 **1:1 伴随对象 + link 回 equipment**（serial_number），语义上可联查、可回退。
- **C 组（1:N 事件/会话/工单/日汇总）**：8 张表各自建对象 + N:1 link 回 equipment。

## 站点门禁

模型 deploy_sites=5 站，但这批表只在 **cn** 实库验证过、且仅 cn 元数据镜像已同步。故新对象
一律用 object_site_rules 收紧到 ['cn']（ontology-modeling §1 的对象级白名单），避免跨站取数
时命中他站不存在/不同构的表。

## 写入通道（唯一合规路径，绝不裸写派生表 —— ontology-modeling §1 / product-capability-first）

canonical doc → save_draft（追加对象，保留既有 20 对象）→ claim 数据产品 → set_object_site_rules
→ activate（级联：展开对象→图谱→知识库）→ _persist_bindings（部署绑定）→ metrics_service 字典
→ 图谱/KB 重建 → 逐对象治理口取数核验。

## 用法

    venv/bin/python -m backend.scripts.build_lianyao_equipment_domain_ontology          # dry-run（含全量撞名校验，不写库）
    venv/bin/python -m backend.scripts.build_lianyao_equipment_domain_ontology --apply  # 落库并发布

## 幂等 / 边界

- 对象按 key 判存在（已在 doc 中则跳过新增，仅对齐 links）；
- 指标/维度按 name 判存在，已存在则 update 对齐（不重复插）；
- 撞名检查：新指标/维度 name/name_en/alias 命中既有活跃行即整体拒写（不制造解析串味）；
- 逐对象取数核验失败显式列名，不静默当成功。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from backend.common.db import execute_query  # noqa: E402
from backend.common.db.metadata_db import get_metadata_conn  # noqa: E402
from backend.modules.catalog.services import metrics_service, ontology_service  # noqa: E402
from backend.modules.catalog.services import ontology_kb_sync, ontology_yaml_import, metadata_service  # noqa: E402
from backend.core import site_service  # noqa: E402

MODEL_ID = 1789467214865307
DS_ID = 1780478236183            # prd-cn
DS_NAME = "prd-cn"
SITE = "cn"
CATALOG = "stardb"
CREATED_BY = "script:build_lianyao_equipment_domain_ontology"
EQUIP_KEY = "equipment"


def _camel(key: str) -> str:
    """对象 key → link join 里的实体 token（与既有 doc 写法一致：patient→Patient）。"""
    return "".join(p[:1].upper() + p[1:] for p in key.split("_"))


# 每个对象：key/display/aliases/table + 属性(props) + 维度(dims) + 指标(metrics)。
# props 供对象属性显示与列名解析；dims/metrics 落字典（域前缀名避撞既有 294 指标/347 维度）。
SPECS: list[dict] = [
    # ── B 组：1:1 设备状态快照（伴随对象，link N:1 → equipment） ──
    dict(
        key="device_realtime_status", display="设备实时状态", table="t_product_device_shadow",
        aliases=["设备影子", "设备实时状态", "在线状态", "设备画像"],
        group="B",
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string", "is_key": True},
            {"column": "model", "name": "影子设备型号", "type": "string"},
            {"column": "online_status", "name": "在线状态", "type": "int",
             "enum": {"0": "未激活", "1": "在线", "2": "离线"}},
            {"column": "status", "name": "激活状态码", "type": "int",
             "enum": {"0": "未激活", "1": "已激活", "2": "已注销", "3": "数据转移中", "4": "数据已转移"}},
            {"column": "binding_company_name", "name": "绑定企业名称", "type": "string"},
            {"column": "charge_mode", "name": "充电模式", "type": "int",
             "enum": {"0": "快充(正常)", "1": "慢充(优化)"}},
        ],
        dims=[
            {"name": "影子在线状态", "name_en": "shadow_online_status", "col": "online_status",
             "category": "分类", "vl": {"0": "未激活", "1": "在线", "2": "离线"}, "aliases": ["实时在线状态"],
             "desc": "设备影子在线状态：0未激活/1在线/2离线"},
            {"name": "影子绑定企业", "name_en": "shadow_binding_company", "col": "binding_company_name",
             "category": "属性", "vl": None, "aliases": [], "desc": "影子表绑定企业名称"},
            {"name": "影子充电模式", "name_en": "shadow_charge_mode", "col": "charge_mode",
             "category": "分类", "vl": {"0": "快充", "1": "慢充"}, "aliases": [], "desc": "0快充/1慢充(优化模式)"},
            {"name": "影子激活日期", "name_en": "shadow_activate_time", "col": "activate_time",
             "category": "时间", "vl": None, "aliases": [], "desc": "设备影子激活时间"},
        ],
        metrics=[
            {"name": "在册影子设备数", "name_en": "shadow_device_count", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT serial_number)", "unit": "台",
             "aliases": ["影子设备总数"], "desc": "影子表去重设备总数（对齐设备域既有口径：不按 del_flag 过滤，设备总数=COUNT(*)）"},
            {"name": "实时在线设备数", "name_en": "shadow_online_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT CASE WHEN online_status = 1 THEN serial_number END)", "unit": "台",
             "aliases": ["在线设备数(影子)"], "desc": "online_status=1 的去重设备数"},
            {"name": "实时离线设备数", "name_en": "shadow_offline_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT CASE WHEN online_status = 2 THEN serial_number END)", "unit": "台",
             "aliases": [], "desc": "online_status=2 的去重设备数"},
            {"name": "服役总扫描案例数", "name_en": "shadow_scan_case_sum", "agg": "SUM",
             "formula": "SUM(scan_case_count)", "unit": "例",
             "aliases": [], "desc": "影子表累计扫描案例数合计"},
            {"name": "服役总维修次数", "name_en": "shadow_service_count_sum", "agg": "SUM",
             "formula": "SUM(service_count)", "unit": "次", "aliases": [], "desc": "影子表累计维修次数合计"},
            {"name": "平均服役时长", "name_en": "shadow_avg_service_length", "agg": "AVG",
             "formula": "AVG(service_total_length)", "unit": "秒", "aliases": [], "desc": "服役总时长(秒)均值"},
        ],
    ),
    dict(
        key="device_environment", display="设备运行环境", table="t_equipment_operation_environment",
        aliases=["设备运行环境", "设备环境", "运行配置"], group="B",
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string", "is_key": True},
            {"column": "os", "name": "操作系统", "type": "string"},
            {"column": "cpu", "name": "CPU型号", "type": "string"},
            {"column": "gpu", "name": "GPU型号", "type": "string"},
            {"column": "memory", "name": "内存大小", "type": "string"},
        ],
        dims=[
            {"name": "运行环境系统", "name_en": "env_os", "col": "os", "category": "属性",
             "vl": None, "aliases": [], "desc": "设备运行环境操作系统"},
            {"name": "运行环境CPU", "name_en": "env_cpu", "col": "cpu", "category": "属性",
             "vl": None, "aliases": [], "desc": "设备运行环境CPU型号"},
            {"name": "运行环境GPU", "name_en": "env_gpu", "col": "gpu", "category": "属性",
             "vl": None, "aliases": [], "desc": "设备运行环境GPU型号"},
        ],
        metrics=[
            {"name": "环境记录数", "name_en": "env_record_count", "agg": "COUNT",
             "formula": "COUNT(*)", "unit": "条", "aliases": [], "desc": "设备运行环境上报记录数"},
            {"name": "环境覆盖设备数", "name_en": "env_device_count", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT serial_number)", "unit": "台", "aliases": [], "desc": "有运行环境记录的去重设备数"},
        ],
    ),

    # ── C 组：1:N 事件/会话/工单/日汇总（对象 + link N:1 → equipment） ──
    dict(
        key="operation_event", display="设备操作事件", table="t_equipment_operation_log", group="C",
        aliases=["设备操作日志", "操作日志", "操作事件"],
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string"},
            {"column": "action", "name": "操作类型", "type": "string"},
            {"column": "site", "name": "操作站点", "type": "string"},
            {"column": "operation_time", "name": "操作时间", "type": "datetime"},
        ],
        dims=[
            {"name": "操作事件类型", "name_en": "op_event_action", "col": "action", "category": "分类",
             "vl": None, "aliases": [], "desc": "设备操作日志的行为类型"},
            {"name": "操作事件站点", "name_en": "op_event_site", "col": "site", "category": "属性",
             "vl": None, "aliases": [], "desc": "操作日志发生区域站点"},
            {"name": "操作事件客户端版本", "name_en": "op_event_cversion", "col": "c_version", "category": "属性",
             "vl": None, "aliases": [], "desc": "操作时客户端版本号"},
            {"name": "操作事件日期", "name_en": "op_event_date", "col": "operation_time", "category": "时间",
             "vl": None, "aliases": [], "desc": "操作时间（天粒度）"},
        ],
        metrics=[
            {"name": "操作事件数", "name_en": "op_event_count", "agg": "COUNT",
             "formula": "COUNT(*)", "unit": "条", "aliases": ["操作日志数"], "desc": "设备操作日志总量"},
            {"name": "操作事件设备数", "name_en": "op_event_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT serial_number)", "unit": "台", "aliases": [], "desc": "产生操作日志的去重设备数"},
            {"name": "操作事件用户数", "name_en": "op_event_users", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT user_code)", "unit": "人", "aliases": [], "desc": "触发操作的去重用户数"},
        ],
    ),
    dict(
        key="scan_session", display="扫描作业会话", table="t_equipment_operation_shadow", group="C",
        aliases=["扫描会话", "作业会话", "操作画像", "扫描作业"],
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string"},
            {"column": "tip_type", "name": "扫描头类型", "type": "int"},
            {"column": "site", "name": "会话站点", "type": "string"},
            {"column": "operation_date", "name": "会话日期", "type": "date"},
            {"column": "os", "name": "操作系统", "type": "string"},
        ],
        dims=[
            {"name": "会话扫描头类型", "name_en": "sess_tip_type", "col": "tip_type", "category": "分类",
             "vl": None, "aliases": [], "desc": "扫描会话使用的扫描仪头类型"},
            {"name": "会话站点", "name_en": "sess_site", "col": "site", "category": "属性",
             "vl": None, "aliases": [], "desc": "扫描作业发生区域站点"},
            {"name": "会话操作系统", "name_en": "sess_os", "col": "os", "category": "属性",
             "vl": None, "aliases": [], "desc": "扫描作业客户端操作系统"},
            {"name": "会话日期", "name_en": "sess_date", "col": "operation_date", "category": "时间",
             "vl": None, "aliases": [], "desc": "扫描作业操作日期（天粒度）"},
        ],
        metrics=[
            {"name": "扫描会话数", "name_en": "sess_count", "agg": "COUNT",
             "formula": "COUNT(*)", "unit": "条", "aliases": ["作业会话数"], "desc": "扫描作业会话事务数"},
            {"name": "会话扫描次数合计", "name_en": "sess_scan_qty_sum", "agg": "SUM",
             "formula": "SUM(scan_quantity)", "unit": "次", "aliases": [], "desc": "扫描次数累计"},
            {"name": "会话扫描耗时合计", "name_en": "sess_scan_time_sum", "agg": "SUM",
             "formula": "SUM(scan_consume_time)", "unit": "秒", "aliases": [], "desc": "扫描消费时长累计(秒)"},
            {"name": "会话优化次数合计", "name_en": "sess_refine_sum", "agg": "SUM",
             "formula": "SUM(refine_quantity)", "unit": "次", "aliases": [], "desc": "优化次数累计"},
            {"name": "会话优化失败率", "name_en": "sess_refine_fail_rate", "agg": "NONE",
             "formula": "SUM(refine_fail_quantity) / NULLIF(SUM(refine_quantity), 0)", "unit": "%",
             "aliases": [], "desc": "优化失败次数 / 优化总次数，0~1"},
            {"name": "会话平均电量消耗", "name_en": "sess_avg_battery", "agg": "AVG",
             "formula": "AVG(battery_consumption)", "unit": "%", "aliases": [], "desc": "单次会话电量下降均值"},
        ],
    ),
    dict(
        key="device_alarm", display="设备报警", table="t_equipment_warning_log", group="C",
        aliases=["设备报警", "报警日志", "设备告警", "预警"],
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string"},
            {"column": "level", "name": "报警级别", "type": "string"},
            {"column": "type_name", "name": "报警分类", "type": "string"},
            {"column": "warning_time", "name": "报警时间", "type": "datetime"},
        ],
        dims=[
            {"name": "报警级别", "name_en": "alarm_level", "col": "level", "category": "分类",
             "vl": None, "aliases": [], "desc": "设备报警日志级别"},
            # 2026-11-28 建板核验：type_name 实库 2.77M 行全 NULL，维度已退役（is_active=0），
            # 分析位由「报警硬件模块」(hardware) 接替，见 build_lianyao_equipment_ops_dashboard.py
            {"name": "报警分类", "name_en": "alarm_type_name", "col": "type_name", "category": "分类",
             "vl": None, "aliases": [], "desc": "设备报警分类名称"},
            {"name": "报警站点", "name_en": "alarm_site", "col": "site", "category": "属性",
             "vl": None, "aliases": [], "desc": "报警发生区域站点"},
            {"name": "报警日期", "name_en": "alarm_date", "col": "warning_time", "category": "时间",
             "vl": None, "aliases": [], "desc": "报警时间（天粒度）"},
        ],
        metrics=[
            {"name": "报警事件数", "name_en": "alarm_count", "agg": "COUNT",
             "formula": "COUNT(*)", "unit": "条", "aliases": ["报警日志数"], "desc": "设备报警日志总量"},
            {"name": "报警设备数", "name_en": "alarm_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT serial_number)", "unit": "台", "aliases": [], "desc": "触发过报警的去重设备数"},
        ],
    ),
    dict(
        key="device_heartbeat", display="设备心跳日志", table="t_product_equipment_health_log", group="C",
        aliases=["设备心跳", "心跳日志", "健康日志", "设备健康"],
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string"},
            {"column": "online_status", "name": "心跳在线状态", "type": "int",
             "enum": {"0": "未激活", "1": "在线", "2": "离线"}},
            {"column": "site", "name": "心跳站点", "type": "string"},
            {"column": "create_time", "name": "心跳时间", "type": "datetime"},
        ],
        dims=[
            {"name": "心跳在线状态", "name_en": "hb_online_status", "col": "online_status", "category": "分类",
             "vl": {"0": "未激活", "1": "在线", "2": "离线"}, "aliases": [], "desc": "心跳上报时在线状态"},
            {"name": "心跳站点", "name_en": "hb_site", "col": "site", "category": "属性",
             "vl": None, "aliases": [], "desc": "心跳上报区域站点"},
            {"name": "心跳日期", "name_en": "hb_date", "col": "create_time", "category": "时间",
             "vl": None, "aliases": [], "desc": "心跳创建时间（天粒度）"},
        ],
        metrics=[
            {"name": "心跳事件数", "name_en": "hb_count", "agg": "COUNT",
             "formula": "COUNT(*)", "unit": "条", "aliases": ["健康日志数"], "desc": "设备心跳/健康上报日志量"},
            {"name": "心跳上报设备数", "name_en": "hb_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT serial_number)", "unit": "台", "aliases": [], "desc": "有健康上报的去重设备数"},
        ],
    ),
    dict(
        key="device_action", display="用户设备操作行为", table="t_equipment_user_action_log", group="C",
        aliases=["用户操作行为", "设备操作行为", "用户行为日志"],
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string"},
            {"column": "user_code", "name": "操作用户编码", "type": "string"},
            {"column": "company_name", "name": "操作公司名称", "type": "string"},
            {"column": "operation_date", "name": "行为日期", "type": "date"},
        ],
        dims=[
            {"name": "行为站点", "name_en": "act_site", "col": "site", "category": "属性",
             "vl": None, "aliases": [], "desc": "用户操作行为区域站点"},
            {"name": "行为公司", "name_en": "act_company", "col": "company_name", "category": "属性",
             "vl": None, "aliases": [], "desc": "操作用户所属公司名称"},
            {"name": "行为日期", "name_en": "act_date", "col": "operation_date", "category": "时间",
             "vl": None, "aliases": [], "desc": "用户操作行为日期（天粒度）"},
        ],
        metrics=[
            {"name": "用户行为记录数", "name_en": "act_count", "agg": "COUNT",
             "formula": "COUNT(*)", "unit": "条",
             "aliases": [], "desc": "用户在设备上操作行为量（对齐设备域口径：不按 del_flag 过滤）"},
            {"name": "行为活跃用户数", "name_en": "act_users", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT user_code)", "unit": "人",
             "aliases": [], "desc": "有操作行为的去重用户数"},
            {"name": "行为触达设备数", "name_en": "act_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT serial_number)", "unit": "台",
             "aliases": [], "desc": "被操作过的去重设备数"},
            {"name": "行为触达企业数", "name_en": "act_companies", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT company_code)", "unit": "家",
             "aliases": [], "desc": "产生操作行为的去重企业数"},
        ],
    ),
    dict(
        key="permission_sync", display="设备权限同步记录", table="t_product_equipment_premission_log", group="C",
        aliases=["权限同步", "设备权限日志", "权限下发记录"],
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string"},
            {"column": "sync_status", "name": "同步状态", "type": "int", "enum": {"0": "未同步", "1": "已同步"}},
            {"column": "site", "name": "权限站点", "type": "string"},
            {"column": "create_time", "name": "权限日志时间", "type": "datetime"},
        ],
        dims=[
            {"name": "权限同步状态", "name_en": "perm_sync_status", "col": "sync_status", "category": "分类",
             "vl": {"0": "未同步", "1": "已同步"}, "aliases": [], "desc": "客户端权限同步状态"},
            {"name": "权限触发事件", "name_en": "perm_log_event", "col": "log_event_describe", "category": "分类",
             "vl": None, "aliases": [], "desc": "权限日志触发事件描述"},
            {"name": "权限操作用户类型", "name_en": "perm_user_type", "col": "user_type", "category": "分类",
             "vl": None, "aliases": [], "desc": "操作人类型（普通/内部/医院/技工所/经销商等）"},
            {"name": "权限日志日期", "name_en": "perm_date", "col": "create_time", "category": "时间",
             "vl": None, "aliases": [], "desc": "权限同步日志创建时间（天粒度）"},
        ],
        metrics=[
            {"name": "权限同步日志数", "name_en": "perm_log_count", "agg": "COUNT",
             "formula": "COUNT(*)", "unit": "条", "aliases": [], "desc": "权限下发/同步日志量"},
            {"name": "权限已同步数", "name_en": "perm_synced", "agg": "COUNT",
             "formula": "COUNT(CASE WHEN sync_status = 1 THEN 1 END)", "unit": "条", "aliases": [], "desc": "客户端已同步记录数"},
            {"name": "权限同步成功率", "name_en": "perm_sync_rate", "agg": "NONE",
             "formula": "COUNT(CASE WHEN sync_status = 1 THEN 1 END) / NULLIF(COUNT(*), 0)", "unit": "%",
             "aliases": [], "desc": "已同步 / 总量，0~1"},
            {"name": "权限变更设备数", "name_en": "perm_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT serial_number)", "unit": "台", "aliases": [], "desc": "有权限同步记录的去重设备数"},
        ],
    ),
    dict(
        key="service_ticket", display="设备售后工单", table="t_product_equipment_tickets", group="C",
        aliases=["售后工单", "设备工单", "维修工单", "SFDC工单"],
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string"},
            {"column": "case_status", "name": "工单状态", "type": "string"},
            {"column": "issue_category", "name": "问题分类", "type": "string"},
            {"column": "warranty_status", "name": "保修状态", "type": "string"},
            {"column": "repair_status", "name": "维修状态", "type": "int", "enum": {"1": "待维修", "2": "已维修"}},
            {"column": "case_created_date", "name": "工单创建时间", "type": "datetime"},
        ],
        dims=[
            {"name": "工单SF状态", "name_en": "ticket_case_status", "col": "case_status", "category": "分类",
             "vl": None, "aliases": [], "desc": "售后工单（SFDC Case）状态"},
            {"name": "工单问题分类", "name_en": "ticket_issue_category", "col": "issue_category", "category": "分类",
             "vl": None, "aliases": [], "desc": "工单问题分类"},
            {"name": "工单保修状态", "name_en": "ticket_warranty_status", "col": "warranty_status", "category": "分类",
             "vl": None, "aliases": [], "desc": "工单关联保修状态"},
            {"name": "工单维修状态", "name_en": "ticket_repair_status", "col": "repair_status", "category": "分类",
             "vl": {"1": "待维修", "2": "已维修"}, "aliases": [], "desc": "1待维修/2已维修"},
            {"name": "工单优先级", "name_en": "ticket_priority", "col": "case_priority", "category": "分类",
             "vl": None, "aliases": [], "desc": "工单优先级"},
            {"name": "工单创建日期", "name_en": "ticket_created_date", "col": "case_created_date", "category": "时间",
             "vl": None, "aliases": [], "desc": "工单创建时间（天粒度）"},
        ],
        metrics=[
            {"name": "售后工单数", "name_en": "ticket_count", "agg": "COUNT",
             "formula": "COUNT(*)", "unit": "单", "aliases": ["工单总数"],
             "desc": "设备售后工单量（对齐设备域口径：不按 del_flag 过滤）"},
            {"name": "工单已关闭数", "name_en": "ticket_closed", "agg": "COUNT",
             "formula": "COUNT(CASE WHEN is_closed = 1 THEN 1 END)", "unit": "单",
             "aliases": [], "desc": "已关闭工单数"},
            {"name": "工单关闭率", "name_en": "ticket_close_rate", "agg": "NONE",
             "formula": "COUNT(CASE WHEN is_closed = 1 THEN 1 END) / NULLIF(COUNT(*), 0)",
             "unit": "%", "aliases": [], "desc": "已关闭 / 总数，0~1"},
            {"name": "待维修工单数", "name_en": "ticket_wait_repair", "agg": "COUNT",
             "formula": "COUNT(CASE WHEN repair_status = 1 THEN 1 END)", "unit": "单",
             "aliases": [], "desc": "repair_status=1 待维修"},
            {"name": "售后工单设备数", "name_en": "ticket_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT serial_number)", "unit": "台",
             "aliases": [], "desc": "报修过的去重设备数"},
        ],
    ),
    dict(
        key="device_daily_flow", display="设备日数据流", table="dws_equipment_dataflow_daily", group="C",
        aliases=["设备数据流", "数据流日汇总", "日数据流"],
        props=[
            {"column": "serial_number", "name": "设备序列号", "type": "string"},
            {"column": "connection_type", "name": "连接类型", "type": "int", "enum": {"0": "有线", "1": "无线"}},
            {"column": "dealer_company_name", "name": "归属经销商", "type": "string"},
            {"column": "stat_date", "name": "统计日期", "type": "date"},
        ],
        dims=[
            {"name": "数据流连接类型", "name_en": "flow_connection_type", "col": "connection_type", "category": "分类",
             "vl": {"0": "有线", "1": "无线"}, "aliases": [], "desc": "设备数据流连接类型"},
            {"name": "数据流设备状态", "name_en": "flow_status", "col": "status", "category": "分类",
             "vl": {"0": "未激活", "1": "已激活", "2": "已注销", "3": "数据转移中", "4": "数据已转移"},
             "aliases": [], "desc": "日汇总快照的设备状态"},
            {"name": "数据流经销商", "name_en": "flow_dealer", "col": "dealer_company_name", "category": "属性",
             "vl": None, "aliases": [], "desc": "归属经销商名称（非经销商设备为空）"},
            {"name": "数据流统计日期", "name_en": "flow_stat_date", "col": "stat_date", "category": "时间",
             "vl": None, "aliases": [], "desc": "日汇总统计日期"},
        ],
        metrics=[
            {"name": "数据流案例数", "name_en": "flow_case_sum", "agg": "SUM",
             "formula": "SUM(case_count)", "unit": "例", "aliases": [], "desc": "区间案例数合计"},
            {"name": "数据流订单数", "name_en": "flow_order_sum", "agg": "SUM",
             "formula": "SUM(order_count)", "unit": "单", "aliases": [], "desc": "区间订单数合计"},
            {"name": "数据流送企订单数", "name_en": "flow_lab_sum", "agg": "SUM",
             "formula": "SUM(lab_count)", "unit": "单", "aliases": [], "desc": "发往经销商绑定企业订单数合计"},
            {"name": "数据流活跃设备数", "name_en": "flow_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT serial_number)", "unit": "台", "aliases": [], "desc": "有数据流上报的去重设备数"},
            {"name": "数据流无线设备数", "name_en": "flow_wireless_devices", "agg": "COUNT_DISTINCT",
             "formula": "COUNT(DISTINCT CASE WHEN connection_type = 1 THEN serial_number END)", "unit": "台",
             "aliases": [], "desc": "connection_type=1 无线的去重设备数"},
        ],
    ),
]

_SYNC_TABLES = sorted({s["table"] for s in SPECS})


def _log(msg: str = "") -> None:
    print(msg, flush=True)


def _load_doc() -> dict:
    with get_metadata_conn() as c:
        with c.cursor() as cur:
            cur.execute("SELECT json_content FROM adh_ontology_models WHERE id=%s", (MODEL_ID,))
            jr = cur.fetchone()
    doc = jr["json_content"]
    return doc if isinstance(doc, dict) else json.loads(doc)


def _occupied_names(table: str, keep_keys: set) -> tuple[set, dict]:
    """既有活跃行的 name/name_en 集合 + 别名归属（keep_keys 内对象的行排除，属本次收敛对象）。"""
    names, alias_owner = set(), {}
    with get_metadata_conn() as c:
        with c.cursor() as cur:
            cur.execute(
                f"SELECT name, name_en, aliases, COALESCE(bound_object_key,'') bok FROM {table} WHERE is_active=1")
            for r in cur.fetchall():
                if str(r.get("bok") or "") in keep_keys:
                    continue
                names.add(str(r["name"]).strip())
                if r.get("name_en"):
                    names.add(str(r["name_en"]).strip())
                raw = r["aliases"]
                al = json.loads(raw) if isinstance(raw, (str, bytes)) and raw else (raw or [])
                for a in (al if isinstance(al, list) else []):
                    alias_owner.setdefault(str(a).strip(), r["name"])
    return names, alias_owner


def preflight(doc: dict) -> list[str]:
    problems: list[str] = []
    existing_keys = {str(o.get("key")) for o in doc.get("objects", [])}
    new_keys = {s["key"] for s in SPECS} - existing_keys
    keep = {s["key"] for s in SPECS}

    for tbl, kind, getter in (("adh_metrics", "指标", "metrics"), ("adh_dimensions", "维度", "dims")):
        names, alias_owner = _occupied_names(tbl, keep)
        for s in SPECS:
            for m in s[getter]:
                nm = m["name"]
                if nm in names and s["key"] in new_keys:
                    problems.append(f"{kind}名已存在: {nm}（对象 {s['key']}）")
                en = m.get("name_en") or m.get("col")
                if en and en in names:
                    problems.append(f"{kind}英文句柄已占用: {en}（{nm}）")
                for a in (m.get("aliases") or []):
                    if a in names:
                        problems.append(f"{kind}别名撞既有名: {a}（{nm}）")
                    elif a in alias_owner:
                        problems.append(f"{kind}别名已被「{alias_owner[a]}」占用: {a}（{nm}）")
    # 对象 key 冲突
    from backend.modules.catalog.services.ontology_service import object_identity_key
    for s in SPECS:
        if s["key"] in existing_keys:
            continue
        mine = object_identity_key(s["key"])
        cur_rows = execute_query("SELECT DISTINCT object_key FROM adh_ontology_objects WHERE is_active=1") or []
        for r in cur_rows:
            if object_identity_key(str(r["object_key"])) == mine and str(r["object_key"]) != s["key"]:
                problems.append(f"对象 key 身份冲突: {r['object_key']} vs {s['key']}")
    return problems


def _db_type(dt) -> str:
    d = str(dt or "").lower()
    if "date" in d and "time" in d:
        return "datetime"
    if d.startswith("date"):
        return "date"
    if "int" in d:
        return "int"
    if any(k in d for k in ("decimal", "numeric", "float", "double")):
        return "number"
    return "string"


_MIRROR_CACHE: dict[str, dict] = {}


def _mirror_lookup(table: str) -> dict:
    """物理列镜像 {lower_name: {column, name, type}}（自动补齐对象属性时取业务名/类型）。
    业务名优先用 business_desc（已随元数据同步入镜像），次选 comment，再退裸列名。"""
    if table not in _MIRROR_CACHE:
        rows = execute_query(
            "SELECT column_name, data_type, business_desc, column_comment "
            "FROM adh_column_metadata WHERE datasource_id=%s AND table_name=%s", (DS_ID, table)) or []
        m: dict[str, dict] = {}
        for r in rows:
            cn = str(r["column_name"])
            nm = str(r.get("business_desc") or r.get("column_comment") or cn).strip() or cn
            m[cn.lower()] = {"column": cn, "name": nm, "type": _db_type(r.get("data_type"))}
        _MIRROR_CACHE[table] = m
    return _MIRROR_CACHE[table]


def _full_properties(spec: dict) -> list[dict]:
    """对象属性 = 显式 props ∪ 维度物理列 ∪ 指标公式引用的全部列。

    metrics_service._require_formula_matches_object 硬要求：指标口径里出现的每个列名，
    都必须在归属对象的 properties[].column 中登记（否则视为跨对象错绑、静默返回 0，拒落库）。
    仅为公式执行补登记的列，业务名/类型取自物理列镜像（已同步且带 business_desc），
    不是把物理细节外泄——它们本就是该主表的真实业务列。
    """
    from backend.modules.catalog.services.metrics_service import _formula_columns
    props: list[dict] = []
    seen: set[str] = set()

    def add(column, name, typ, is_key=False, enum=None):
        c = str(column).split(".")[-1].strip()
        if not c or c.lower() in seen:
            return
        seen.add(c.lower())
        props.append({"column": c, "name": name or c, "type": typ or "string",
                      "is_key": bool(is_key), "enum": enum or []})

    for p in spec["props"]:
        add(p["column"], p.get("name"), p.get("type", "string"), p.get("is_key"), p.get("enum"))
    for d in spec.get("dims", []):
        add(d["col"], d["name"], "string", False, d.get("vl"))
    mirror = _mirror_lookup(spec["table"])
    for m in spec.get("metrics", []):
        for col in sorted(_formula_columns(m["formula"])):
            info = mirror.get(col)
            add(info["column"] if info else col,
                info["name"] if info else col,
                info["type"] if info else "string")
    return props


def _build_object(spec: dict) -> dict:
    camel = _camel(spec["key"])
    obj = {
        "key": spec["key"],
        "display_name": spec["display"],
        "aliases": spec["aliases"],
        "description": f"设备域对象（主表 {spec['table']}），以 serial_number 关联 equipment。{spec.get('desc', '')}",
        "primary_table": spec["table"],
        "source_ref": f"{CATALOG}.{spec['table']}",
        "properties": _full_properties(spec),
        "links": [
            {"target": EQUIP_KEY, "type": spec["key"] + "_of_equipment",
             "join": f"{camel}.serial_number = Equipment.serial_number",
             "cardinality": "N:1", "description": "关联到设备台账"}
        ],
        "metrics": [m["name"] for m in spec["metrics"]],
    }
    return obj


def _ensure_in_doc(doc: dict, by_key: dict, spec: dict) -> tuple[str, int]:
    """幂等把 spec 落进 doc：不存在→整体新增；已存在→补齐缺失属性/links（把存量对象口径
    收敛到指标公式可执行）。返回 (动作描述, 补齐属性数)，不改其它字段。"""
    obj = _build_object(spec)
    cur = by_key.get(spec["key"])
    if cur is None:
        doc["objects"].append(obj)
        by_key[spec["key"]] = obj
        return ("新增", len(obj["properties"]))
    have = {str(p.get("column", "")).split(".")[-1].strip().lower()
            for p in (cur.get("properties") or [])}
    added = 0
    for p in obj["properties"]:
        if p["column"].lower() not in have:
            cur.setdefault("properties", []).append(p)
            have.add(p["column"].lower())
            added += 1
    if not cur.get("links"):
        cur["links"] = obj["links"]
    return ("补齐属性", added)


def _apply_dicts(spec: dict, apply: bool) -> None:
    for m in spec["metrics"]:
        payload = {"display_name": m["name"], "name": m["name_en"],
                   "calculation_type": m["agg"], "expression": m["formula"],
                   "unit": m["unit"], "description": m["desc"], "aliases": m.get("aliases") or [],
                   "category": "设备", "bound_object_key": spec["key"], "target_table": spec["table"]}
        row = execute_query("SELECT id FROM adh_metrics WHERE name=%s", (m["name"],), fetchone=True)
        if not apply:
            _log(f"    [{'~' if row else '+'}] 指标 {m['name']}")
            continue
        if row:
            metrics_service.update_metric(int(row["id"]), payload)
        else:
            res = metrics_service.create_metric(payload)
            _log(f"    + 指标 #{res['id']} {m['name']}")
    for d in spec["dims"]:
        payload = {"display_name": d["name"], "name_en": d["name_en"],
                   "target_table": spec["table"], "target_column": d["col"],
                   "category": d["category"], "description": d["desc"],
                   "bound_object_key": spec["key"], "aliases": d.get("aliases") or [],
                   "value_labels": d.get("vl"), "certified": 0}
        row = execute_query("SELECT id FROM adh_dimensions WHERE name=%s", (d["name"],), fetchone=True)
        if not apply:
            _log(f"    [{'~' if row else '+'}] 维度 {d['name']} → {d['col']}")
            continue
        if row:
            metrics_service.update_dimension(int(row["id"]), payload)
        else:
            res = metrics_service.create_dimension(payload)
            _log(f"    + 维度 #{res['id']} {d['name']}")


def main() -> int:
    ap = argparse.ArgumentParser(description="设备域扩展本体（B 伴随 + C 事件）→ equipment 模型")
    ap.add_argument("--apply", action="store_true")
    apply = bool(ap.parse_args().apply)
    _log(f"== 设备域扩展本体（{'APPLY' if apply else 'DRY-RUN'}）模型 {MODEL_ID} ==")

    # 0) 元数据镜像同步（幂等，缺列补齐才不会被 planner 判不可编译）
    _log("\n[0] 元数据镜像同步")
    for t in _SYNC_TABLES:
        with get_metadata_conn() as c:
            with c.cursor() as cur:
                cur.execute("SELECT COUNT(*) n FROM adh_column_metadata WHERE datasource_id=%s AND table_name=%s",
                            (DS_ID, t))
                have = cur.fetchone()["n"]
        if have:
            _log(f"    = {t} 已同步（{have} 列）")
        else:
            _log(f"    + {t} 待同步" + ("" if not apply else
                 " → " + str(metadata_service.MetadataService.sync_table_columns(DS_ID, t).get("message"))))

    doc = _load_doc()
    problems = preflight(doc)
    for p in problems:
        _log(f"[preflight][FAIL] {p}")
    if problems:
        _log("[FATAL] 撞名/冲突未过，未写入任何内容（请改名后重跑）")
        return 2

    by_key = {str(o.get("key")): o for o in doc.get("objects", [])}
    _log(f"\n[1] 对象：doc 现有 {len(by_key)} 个，本批规格 {len(SPECS)} 个")
    for s in SPECS:
        obj = _build_object(s)          # properties = props ∪ 维度列 ∪ 公式列
        cur = by_key.get(s["key"])
        have = {str(p.get("column", "")).split(".")[-1].strip().lower()
                for p in ((cur or {}).get("properties") or [])}
        need = [p["column"] for p in obj["properties"] if p["column"].lower() not in have]
        tag = "已存在" if cur else "新增"
        extra = (f"  补属性{len(need)}: {','.join(need[:10])}" if cur and need else "")
        _log(f"    [{tag}] {s['key']}「{s['display']}」 ← {s['table']}  [{s['group']}组] "
             f"link→equipment(N:1)  属性{len(obj['properties'])}{extra}  "
             f"指标{len(s['metrics'])}/维度{len(s['dims'])}")

    n_metric = sum(len(s["metrics"]) for s in SPECS)
    n_dim = sum(len(s["dims"]) for s in SPECS)
    _log(f"\n[2] 字典登记计划：指标 {n_metric} 条 + 维度 {n_dim} 条（全部 bound 到各新对象）")
    if not apply:
        for s in SPECS:
            _log(f"  —— {s['key']}")
            _apply_dicts(s, False)
        _log("\n=== DRY-RUN 结束（未写本体/字典）。加 --apply 落库并发布。")
        return 0

    # APPLY：doc 落对象（新增/补齐属性）→ save_draft → claim → 站点门禁 → activate → bindings → dicts → graph/kb
    _log("\n=== APPLY：canonical doc 落对象（新增 + 补齐公式属性）+ save_draft")
    n_add = n_patch = 0
    for s in SPECS:
        act, cnt = _ensure_in_doc(doc, by_key, s)
        if act == "新增":
            n_add += 1
        elif cnt:
            n_patch += 1
            _log(f"    补齐 {cnt} 属性 → {s['key']}")
    saved = ontology_service.save_draft(MODEL_ID, json.dumps(doc, ensure_ascii=False, indent=2))
    for w in saved.get("validation_warnings") or []:
        _log(f"    [warn] {w}")
    _log(f"    新增 {n_add} / 补齐 {n_patch} 对象，doc.objects={len(doc['objects'])} 已保存")

    _log("=== APPLY：claim 数据产品（激活门禁）")
    from backend.scripts import claim_ontology_tables_as_products as claim
    cres = claim.claim_model(MODEL_ID, dry_run=False, owner=CREATED_BY)
    _log(f"    claimed={cres.get('claimed') or '（无缺项）'} gate_missing={cres.get('gate_missing') or '（空=通过）'}")

    _log(f"=== APPLY：新对象站点门禁 → 仅 [{SITE}]")
    rules = site_service.model_object_site_rules(MODEL_ID) or {}
    for s in SPECS:
        rules[s["key"]] = [SITE]
    site_service.set_model_object_site_rules(MODEL_ID, rules)
    _log(f"    object_site_rules 已写入 {len(SPECS)} 个对象 → [{SITE}]")

    _log("=== APPLY：activate（级联：展开对象→枚举→图谱→知识库）")
    model = ontology_service.activate(MODEL_ID)
    _log(f"    已激活 status={model.get('status')} objects={model.get('object_count')}")

    _log("=== APPLY：部署绑定对账（reconcile_deploy_bindings，与 activate step3 同源，非破坏性）")
    # 不得用 _persist_bindings 逐对象多次调用：它 step1 会先按 model_id+datasource 废弃全部 active
    # 再按传入 doc 重建——单对象 doc 会互相把上一个对象的绑定挨废掉，只剩最后一个 active
    # （且会连带挨废存量 20 个对象的绑定，看板直接挂）。reconcile_deploy_bindings 只写缺行/
    # 改形状的行、不动未变行、不批量废弃——才能安全修复被误废的全模型绑定。
    # 传完整 doc（含全部 30 对象）：新对象带显式 execution_binding，其余按 primary_table 派生。
    spec_by_key = {s["key"]: s for s in SPECS}
    bdoc = dict(doc)
    bdoc["datasource_id"] = DS_ID
    bdoc["datasource_name"] = DS_NAME
    for o in bdoc.get("objects") or []:
        sp = spec_by_key.get(str(o.get("key")))
        if sp:
            o["execution_binding"] = {"bind_kind": "primary", "physical_table": sp["table"],
                                      "datasource_name": DS_NAME, "query_mode": "raw_source",
                                      "allow_full_scan": 1, "sync_state": "bound"}
    rst = ontology_yaml_import.reconcile_deploy_bindings(bdoc, MODEL_ID, DS_ID)
    _log(f"    registered={len(rst.get('registered') or [])} "
         f"refreshed={len(rst.get('refreshed') or [])} "
         f"deprecated={len(rst.get('deprecated') or [])} "
         f"unchanged={rst.get('unchanged')} drift={len(rst.get('drift') or [])}")

    _log("\n=== APPLY：指标/维度字典")
    for s in SPECS:
        _log(f"  —— {s['key']}")
        _apply_dicts(s, True)

    _log("\n=== APPLY：图谱重建 + 知识库同步")
    g = ontology_yaml_import._rebuild_graph(DS_ID, "business")
    _log(f"[graph] {'ok tables=' + str(g.get('tables')) + ' relations=' + str(g.get('relations')) if g.get('success') else 'warn: ' + str(g.get('error') or g.get('message'))[:160]}")
    kb = ontology_kb_sync.sync_model_to_qmind(MODEL_ID)
    _log(f"[kb] synced={kb.get('synced')} {'' if kb.get('synced') else '（原因 ' + str(kb.get('skipped')) + '，可本体页重试）'}")

    # 收尾核验：对象展开 + 绑定 + 字典落地
    _log("\n=== 落库后核对")
    bad = []
    for s in SPECS:
        orow = execute_query("SELECT id FROM adh_ontology_objects WHERE model_id=%s AND object_key=%s AND is_active=1",
                             (MODEL_ID, s["key"]), fetchone=True)
        if not orow:
            bad.append(f"对象未展开: {s['key']}")
        bind = execute_query("SELECT id FROM adh_ontology_bindings WHERE object_key=%s AND datasource_id=%s AND status='active'",
                             (s["key"], DS_ID), fetchone=True)
        if not bind:
            bad.append(f"绑定未生效: {s['key']}")
        for m in s["metrics"]:
            if not execute_query("SELECT id FROM adh_metrics WHERE name=%s AND bound_object_key=%s",
                                 (m["name"], s["key"]), fetchone=True):
                bad.append(f"指标未落: {m['name']}")
        for d in s["dims"]:
            if not execute_query("SELECT id FROM adh_dimensions WHERE name=%s AND bound_object_key=%s",
                                 (d["name"], s["key"]), fetchone=True):
                bad.append(f"维度未落: {d['name']}")
    # 全局回归护栏：本模型自有源上凡 doc 声明了 primary_table 的对象都必须有 active 绑定
    # （防止绑定对账把存量对象的绑定挨废掉——历史事故：逐对象 _persist_bindings 挨废 46 个）。
    doc_tables = {str(o.get("key")): o for o in doc.get("objects") or [] if o.get("primary_table")}
    active_keys = {str(r["object_key"]) for r in execute_query(
        "SELECT DISTINCT object_key FROM adh_ontology_bindings "
        "WHERE model_id=%s AND datasource_id=%s AND status='active'", (MODEL_ID, DS_ID)) or []}
    lost = sorted(k for k in doc_tables if k not in active_keys)
    if lost:
        bad.append(f"自有源丢失 active 绑定的对象({len(lost)}): {','.join(lost[:20])}")
    _log(f"    自有源绑定覆盖：doc 声明主表对象 {len(doc_tables)}，active {len(active_keys)}，缺失 {lost or '无'}")
    _log(f"    结构/字典核对：{bad or '全部通过'}")
    if bad:
        raise SystemExit("[fail] 落库核对不通过，见上")
    _log(f"\n=== 完成：设备域新增 {len(SPECS)} 对象 / {n_metric} 指标 / {n_dim} 维度（站点 [{SITE}]），"
         f"模型 {MODEL_ID} 已重新发布")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
