"""多语言管理服务（独立管理台 + 看板/字典就地编辑双入口共用同一份 i18n 真源）。

为什么需要它：
- 双入口读写同一份 i18n JSON 覆盖列，任何入口保存都**只改自己那条路径**（单路径 patch +
  `i18n.merge_i18n_patch` 深合并），绝不拿前端整棵旧快照覆盖写库 → 两个入口互不冲掉对方译文。
- `i18n:manage` 只决定「能否提交多语言管理操作」（由 api_permission 中间件把关）；
  每条保存**叠加原域写权限**：看板/图表走 `check_dashboard_editable`（admin 或属主），
  指标/维度走中间件同源 `check_api_permission(role, 'PUT', '/api/metrics/0')`（`metrics:manage`）。
- 批量保存逐条执行逐条返回 `{key, ok, error}`，不做整批事务回滚（与看板 `batch_save` 同范式）；
  单次上限 100 条，空列表/超限直接 ValueError（路由转 400）。
- AI 起草只在管理页由人工触发：LLM 输出解析为 JSON 草稿映射**不自动落库**，未给出的 key 显式
  列入 `missing`（绝不伪造翻译或用中文冒充英文）；术语表读库失败显式报错（不静默冒充用了术语表）。
"""

import csv
import io
import json
import logging
import re
import urllib.parse
from typing import Optional

import httpx
import pymysql

from backend.common import i18n
from backend.common.api_permission import check_api_permission
from backend.common.db import execute_query
from backend.common.db.metadata_db import get_metadata_conn
from backend.core.governed_query import NoIdentityError
from backend.modules.catalog.services import metrics_service
from backend.modules.viz.services.dashboard_service import (
    _CONFIG_TEXT_KEYS,
    _is_admin_user,
    _json_loads_safe,
    chart_identity_from_user,
    chart_service,
    check_dashboard_editable,
    dashboard_service as dash_service,
)

logger = logging.getLogger(__name__)

MAX_BATCH = 100
TARGET_LOCALE = "en-US"

_DOMAIN_LABELS = {"dashboard": "看板", "chart": "图表", "metric": "指标", "dimension": "维度"}
_CONFIG_FIELD_LABELS = {
    "title": "图表内标题",
    "description": "副标题/描述",
    "content": "说明文案",
    "label": "控件标签",
    "text": "文本内容",
    "placeholder": "输入提示",
    "yAxisName": "Y 轴名称",
}


class GlossaryUnavailableError(RuntimeError):
    """术语表读取失败（AI 起草显式中止，不静默回退硬编码常量冒充已用术语表）。"""


def _q(value) -> str:
    return urllib.parse.quote(str(value), safe="")


def _uq(value: str) -> str:
    return urllib.parse.unquote(value)


def _parse_item_key(key: object) -> Optional[dict]:
    """严格解析条目 key；非法返回 None（不抛异常，供逐条结果回报）。"""
    if not isinstance(key, str) or not key:
        return None
    m = re.fullmatch(r"dashboard:(\d+):(name|description)", key)
    if m:
        return {"kind": f"dash_{m.group(2)}", "id": int(m.group(1)), "domain": "dashboard"}
    m = re.fullmatch(r"dashboard:(\d+):param:(.+)\.label", key)
    if m and m.group(2):
        return {"kind": "dash_param", "id": int(m.group(1)), "name": _uq(m.group(2)), "domain": "dashboard"}
    m = re.fullmatch(r"dashboard:(\d+):pageParam:(.+)\.label", key)
    if m and m.group(2):
        return {"kind": "dash_page_param", "id": int(m.group(1)), "name": _uq(m.group(2)), "domain": "dashboard"}
    m = re.fullmatch(r"chart:(\d+):name", key)
    if m:
        return {"kind": "chart_name", "id": int(m.group(1)), "domain": "chart"}
    m = re.fullmatch(r"chart:(\d+):config:([A-Za-z]+)", key)
    if m and m.group(2) in _CONFIG_TEXT_KEYS:
        return {"kind": "chart_config", "id": int(m.group(1)), "cfg_key": m.group(2), "domain": "chart"}
    m = re.fullmatch(r"chart:(\d+):option:(.+)", key)
    if m and m.group(2):
        return {"kind": "chart_option", "id": int(m.group(1)), "value": _uq(m.group(2)), "domain": "chart"}
    m = re.fullmatch(r"chart:(\d+):columnLabel:(.+)", key)
    if m and m.group(2):
        return {"kind": "chart_col_label", "id": int(m.group(1)), "col_key": _uq(m.group(2)), "domain": "chart"}
    m = re.fullmatch(r"metric:(\d+):name", key)
    if m:
        return {"kind": "metric_name", "id": int(m.group(1)), "domain": "metric"}
    m = re.fullmatch(r"dimension:(\d+):name", key)
    if m:
        return {"kind": "dim_name", "id": int(m.group(1)), "domain": "dimension"}
    m = re.fullmatch(r"dimension:(\d+):valueLabel:(.+)", key)
    if m and m.group(2):
        return {"kind": "dim_value_label", "id": int(m.group(1)), "code": _uq(m.group(2)), "domain": "dimension"}
    return None


def _en_leaf(blob: dict, field: str, lang: str = TARGET_LOCALE) -> str:
    per = blob.get(field) if isinstance(blob.get(field), dict) else {}
    val = per.get(lang)
    return str(val).strip() if isinstance(val, str) else ""


def _sparse_list_label(blob: dict, field: str, name: str, lang: str = TARGET_LOCALE,
                       sub_key: Optional[str] = None) -> str:
    entry = blob.get(field) if isinstance(blob.get(field), dict) else {}
    per = entry.get(lang)
    if sub_key:
        ov_list = per.get(sub_key) if isinstance(per, dict) and isinstance(per.get(sub_key), list) else []
    else:
        ov_list = per if isinstance(per, list) else []
    for item in ov_list:
        if isinstance(item, dict) and str(item.get("name") or item.get("key") or "") == name:
            val = item.get("label")
            return str(val).strip() if isinstance(val, str) else ""
    return ""


def _as_dict(value) -> dict:
    parsed = _json_loads_safe(value)
    return parsed if isinstance(parsed, dict) else {}


def _as_list(value) -> list:
    parsed = _json_loads_safe(value)
    return parsed if isinstance(parsed, list) else []


def _build_catalog(user: dict) -> tuple[list, dict]:
    """构建全量可翻译文案盘点清单 + 统计上下文。"""
    uid = int((user or {}).get("user_id") or 0)
    urole = str((user or {}).get("role") or (user or {}).get("user_role") or "")
    is_admin = _is_admin_user(uid, urole)
    can_metrics = is_admin or check_api_permission(urole, "PUT", "/api/metrics/0")
    can_i18n_manage = is_admin or check_api_permission(urole, "PUT", "/api/i18n-admin/batch-save")

    dashboards = execute_query(
        "SELECT id, name, description, params, filters, i18n, owner_id "
        "FROM adh_dashboards ORDER BY name, id") or []
    dash_by_id = {}
    for d in dashboards:
        dash_by_id[int(d["id"])] = d

    items: list = []

    def _push(spec_key: str, domain: str, resource_id: int, resource_name: str,
              parent_name: str, field_label: str, zh, en: str, perm_ok: bool):
        zh_text = str(zh or "").strip()
        items.append({
            "key": spec_key,
            "domain": domain,
            "domain_label": _DOMAIN_LABELS.get(domain, domain),
            "resource_id": resource_id,
            "resource_name": resource_name,
            "parent_name": parent_name or "",
            "field_label": field_label,
            "zh": zh_text,
            "en": (en or "").strip() if isinstance(en, str) else "",
            "domain_perm_ok": bool(perm_ok),
        })

    for d in dashboards:
        did = int(d["id"])
        blob = i18n.parse_i18n_blob(d.get("i18n"))
        perm_ok = is_admin or int(d.get("owner_id") or 0) == uid
        name = str(d.get("name") or "")
        _push(f"dashboard:{did}:name", "dashboard", did, name, "", "看板名称",
              name, _en_leaf(blob, "name"), perm_ok)
        desc = str(d.get("description") or "").strip()
        if desc:
            _push(f"dashboard:{did}:description", "dashboard", did, name, "", "看板描述",
                  desc, _en_leaf(blob, "description"), perm_ok)
        for p in _as_list(d.get("params")):
            if not isinstance(p, dict):
                continue
            pname = str(p.get("name") or p.get("key") or "").strip()
            plabel = p.get("label")
            if pname and isinstance(plabel, str) and plabel.strip():
                _push(f"dashboard:{did}:param:{_q(pname)}.label", "dashboard", did, name, "",
                      f"看板参数「{plabel.strip()}」标签", plabel,
                      _sparse_list_label(blob, "params", pname), perm_ok)
        filters = _as_dict(d.get("filters"))
        for p in (filters.get("pageParams") if isinstance(filters.get("pageParams"), list) else []):
            if not isinstance(p, dict):
                continue
            pname = str(p.get("name") or p.get("key") or "").strip()
            plabel = p.get("label")
            if pname and isinstance(plabel, str) and plabel.strip():
                _push(f"dashboard:{did}:pageParam:{_q(pname)}.label", "dashboard", did, name, "",
                      f"页面参数「{plabel.strip()}」标签", plabel,
                      _sparse_list_label(blob, "filters", pname, sub_key="pageParams"), perm_ok)

    charts = execute_query(
        "SELECT id, dashboard_id, name, config, i18n FROM adh_charts ORDER BY dashboard_id, id") or []
    for c in charts:
        cid = int(c["id"])
        did = int(c.get("dashboard_id") or 0)
        parent = dash_by_id.get(did)
        if not parent:
            continue  # 孤儿图表不盘点（保存同样无有效看板可写）
        d_name = str(parent.get("name") or "")
        perm_ok = is_admin or int(parent.get("owner_id") or 0) == uid
        blob = i18n.parse_i18n_blob(c.get(i18n.I18N_COLUMN))
        cfg = _as_dict(c.get("config"))
        cname = str(c.get("name") or "")
        _push(f"chart:{cid}:name", "chart", cid, cname, d_name, "图表标题（卡片标题）",
              cname, _en_leaf(blob, "name"), perm_ok)
        cfg_ov = blob.get("config") if isinstance(blob.get("config"), dict) else {}
        cfg_en = cfg_ov.get(TARGET_LOCALE) if isinstance(cfg_ov.get(TARGET_LOCALE), dict) else {}
        for k in _CONFIG_TEXT_KEYS:
            val = cfg.get(k)
            if isinstance(val, str) and val.strip():
                en_val = cfg_en.get(k)
                _push(f"chart:{cid}:config:{k}", "chart", cid, cname, d_name,
                      _CONFIG_FIELD_LABELS.get(k, k), val,
                      en_val if isinstance(en_val, str) else "", perm_ok)
        opt_labels = cfg_en.get("optionLabels") if isinstance(cfg_en.get("optionLabels"), dict) else {}
        legacy_opts = cfg_en.get("options") if isinstance(cfg_en.get("options"), list) else []
        for opt in (cfg.get("options") if isinstance(cfg.get("options"), list) else []):
            if not isinstance(opt, dict) or opt.get("value") is None:
                continue
            olabel = opt.get("label")
            if not isinstance(olabel, str) or not olabel.strip():
                continue
            oval = str(opt.get("value"))
            en_opt = opt_labels.get(oval)
            if not (isinstance(en_opt, str) and en_opt.strip()):
                for lo in legacy_opts:
                    if isinstance(lo, dict) and str(lo.get("value")) == oval and isinstance(lo.get("label"), str):
                        en_opt = lo["label"]
                        break
            _push(f"chart:{cid}:option:{_q(oval)}", "chart", cid, cname, d_name,
                  f"选项标签（{olabel.strip()}）", olabel,
                  en_opt if isinstance(en_opt, str) else "", perm_ok)
        en_cols = cfg_en.get("columnLabels") if isinstance(cfg_en.get("columnLabels"), dict) else {}
        col_labels = cfg.get("columnLabels") if isinstance(cfg.get("columnLabels"), dict) else {}
        for col_key, zh_header in col_labels.items():
            if isinstance(zh_header, str) and zh_header.strip():
                en_col = en_cols.get(col_key)
                _push(f"chart:{cid}:columnLabel:{_q(col_key)}", "chart", cid, cname, d_name,
                      f"英文表头（{zh_header.strip()}）", zh_header,
                      en_col if isinstance(en_col, str) else "", perm_ok)

    metrics = execute_query("SELECT id, name, i18n FROM adh_metrics ORDER BY name, id") or []
    for m in metrics:
        mid = int(m["id"])
        blob = i18n.parse_i18n_blob(m.get(i18n.I18N_COLUMN))
        mname = str(m.get("name") or "")
        _push(f"metric:{mid}:name", "metric", mid, mname, "指标字典", "指标英文展示名",
              mname, _en_leaf(blob, "name"), can_metrics)

    dims = execute_query("SELECT id, name, value_labels, i18n FROM adh_dimensions ORDER BY name, id") or []
    for d in dims:
        did = int(d["id"])
        blob = i18n.parse_i18n_blob(d.get(i18n.I18N_COLUMN))
        dname = str(d.get("name") or "")
        _push(f"dimension:{did}:name", "dimension", did, dname, "维度字典", "维度英文展示名",
              dname, _en_leaf(blob, "name"), can_metrics)
        vl_zh = _as_dict(d.get("value_labels"))
        vl_ov = blob.get("value_labels") if isinstance(blob.get("value_labels"), dict) else {}
        vl_en = vl_ov.get(TARGET_LOCALE) if isinstance(vl_ov.get(TARGET_LOCALE), dict) else {}
        for code, zh_label in vl_zh.items():
            if isinstance(zh_label, str) and zh_label.strip():
                en_label = vl_en.get(str(code))
                _push(f"dimension:{did}:valueLabel:{_q(code)}", "dimension", did, dname, "维度字典",
                      f"枚举标签（{code} → {zh_label.strip()}）", zh_label,
                      en_label if isinstance(en_label, str) else "", can_metrics)

    glossary_stats = _glossary_counts()
    ctx = {
        "is_admin": is_admin,
        "can_metrics": can_metrics,
        "can_manage": can_i18n_manage,
        "glossary_total": glossary_stats["total"],
        "glossary_active": glossary_stats["active"],
    }
    return items, ctx


def _glossary_counts() -> dict:
    try:
        rows = execute_query(
            "SELECT COUNT(*) AS total, COALESCE(SUM(is_active), 0) AS active FROM adh_i18n_glossary") or []
    except Exception as exc:
        raise GlossaryUnavailableError(f"术语表读取失败，请检查迁移是否已应用：{type(exc).__name__}") from exc
    row = rows[0] if rows else {}
    return {"total": int(row.get("total") or 0), "active": int(row.get("active") or 0)}


def _stats_from_items(items: list) -> dict:
    stats = {dom: {"total": 0, "translated": 0, "missing": 0}
             for dom in ("dashboard", "chart", "metric", "dimension")}
    for it in items:
        bucket = stats.get(it["domain"])
        if not bucket:
            continue
        bucket["total"] += 1
        if it.get("en"):
            bucket["translated"] += 1
        else:
            bucket["missing"] += 1
    total = sum(b["total"] for b in stats.values())
    translated = sum(b["translated"] for b in stats.values())
    return {"by_domain": stats, "total": total, "translated": translated,
            "missing": total - translated}


def get_overview(user: dict) -> dict:
    items, ctx = _build_catalog(user)
    summary = _stats_from_items(items)
    summary.update({
        "glossary_total": ctx["glossary_total"],
        "glossary_active": ctx["glossary_active"],
        "can_manage": ctx["can_manage"],
        "max_batch": MAX_BATCH,
    })
    return summary


def list_items(user: dict, domain: str = "all", search: str = "",
               only_missing: bool = False, page: int = 1, size: int = 50) -> dict:
    if domain not in ("all", "dashboard", "chart", "metric", "dimension"):
        raise ValueError(f"domain 仅支持 all/dashboard/chart/metric/dimension，当前为 {domain}")
    page = max(1, int(page or 1))
    size = min(200, max(1, int(size or 50)))
    items, ctx = _build_catalog(user)
    q = (search or "").strip().lower()
    filtered = []
    for it in items:
        if domain != "all" and it["domain"] != domain:
            continue
        if only_missing and it["en"]:
            continue
        if q and not any(q in str(it.get(k) or "").lower()
                         for k in ("zh", "en", "resource_name", "parent_name", "field_label")):
            continue
        filtered.append(it)
    start = (page - 1) * size
    return {
        "total": len(filtered),
        "page": page,
        "size": size,
        "items": filtered[start:start + size],
        "stats": _stats_from_items(filtered),
        "max_batch": MAX_BATCH,
    }


# ── 批量保存（单路径深合并，逐条原域权限校验，逐条回报）─────────────────────

def _domain_perm_for_spec(spec: dict, uid: int, urole: str) -> tuple[bool, str, int]:
    """返回 (是否有原域写权限, 拒绝原因, 关联看板 id)。供保存前实时裁决。"""
    is_admin = _is_admin_user(uid, urole)
    domain = spec["domain"]
    if domain == "dashboard":
        ok = check_dashboard_editable(spec["id"], uid, urole)
        return ok, "" if ok else "无该看板编辑权限（仅看板属主或管理员可修改）", spec["id"]
    if domain == "chart":
        rows = execute_query("SELECT dashboard_id FROM adh_charts WHERE id = %s", (spec["id"],)) or []
        if not rows:
            return False, "图表不存在（可能已被删除）", 0
        dash_id = int(rows[0]["dashboard_id"])
        ok = check_dashboard_editable(dash_id, uid, urole)
        return ok, "" if ok else "无该图表所属看板的编辑权限（仅看板属主或管理员可修改）", dash_id
    # metric / dimension
    ok = is_admin or check_api_permission(urole, "PUT", "/api/metrics/0")
    return ok, "" if ok else "无指标/维度字典写权限（需 metrics:manage）", 0


def _read_table_i18n(table: str, row_id: int) -> dict:
    assert table in ("adh_dashboards", "adh_charts", "adh_metrics", "adh_dimensions")
    rows = execute_query(f"SELECT i18n FROM {table} WHERE id = %s", (row_id,)) or []
    return i18n.parse_i18n_blob(rows[0].get("i18n")) if rows else {}


def _next_sparse_list(current_list, name: str, en_text: str) -> list:
    """基于数据库最新稀疏列表更新/移除单个 name 项（不动其他参数的译文）。"""
    kept = []
    for item in current_list if isinstance(current_list, list) else []:
        if isinstance(item, dict) and str(item.get("name") or item.get("key") or "") == name:
            continue
        kept.append(item)
    if en_text.strip():
        kept.append({"name": name, "label": en_text.strip()})
    return kept


def _sparse_lang_list(blob: dict, field: str, lang: str, sub_key: Optional[str] = None) -> list:
    entry = blob.get(field) if isinstance(blob.get(field), dict) else {}
    per = entry.get(lang)
    if sub_key:
        per = per.get(sub_key) if isinstance(per, dict) else None
    return per if isinstance(per, list) else []


def _build_patch_for_spec(spec: dict, en_value, table: str) -> dict:
    en_text = "" if en_value is None else str(en_value)
    lang = TARGET_LOCALE
    kind = spec["kind"]
    if kind == "dash_name":
        return {"name": {lang: en_text}}
    if kind == "dash_description":
        return {"description": {lang: en_text}}
    if kind == "dash_param":
        blob = _read_table_i18n(table, spec["id"])
        cur = _sparse_lang_list(blob, "params", lang)
        return {"params": {lang: _next_sparse_list(cur, spec["name"], en_text)}}
    if kind == "dash_page_param":
        blob = _read_table_i18n(table, spec["id"])
        cur = _sparse_lang_list(blob, "filters", lang, sub_key="pageParams")
        return {"filters": {lang: {"pageParams": _next_sparse_list(cur, spec["name"], en_text)}}}
    if kind == "chart_name":
        return {"name": {lang: en_text}}
    if kind == "chart_config":
        return {"config": {lang: {spec["cfg_key"]: en_text}}}
    if kind == "chart_option":
        return {"config": {lang: {"optionLabels": {str(spec["value"]): en_text}}}}
    if kind == "chart_col_label":
        return {"config": {lang: {"columnLabels": {str(spec["col_key"]): en_text}}}}
    if kind in ("metric_name", "dim_name"):
        return {"name": {lang: en_text}}
    if kind == "dim_value_label":
        return {"value_labels": {lang: {str(spec["code"]): en_text}}}
    raise ValueError("不支持的多语言条目类型")


def _apply_one_entry(user: dict, key: str, en_value) -> tuple[bool, str]:
    spec = _parse_item_key(key)
    if not spec:
        return False, "不合法或不支持的多语言条目 key"
    if en_value is not None and not isinstance(en_value, str):
        return False, "英文译文必须是字符串（清空请传空字符串）"
    uid = int((user or {}).get("user_id") or 0)
    urole = str((user or {}).get("role") or (user or {}).get("user_role") or "")
    if not uid:
        return False, "缺少可信用户身份，拒绝写入"
    perm_ok, perm_err, dash_id = _domain_perm_for_spec(spec, uid, urole)
    if not perm_ok:
        return False, perm_err

    kind = spec["kind"]
    table = {
        "dashboard": "adh_dashboards", "chart": "adh_charts",
        "metric": "adh_metrics", "dimension": "adh_dimensions",
    }[spec["domain"]]

    try:
        patch = _build_patch_for_spec(spec, en_value, table)
        if spec["domain"] == "dashboard":
            ok = dash_service.update_dashboard(spec["id"], {"i18n": patch}, uid)
            return (True, "") if ok else (False, "看板不存在或未写入")
        if spec["domain"] == "chart":
            ident = chart_identity_from_user(user)
            ok = chart_service.update_chart(
                dash_id, spec["id"], {"i18n": patch}, identity=ident)
            return (True, "") if ok else (False, "图表不存在或未写入")
        if spec["domain"] == "metric":
            ok = metrics_service.update_metric(spec["id"], {"i18n": patch})
            return (True, "") if ok else (False, "指标不存在（可能已被删除）")
        ok = metrics_service.update_dimension(spec["id"], {"i18n": patch})
        return (True, "") if ok else (False, "维度不存在（可能已被删除）")
    except (ValueError, NoIdentityError) as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 — 对外不回原始 SQL/连接栈（护栏 §7），逐条报错不回滚整批
        logger.warning("[i18n-admin] 保存条目失败 kind=%s: %s", kind, exc)
        return False, "保存失败：服务端写入异常，请查看服务端日志"


def batch_save_translations(user: dict, entries: list) -> dict:
    if not isinstance(entries, list):
        raise ValueError("保存内容必须是数组")
    if not entries:
        raise ValueError("保存列表不能为空")
    if len(entries) > MAX_BATCH:
        raise ValueError(f"单次最多保存 {MAX_BATCH} 条，当前 {len(entries)} 条，请分批提交")
    results = []
    for entry in entries:
        if not isinstance(entry, dict):
            results.append({"key": "", "ok": False, "error": "条目格式错误（需为对象）"})
            continue
        key = entry.get("key") if isinstance(entry.get("key"), str) else ""
        en_value = entry.get("en")
        ok, err = _apply_one_entry(user, key, en_value)
        results.append({"key": key, "ok": ok, "error": err})
    succeeded = sum(1 for r in results if r["ok"])
    return {
        "total": len(results),
        "succeeded": succeeded,
        "failed": len(results) - succeeded,
        "results": results,
    }


# ── 导入导出（CSV 带 UTF-8 BOM，导入单次 ≤100 条复用批量保存）──────────────────

def export_csv(user: dict, domain: str = "all", search: str = "",
               only_missing: bool = False) -> str:
    items, _ = _build_catalog(user)
    q = (search or "").strip().lower()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["key", "domain", "resource_name", "parent_name", "field_label", "zh", "en"])
    for it in items:
        if domain != "all" and it["domain"] != domain:
            continue
        if only_missing and it["en"]:
            continue
        if q and not any(q in str(it.get(k) or "").lower()
                         for k in ("zh", "en", "resource_name", "parent_name", "field_label")):
            continue
        writer.writerow([it["key"], it["domain"], it["resource_name"], it["parent_name"],
                         it["field_label"], it["zh"], it["en"]])
    return "\ufeff" + buf.getvalue()


def import_csv(user: dict, csv_text: str) -> dict:
    if not isinstance(csv_text, str) or not csv_text.strip():
        raise ValueError("导入内容为空")
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    fieldnames = set(reader.fieldnames or [])
    if "key" not in fieldnames or "en" not in fieldnames:
        raise ValueError("CSV 表头必须包含 key 与 en 两列（请使用本页导出的文件编辑后再导入）")
    rows = [r for r in reader if any(str(v or "").strip() for v in r.values())]
    if not rows:
        raise ValueError("导入 CSV 没有有效数据行")
    if len(rows) > MAX_BATCH:
        raise ValueError(f"单次导入最多 {MAX_BATCH} 条，当前 {len(rows)} 条，请拆成多个文件分批导入")
    entries = [{"key": (r.get("key") or "").strip(), "en": r.get("en") or ""} for r in rows]
    return batch_save_translations(user, entries)


# ── AI 起草（不自动落库；术语约束；失败显式报错，绝不伪造翻译）──────────────────

def _call_llm_for_translations(user_prompt: str, model_id: Optional[int] = None) -> tuple[dict, str]:
    from backend.modules.platform.services.model_config_service import get_llm_model_config

    cfg = get_llm_model_config(model_id)
    base_url = str((cfg or {}).get("base_url") or "").strip().rstrip("/")
    api_key = str((cfg or {}).get("api_key") or "").strip()
    model_name = str((cfg or {}).get("model_name") or "").strip()
    provider = str((cfg or {}).get("provider") or "openai").strip().lower()
    if not base_url or not model_name:
        raise RuntimeError("模型中心默认模型未配置完整的 API 地址或模型名，AI 起草未执行")

    timeout = httpx.Timeout(90.0, connect=15.0)
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            if provider == "anthropic":
                if base_url.endswith("/v1/messages"):
                    url = base_url
                elif base_url.endswith("/v1") or base_url.endswith("/apps/anthropic"):
                    url = base_url + ("/messages" if base_url.endswith("/v1") else "/v1/messages")
                else:
                    url = base_url + "/v1/messages"
                headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
                if api_key:
                    headers["x-api-key"] = api_key
                max_tokens = int((cfg or {}).get("max_tokens") or 4096) or 4096
                body = {
                    "model": model_name,
                    "max_tokens": min(max_tokens, 8192),
                    "temperature": 0.1,
                    "messages": [{"role": "user", "content": user_prompt}],
                }
                resp = client.post(url, json=body, headers=headers)
            else:
                url = base_url if base_url.endswith("/chat/completions") else base_url + "/chat/completions"
                headers = {"content-type": "application/json"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                body = {
                    "model": model_name,
                    "temperature": 0.1,
                    "messages": [{"role": "user", "content": user_prompt}],
                }
                resp = client.post(url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"AI 起草模型请求超时或连接失败（{type(exc).__name__}），请稍后重试") from exc

    if resp.status_code >= 400:
        detail = ""
        try:
            err_json = resp.json()
            err_obj = err_json.get("error") if isinstance(err_json, dict) else None
            if isinstance(err_obj, dict):
                detail = str(err_obj.get("message") or "")[:200]
        except ValueError:
            pass
        raise RuntimeError(f"AI 起草模型返回错误（HTTP {resp.status_code}）"
                           + (f"：{detail}" if detail else "，请检查模型中心配置"))

    try:
        payload = resp.json()
    except ValueError as exc:
        raise RuntimeError("AI 起草模型响应不是合法 JSON") from exc

    text = ""
    if provider == "anthropic":
        content = payload.get("content") if isinstance(payload, dict) else None
        if isinstance(content, list):
            text = "".join(str(b.get("text") or "") for b in content
                           if isinstance(b, dict) and b.get("type") == "text")
    else:
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            content = (choices[0].get("message") or {}).get("content")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
    if not text.strip():
        raise RuntimeError("AI 起草模型返回了空内容，请重试")
    return _extract_json_object(text), model_name


def _extract_json_object(text: str) -> dict:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise RuntimeError("AI 起草返回内容未包含 JSON 对象，未生成草稿")
    try:
        obj = json.loads(cleaned[start:end + 1])
    except ValueError as exc:
        raise RuntimeError("AI 起草返回的 JSON 无法解析，未生成草稿（请重试）") from exc
    if not isinstance(obj, dict):
        raise RuntimeError("AI 起草返回的 JSON 不是对象映射，未生成草稿")
    return obj


def ai_draft(user: dict, keys: list, model_id: Optional[int] = None) -> dict:
    if not isinstance(keys, list):
        raise ValueError("keys 必须是数组")
    clean_keys = []
    seen = set()
    for k in keys:
        if not isinstance(k, str) or not k.strip():
            raise ValueError("keys 中的每一项都必须是非空字符串")
        ks = k.strip()
        if ks not in seen:
            seen.add(ks)
            clean_keys.append(ks)
    if not clean_keys:
        raise ValueError("AI 起草列表不能为空")
    if len(clean_keys) > MAX_BATCH:
        raise ValueError(f"单次 AI 起草最多 {MAX_BATCH} 条，当前 {len(clean_keys)} 条，请分批起草")

    # 术语表读取失败显式中止（不静默回退 METADATA_GLOSSARY 冒充已应用术语约束）
    glossary_rows = list_glossary(active_only=True)
    glossary_map = {r["zh_term"]: r["en_term"] for r in glossary_rows}

    catalog, _ = _build_catalog(user)
    by_key = {it["key"]: it for it in catalog}
    invalid = []
    targets = []
    for k in clean_keys:
        if _parse_item_key(k) is None or k not in by_key:
            invalid.append(k)
            continue
        zh = by_key[k]["zh"]
        if zh:
            targets.append({"key": k, "zh": zh[:1000]})
        else:
            invalid.append(k)

    if not targets:
        return {"drafts": {}, "missing": [], "invalid": invalid, "count": 0, "model": ""}

    glossary_lines = "\n".join(f"- {zh} → {en}" for zh, en in sorted(glossary_map.items(), key=lambda x: -len(x[0])))
    prompt_parts = [
        "你是数据看板与指标语义层的专业英文翻译。请把下面每条中文 UI/业务标签翻译成自然、简洁的商务英文。",
        "规则：",
        "1. 只输出一个 JSON 对象，键必须与输入 key 完全一致（原样保留，不要改动 key 字符串），值为英文字符串；不要输出 markdown 代码块、解释或注释。",
        "2. 标题/指标/维度名用简洁短语或 Title Case；说明文案用简洁自然句式；保留 {placeholder}、%s、{xxx} 等占位符原样不译。",
        "3. 只翻译 zh 文案本身，绝不返回中文冒充英文（无合适译法时也必须尽力给出合理英文，或省略该 key）。",
    ]
    if glossary_lines:
        prompt_parts.append("4. 必须严格遵守以下平台统一术语译法（同词同译，优先匹配长词）：\n" + glossary_lines)
    prompt_parts.append("待翻译条目 JSON 数组：\n" + json.dumps(targets, ensure_ascii=False))
    raw_obj, model_name = _call_llm_for_translations("\n\n".join(prompt_parts), model_id=model_id)

    requested_keys = {t["key"] for t in targets}
    drafts: dict = {}
    for k, v in raw_obj.items():
        if k not in requested_keys or not isinstance(v, str):
            continue
        en_val = v.strip()
        # 模型把中文原样吐回不算有效英文草稿
        if en_val and not re.search(r"[一-鿿]", en_val):
            drafts[k] = en_val
    missing = [t["key"] for t in targets if t["key"] not in drafts]
    return {
        "drafts": drafts,
        "missing": missing,
        "invalid": invalid,
        "count": len(drafts),
        "model": model_name,
    }


# ── 术语表在线维护（线上真源 adh_i18n_glossary）────────────────────────────────

def _serialize_glossary_row(row: dict) -> dict:
    out = dict(row)
    if hasattr(out.get("updated_at"), "isoformat"):
        out["updated_at"] = out["updated_at"].isoformat()
    if hasattr(out.get("created_at"), "isoformat"):
        out["created_at"] = out["created_at"].isoformat()
    out["is_active"] = int(out.get("is_active") or 0)
    return out


def list_glossary(active_only: bool = False, search: str = "") -> list:
    conds, params = [], []
    if active_only:
        conds.append("is_active = 1")
    q = (search or "").strip()
    if q:
        conds.append("(zh_term LIKE %s OR en_term LIKE %s OR notes LIKE %s)")
        like = f"%{q}%"
        params.extend([like, like, like])
    where = f"WHERE {' AND '.join(conds)}" if conds else ""
    try:
        rows = execute_query(
            f"SELECT id, zh_term, en_term, notes, is_active, created_at, updated_at "
            f"FROM adh_i18n_glossary {where} ORDER BY zh_term, id", params or None) or []
    except Exception as exc:
        raise GlossaryUnavailableError(f"术语表读取失败：{type(exc).__name__}") from exc
    return [_serialize_glossary_row(r) for r in rows]


def _validate_glossary_payload(data: dict, *, partial: bool) -> dict:
    if not isinstance(data, dict):
        raise ValueError("请求体必须是 JSON 对象")
    out = {}
    if not partial or "zh_term" in data:
        zh = str(data.get("zh_term") or "").strip()
        if not zh or len(zh) > 128:
            raise ValueError("中文术语必填且长度不超过 128 字")
        out["zh_term"] = zh
    if not partial or "en_term" in data:
        en = str(data.get("en_term") or "").strip()
        if not en or len(en) > 128:
            raise ValueError("英文标准译法必填且长度不超过 128 字")
        out["en_term"] = en
    if "notes" in data:
        notes = str(data.get("notes") or "").strip()
        if len(notes) > 255:
            raise ValueError("语境说明长度不超过 255 字")
        out["notes"] = notes
    elif not partial:
        out["notes"] = ""
    if "is_active" in data:
        if isinstance(data["is_active"], bool):
            out["is_active"] = 1 if data["is_active"] else 0
        elif data["is_active"] in (0, 1):
            out["is_active"] = int(data["is_active"])
        else:
            raise ValueError("is_active 仅支持 0/1 或布尔值")
    elif not partial:
        out["is_active"] = 1
    return out


def create_glossary(data: dict) -> dict:
    fields = _validate_glossary_payload(data, partial=False)
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO adh_i18n_glossary (zh_term, en_term, notes, is_active) VALUES (%s, %s, %s, %s)",
                (fields["zh_term"], fields["en_term"], fields["notes"], fields["is_active"]),
            )
            gid = int(cur.lastrowid)
        conn.commit()
    except pymysql.err.IntegrityError as exc:
        raise ValueError(f"中文术语「{fields['zh_term']}」已存在，请直接编辑原条目") from exc
    finally:
        conn.close()
    return {"id": gid, **fields}


def update_glossary(gid: int, data: dict) -> bool:
    fields = _validate_glossary_payload(data, partial=True)
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM adh_i18n_glossary WHERE id = %s", (gid,))
            if not cur.fetchone():
                return False
            if not fields:
                return True
            sets = [f"{k} = %s" for k in fields]
            params = list(fields.values()) + [gid]
            cur.execute(f"UPDATE adh_i18n_glossary SET {', '.join(sets)} WHERE id = %s", params)
        conn.commit()
        return True
    except pymysql.err.IntegrityError as exc:
        raise ValueError(f"中文术语「{fields.get('zh_term') or ''}」已存在") from exc
    finally:
        conn.close()


def delete_glossary(gid: int) -> bool:
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM adh_i18n_glossary WHERE id = %s", (gid,))
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    finally:
        conn.close()
