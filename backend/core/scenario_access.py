"""分析场景的「主体授权」派生 —— 场景绑定业务主体（本体对象），可见性由角色权限派生。

用户 2026-11-06 拍板：场景不按"角色 × 场景"逐个勾，而是**按场景对应的主体授权**——
角色对该主体有权限，就能看到这个场景、也才会在 AI 侧命中它。

为什么这样切（而不是新建一张 adh_role_scenario_access）：
  * 主体（本体对象）的物理落点就是"哪个数据源的哪张表"，而**数据源可用性在本仓只有一个
    裁决点**：角色授权（`role_service.get_user_allowed_datasources`，见 waker-datasource-domain §1）。
    再建一张场景授权表等于给同一件事配第二个真值源，两边迟早不一致。
  * 场景正文编排的就是对象/指标/维度。角色查不到这个主体，那份正文对它没有意义
    （注入了也取不到数），把它藏起来才是正确语义。

口径（三条硬要求）：
  1. **fail-closed**：场景没登记主体、也没显式勾「不限主体」→ 不可见、不命中、不进 `/` 候选。
     空授权不得被解释为全量（与 §1 同口径）。
  2. **不限主体是显式动作**：`metadata.subject_all=true` 才全员可见 —— 让"扩权"由管理员主动
     勾选，而不是漏填主体时的副作用。
  3. **三处消费同源**：`/` 面板候选、`match_quick_paths` 提示词注入、管理面可见性说明，
     必须走同一个判定函数。只过滤展示层是假的 —— 那样别人的场景正文仍会被触发词带进
     提示词（越权信息面）。

系统本体（kind='system'，如 dataset/dashboard/role 这些平台自身对象）不在数据源授权里，
按 AS-BOT 是否持有 `system` 工具组裁决（`system_scope` 参数）；调用方拿不到策略时按 False
处理（宁缺勿滥）。

2026-12-07 起在主体门之上**再叠一层归属可见性**（用户拍板）：
  private = 仅创建者可见；role = 与创建者同角色的用户可见；public = 全部可见。
两道门是 **AND**：公开只放开"谁能看见/选用这条场景"，命中与取数仍受主体授权约束
（否则公开就成了越权取数通道）。所有读/写口必须走 `scenario_visible_to` /
`visibility_sql_predicate` 这两个裁决点，只过滤列表等于假私有。
"""
from __future__ import annotations
from backend.common.role_names import is_admin_role

import json
import logging
import re
import time
from dataclasses import dataclass, field

from backend.common.db import execute_query

logger = logging.getLogger(__name__)

_TTL_SECONDS = 60.0          # 配置类事实短 TTL：改本体/改角色授权后最多 1 分钟生效
# 主体解析不到模型时的占位域（不是可选域，不进 `all_domains`）
UNRATED_DOMAIN = "未归域"
_catalog_cache: tuple[float, list[dict]] | None = None
_models_cache: tuple[float, dict] | None = None
_ds_name_cache: tuple[float, dict] | None = None
_role_ids_cache: dict[int, tuple[float, frozenset]] = {}


def clear_cache() -> None:
    """主体清单 / 模型映射 / 数据源名 / 用户角色缓存失效（本体发布或角色授权变更后调用）。"""
    global _catalog_cache, _models_cache, _ds_name_cache
    _catalog_cache = _models_cache = _ds_name_cache = None
    _role_ids_cache.clear()


def _cached(cache: tuple | None, builder):
    """TTL 缓存读取（命中返回旧值，否则重建并回填）。"""
    if cache is not None and time.time() - cache[0] <= _TTL_SECONDS:
        return cache[1]
    return builder()


# ── 主体清单（管理页选择框的唯一数据源）────────────────────────────────────

def subject_catalog() -> list[dict]:
    """全部启用本体对象：``[{key, display_name, kind, model_id, model_name, model_domain, datasource_id}]``。

    显示一律用业务名（ui-resource-display：选择框给 name，value 才用内部 key）。
    `model_domain` 一并下发：它是「分析域」的唯一口径来源（见 `subject_domains`），
    场景检索按域收窄要用它，另开一条 SELECT 会变成第二份模型清单与真值源漂移。
    """
    def build():
        rows: list[dict] = []
        try:
            # `key` 是 MySQL 保留字，必须加反引号（不加会 1064 语法错，而异常被下面
            # 吞成空清单，表现为“所有场景对所有角色都不可见”——难查且危险）
            rows = [dict(r) for r in (execute_query(
                """SELECT o.object_key AS `key`, o.display_name, m.kind, m.id AS model_id,
                          m.name AS model_name, m.domain AS model_domain, m.datasource_id
                   FROM adh_ontology_objects o
                   JOIN adh_ontology_models m ON m.id = o.model_id
                   WHERE o.is_active = 1 AND m.status = 'active'
                   ORDER BY CASE m.kind WHEN 'business' THEN 0 WHEN 'system' THEN 1 ELSE 2 END,
                            m.name, o.display_name, o.object_key""") or [])]
        except Exception as e:  # noqa: BLE001 — 加载失败要可诊断，不能静默当"没有主体"
            logger.warning("[ScenarioAccess] 主体清单加载失败: %s", e)
        global _catalog_cache
        _catalog_cache = (time.time(), rows)
        return rows

    return _cached(_catalog_cache, build)


def _models_by_id() -> dict:
    """``{model_id: {kind, datasource_id, datasource_names}}`` —— 判模型落在哪些数据源。

    业务本体的多站点归属在模型级 `deploy_sites`（[{site_code, datasource(业务名)}]，
    ontology-modeling §1），所以"模型落在哪些源" = 主源 id ∪ deploy_sites 里的业务名。
    """
    def build():
        out: dict = {}
        try:
            for r in (execute_query(
                    "SELECT id, kind, datasource_id, deploy_sites FROM adh_ontology_models "
                    "WHERE status='active'") or []):
                raw = r.get("deploy_sites")
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw or "[]")
                    except (json.JSONDecodeError, TypeError):
                        raw = []
                names = {str(d["datasource"]).strip() for d in (raw or [])
                         if isinstance(d, dict) and d.get("datasource")}
                out[int(r["id"])] = {"kind": r.get("kind") or "",
                                     "datasource_id": int(r.get("datasource_id") or 0),
                                     "datasource_names": names}
        except Exception as e:  # noqa: BLE001
            logger.warning("[ScenarioAccess] 本体模型映射加载失败: %s", e)
        global _models_cache
        _models_cache = (time.time(), out)
        return out

    return _cached(_models_cache, build)


def _datasource_names(ids: set[int]) -> set[str]:
    if not ids:
        return set()
    def build():
        out: dict = {}
        try:
            placeholders = ",".join(["%s"] * len(ids))
            for r in (execute_query(
                    f"SELECT id, name FROM adh_datasources WHERE id IN ({placeholders})",
                    tuple(ids)) or []):
                out[int(r["id"])] = str(r.get("name") or "").strip()
        except Exception as e:  # noqa: BLE001
            logger.warning("[ScenarioAccess] 数据源名解析失败: %s", e)
        global _ds_name_cache
        _ds_name_cache = (time.time(), out)
        return out

    mapping = _cached(_ds_name_cache, build)
    return {mapping[int(i)] for i in ids if mapping.get(int(i))}


# ── 可见主体派生 ────────────────────────────────────────────────────────────

def visible_subject_keys(user_id: int, workspace_id: int = 0, *, role: str = "",
                         system_scope: bool = False,
                         allowed_datasource_ids: list[int] | None = None) -> set[str]:
    """当前身份可见的主体（object_key）集合。

    业务主体：角色授权数据源命中模型 `datasource_id` 或 `deploy_sites.datasource` 业务名。
    系统主体：仅当 `system_scope=True`（AS-BOT 持有 system 工具组）才纳入。
    admin：不受主体限制（与 dashboard/dataset 的 admin 代码层旁路同口径）。
    """
    catalog = subject_catalog()
    if not catalog:
        return set()
    if is_admin_role(role):
        return {c["key"] for c in catalog if c.get("key")}

    ids = allowed_datasource_ids
    if ids is None:
        from backend.core.role_service import role_service
        ids = role_service.get_user_allowed_datasources(user_id, workspace_id)
    allowed_ids = {int(i) for i in (ids or [])}
    if not allowed_ids:
        return set()          # 空授权 = 无任何主体可见（fail-closed，不是"不限制"）

    names = _datasource_names(allowed_ids)
    models = _models_by_id()
    out: set[str] = set()
    for c in catalog:
        key = c.get("key")
        if not key:
            continue
        kind = (c.get("kind") or "").lower()
        if kind == "system":
            if system_scope:
                out.add(key)
            continue
        if kind == "source":
            continue          # 源本体已退役（kind 二分拦截），不参与场景主体
        m = models.get(int(c.get("model_id") or 0))
        if m is None:         # 映射缺失时不猜可见：退回对象行自己的数据源
            ds_id = int(c.get("datasource_id") or 0)
            if ds_id and ds_id in allowed_ids:
                out.add(key)
            continue
        if (m["datasource_id"] and m["datasource_id"] in allowed_ids) or \
           (m["datasource_names"] & names):
            out.add(key)
    return out


# ── 分析域（场景检索的收窄维度，零新表零新配置）──────────────────────────────

def subject_domains() -> dict[str, str]:
    """``{object_key: 分析域业务名}`` —— 域 = 主体所属模型的 `domain`（非空），空则回退模型业务名。

    为什么不直接用模型名当域：跨站同域是两个模型行（实测「平台请求日志本体（中国站）」与
    「（国际站）」的 `domain` 字符串相同），按模型名会把**一个分析域拆成两个**，用户按域收窄
    时只能选一边。为什么不用新表：`adh_ontology_models.domain` 已是建模层既有字段，只是此前
    没有消费方；另建 `adh_semantic_domains` 等于给同一件事配第二个真值源（与 §「为什么不新建场景
    授权表」同口径）。域受控清单是另案，本函数只保证「有值就用、没值回退业务名」。
    """
    out: dict[str, str] = {}
    for c in subject_catalog():
        key = str(c.get("key") or "").strip()
        if not key:
            continue
        domain = str(c.get("model_domain") or "").strip()
        out[key] = domain or str(c.get("model_name") or "").strip()
    return out


def domains_for_keys(object_keys) -> list[str]:
    """场景主体 → 该场景覆盖的分析域清单（去重、按名字排序，一个场景可跨多域）。

    主体解析不到模型（对象已删/模型已归档）时回退「未归域」而不是丢掉：静默少一个域
    会让「按域筛完什么都没有」被误读成「这个域没配场景」。
    """
    mapping = subject_domains()
    out = {mapping.get(str(k).strip()) or UNRATED_DOMAIN for k in (object_keys or []) if str(k).strip()}
    return sorted(out)


def all_domains() -> list[str]:
    """当前本体里的全部分析域（未归域不进清单，它不是一个可选域）。"""
    return sorted({v for v in subject_domains().values() if v and v != UNRATED_DOMAIN})


def resolve_domain(want: str, universe: list[str]) -> tuple[list[str], list[str]]:
    """把用户/模型给的域说法解析成清单内的域值，返回 ``(命中, 候选)``。

    口径与 `binding_resolver._normalize_object_ref` 一致：**唯一命中才改写，多命中回抛候选**，
    一个都不中时把可选域交回去（waker-datasource-domain §2：不猜、不传 id、错误可操作）。
    匹配优先级：精确（去空白/小写）> 括注前主名相等 > 双向包含。
    """
    raw = str(want or "").strip()
    if not raw:
        return [], []
    norm = raw.lower().replace(" ", "")

    def head(text: str) -> str:
        return re.split(r"[（(·/、,，]", str(text or ""))[0].strip().lower().replace(" ", "")

    exact = [d for d in universe if d.lower().replace(" ", "") == norm]
    if exact:
        return exact, []
    by_head = [d for d in universe if head(d) == head(raw) and head(raw)]
    if len(by_head) == 1:
        return by_head, []
    loose = [d for d in universe if norm in d.lower().replace(" ", "")
             or d.lower().replace(" ", "") in norm]
    if len(loose) == 1:
        return loose, []
    return [], (loose or by_head or universe)


# ── 场景与主体的绑定判定 ────────────────────────────────────────────────────

def scenario_subjects(metadata: dict | str | None) -> tuple[list[str], bool]:
    """解析场景登记的主体：返回 ``(object_keys, 不限主体)``。

    历史 `related_tables` 存的是物理表名，**不算主体**；所以老数据没登记 subjects 时返回
    空列表，由调用方按 fail-closed 处理（不可见 + 给出可诊断原因）。
    """
    meta = metadata
    if isinstance(meta, str):
        try:
            meta = json.loads(meta or "{}")
        except (json.JSONDecodeError, TypeError):
            meta = {}
    if not isinstance(meta, dict):
        return [], False
    subjects = meta.get("subjects") or []
    if isinstance(subjects, str):
        subjects = subjects.replace("，", ",").split(",")
    return [str(s).strip() for s in subjects if str(s).strip()], bool(meta.get("subject_all"))


def is_scenario_visible(metadata: dict | str | None, allowed_keys: set[str]) -> tuple[bool, str]:
    """场景对当前身份是否可见，同时给出不可见原因（可诊断，不静默丢）。"""
    keys, all_visible = scenario_subjects(metadata)
    if all_visible:
        return True, ""
    if not keys:
        return False, "未绑定主体（既未选主体也未勾「不限主体」），不会命中、也不进 / 候选"
    if not (set(keys) & set(allowed_keys or set())):
        return False, "所绑主体当前身份无权限（主体：" + "、".join(keys) + "）"
    return True, ""


def subject_display_names(keys: list[str]) -> list[str]:
    """object_key → 业务名（列表页/提示词显示用；查不到就原样回 key，不编造）。"""
    if not keys:
        return []
    by_key = {c.get("key"): (c.get("display_name") or c.get("key")) for c in subject_catalog()}
    return [by_key.get(k) or k for k in keys]


# ── 归属可见性（private / role / public），与主体门 AND 叠加 ─────────────────

VISIBILITIES = ("private", "role", "public")
VISIBILITY_LABELS = {"private": "仅创建者", "role": "同角色", "public": "全部可见"}


def normalize_visibility(value) -> str:
    """未知/空值一律落最严档 private（fail-closed）。

    写错枚举值的后果必须是"少让人看见"而不是"把私有当公开"；因此不在 SQL 侧用宽松匹配，
    也不把未知值当 public。
    """
    v = str(value or "").strip().lower()
    return v if v in VISIBILITIES else "private"


def user_role_ids(user_id: int) -> frozenset:
    """用户所属角色 id 集合（真值源 adh_user_roles，短 TTL 缓存）。

    读不到时回空集：同角色档因此不放行（fail-closed），不猜"应该同角色"。
    """
    uid = int(user_id or 0)
    if uid <= 0:
        return frozenset()
    hit = _role_ids_cache.get(uid)
    if hit is not None and time.time() - hit[0] <= _TTL_SECONDS:
        return hit[1]
    ids: frozenset = frozenset()
    try:
        ids = frozenset(int(r["role_id"]) for r in (execute_query(
            "SELECT role_id FROM adh_user_roles WHERE user_id = %s", (uid,)) or []))
    except Exception as e:  # noqa: BLE001 — 读不到角色不得当"无限制"
        logger.warning("[ScenarioAccess] 用户角色读取失败（同角色档本次不放行）: %s", e)
    _role_ids_cache[uid] = (time.time(), ids)
    return ids


@dataclass(frozen=True)
class ScenarioViewer:
    """归属可见性的判定主体。

    `manage_all` 只给**管理面**用（持 knowledge:manage / admin 看全部）；用户面与
    AI 命中链路不得传 True，否则归属可见性形同虚设。
    """

    user_id: int = 0
    role_ids: frozenset = field(default_factory=frozenset)
    is_admin: bool = False
    manage_all: bool = False

    @property
    def sees_all(self) -> bool:
        return bool(self.is_admin or self.manage_all)


def viewer_from_user(user_id, role: str = "", *, manage_all: bool = False) -> ScenarioViewer:
    """从可信身份构造 viewer（身份只信服务端传入，不从请求体取）。"""
    uid = int(user_id or 0)
    return ScenarioViewer(user_id=uid, role_ids=user_role_ids(uid),
                          is_admin=is_admin_role(role),
                          manage_all=bool(manage_all))


def visibility_ok(owner_id, visibility, viewer: ScenarioViewer | None) -> tuple[bool, str]:
    """归属可见性单门判定，返回 ``(是否可见, 不可见原因)``。

    `viewer=None` = 调用方显式声明不做归属裁决（只允许内部/管理面路径使用）。
    """
    if viewer is None or viewer.sees_all:
        return True, ""
    owner = int(owner_id or 0)
    if owner and owner == int(viewer.user_id or 0):
        return True, ""
    vis = normalize_visibility(visibility)
    if vis == "public":
        return True, ""
    if vis == "role":
        if owner <= 0:
            return False, "该场景声明为「同角色可见」，但没有创建者，无法判定同角色"
        if viewer.role_ids and (user_role_ids(owner) & viewer.role_ids):
            return True, ""
        return False, "该场景仅对创建者同角色的用户可见"
    return False, "该场景为私有（仅创建者可见）"


def scenario_visible_to(row_or_meta, viewer: ScenarioViewer | None,
                        allowed_subjects: set[str] | None = None) -> tuple[bool, str]:
    """**唯一裁决点**：归属可见性 AND 主体授权，两道门都过才算可见。

    `row_or_meta` 可以是 DB 行（带 owner_id/visibility/metadata）或 quick_paths 归一化后的
    路径字典（subjects/subject_all 在顶层）。`allowed_subjects=None` = 调用方显式不做主体裁决。
    """
    row = row_or_meta if isinstance(row_or_meta, dict) else {}
    ok, reason = visibility_ok(row.get("owner_id"), row.get("visibility"), viewer)
    if not ok:
        return False, reason
    if allowed_subjects is None:
        return True, ""
    meta = row.get("metadata", row)
    return is_scenario_visible(meta, allowed_subjects)


def visibility_sql_predicate(viewer: ScenarioViewer | None, *, alias: str = "") -> tuple[str, list]:
    """列表 / COUNT 用的归属可见性 SQL 条件（与 `visibility_ok` 同一口径）。

    列表过滤必须下推到 SQL：Python 侧二次过滤会让 total 与渲染行数错配，用户以为只有一页。
    未知 visibility 值不匹配任何分支 = 按 private 处理（与 normalize_visibility 一致）。
    """
    if viewer is None or viewer.sees_all:
        return "1=1", []
    p = f"{alias}." if alias else ""
    uid = int(viewer.user_id or 0)
    sql = (f"({p}visibility = 'public' OR {p}owner_id = %s "
           f"OR ({p}visibility = 'role' AND {p}owner_id IN ("
           f"SELECT ur2.user_id FROM adh_user_roles ur2 WHERE ur2.role_id IN ("
           f"SELECT ur.role_id FROM adh_user_roles ur WHERE ur.user_id = %s))))")
    return sql, [uid, uid]
