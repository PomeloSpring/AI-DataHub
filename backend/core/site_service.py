"""站点作用域服务 — 多站点部署拓扑的唯一读取口（L1，common ← core ← modules）。

三层事实源（迁移 docker/mysql/site_scope_migration.sql）：
  adh_sites                        站点清单（含聚合态「全球」）
  adh_datasources.site_code        数据源归属站点
  adh_ontology_models.deploy_sites 业务本体整体适用站点 + 每站点路由到哪个数据源

设计边界：
- **可选站点是派生视图**，不是第二套授权裁决：可查站点 = 角色已授权数据源
  （role_service.get_user_allowed_datasources）携带的 site_code 集合
  （见 waker-datasource-domain.md §1，空授权 fail-closed 返回空）。
- 站点标识对 LLM 是**业务名/代码**（"中国"/"cn"），数据源 id 仍是黑盒
  （护栏 §7）：本模块的解析只在调用方传入的授权集内做 name↔id 映射。
- 错误消息只含业务名（站点名 + 数据源名），不得出现 id/host/账号（SiteError 是
  ResourceScopeError 的同级可外显错误）。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterable, Optional

from backend.common.db.metadata_db import get_metadata_conn

logger = logging.getLogger(__name__)

# 聚合态站点：不对应单一数据源（全部站点 = 逐站各查一次后分站呈现；取数路径 carrier
# 已下线，不再做跨站合计）。业务名旧为「全球站点」，已改名（site_display_name_migration.sql）
AGGREGATE_SITE = "global"

# 旧业务名 → site_code：站点可解析别名默认由 display_name 反推（见 _alias_index），
# 改名后反推就拿不到旧名了。不补这张表会出现“界面上已没有旧名，但用户/历史会话
# 说旧名时直接解析失败”的空承诺，所以旧写法继续映射到同一 site_code。
#   全球站点 → 全部站点；国际站点(新加坡) → 新加坡站点
_LEGACY_SITE_ALIASES = {
    "全球": AGGREGATE_SITE,
    "全球站": AGGREGATE_SITE,
    "全球站点": AGGREGATE_SITE,
    "国际": "int",
    "国际站": "int",
    "国际站点": "int",
    "国际站点(新加坡)": "int",
    "国际站点（新加坡）": "int",
}

# 观测/日志类数据源：承载 SLS/ARMS 等前端监控数据，不是「业务库」。
# 源本体（kind='source'）退役并入 business 后，观测本体（如 ARMS RUM）也带
# deploy_sites，但本站「默认业务库」绝不能落到观测源上——按 db_type 排除。
OBSERVATION_DB_TYPES = {"sls"}


class SiteError(ValueError):
    """可直接提示用户的站点解析错误；只含业务名，不含物理标识。"""


# ── 站点清单 ──────────────────────────────────────────────────────────

def list_sites(only_active: bool = True, include_aggregate: bool = True) -> list[dict]:
    """站点清单（按 sort_order）。include_aggregate=False 时剔除聚合态。

    走 TTL 缓存：站点清单是近静态配置（写操作已带 `invalidate_site_cache()`），
    而元库在公网（单次往返 ~190ms）。不缓存时一个聊天页加载就要重复拉 3~4 次，
    工具侧每次 site 解析再拉 2 次，全部累在用户可感知的请求延连上。
    """
    from backend.common.ttl_cache import datasource_cache

    cache_key = f"sites:list:{int(bool(only_active))}:{int(bool(include_aggregate))}"
    cached = datasource_cache.get(cache_key)
    if isinstance(cached, list):
        return [dict(s) for s in cached]
    rows = _query_sites(only_active=only_active, include_aggregate=include_aggregate)
    datasource_cache.set(cache_key, rows)
    return [dict(s) for s in rows]


def _field_values_of(raw: Any) -> dict:
    """`field_values` 列归一成 dict（JSON 列可能回字符串 / None / 已解析对象）。

    脏数据不抛错也不编映射：返回空 dict 后调用方按"没配映射"原值下发，
    并在翻译结果里留下可诊断的 note，不静默换成别的站点。
    """
    if isinstance(raw, str):
        import json
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(v or "").strip()}


def _query_sites(only_active: bool, include_aggregate: bool) -> list[dict]:
    sql = ("SELECT site_code, display_name, is_aggregate, sort_order, is_active, field_values "
           "FROM adh_sites")
    conds = []
    if only_active:
        conds.append("is_active = 1")
    if not include_aggregate:
        conds.append("is_aggregate = 0")
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY sort_order ASC, site_code ASC"
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return [
        {"site_code": str(r["site_code"]), "display_name": str(r["display_name"]),
         "is_aggregate": int(r.get("is_aggregate") or 0),
         "sort_order": int(r.get("sort_order") or 0),
         "is_active": int(r.get("is_active") or 0),
         "field_values": _field_values_of(r.get("field_values"))}
        for r in rows
    ]


def get_site(site_code: str) -> Optional[dict]:
    """按 code 取站点（含停用行，供管理页回显）。"""
    code = str(site_code or "").strip()
    if not code:
        return None
    for s in list_sites(only_active=False):
        if s["site_code"] == code:
            return s
    return None


def is_aggregate_site(site_ref: Any) -> bool:
    """站点写法（code/业务名/别名）→ 是否聚合态（如「全部站点」，旧名「全球站点」）。

    聚合态会话 `ctx.datasource_id` 合法地为 0（=逐站编排 / 读全局共享字典），
    与「具体站点但未选会话源」是两回事；工具侧闸门/文案必须能区分二者，
    不得把聚合态一律当"未选源"退回"请先在会话中选择"死胡同。
    空/未识别写法 → False（按非聚合态处理，交调用方 fail-loud）。
    """
    code = normalize_site_ref(site_ref)
    if not code:
        return False
    return bool(int((get_site(code) or {}).get("is_aggregate") or 0))


def _alias_index() -> dict[str, str]:
    """站点别名 → site_code：code、业务名、去/补「站点|站」后缀、括号内别名（新加坡），
    再补上改名前的旧写法（_LEGACY_SITE_ALIASES）。"""
    idx: dict[str, str] = {}
    codes: set[str] = set()
    for s in list_sites(only_active=False):
        code, dn = s["site_code"], s["display_name"]
        codes.add(str(code or ""))
        names = {code, dn}
        names.update(re.findall(r"[(（]([^()（）]+)[)）]", dn))
        base = re.sub(r"[(（][^()（）]*[)）]", "", dn).strip()
        if base:
            names.add(base)
            # 业务名与口语写法双向对齐：中国 / 中国站 / 中国站点 都合法
            core = re.sub(r"(站点|站)$", "", base)
            for variant in (core, core + "站", core + "站点"):
                if variant:
                    names.add(variant)
        for n in names:
            key = str(n or "").strip().lower()
            if key:
                idx.setdefault(key, code)
    # 旧写法只在目标 code 真存在于清单时才登记：给别的部署凭空造一个站点比不认旧名更坏
    for legacy, code in _LEGACY_SITE_ALIASES.items():
        if code in codes:
            idx.setdefault(legacy.strip().lower(), code)
    return idx


def normalize_site_ref(ref: Any) -> str:
    """站点写法归一为 site_code（不识别返回空串，由调用方决定如何报错）。"""
    key = str(ref or "").strip().lower()
    if not key:
        return ""
    return _alias_index().get(key, "")


def validate_site_code(ref: Any, allow_aggregate: bool = False) -> str:
    """校验并归一站点标识（数据源归属用：不允许聚合态）。不合法抛 SiteError。"""
    code = normalize_site_ref(ref)
    if not code:
        raise SiteError(f"未知站点「{ref}」；可选站点："
                        f"{'、'.join(s['display_name'] for s in list_sites(include_aggregate=allow_aggregate)) or '（站点清单为空，请先在系统管理-站点维护）'}")
    site = get_site(code) or {}
    if not int(site.get("is_active") or 0):
        raise SiteError(f"站点「{site.get('display_name') or code}」已停用，不可选用")
    if int(site.get("is_aggregate") or 0) and not allow_aggregate:
        raise SiteError(f"「{site.get('display_name') or code}」是聚合态站点，"
                        f"数据源只能归属具体站点")
    return code


# ── 站点 CRUD（管理页）────────────────────────────────────────────────

def upsert_site(site_code: str, display_name: str, *, is_aggregate: int = 0,
                sort_order: int = 0, is_active: int = 1,
                field_values: Optional[dict] = None) -> dict:
    """新增/更新站点（幂等 upsert；code 一经使用不得改名，避免拓扑漂移）。

    `field_values` 传 None 表示不动现有映射（部分更新不抹配置）；传 dict（含空 dict）为全量覆盖。
    """
    code = str(site_code or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", code):
        raise ValueError("站点代码只允许小写字母/数字/-/_，长度 1~32")
    name = str(display_name or "").strip()
    if not name:
        raise ValueError("站点名称不能为空")
    mapped: Optional[dict] = None
    if field_values is not None:
        mapped = {}
        for k, v in (field_values or {}).items():
            key = str(k or "").strip().lower()
            val = str(v or "").strip()
            if not key:
                continue
            if not val:
                raise ValueError(f"字段「{k}」的站点取值不能为空（不配就删掉那一行，不要留空值）")
            mapped[key] = val
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            if mapped is None:
                cur.execute(
                    "INSERT INTO adh_sites (site_code, display_name, is_aggregate, sort_order, is_active) "
                    "VALUES (%s, %s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE display_name = VALUES(display_name), "
                    "is_aggregate = VALUES(is_aggregate), sort_order = VALUES(sort_order), "
                    "is_active = VALUES(is_active)",
                    (code, name, int(bool(is_aggregate)), int(sort_order or 0),
                     int(bool(is_active))))
            else:
                cur.execute(
                    "INSERT INTO adh_sites (site_code, display_name, is_aggregate, sort_order, is_active, field_values) "
                    "VALUES (%s, %s, %s, %s, %s, CAST(%s AS JSON)) "
                    "ON DUPLICATE KEY UPDATE display_name = VALUES(display_name), "
                    "is_aggregate = VALUES(is_aggregate), sort_order = VALUES(sort_order), "
                    "is_active = VALUES(is_active), field_values = VALUES(field_values)",
                    (code, name, int(bool(is_aggregate)), int(sort_order or 0),
                     int(bool(is_active)), json.dumps(mapped, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()
    invalidate_site_cache()
    return get_site(code) or {}


def site_field_value(site_ref: Any, field_key: str) -> Optional[str]:
    """站点在某个业务字段上的实际取值（映射唯一出口，按字段名区分）。

    现网实测：新加坡站点（site_code=int）在业务表 `site` 列写成 `global`，
    在日志侧 `region` 列写成 `en`；其余站点两列都等于站点代码。
    返回 None 表示"不会解析成站点"或"该字段没配映射"，由调用方决定如何处理
    （原值下发 + 可见 note），不得自己猜一个值。
    """
    code = normalize_site_ref(site_ref)
    if not code or not str(field_key or "").strip():
        return None
    values = (get_site(code) or {}).get("field_values") or {}
    return str(values.get(str(field_key).strip().lower()) or "").strip() or None


def delete_site(site_code: str) -> dict:
    """删除站点：被数据源或本体引用时拒绝（fail-loud，不级联删拓扑）。"""
    code = str(site_code or "").strip()
    if not code or not get_site(code):
        raise ValueError("站点不存在")
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM adh_datasources WHERE site_code = %s ORDER BY name",
                        (code,))
            used_by = [str(r["name"]) for r in (cur.fetchall() or [])]
            cur.execute(
                "SELECT id, name FROM adh_ontology_models "
                "WHERE deploy_sites IS NOT NULL AND JSON_SEARCH("
                "deploy_sites, 'one', %s, NULL, '$[*].site_code') IS NOT NULL")
            models = [str(r["name"]) for r in (cur.fetchall() or [])]
    finally:
        conn.close()
    if used_by or models:
        parts = []
        if used_by:
            parts.append(f"数据源 {', '.join(used_by)}")
        if models:
            parts.append(f"业务本体 {', '.join(models)}")
        raise ValueError("该站点仍被引用，无法删除：" + "；".join(parts))
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM adh_sites WHERE site_code = %s", (code,))
        conn.commit()
    finally:
        conn.close()
    invalidate_site_cache()
    return {"success": True}


def invalidate_site_cache() -> None:
    """站点/数据源拓扑变更后失效派生缓存（缓存不可用不影响正确性）。"""
    try:
        from backend.common.ttl_cache import datasource_cache
        datasource_cache.invalidate_prefix("sites:")
    except Exception as e:  # noqa: BLE001 — 缓存层故障不阻断写路径
        logger.debug("[site] cache invalidate skipped: %s", e)


# ── 数据源 ↔ 站点 ─────────────────────────────────────────────────────

def datasource_sites(datasource_ids: Iterable[int] | None = None) -> dict[int, str]:
    """datasource_id → site_code（只回有站点的源）。"""
    ids = [int(i) for i in (datasource_ids or []) if str(i).strip() != ""]
    sql = "SELECT id, site_code FROM adh_datasources WHERE COALESCE(site_code, '') <> ''"
    params: tuple = ()
    if ids:
        sql += f" AND id IN ({','.join(['%s'] * len(ids))})"
        params = tuple(ids)
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return {int(r["id"]): str(r["site_code"]) for r in rows}


def datasources_of_site(site_code: str, allowed_ids: Iterable[int] | None = None) -> list[dict]:
    """站点内的数据源候选（业务名 + id）；限定在授权集内时只回交集。

    默认源（is_default）排首，作为“该站点的业务库”启发式候选（仅当站点内多源且
    本体未声明路由时才会被注意到）；排序稳同，不依赖入库时间。
    """
    code = str(site_code or "").strip()
    if not code:
        return []
    ids = [int(i) for i in (allowed_ids or []) if str(i).strip() != ""]
    sql = "SELECT id, name, db_type, is_default FROM adh_datasources WHERE site_code = %s"
    params: list[Any] = [code]
    if ids:
        sql += f" AND id IN ({','.join(['%s'] * len(ids))})"
        params += ids
    sql += " ORDER BY is_default DESC, name"
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return [{"id": int(r["id"]), "name": str(r["name"]), "db_type": str(r.get("db_type") or ""),
             "is_default": int(r.get("is_default") or 0)}
            for r in rows]


# ── 业务本体适用站点 ──────────────────────────────────────────────────

def model_deploy_sites(model_id: int) -> list[dict]:
    """模型级适用站点：[{site_code, datasource(业务名)}]；未配置返回空列表。"""
    mid = int(model_id or 0)
    if not mid:
        return []
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT deploy_sites FROM adh_ontology_models WHERE id = %s", (mid,))
            row = cur.fetchone()
    finally:
        conn.close()
    raw = (row or {}).get("deploy_sites") if row else None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except (ValueError, TypeError):
            logger.warning("[site] 模型 %s deploy_sites 非法 JSON，按未配置处理", mid)
            return []
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        code = str(item.get("site_code") or "").strip()
        ds = str(item.get("datasource") or "").strip()
        if code:
            out.append({"site_code": code, "datasource": ds})
    return out


def set_model_deploy_sites(model_id: int, sites: list[dict]) -> None:
    """写模型级适用站点（调用方负责校验；空列表 = 未配置，落 NULL 回落逐对象绑定行）。"""
    payload = json.dumps([{"site_code": str(s.get("site_code") or ""),
                           "datasource": str(s.get("datasource") or "")}
                          for s in sites or [] if (s or {}).get("site_code")],
                         ensure_ascii=False)
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE adh_ontology_models SET deploy_sites = %s WHERE id = %s",
                        (payload if payload != "[]" else None, int(model_id or 0)))
        conn.commit()
    finally:
        conn.close()


def _parse_json_field(raw) -> object:
    """MySQL JSON 列 → Python 对象（bytes/str 统一解码；非法返回 None）。"""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "null")
        except (ValueError, TypeError):
            return None
    return raw


def model_object_site_rules(model_id: int) -> dict[str, list[str]]:
    """对象级站点白名单 {object_key: [site_code,...]}；未配置/列未迁移返回 {}。

    语义：仅显式列出的对象受限（只在所列站点可查）；未列出的对象沿用模型级
    deploy_sites 全部声明站点（默认全可用）。空列表按未配置处理（不收紧）。
    """
    mid = int(model_id or 0)
    if not mid:
        return {}
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT object_site_rules FROM adh_ontology_models WHERE id = %s", (mid,))
            row = cur.fetchone()
    except Exception:  # noqa: BLE001 — 列未迁移时按无限制处理（回退旧口径）
        return {}
    finally:
        conn.close()
    raw = _parse_json_field((row or {}).get("object_site_rules") if row else None)
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in raw.items():
        codes = [str(c).strip() for c in (v or []) if str(c).strip()] if isinstance(v, list) else []
        if str(k).strip() and codes:
            out[str(k).strip()] = codes
    return out


def object_allowed_site_codes(model_id: int, object_key: str) -> list[str] | None:
    """该对象显式限定的站点 code 列表；None = 未配置（模型级全部声明站点可用）。"""
    if not object_key:
        return None
    codes = model_object_site_rules(model_id).get(str(object_key))
    return codes or None


def set_model_object_site_rules(model_id: int, rules: dict) -> None:
    """写对象级站点白名单（调用方负责校验）；清洗后为空 → NULL（回落模型级全站点）。"""
    cleaned: dict[str, list[str]] = {}
    for k, v in (rules or {}).items():
        key = str(k or "").strip()
        codes = sorted({str(c).strip() for c in (v or []) if str(c).strip()}) if isinstance(v, list) else []
        if key and codes:
            cleaned[key] = codes
    payload = json.dumps(cleaned, ensure_ascii=False) if cleaned else None
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE adh_ontology_models SET object_site_rules = %s WHERE id = %s",
                        (payload, int(model_id or 0)))
        conn.commit()
    finally:
        conn.close()


def site_of_model_target(model_id: int, site_code: str) -> str:
    """模型在该站点声明的路由目标数据源业务名（未声明返回空）。"""
    for entry in model_deploy_sites(model_id):
        if entry["site_code"] == site_code:
            return entry["datasource"]
    return ""


def datasource_name_id_map() -> dict[str, int]:
    """数据源业务名 → id（供 deploy_sites 的路由源名解析为授权判定用的 id）。"""
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name FROM adh_datasources")
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return {str(r["name"]): int(r["id"]) for r in rows}


def datasource_name_site_map() -> dict[str, str]:
    """数据源业务名 → `site_code`（空串 = 未归站）。

    供“按对象部署事实定源”时按会话站点收口：具体站点会话不得把别站的数据
    当作本站答案（未归站的跨站聚合仓例外，它本就不属于任何站点）。
    """
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT name, site_code FROM adh_datasources")
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return {str(r["name"]): str(r.get("site_code") or "") for r in rows}


def model_source_scope_ids(model_id: int, datasource_id: int = 0,
                           name_id_map: dict[str, int] | None = None) -> set[int]:
    """模型触达的数据源 id 集 = 主源 ∪ deploy_sites 路由源（按名解析为 id）。

    用于本体可见性收口（waker-datasource-domain §1）：本体合并后 business 不再是
    「全员可见」，须按用户授权数据源裁决。按 datasource **id** 粒度收口而非站点粒度，
    以杜绝同站内跨源泄漏（原源本体即按 id 门控）。
    - 全局跨站业务本体（联耀，deploy_sites 覆盖 5 站）：任一部署源的授权用户均可见；
    - 单源派生本体（原 source→business，deploy_sites 仅本站）：仅该源授权用户可见。
    解析不到 id 的源名（已删/改名）不计入交集，fail-closed（宁少可见，不可泄漏）。
    """
    ids: set[int] = set()
    d = int(datasource_id or 0)
    if d > 0:
        ids.add(d)
    if model_id:
        mmap = name_id_map if name_id_map is not None else datasource_name_id_map()
        for entry in model_deploy_sites(model_id):
            ds = str(entry.get("datasource") or "").strip()
            if ds and ds in mmap:
                ids.add(int(mmap[ds]))
    return ids


# ── 可查站点（角色授权派生）───────────────────────────────────────────

def authorized_sites(user_id: int, workspace_id: int = 0) -> list[dict]:
    """用户可查站点 = 角色已授权数据源携带的 site_code 集合（派生，非第二套裁决）。

    聚合态（全球）仅在可查站点数 ≥2 时提供——单站用户看到「全球」是空承诺。
    空角色授权 fail-closed 返回空列表（不解释为全量）。
    """
    from backend.core.role_service import role_service

    allowed = sorted(set(role_service.get_user_allowed_datasources(
        int(user_id or 0), int(workspace_id or 0))))
    if not allowed:
        return []
    marks = ",".join(["%s"] * len(allowed))
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, name, db_type, site_code FROM adh_datasources "
                f"WHERE id IN ({marks}) AND COALESCE(site_code, '') <> '' ORDER BY name",
                tuple(allowed))
            rows = cur.fetchall() or []
    finally:
        conn.close()
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(str(r["site_code"]), []).append(
            {"id": int(r["id"]), "name": str(r["name"]), "db_type": str(r.get("db_type") or "")})
    # 站点清单只取一次：旧写法在 concrete / out 两个推导式里各调一次 list_sites()，
    # 等于白送一次公网往返。
    known = list_sites()
    concrete = [
        {"site_code": s["site_code"], "display_name": s["display_name"],
         "is_aggregate": 0, "sort_order": s["sort_order"],
         "datasources": grouped.get(s["site_code"], [])}
        for s in known if s["site_code"] in grouped and not s["is_aggregate"]
    ]
    out = [
        {"site_code": s["site_code"], "display_name": s["display_name"],
         "is_aggregate": 1, "sort_order": s["sort_order"], "datasources": []}
        for s in known
        if s["is_aggregate"] and len(concrete) >= 2
    ]
    return sorted(out + concrete, key=lambda x: (x["sort_order"], x["site_code"]))


def unsited_authorized_sources(user_id: int, workspace_id: int = 0) -> list[str]:
    """已授权但**未归站**的数据源业务名（跨站聚合仓/共享仓，如云平台 ES）。

    这些源 `site_code` 为空 ⇒ 既进不了 `authorized_sites` 的派生站点（被
    `COALESCE(site_code,'') <> ''` 过滤），也推导不出生效源
    （`session_source_for_site` 恒得 0）；它们本来就是**跨站聚合**的仓，语义上
    不属于任何站点，只能按 `datasource`（业务名）直接寻址。

    提示词「数据源拓扑」段必须把它们列出来：否则没有 `list_datasources` 的角色
    （如 Operations Manager 的 catalog 组为空且角色无 `datasource:read`）拿不到
    这些源名，唯一可定源的方式（`datasource="<源业务名>"`）就不可达——历史缺陷。

    只回业务名（护栏 §7）；空授权 fail-closed 返回空，不解释为全量。
    """
    from backend.core.role_service import role_service

    allowed = sorted(set(role_service.get_user_allowed_datasources(
        int(user_id or 0), int(workspace_id or 0))))
    if not allowed:
        return []
    marks = ",".join(["%s"] * len(allowed))
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT name FROM adh_datasources "
                f"WHERE id IN ({marks}) AND COALESCE(site_code, '') = '' ORDER BY name",
                tuple(allowed))
            rows = cur.fetchall() or []
    finally:
        conn.close()
    return [str(r["name"]) for r in rows]


# ── 站点 → 生效数据源（服务端解析，LLM 只见业务名）────────────────────

def business_route_target(site_code: str, allowed_ids: Iterable[int] | None = None) -> str:
    """该站点上「业务库」是哪个源：从已激活业务本体的 deploy_sites 声明派生。

    一个站点常挂多个源（业务库 + SLS/ARMS 等观测源），光看 `site_code` 分不出
    默认该查哪个。本体已经声明了“本站路由到哪个源”，拿它作为消歧依据是读已配事实，
    不是猜。多个活跃业务本体声明不同目标 → 返回空（交回调用方 fail-loud 要求显式选源）。

    源本体（kind='source'）已退役合并为 business：观测本体（如 ARMS/SLS）现在同样
    kind='business' 且带 deploy_sites，其路由目标是观测源（db_type∈OBSERVATION_DB_TYPES），
    不是「业务库」。本站默认业务库只认关系型业务源，观测源声明一律排除——否则会把它
    与真正的业务库（如 prd-cn）混成多目标而 fail-loud，导致选中国站却定不下业务库。
    """
    code = str(site_code or "").strip()
    if not code:
        return ""
    ids = {int(i) for i in (allowed_ids or []) if str(i).strip() != ""}
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT deploy_sites FROM adh_ontology_models "
                "WHERE kind = 'business' AND status = 'active' AND deploy_sites IS NOT NULL")
            rows = cur.fetchall() or []
            # name→id / name→db_type 必须在连接关闭前取完：事后再查会拿到已关闭连接，
            # 异常被当成“不在授权集”而静默丢掉路由目标（多源站点永远定不下）。
            cur.execute("SELECT id, name, db_type FROM adh_datasources")
            ds_rows = cur.fetchall() or []
            id_by_name = {str(r["name"]): int(r["id"]) for r in ds_rows}
            observation = {str(r["name"]) for r in ds_rows
                           if str(r.get("db_type") or "").lower() in OBSERVATION_DB_TYPES}
    finally:
        conn.close()
    targets: set[str] = set()
    for r in rows:
        raw = r.get("deploy_sites")
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw or "[]")
            except (ValueError, TypeError):
                continue
        for item in raw or []:
            if isinstance(item, dict) and str(item.get("site_code") or "") == code:
                ds = str(item.get("datasource") or "")
                if ds and ds not in observation and (not ids or id_by_name.get(ds) in ids):
                    targets.add(ds)
    return targets.pop() if len(targets) == 1 else ""


def _norm_obj_ref(s: Any) -> str:
    """对象 key 归一（忽略大小写与分隔符）：绑定行与 intent 里的写法存在变体。"""
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _object_active_targets_by_model(object_ref: str, site_code: str,
                                    candidate_ids: Iterable[int]) -> dict[int, dict]:
    """按模型拆分「该对象在本站候选源内可路由的源 id」与模型名（仅 active 非系统模型）。"""
    cands = {int(i) for i in (candidate_ids or []) if str(i).strip() != ""}
    ref = _norm_obj_ref(object_ref)
    code = str(site_code or "").strip()
    if not ref or not code or not cands:
        return {}
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT b.model_id, b.datasource_id, m.name, m.deploy_sites "
                "FROM adh_ontology_bindings b "
                "JOIN adh_ontology_models m ON m.id = b.model_id "
                "WHERE b.status = 'active' AND m.status = 'active' "
                "AND COALESCE(m.kind, 'business') <> 'system' "
                "AND LOWER(REPLACE(b.object_key, '_', '')) = %s",
                (ref,))
            rows = cur.fetchall() or []
            # canonical 已展开对象表补充没有绑定行但声明了 deploy_sites 的模型
            try:
                cur.execute(
                    "SELECT DISTINCT o.model_id, m.name, m.deploy_sites "
                    "FROM adh_ontology_objects o "
                    "JOIN adh_ontology_models m ON m.id = o.model_id "
                    "WHERE o.is_active = 1 AND m.status = 'active' "
                    "AND COALESCE(m.kind, 'business') <> 'system' AND o.object_key = %s",
                    (str(object_ref or "").strip(),))
                obj_rows = cur.fetchall() or []
            except Exception:  # noqa: BLE001 — 展开表不可读时退绑定行
                obj_rows = []
    except Exception as e:  # noqa: BLE001 — 拓扑不可用交回调用方原链路
        logger.debug("[site] model-scoped object lookup skipped: %s", e)
        return {}
    finally:
        conn.close()

    by_mid: dict[int, dict] = {}
    for r in rows:
        mid = int(r.get("model_id") or 0)
        if not mid:
            continue
        ent = by_mid.setdefault(mid, {"model_id": mid, "model_name": r.get("name") or "",
                                      "deploy_sites": r.get("deploy_sites"),
                                      "binding_ds": set(), "target_ids": set()})
        if r.get("datasource_id"):
            ent["binding_ds"].add(int(r["datasource_id"]))
    for r in obj_rows:
        mid = int(r.get("model_id") or 0)
        if not mid:
            continue
        by_mid.setdefault(mid, {"model_id": mid, "model_name": r.get("name") or "",
                                "deploy_sites": r.get("deploy_sites"),
                                "binding_ds": set(), "target_ids": set()})
    name_id = datasource_name_id_map() if by_mid else {}
    for mid, ent in by_mid.items():
        targets = set(ent["binding_ds"]) & cands
        raw = ent.get("deploy_sites")
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw or "[]")
            except (ValueError, TypeError):
                raw = []
        for item in raw or []:
            if isinstance(item, dict) and str(item.get("site_code") or "") == code:
                got = name_id.get(str(item.get("datasource") or ""))
                if got in cands:
                    targets.add(int(got))
        ent["target_ids"] = targets
    return {mid: ent for mid, ent in by_mid.items() if ent["target_ids"]}


def object_site_target_ids(object_ref: str, site_code: str,
                           candidate_ids: Iterable[int], model_id: int = 0) -> set[int]:
    """候选源里「该对象在本站可取数」的源 id（读部署事实，不是猜）。

    背景：一个站点常挂多个已授权源（业务库 + ARMS/SLS 观测源）。`site` 参数只能
    定到「本站默认业务库」（`business_route_target` 故意排除观测源），于是问 RUM 对象
    却路由到 mysql 业务库 → “object 未绑定到任何物理表”。而对象本身在绑定层/模型
    `deploy_sites` 已声明它在各站走哪个源，那是已配事实，应该优先用它消歧
    （waker-datasource-domain.md §2「站点内多源时用模型 deploy_sites 路由目标消歧」）。

    口径（宁缺勿错）：同时取「对象 active 绑定行自带的源」∩候选与「对象所属模型在
    本站声明的路由目标」∩候选（传 `model_id` 时只认该模型，防止另一模型同名 object_key
    的绑定把候选撑成多义）；命中不唯一（≥2）或零命中 → 返回空集，由调用方回到
    原有链路与 fail-loud 提示，绝不在这里猜一个源。
    """
    cands = {int(i) for i in (candidate_ids or []) if str(i).strip() != ""}
    code = str(site_code or "").strip()
    ref = _norm_obj_ref(object_ref)
    mid_filter = int(model_id or 0)
    if not ref or not code or not cands:
        return set()
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT model_id, object_key, datasource_id FROM adh_ontology_bindings "
                "WHERE status = 'active'")
            rows = cur.fetchall() or []
    except Exception as e:  # noqa: BLE001 — 拓扑不可用不阻断主链路，交回调用方 fail-loud
        logger.debug("[site] object binding lookup skipped: %s", e)
        return set()
    finally:
        conn.close()
    hit_rows = [r for r in rows if _norm_obj_ref(r.get("object_key")) == ref
                and (not mid_filter or int(r.get("model_id") or 0) == mid_filter)]
    if not hit_rows and not mid_filter:
        return set()
    targets = {int(r["datasource_id"]) for r in hit_rows if r.get("datasource_id")} & cands
    model_ids = {mid_filter} if mid_filter else {int(r["model_id"]) for r in hit_rows if r.get("model_id")}
    if model_ids:
        name_id = datasource_name_id_map()
        for mid in model_ids:
            got = name_id.get(site_of_model_target(mid, code))
            if got in cands:
                targets.add(int(got))
    return targets


def source_for_physical_table(table_ref: Any, candidate_ids: Iterable[int]) -> set[int]:
    """候选源里「有对象的 active 绑定把该物理表当 physical_table」的源 id（读部署事实，不是猜）。

    为什么需要：SQL 旁路（execute_sql/check_sql）只有 site、没有对象上下文，拿不到
    `object_site_target_ids` 的消歧输入，于是问 ARMS/SLS 观测数据却被本站默认业务库
    （MySQL）抢走 → SLS 方言的 SQL 打到 MySQL 报 1064（历史缺陷：会话 1783069459277）。
    SQL 里已经有表名这个事实，服务端按它反查绑定行即可确定性消歧，不需要 LLM 传任何
    内部 id（守 waker-datasource-domain §2 黑盒）。

    口径（宁缺勿错）：命中不唯一（≥2）或零命中返回空集，由调用方回到原有链路与
    fail-loud 提示，绝不在这里猜一个源。跨库同名表属于多义，不选。
    """
    cands = {int(i) for i in (candidate_ids or []) if str(i).strip() != ""}
    name = _norm_table_ref(table_ref)
    if not name or not cands:
        return set()
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT datasource_id, execution_binding FROM adh_ontology_objects "
                "WHERE is_active = 1")
            rows = cur.fetchall() or []
    except Exception as e:  # noqa: BLE001 — 拓扑不可用不阻断主链路，交由调用方回到原链路
        logger.debug("[site] physical-table lookup skipped: %s", e)
        return set()
    finally:
        conn.close()
    hits: set[int] = set()
    for r in rows:
        ds = int((r or {}).get("datasource_id") or 0)
        if ds not in cands:
            continue
        binding = _parse_json_field((r or {}).get("execution_binding"))
        if not isinstance(binding, dict):
            continue
        for key in ("physical_table", "table"):
            if _norm_table_ref(binding.get(key)) == name:
                hits.add(ds)
                break
    return hits


def _norm_table_ref(ref: Any) -> str:
    """表名归一：剥引号/反引号与 `db.`/`catalog.db.` 限定，只留裸表名（小写）。"""
    s = str(ref or "").strip().strip('`"\'')
    if not s:
        return ""
    return s.split(".")[-1].strip().lower()


def resolve_site_to_source(site_ref: Any, allowed_ids: Iterable[int],
                           model_id: int = 0, object_key: str = "",
                           table_hint: str = "") -> int:
    """站点业务名/代码 → 生效 datasource_id（只在角色授权集内解析）。

    唯一命中直接返回；站点内多源时先用模型 deploy_sites 的路由目标消歧，再用
    “对象在本站的部署绑定/模型声明源”按对象消歧，再用“SQL 里出现的物理表名”反查
    绑定行消歧（`table_hint`，给只有 site 没有对象上下文的 nl2sql 旁路用），再用
    “任一活跃业务本体在本站声明的业务库”兼容（会话层不知道具体模型）；仍多义/零命中
    /聚合态 → 抛 SiteError（含业务名候选，不猜）。
    """
    ids = sorted({int(i) for i in (allowed_ids or []) if str(i).strip() != ""})
    code = normalize_site_ref(site_ref)
    site = get_site(code) if code else None
    if site is None:
        known = "、".join(s["display_name"] for s in list_sites(include_aggregate=False))
        raise SiteError(
            f"未识别站点「{site_ref}」；可选站点：{known or '（站点清单为空，请先在系统管理-站点维护）'}。"
            f"不确定就问用户，不要猜站点名。")
    if int(site.get("is_aggregate") or 0):
        raise SiteError(
            f"「{site['display_name']}」是聚合态站点，不对应单一数据源："
            f"请对每个具体站点各调一次查询（site=中国/国际/…）后**分站呈现**；"
            f"用户明确要合计时，再对已回的各站数字相加并标注“各站之和（各站独立统计，非跨站去重值）”"
            f"（取数路径 carrier 已下线，服务端不做跨站汇总）；"
            f"统一台账（如设备）与跨站重复登记的主体（用户/企业）不得相加。")
    candidates = datasources_of_site(code, ids)
    if not candidates:
        available = "、".join(s["display_name"] for s in authorized_sites_from_ids(ids))
        raise SiteError(
            f"当前身份没有「{site['display_name']}」对应的已授权数据源；"
            f"当前可查站点：{available or '无'}。请如实告知用户，不要换站重试。")
    if len(candidates) == 1:
        return int(candidates[0]["id"])
    effective_model_id = int(model_id or 0)
    target = site_of_model_target(effective_model_id, code) if effective_model_id else ""
    if not target and object_key:
        # 问的是具体对象 → 用该对象在本站的部署事实定源（观测对象不会被“默认业务库”
        # 启发式抢走）。未指定 model_id 时先锁定该对象所属 active 模型：只归属单一模型
        # 就只用该模型的绑定/deploy_sites；多模型撞 key 且目标不一致时 fail-loud 报模型名，
        # 绝不把另一模型（如 CRM 员工）的源并进候选后退回全局默认业务库。
        cands = [int(c["id"]) for c in candidates]
        hits: set[int] = set()
        if not effective_model_id:
            by_model = _object_active_targets_by_model(object_key, code, cands)
            if len(by_model) == 1:
                effective_model_id = next(iter(by_model))
            elif len(by_model) > 1:
                single_targets = {next(iter(ent["target_ids"])) for ent in by_model.values()
                                  if len(ent["target_ids"]) == 1}
                if len(single_targets) == 1 and all(len(e["target_ids"]) == 1 for e in by_model.values()):
                    return next(iter(single_targets))
                id_name = {int(c["id"]): str(c.get("name") or "") for c in candidates}
                detail = "；".join(
                    f"模型「{ent['model_name'] or ent['model_id']}」→ "
                    + "/".join(sorted(id_name.get(i, str(i)) for i in ent["target_ids"]))
                    for ent in by_model.values())
                raise SiteError(
                    f"对象「{object_key}」在「{site['display_name']}」被多个已生效模型同名声明且路由目标不同："
                    f"{detail}。请用 datasource=<数据源业务名> 显式指定目标源，或联系建模管理员先消除同名对象撞车。")
        if effective_model_id:
            target = site_of_model_target(effective_model_id, code)
            if target:
                for c in candidates:
                    if c["name"] == target:
                        return int(c["id"])
        if not hits:
            hits = object_site_target_ids(object_key, code, cands, model_id=effective_model_id)
        if len(hits) == 1:
            return int(next(iter(hits)))
    if not target and table_hint:
        # nl2sql 旁路只有 site、没有对象上下文：用 SQL 里已有的名字反查部署事实定源。
        # 这个名字可能是物理表（走绑定行），也可能是被当成表写的**本体对象 key**
        # （历史缺陷会话 1783069459277：模型写 FROM "rum_event"，而物理表叫 logstore-rum）。
        # 两条都试，各自只认唯一命中；都不唯一时回到下面的 fail-loud，不猜。
        cands = [int(c["id"]) for c in candidates]
        hits = source_for_physical_table(table_hint, cands) or object_site_target_ids(
            table_hint, code, cands)
        if len(hits) == 1:
            return int(next(iter(hits)))
    if not target:
        target = business_route_target(code, ids)
    if target:
        for c in candidates:
            if c["name"] == target:
                return int(c["id"])
        raise SiteError(
            f"业务本体在「{site['display_name']}」配置的数据源「{target}」不在当前授权范围内；"
            f"该站点已授权候选：{'、'.join(c['name'] for c in candidates)}。")
    names = "、".join(c["name"] for c in candidates)
    raise SiteError(
        f"「{site['display_name']}」有多个已授权数据源（{names}），无法确定取哪个；"
        f"请用 datasource 指定其一，或询问用户。")


def authorized_sites_from_ids(allowed_ids: Iterable[int]) -> list[dict]:
    """按授权源 id 集派生可查站点（不查角色，供已持有授权集的调用方复用）。"""
    ids = sorted({int(i) for i in (allowed_ids or []) if str(i).strip() != ""})
    if not ids:
        return []
    marks = ",".join(["%s"] * len(ids))
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT name, site_code FROM adh_datasources "
                f"WHERE id IN ({marks}) AND COALESCE(site_code, '') <> '' ORDER BY name",
                tuple(ids))
            rows = cur.fetchall() or []
    finally:
        conn.close()
    grouped: dict[str, list[str]] = {}
    for r in rows:
        grouped.setdefault(str(r["site_code"]), []).append(str(r["name"]))
    return [
        {"site_code": s["site_code"], "display_name": s["display_name"],
         "is_aggregate": int(s["is_aggregate"]), "sort_order": s["sort_order"],
         "datasources": grouped.get(s["site_code"], [])}
        for s in list_sites() if s["site_code"] in grouped and not s["is_aggregate"]
    ]


def session_source_for_site(site_ref: Any, allowed_ids: Iterable[int],
                            model_id: int = 0) -> int:
    """会话站点 → 生效 datasource_id；聚合态/未站点化/拿不定返回 0（不猜源）。

    站点内多源时的消歧顺序：模型 deploy_sites → 活跃业务本体在本站声明的业务库；
    仍定不下则返回 0，由工具侧 site/datasource 参数逐查询解析（多候选要求显式选择）。
    """
    code = normalize_site_ref(site_ref)
    if not code:
        return 0
    site = get_site(code) or {}
    if int(site.get("is_aggregate") or 0):
        return 0
    candidates = datasources_of_site(code, allowed_ids)
    if not candidates:
        return 0
    if len(candidates) == 1:
        return int(candidates[0]["id"])
    target = site_of_model_target(model_id, code) if model_id else ""
    if not target:
        target = business_route_target(code, allowed_ids)
    if target:
        for c in candidates:
            if c["name"] == target:
                return int(c["id"])
    return 0


def site_display_name(site_ref: Any) -> str:
    """站点写法 → 业务名（不识别时原样返回，供文案兜底不编造）。"""
    code = normalize_site_ref(site_ref)
    site = get_site(code) if code else None
    return (site or {}).get("display_name") or str(site_ref or "")
