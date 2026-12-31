"""本体模型 → qmind 知识库自动同步.

语义层(本体模型)保存/激活/YAML导入后, 把服务端按 canonical 白名单派生的分对象语义文档
（overview 1 篇 + 每对象 1 篇，标题「本体模型[m<model_id>]-<模型名>-s<section_key>.md」，
先按 synced_titles/[m{id}]/legacy 标题删本模型旧篇再传新篇）上传到目标 qmind notebook,
使 knowledge_search 能"优先检索知识库拿到最新本体定义、信息不全再补查语义工具"。

目标知识库: adh_knowledge_bases 中 kb_type='qmind'、status='active' 且
source_config.sync_ontology=true 的条目(source_config.notebook_id 须为真实 notebook)。

失败策略: 全异步后台执行、异常只记日志, 绝不影响本体保存主链路。
"""

import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# 旧版整篇文档标题前缀（用于迁移期清理 legacy 残留，不动外部手工文档）
TITLE_PREFIX = "本体模型-"
# 新版分对象源标题标记：`本体模型[m<model_id>]-...`（含 model_id 稳定外部键）
SECTION_MARKER_PREFIX = "本体模型["

import threading as _threading

_MODEL_LOCKS_GUARD = _threading.Lock()
_MODEL_LOCKS: dict = {}


def _model_lock(model_id: int):
    mid = int(model_id or 0)
    with _MODEL_LOCKS_GUARD:
        lk = _MODEL_LOCKS.get(mid)
        if lk is None:
            lk = _threading.Lock()
            _MODEL_LOCKS[mid] = lk
        return lk

# 对外错误文本脱敏: token 形态串(pt-/jt-/qt-开头)不得出站(护栏§7)
_TOKEN_RE = re.compile(r"\b(?:pt|jt|qt)-[A-Za-z0-9_\-]{4,}")


def _safe_err(msg: str) -> str:
    """错误文本脱敏截断后随响应回传(可诊断但不泄凭据)."""
    return _TOKEN_RE.sub("***", (msg or "")).strip()[:300]


# 凭据类失败的可操作提示(提醒用户而非只丢原始 stderr; qodercn 口径)
_CRED_HINT = ("qmind 凭据未通过 Qoder 平台认证：请在 qoder.cn 账号中心"
              "(qoder.cn/account/integrations)生成有效的 Personal Access Token(pt- 开头),"
              "更新 backend/.env 的 QODERCN_PERSONAL_ACCESS_TOKEN 后重启服务；"
              "或配置 QMIND_TOKEN=jt- 开头的 job token 直连")


def _cred_hint(err: str) -> str | None:
    """识别凭据无效类错误(认证失败/令牌交换被拒), 返回可操作提示."""
    e = (err or "").lower()
    if "unauthorized" in e or "not authenticated" in e or "exchange" in e:
        return _CRED_HINT
    return None


def _parse_cfg(value) -> dict:
    if isinstance(value, dict):
        return value
    if value in (None, ""):
        return {}
    try:
        return json.loads(value)
    except Exception:
        return {}


def _make_dataset_vars_resolver():
    """返回 dataset_ref(数据集名) -> {var_name: decl} 的解析器
    (仅取声明的参数名/类型, 不取 SQL 正文)。

    失败静默返回 None(to_cloud_md 会省略参数行), 不影响同步主链路。
    """
    cache: dict[str, dict | None] = {}

    def resolve(dataset_ref: str):
        if not dataset_ref:
            return None
        if dataset_ref in cache:
            return cache[dataset_ref]
        decl: dict | None = None
        try:
            from backend.common.db import execute_query
            from backend.semantics.sql_params import parse_variables

            rows = execute_query(
                "SELECT variables FROM adh_datasets "
                "WHERE name = %s AND status = 'active' LIMIT 1",
                (dataset_ref,),
            )
            if rows:
                parsed = parse_variables(rows[0].get("variables"))
                decl = parsed or None
        except Exception as e:  # noqa: BLE001
            logger.debug("[OntoSync] dataset vars load failed for %s: %s", dataset_ref, e)
            decl = None
        cache[dataset_ref] = decl
        return decl

    return resolve


def current_active_version(datasource_id: int) -> dict | None:
    """返回指定数据源当前生效本体的版本标识 {model_id, model_version}, 供新鲜度比对。

    model_version 与 _version_header 写入文档头部的值同源(均为 active 模型 updated_at isoformat)。
    无 active 模型/异常时返回 None(调用方据此不下 stale 结论)。
    """
    if not datasource_id:
        return None
    try:
        from backend.common.db import execute_query

        rows = execute_query(
            "SELECT id, updated_at, created_at FROM adh_ontology_models "
            "WHERE datasource_id = %s AND status = 'active' "
            "ORDER BY updated_at DESC LIMIT 1",
            (datasource_id,),
        )
        if not rows:
            return None
        r = rows[0]
        return {"model_id": r.get("id"), "model_version": _model_version(r)}
    except Exception as e:  # noqa: BLE001
        logger.debug("[OntoSync] current_active_version(ds=%s) failed: %s", datasource_id, e)
        return None


def active_version_by_model(model_ids: list[int]) -> dict[str, str]:
    """按 model_id 批量查当前 status='active' 模型的版本串（不要求 datasource_id > 0）。

    返回 {str(model_id): model_version}；查不到（非 active/已删）的模型不在返回 dict 中。
    与 _version_header / 可见版本行 `_model_version` 完全同源。
    """
    mids = sorted({int(m) for m in (model_ids or []) if int(m or 0) > 0})
    if not mids:
        return {}
    from backend.common.db import execute_query
    marks = ",".join(["%s"] * len(mids))
    rows = execute_query(
        f"SELECT id, updated_at, created_at FROM adh_ontology_models "
        f"WHERE status = 'active' AND id IN ({marks})",
        tuple(mids),
    ) or []
    return {str(int(r["id"])): _model_version(r) for r in rows if r.get("id") is not None}


def model_sync_status(model_id: int) -> dict:
    """模型的图谱/知识库同步状态(工作区头部徽章)。全程容错, 绝不抛异常。

    graph: active 模型比对 Oxigraph 命名图 owl:Class 数与 object_count
           (synced/lagging/absent); 草案=draft; 图不可达=unreachable。
           查哪张命名图由 ``graph_target_for_model(kind, datasource_id)`` 定（与写入侧同一口径），
           返回体的 graph_datasource_id 可诊断“到底在对哪张图”——误报时先看这个字段。
    kb:    adh_ontology_kb_sync_state 水位线行(success/failed/removed)；
           P0-3 起水位按 (model_id, kb_id) 逐目标落行，返回 state 为多目标聚合
           (failed/partial/pending/success) + details[{kb_id,name,state,error}]；
           无行且存在开启同步的库=pending, 无库=no_kb; 表未迁移=unknown。
    """
    from backend.modules.catalog.services.ontology_service import get_model

    try:
        model = get_model(model_id)
    except Exception:
        model = None
    if not model:
        return {"graph": {"state": "absent"}, "kb": {"state": "absent"}}

    ds = int(model.get("datasource_id") or 0)
    obj_n = int(model.get("object_count") or 0)
    graph = {"state": "draft" if model.get("status") == "draft" else "unknown",
             "objects": obj_n}
    if model.get("status") == "active":
        try:
            from backend.common.rdf.sparql_client import get_sparql_client
            from backend.common.rdf.namespaces import ADH_NS
            from backend.common.rdf.ontology_to_rdf import ontology_class_keys
            from backend.semantics.graph_rag.oxigraph_store import graph_target_for_model

            # 目标图按 kind 选（与写入侧 graph_builder 共用同一口径）——
            # 旧写法直接查 ds:{datasource_id}，系统本体查到的是业务聚合图、
            # 业务本体查到的是空图，两个活着的 kind 徽章全部误报。
            target_ds = graph_target_for_model(str(model.get("kind") or ""), ds)

            # 多模型共享一张聚合图（business→ds:0）时，不能拿「全图 owl:Class 总数」
            # 去比「单模型对象数」（永远不等 → 人人误报滞后）。改为按本模型口径：
            # 本模型的对象 key（与写入侧 _emit_class 同源派生）中有多少已作为类入图。
            own_keys = ontology_class_keys(model)

            rows = get_sparql_client().query(
                f"SELECT ?s WHERE {{ GRAPH <{ADH_NS}ds:{target_ds}> "
                "{{ ?s a <http://www.w3.org/2002/07/owl#Class> } } } LIMIT 5000")
            obj_prefix = f"{ADH_NS}obj:"
            graph_keys = {str(r.get("s", "")).replace(obj_prefix, "") for r in (rows or [])}
            if own_keys:
                n = len(own_keys & graph_keys)   # 本模型已入图对象数
                obj_n = len(own_keys) or obj_n    # 本模型对象总数（与分子同源）
            else:
                n = len(graph_keys)              # 退回旧口径（全图类数）
            graph = {"state": "absent" if n == 0 else ("synced" if n == obj_n else "lagging"),
                     "classes": n, "objects": obj_n, "graph_datasource_id": target_ds}
        except Exception as e:  # noqa: BLE001 — 图服务不可达不影响徽章展示
            logger.debug("[OntoSync] graph status check failed: %s", e)
            graph = {"state": "unreachable", "objects": obj_n}

    kb: dict = {"state": "unknown"}
    kb_id = model.get("kb_id")
    targets_list: list[dict] = []
    try:
        targets_list = sync_targets_for_model(model)
    except Exception:  # noqa: BLE001
        pass
    targets = len(targets_list)
    target_names = [t.get("name") or str(t.get("id")) for t in targets_list]
    # P5：模型级多选绑定里不可用的库（已停用/已删除/非 qmind）——必须进徽章明细，
    # 不得因为「筛掉不可用项」就把部分目标静默丢失。
    unavailable_list: list[dict] = []
    try:
        unavailable_list = unavailable_kb_targets_for_model(model)
    except Exception:  # noqa: BLE001
        pass
    # v0.5: 业务本体默认同步系统知识库（全局 sync_ontology 库，sync_targets_for_model
    # 已路由），不需要手动选库——旧 no_kb_bound 口径退役（含 is_business 旧口径判定）。
    # P0-3: 水位线按 (model_id, kb_id) 逐目标落行，徽章按目标聚合——多库部分失败必须
    # 显式可见（state='partial' + details），不得塌缩成整行绿色“已同步”。
    state_by_kb: dict[int, dict] = {}
    try:
        from backend.common.db import execute_query

        rows = execute_query(
            "SELECT kb_id, status, synced_version, synced_at, error "
            "FROM adh_ontology_kb_sync_state WHERE model_id = %s", (model_id,))
        for r in rows or []:
            state_by_kb[int(r.get("kb_id") or 0)] = r
    except Exception as e:  # noqa: BLE001 — 水位线表未迁移属正常
        logger.debug("[OntoSync] kb state read failed: %s", e)
        kb = {"state": "no_kb" if not targets else "unknown",
              "targets": targets, "kb_id": kb_id, "target_names": target_names}
        if unavailable_list:
            kb["unavailable"] = unavailable_list
        return {"graph": graph, "kb": kb}
    details: list[dict] = []
    for t in targets_list:
        tid = int(t.get("id") or 0)
        r = state_by_kb.get(tid) or {}
        details.append({
            "kb_id": tid,
            "name": t.get("name") or str(t.get("id")),
            "state": str(r.get("status") or "pending"),
            "synced_at": str(r.get("synced_at") or ""),
            "error": str(r.get("error") or "")[:200],
        })
    for u in unavailable_list:
        details.append({
            "kb_id": int(u.get("id") or 0),
            "name": u.get("name") or str(u.get("id")),
            "state": "unavailable",
            "synced_at": "",
            "error": str(u.get("reason") or "")[:200],
        })
    if not targets_list and not unavailable_list:
        kb = {"state": "no_kb"}
    else:
        failed = [d for d in details if d["state"] in ("failed", "unavailable")]
        ok_n = sum(1 for d in details if d["state"] == "success")
        if failed:
            kb = {"state": "partial" if ok_n else "failed",
                  "error": "; ".join(
                      f"{d['name']}: {d['error']}" for d in failed)[:200]}
        elif any(d["state"] == "removed" for d in details):
            kb = {"state": "removed"}
        elif any(d["state"] == "pending" for d in details):
            kb = {"state": "pending"}
        else:
            kb = {"state": "success"}
        kb["synced_at"] = max((d["synced_at"] for d in details if d["synced_at"]), default="")
        kb["details"] = details
    kb["targets"] = targets
    kb["kb_id"] = kb_id
    kb["target_names"] = target_names
    if unavailable_list:
        kb["unavailable"] = unavailable_list
    return {"graph": graph, "kb": kb}


def sync_targets() -> list[dict]:
    """列出开启了本体自动同步的 qmind 知识库: [{id, name, notebook_id}]."""
    from backend.common.db import execute_query

    try:
        rows = execute_query(
            "SELECT id, name, source_config FROM adh_knowledge_bases "
            "WHERE kb_type='qmind' AND status='active'"
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[OntoSync] load knowledge bases failed: %s", e)
        return []
    out = []
    for r in rows or []:
        cfg = _parse_cfg(r.get("source_config"))
        nb = cfg.get("notebook_id")
        if cfg.get("sync_ontology") and nb and nb != "system":
            out.append({"id": r["id"], "name": r.get("name"), "notebook_id": nb})
    return out


def _model_kind(model: dict | None) -> str:
    """归一模型 kind —— 域裁决的单一真值源，别处不得另写第二套判断。

    存量无 kind 的模型行按旧口径回退：ds<=0 视为系统域，ds>0 视为业务本体
    （源本体已退役，kind='source' 已合并为 'business'）。
    """
    m = model or {}
    kind = str(m.get("kind") or "").strip()
    if not kind:
        return "system" if int(m.get("datasource_id") or 0) <= 0 else "business"
    return kind


def _model_source_ids(model: dict | None) -> list[int]:
    """模型触达的数据源 id 集（主源 ∪ deploy_sites 声明源），升序去重。

    复用 ``site_service.model_source_scope_ids`` —— 与本体可见性收口同一口径
    （waker-datasource-domain §1），不另造第二套域判定。deploy_sites 声明的是
    数据源业务名，按名解析为 id；解析不到的源名（已删/改名）不计入并显式告警，
    fail-closed：宁少注入，不可把别源资产灌进来。

    解析失败（元库不可用等）时退化为只认主源并显式告警 —— **不静默退回全表口径**，
    因为全表正是跨源串味的根因。
    """
    m = model or {}
    ds = int(m.get("datasource_id") or 0)
    model_id = int(m.get("id") or 0)
    ids: set[int] = {ds} if ds > 0 else set()
    if model_id <= 0:
        return sorted(ids)
    try:
        from backend.core.site_service import datasource_name_id_map, model_source_scope_ids

        mmap = datasource_name_id_map()
        ids = {int(x) for x in (model_source_scope_ids(model_id, ds, mmap) or set())
               if int(x) > 0}
        raw = m.get("deploy_sites")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw or "[]")
            except (ValueError, TypeError):
                raw = []
        for entry in raw if isinstance(raw, list) else []:
            name = str((entry or {}).get("datasource") or "").strip() if isinstance(entry, dict) else ""
            if name and name not in mmap:
                logger.warning("[OntoSync] model=%s deploy_sites 声明的数据源「%s」解析不到 id，"
                               "该源的术语/字典不注入（fail-closed）", model_id, name)
    except Exception as e:  # noqa: BLE001 — 同步属旁路，不得影响发布主链路
        logger.warning("[OntoSync] model=%s 触达源解析失败，仅按主源 ds=%s 注入: %s",
                       model_id, ds, e)
    return sorted(ids)


def _ds_scope(source_ids) -> tuple[str, tuple]:
    """按触达源集合拼 SQL scope：``datasource_id IN (触达源…, 0)``（0 = 全局桶）。

    **绝不返回空 scope** —— 空 scope 等于全表加载，正是跨源串味的根因
    （2026-12-10 系统能力本体缺陷即由此而来）。源集合为空（既无主源又未声明
    deploy_sites 的抽象业务本体）时只取全局桶，由调用方显式告警。
    """
    ids = sorted({int(x) for x in (source_ids or []) if int(x) > 0})
    marks = ", ".join(["%s"] * (len(ids) + 1))
    return f" AND datasource_id IN ({marks})", tuple(ids) + (0,)


def _model_kb_ids(model: dict | None) -> list[int]:
    """解析模型级同步目标清单 ``kb_ids``（P5）：去重保序、只认正整数。

    容忍三种存储形态：JSON 字符串 / list / None；解析失败按空处理（= 未配置，走默认路由，
    不因坏值把模型悄悄断同步——真正的写入口由服务层校验，坏值只可能来自手改库）。
    """
    raw = (model or {}).get("kb_ids")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except (ValueError, TypeError):
            logger.warning("[OntoSync] model=%s kb_ids 非合法 JSON，按未配置处理",
                           (model or {}).get("id"))
            raw = []
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for x in raw:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v > 0 and v not in out:
            out.append(v)
    return out


def _kb_unavailable_reason(kb_id: int) -> tuple[str, str]:
    """显式绑定的目标库不可用时，回可读库名 + 原因（不裸回 id，不静默换库）。"""
    from backend.common.db import execute_query

    try:
        rows = execute_query(
            "SELECT id, name, kb_type, status, source_config FROM adh_knowledge_bases "
            "WHERE id=%s", (int(kb_id),))
    except Exception as e:  # noqa: BLE001 — 可诊断即可，不因查询失败伪造「可用」
        logger.warning("[OntoSync] resolve unavailable kb=%s failed: %s", kb_id, e)
        return (f"知识库(id={kb_id})", f"查询失败：{_safe_err(str(e))}")
    if not rows:
        return ("知识库已删除", f"id={kb_id} 的目标库不存在，请移除该绑定或重新选择")
    r = rows[0]
    name = str(r.get("name") or f"知识库(id={kb_id})")
    if str(r.get("kb_type") or "") != "qmind":
        return (name, "不是 QMind 知识库")
    if str(r.get("status") or "") != "active":
        return (name, "知识库未启用")
    cfg = _parse_cfg(r.get("source_config"))
    nb = cfg.get("notebook_id")
    if not nb or nb == "system":
        return (name, "未配置可用的 notebook")
    return (name, "目标库不可用")


def _resolve_kb_id_targets(kb_ids) -> tuple[list[dict], list[dict]]:
    """把模型级 kb_ids 逐个解析为可同步目标 + 不可用清单（各自带库名/原因）。"""
    targets: list[dict] = []
    unavailable: list[dict] = []
    for kid in kb_ids or []:
        kb = resolve_kb_target(kid)
        if kb:
            targets.append(kb)
            continue
        name, reason = _kb_unavailable_reason(kid)
        unavailable.append({"id": int(kid), "name": name, "reason": reason})
    return targets, unavailable


def unavailable_kb_targets_for_model(model: dict | None) -> list[dict]:
    """模型显式绑定里不可用的目标库（回库名 + 原因，供同步结果与徽章显式暴露）。

    未配置 kb_ids 时恒为空（默认路由由 sync_targets 决定，不存在「绑了但不可用」）。
    """
    ids = _model_kb_ids(model)
    if not ids:
        return []
    _, unavailable = _resolve_kb_id_targets(ids)
    return unavailable


def sync_targets_for_model(model: dict | None) -> list[dict]:
    """解析模型的同步目标知识库。

    P5 口径：
    · 模型级 ``kb_ids`` 非空 → 只推这些库（逐条校验 qmind/active/真实 notebook；
      不可用的库不静默换库、不丢库，由 ``unavailable_kb_targets_for_model`` 显式回报）；
    · 未配置（NULL/空数组）→ 沿用全局默认路由：business/system 走 ``sync_targets()``
      （sync_ontology=true 的 qmind 库），存量本体不断同步。
    """
    if not model:
        return []
    explicit = _model_kb_ids(model)
    if explicit:
        targets, _ = _resolve_kb_id_targets(explicit)
        return targets
    # 默认归属裁决（按 kind，不用 datasource_id=0 旧口径——业务本体跨源 ds_id 也是 0）：
    #   business / system → 全局 sync_ontology 库（共用知识库，RAG 检索是两者共同用途）
    #   源本体已退役（kind='source' 合并为 'business'）：原源本体（如 ARMS 观测/数仓模型）
    #   迁移后即业务本体，与业务本体一同进 RAG 知识库（合并语义下跨源业务知识统一检索）。
    if _model_kind(model) in ("business", "system"):
        return sync_targets()
    return []


def has_semantic_kb(kb_ids) -> bool:
    """给定 AS-BOT 绑定的知识库 id，判断其中是否有**接收语义层文档**的库。

    名称来源是双源（知识库语义层文档 / get_metrics 实时目录），二者其一即可。
    但「绑了任意知识库」不等于「有语义层文档」：只有 `source_config.sync_ontology`
    为真的 qmind 库才随本体发布接收上云文档。判错会让无人值守链路在「没有名称依据」
    的状态下取数（只能猜名称），所以这里按同步目标同口径判定。

    查询失败向上抛（fail-loud）：无法确认时不得静默当成「有」或「没有」。
    """
    ids: list[int] = []
    for kid in kb_ids or []:
        try:
            kid = int(kid)
        except (TypeError, ValueError):
            continue
        if kid not in ids:
            ids.append(kid)
    if not ids:
        return False
    from backend.common.db import execute_query

    placeholders = ", ".join(["%s"] * len(ids))
    rows = execute_query(
        f"SELECT id, source_config FROM adh_knowledge_bases "
        f"WHERE id IN ({placeholders}) AND kb_type='qmind' AND status='active'",
        tuple(ids),
    ) or []
    for r in rows:
        cfg = _parse_cfg(r.get("source_config"))
        nb = cfg.get("notebook_id")
        if cfg.get("sync_ontology") and nb and nb != "system":
            return True
    # P5 模型级多选绑定：即便库未开 source_config.sync_ontology，只要它是某个 active 模型
    # 显式声明的同步目标，也接收语义层文档。漏判会造成「本体同步到 A 库、bot 只绑 A 库 →
    # 检索永远 doc_stale」的空承诺被判成「没有名称依据」。查询失败向上抛（同主查询 fail-loud）。
    model_rows = execute_query(
        "SELECT kb_ids FROM adh_ontology_models "
        "WHERE status='active' AND kb_ids IS NOT NULL",
    ) or []
    id_set = set(ids)
    for mr in model_rows:
        raw = mr.get("kb_ids")
        if not raw:
            continue
        bound = _model_kb_ids({"kb_ids": raw})
        if id_set.intersection(bound):
            return True
    return False


def resolve_kb_target(kb_id: int) -> dict | None:
    """按 id 解析**用户手动指定**的同步目标库: {id, name, notebook_id}。

    用于关系图谱页「同步知识库」选库下拉的一次性定向推送：显式同步到选定的
    active qmind 库（含源本体，属用户主动的手动例外，不受按 kind 的默认路由约束）。
    非 active / 非 qmind / 无真实 notebook 时返回 None（调用方显式报 skipped，不静默换库）。
    """
    from backend.common.db import execute_query

    try:
        rows = execute_query(
            "SELECT id, name, source_config FROM adh_knowledge_bases "
            "WHERE kb_type='qmind' AND status='active' AND id=%s", (int(kb_id),))
    except Exception as e:  # noqa: BLE001
        logger.warning("[OntoSync] resolve kb target id=%s failed: %s", kb_id, e)
        return None
    for r in rows or []:
        cfg = _parse_cfg(r.get("source_config"))
        nb = cfg.get("notebook_id")
        if nb and nb != "system":
            return {"id": r["id"], "name": r.get("name"), "notebook_id": nb}
    return None


def list_syncable_kbs() -> list[dict]:
    """「同步知识库」可选目标库清单: 全部 active qmind 且 notebook 真实（含全局库与业务库）。

    与 list_bindable_kbs 区别：这里不排除全局 sync_ontology 库——选库下拉要能显式
    指定任意可接收上云文档的库。只回 {id, name}（显示用 name、选择 value 用 id，
    不外泄 notebook 内部标识）。
    """
    from backend.common.db import execute_query

    try:
        rows = execute_query(
            "SELECT id, name, source_config FROM adh_knowledge_bases "
            "WHERE kb_type='qmind' AND status='active' ORDER BY name")
    except Exception as e:  # noqa: BLE001
        logger.warning("[OntoSync] list syncable kbs failed: %s", e)
        return []
    out = []
    for r in rows or []:
        cfg = _parse_cfg(r.get("source_config"))
        nb = cfg.get("notebook_id")
        if nb and nb != "system":
            out.append({"id": r["id"], "name": r.get("name")})
    return out


def list_bindable_kbs() -> list[dict]:
    """业务本体可选目标知识库清单: active qmind 且 notebook 真实。

    排除全局 sync_ontology=true 的系统知识库(只服务系统本体), 避免业务本体重误绑进系统库。
    """
    from backend.common.db import execute_query
    try:
        rows = execute_query(
            "SELECT id, name, source_config FROM adh_knowledge_bases "
            "WHERE kb_type='qmind' AND status='active' ORDER BY name")
    except Exception as e:  # noqa: BLE001
        logger.warning("[OntoSync] list bindable kbs failed: %s", e)
        return []
    out = []
    for r in rows or []:
        cfg = _parse_cfg(r.get("source_config"))
        nb = cfg.get("notebook_id")
        if nb and nb != "system" and not cfg.get("sync_ontology"):
            out.append({"id": r["id"], "name": r.get("name"), "notebook_id": nb})
    return out


def _run_cli(args: list[str]) -> dict | None:
    """qmind CLI 执行(复用 datamind 的轻量封装, 顶层仅标准库, 失败返回 None)."""
    data, _err = _run_cli_ex(args)
    return data


def _run_cli_ex(args: list[str]) -> tuple[dict | None, str]:
    """qmind CLI 执行并透出 stderr 错因(供失败显式回传, 不吞成返回空)."""
    try:
        from backend.modules.mind.rag.qmind_retriever import _run_cli_ex as cli
        return cli(args)
    except Exception as e:  # noqa: BLE001
        logger.warning("[OntoSync] qmind CLI unavailable: %s", e)
        return None, f"qmind CLI unavailable: {e}"


def _delete_old_sources(notebook_id: str, title: str) -> int:
    """删除 notebook 下同名旧 source(整篇替换), 返回删除数."""
    data = _run_cli(["source", "list", "--nb", notebook_id, "--format", "json"])
    if not data:
        return 0
    removed = 0
    for s in data.get("sources") or []:
        if (s.get("title") or "") == title and s.get("id"):
            res = _run_cli(["source", "delete", "--nb", notebook_id,
                           "--force", s["id"]])
            if res is not None:
                removed += 1
    return removed


def _upload_markdown(notebook_id: str, title: str, md: str) -> tuple[bool, str]:
    """写临时 md 文件并上传为 source; 返回 (ok, err), err 为 CLI 错因透传."""
    path = ""
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", encoding="utf-8", delete=False
        ) as f:
            f.write(md)
            path = f.name
        data, err = _run_cli_ex(["source", "upload", "--nb", notebook_id,
                                "--file", path, "--title", title, "--format", "json"])
        return (data is not None), ("" if data is not None else (err or "返回空"))
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def ensure_notebook(kb: dict) -> tuple[str | None, str]:
    """确保 kb 绑定的 notebook 对当前凭据可用, 返回 (notebook_id, err)。

    账号切换等场景下旧 notebook 对当前凭据不可用(403/不存在)时, 在当前账号
    自动重建同名 notebook 并回写绑定 —— 知识库内容全部由本项目同步生成(派生视图),
    重建后由本次/下次推送全量补齐, 不存在内容丢失。

    边界(防误建):
    - 仅「无权/不存在」类错误触发重建; 网络抖动/服务端 5xx 维持原绑定交由调用方报错;
    - 重建用 MySQL GET_LOCK 分布式互斥 + 锁内复查(并发同步只建一个),
      不用进程内防重(distributed-first);
    - 重建事件显式落日志与 source_config(previous_notebook_id/rebuilt_at),
      审计可区分正常同步与重建后同步。
    """
    from backend.modules.mind.rag.qmind_retriever import (
        probe_notebook, create_notebook, is_unavailable_error,
    )

    cfg = kb.get("cfg") or {}
    nb = cfg.get("notebook_id") or kb.get("notebook_id") or ""
    if not nb:
        return None, "知识库未绑定 notebook_id"
    ok, err = probe_notebook(nb)
    if ok:
        return nb, ""
    if not is_unavailable_error(err):
        return nb, err  # 网络/服务端异常: 不重建, 保持现状由调用方报错

    from backend.common.db.metadata_db import get_metadata_conn
    kb_id = int(kb.get("id") or 0)
    lock_name = f"adh_kb_nb_rebuild_{kb_id}"
    conn = get_metadata_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 30)", (lock_name,))
            if int(list((cur.fetchone() or {}).values())[0] or 0) != 1:
                return None, "知识库重建互斥锁未获得, 稍后重试"
            try:
                # 锁内复查: 并发同步可能已重建/修复, 避免重复建库
                cur.execute("SELECT name, source_config FROM adh_knowledge_bases WHERE id=%s", (kb_id,))
                row = cur.fetchone() or {}
                nb2 = _parse_cfg(row.get("source_config")).get("notebook_id") or ""
                if nb2 and nb2 != nb:
                    ok2, _ = probe_notebook(nb2)
                    if ok2:
                        return nb2, ""
                    nb = nb2
                new_nb = create_notebook(
                    row.get("name") or kb.get("name") or f"AI-DataHub-KB-{kb_id}",
                    "AI-DataHub 语义文档知识库（由本项目自动同步，重建于凭据不可用场景）",
                )
                if not new_nb:
                    return None, "自动重建知识库失败(qmind notebook create 未返回 id)"
                cfg2 = _parse_cfg(row.get("source_config"))
                cfg2["previous_notebook_id"] = nb
                cfg2["rebuilt_at"] = datetime.now(timezone.utc).isoformat()
                cfg2["notebook_id"] = new_nb
                cur.execute("UPDATE adh_knowledge_bases SET source_config=%s WHERE id=%s",
                            (json.dumps(cfg2, ensure_ascii=False), kb_id))
                conn.commit()
                # 显式声明降级/重建事实(双向声明: 服务端日志 + 落库可查)
                logger.warning("[OntoSync] 知识库 %s(%s) 的 notebook 对当前凭据不可用，"
                               "已在当前账号自动重建: %s -> %s（内容由本次同步全量重建）",
                               kb_id, row.get("name"), nb, new_nb)
                return new_nb, ""
            finally:
                cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
    finally:
        conn.close()


def _has_active_version_with_name(name: str, datasource_id, exclude_id: int = 0) -> bool:
    """同名(同数据源)是否还存在其它 active 版本."""
    try:
        from backend.modules.catalog.services.ontology_service import list_models

        for m in list_models(datasource_id=datasource_id) or []:
            if m.get("status") == "active" and (m.get("name") or "") == name \
                    and int(m.get("id") or 0) != int(exclude_id or 0):
                return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[OntoSync] check active versions failed: %s", e)
    return False


def _model_version(model: dict) -> str:
    ua = model.get("updated_at") or model.get("created_at") or ""
    if hasattr(ua, "isoformat"):
        return ua.isoformat()
    return str(ua).strip().replace(" ", "T")


def _version_header(model: dict) -> str:
    """在文档头部写入版本戳, 供 knowledge_search 判断新鲜度(T4 消费)。

    model_version 取模型 updated_at(每次保存/激活变化), 附 model_id/status。
    """
    ver = _model_version(model)
    synced_at = datetime.now(timezone.utc).isoformat()
    return (
        "<!-- model-version-stamp "
        f"model_id={model.get('id')} "
        f"model_version={ver} "
        f"synced_at={synced_at} "
        "-->\n\n"
    )


def _load_dict_dimensions(source_ids=None) -> dict:
    """把字典维度（adh_dimensions）按 bound_object_key 分组，供 to_cloud_md 渲染。

    为什么必须传：此前只同步了指标，维度在云端知识库完全没有投影——用户问
    “按渠道/按站点”时 KB 只能回答“没有该维度”，而字典里其实有。维度是业务侧
    最高频的 group-by 面，缺失比指标缺失更容易引起“平台没建”的误判。

    只取「名称/英文名/别名/层级/时间标记/枚举业务名」四类：不出 target_column（物理列）。
    作用域按模型触达源集合收口（见 ``_ds_scope``），绝不空 scope 全表加载。
    取数失败返回空 dict（不阻断同步主链路），但日志可见，不静默。
    """
    try:
        from backend.common.db import execute_query
        scope, params = _ds_scope(source_ids)
        rows = execute_query(
            "SELECT name, name_en, aliases, description, category, hierarchy, level, "
            "value_labels, certified, bound_object_key "
            f"FROM adh_dimensions WHERE is_active = 1 AND COALESCE(bound_object_key,'') <> ''{scope}",
            params) or []
    except Exception as e:  # noqa: BLE001 — 不阻断同步主链路
        logger.warning("[OntoSync] load dict dimensions failed: %s", e)
        return {}
    out: dict = {}
    for r in rows:
        labels = r.get("value_labels")
        if isinstance(labels, str):
            try:
                labels = json.loads(labels)
            except Exception:  # noqa: BLE001 — 脏 JSON 当无枚举
                labels = {}
        out.setdefault(str(r.get("bound_object_key") or ""), []).append({
            "name": r.get("name") or "",
            "name_en": r.get("name_en") or "",
            "aliases": _parse_alias(r.get("aliases")),
            "description": r.get("description") or "",
            "category": r.get("category") or "",
            "hierarchy": r.get("hierarchy") or "",
            "level": r.get("level") or "",
            "certified": bool(r.get("certified")),
            "is_time": (r.get("category") or "") == "时间",
            "value_labels": labels if isinstance(labels, dict) else {},
        })
    return out


def _cloud_render_inputs(model: dict):
    """加载渲染白名单输入 (doc, kwargs)；解析失败返回 (None, {})。

    业务字典/术语注入按模型域分治（kind 单一真值源见 ``_model_kind``）：
    * 业务本体：注入 adh_metrics / adh_dimensions / adh_business_terms，作用域 = 模型触达源
      （主源 ∪ deploy_sites 声明源）∪ 全局桶 ds=0。
    * 系统能力本体（kind='system'）：一律不注入（防域串味与 ds=0 空 scope 全表拉取）。
    """
    if _model_kind(model) == "system":
        dict_metrics: dict = {}
        dict_dimensions: dict = {}
        business_terms: list = []
        logger.info("[OntoSync] model=%s kind=system：系统域不注入业务字典/术语（域隔离）",
                    model.get("id"))
    else:
        source_ids = _model_source_ids(model)
        if not source_ids:
            logger.warning("[OntoSync] model=%s 业务本体无触达源（主源 ds=0 且未声明 deploy_sites）："
                           "只注入全局(ds=0)术语/字典，不跨源全表拉取", model.get("id"))
        dict_metrics = _load_dict_metrics(source_ids)
        dict_dimensions = _load_dict_dimensions(source_ids)
        business_terms = _load_business_terms(source_ids)

    raw = model.get("json_content") or ""
    if not raw or not str(raw).strip():
        return None, {}
    try:
        doc = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as e:  # noqa: BLE001
        logger.warning("[OntoSync] parse json_content failed for model=%s: %s",
                       model.get("id"), e)
        return None, {}
    if not isinstance(doc, dict):
        return None, {}
    return doc, {
        "dataset_vars_fn": _make_dataset_vars_resolver(),
        "dict_metrics": dict_metrics,
        "dict_dimensions": dict_dimensions,
        "business_terms": business_terms,
    }


def _render_cloud_doc(model: dict) -> str:
    """从 canonical json_content 渲染白名单脱敏整篇文档 + 版本戳头（预览接口兼容保留）。"""
    from backend.modules.catalog.services.ontology_service import to_cloud_md

    doc, kwargs = _cloud_render_inputs(model)
    if not doc:
        return ""
    body = to_cloud_md(doc, **kwargs)
    if not body.strip():
        return ""
    return _version_header(model) + body


def _clean_title_part(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "-", str(text or "").strip()).strip("-")


def _section_source_title(model_id: int, model_name: str, section_key: str) -> str:
    """稳定外部键标题：本体模型[m<model_id>]-<清洗模型名>-s<section_key>.md。"""
    clean_name = _clean_title_part(model_name or f"model-{model_id}") or f"model-{model_id}"
    clean_sec = _clean_title_part(section_key or "overview") or "overview"
    return f"{SECTION_MARKER_PREFIX}m{int(model_id)}]-{clean_name}-s{clean_sec}.md"


def _render_cloud_sections(model: dict) -> list[dict]:
    """渲染「overview 1 篇 + 每对象 1 篇」分对象上云源（含稳定 source_title）。"""
    from backend.modules.catalog.services.ontology_service import to_cloud_sections

    doc, kwargs = _cloud_render_inputs(model)
    if not doc:
        return []
    raw_secs = to_cloud_sections(doc, model=model, **kwargs) or []
    mid = int(model.get("id") or 0)
    name = model.get("name") or f"model-{mid}"
    out: list[dict] = []
    for s in raw_secs:
        md = str(s.get("markdown") or "").strip()
        if not md:
            continue
        sec_key = str(s.get("section_key") or "overview")
        out.append({
            "section_key": sec_key,
            "title": s.get("title") or "",
            "source_title": _section_source_title(mid, name, sec_key),
            "markdown": md + "\n",
        })
    return out


def sync_model_to_qmind(model_id: int, kb_id: int | None = None) -> dict:
    """把指定本体模型的**脱敏语义文档**同步到目标知识库.

    上云文档经白名单渲染(剔除物理表/列名/JOIN/formula), 不再直接上传含物理信息的 md_content。
    仅同步 active 模型(草案/归档不污染知识库); 非 active 时若存在旧文档则清理。
    kb_id 为空时目标库按模型 kind 默认路由: 系统/业务本体→全局 sync_ontology 库（源本体已退役，
    不再单独裁决）。kb_id 非空时（关系图谱页手动选库）为一次性覆盖：显式推送到该指定库
    （属用户主动的手动例外），不改变自动同步/定时对账的默认路由。
    Returns: {"synced": n, "targets": [...], "skipped": reason|None}
    """
    from backend.modules.catalog.services.ontology_service import get_model

    model = get_model(model_id)
    if not model:
        return {"synced": 0, "targets": [], "skipped": "model_not_found"}
    unavailable: list[dict] = []
    if kb_id:
        # 手动指定目标库（一次性覆盖默认路由）：显式同步到选定的 active qmind 库，
        # 这是用户主动的手动例外（默认按 kind 路由），非静默降级；
        # 目标库不可用时报 skipped 不静默换库，toast 回库名。
        kb = resolve_kb_target(int(kb_id))
        if not kb:
            return {"synced": 0, "targets": [], "skipped": "specified_kb_unavailable"}
        targets = [kb]
    else:
        targets = sync_targets_for_model(model)
        unavailable = unavailable_kb_targets_for_model(model)
    if not targets:
        if unavailable:
            # 显式绑定的目标库全部不可用：显式报错并回库名与原因，不静默换库/丢库
            err = "；".join(f"{u['name']}：{u['reason']}" for u in unavailable)
            return {"synced": 0, "targets": [], "skipped": "configured_kb_unavailable",
                    "unavailable_targets": unavailable, "error": _safe_err(err)}
        if int(model.get("datasource_id") or 0) > 0 and not model.get("kb_id"):
            return {"synced": 0, "targets": [], "skipped": "no_kb_bound"}
        return {"synced": 0, "targets": [], "skipped": "no_kb_with_sync_ontology"}
    with _model_lock(model_id):
        return _sync_model_to_qmind_locked(model_id, model, targets, unavailable)


def _sync_model_to_qmind_locked(model_id: int, model: dict, targets: list[dict],
                                unavailable: list[dict]) -> dict:
    name = model.get("name") or f"model-{model_id}"
    if (model.get("status") or "") != "active":
        # 分源文档按 model_id 归属：本模型残留一律清理；legacy 整篇同名标题只在
        # 无其它同名 active 版本时删除，避免误删其它版本仍在用的文档。
        has_other_active = _has_active_version_with_name(
            name, model.get("datasource_id"), model_id)
        rm_res = _remove_from_targets(name, targets, model_id=int(model_id or 0),
                                      remove_legacy=not has_other_active)
        if rm_res.get("removed") or not has_other_active:
            res = {"removed": rm_res["removed"], "targets": [],
                   "skipped": f"status_{model.get('status')}"}
            if rm_res.get("error"):
                res["error"] = rm_res["error"]
            return res
        return {"synced": 0, "targets": [], "skipped": "superseded_by_active_version"}

    sections = _render_cloud_sections(model)
    if not sections:
        logger.info("[OntoSync] model %s has no renderable content, skip", model_id)
        return {"synced": 0, "targets": [], "skipped": "no_md_content"}

    version = _model_version(model)
    synced: list[str] = []
    failed_kbs: list[str] = []
    last_err = ""
    for kb in targets:
        kb_id_val = int(kb.get("id") or 0)
        kb_label = kb.get("name") or str(kb.get("id"))
        nb = ""
        try:
            nb, nb_err = ensure_notebook(kb)
            if not nb:
                last_err = nb_err or f"kb={kb['id']} notebook 不可用"
                logger.error("[OntoSync] %s", last_err)
                _write_state(model_id, model.get("datasource_id") or 0,
                             str(kb.get("notebook_id") or ""), version, "failed",
                             last_err, kb_id=kb_id_val)
                failed_kbs.append(kb_label)
                continue
            kb["notebook_id"] = nb  # 重建后水位线与后续引用使用新 id
            old_titles = _read_synced_titles(model_id, kb_id_val)
            _delete_model_sources(nb, model_id, name, extra_titles=old_titles,
                                  remove_legacy=True)
            # 有界并发（默认 ≤3）独立上传互不重叠标题的新分源
            results = _upload_sections_bounded(nb, sections, max_workers=3)
            bad = [(t, e) for (t, ok, e) in results if not ok]
            if bad:
                last_err = "; ".join(f"{t}: {e or '返回空'}" for t, e in bad)[:400]
                logger.error("[OntoSync] partial section upload failed model=%s kb=%s: %s",
                             model_id, kb_id_val, last_err)
                # 失败不更新 synced_titles（保留旧记录供下次重试先删后传自动收敛）
                _write_state(model_id, model.get("datasource_id") or 0, nb,
                             version, "failed", last_err, kb_id=kb_id_val)
                failed_kbs.append(kb_label)
                continue
            new_titles = [s["source_title"] for s in sections]
            synced.append(kb_label)
            _write_state(model_id, model.get("datasource_id") or 0, nb,
                         version, "success", "", kb_id=kb_id_val,
                         synced_titles=json.dumps(new_titles, ensure_ascii=False))
        except Exception as e:  # noqa: BLE001
            last_err = str(e)[:400]
            logger.error("[OntoSync] sync to kb=%s error: %s", kb.get("id"), e)
            _write_state(model_id, model.get("datasource_id") or 0,
                         nb or str(kb.get("notebook_id") or ""), version, "failed",
                         last_err, kb_id=kb_id_val)
            failed_kbs.append(kb_label)
    logger.info("[OntoSync] model=%s sections=%d synced=%s", model_id, len(sections), synced)
    # 水位线逐目标各落一行（P0-3）：键=(model_id, kb_id)，一库失败不会被另一库的成功覆盖。
    result = {"synced": len(synced), "targets": synced}
    if failed_kbs:
        result["failed_targets"] = failed_kbs
    if unavailable:
        # 显式绑定的部分库不可用：可用库照常同步，但不可用项必须显式回报（不静默丢库）
        result["unavailable_targets"] = unavailable
        unavail_err = "；".join(f"{u['name']}：{u['reason']}" for u in unavailable)
        last_err = f"{last_err}；{unavail_err}" if last_err else unavail_err
    if last_err:
        # 失败必须显式可诊断(no-silent-degradation): 脱敏错因随响应回传,
        # 全部失败由 API 层转 502, 部分成功随结果附 error 供前端警示。
        result["error"] = _safe_err(last_err)
        hint = _cred_hint(last_err)
        if hint:
            result["error_hint"] = hint
    return result


def _list_notebook_sources(notebook_id: str) -> list[dict]:
    """列出 notebook 下 source（失败返回空 list，删除阶段不会因列表失败误删外部文档）。"""
    data = _run_cli(["source", "list", "--nb", notebook_id, "--format", "json"])
    if not isinstance(data, dict):
        return []
    return [s for s in (data.get("sources") or []) if isinstance(s, dict)]


def _read_synced_titles(model_id: int, kb_id: int) -> list[str]:
    try:
        from backend.common.db import execute_query
        rows = execute_query(
            "SELECT synced_titles FROM adh_ontology_kb_sync_state "
            "WHERE model_id=%s AND kb_id=%s LIMIT 1",
            (int(model_id or 0), int(kb_id or 0)),
        ) or []
        if not rows or not rows[0].get("synced_titles"):
            return []
        val = rows[0]["synced_titles"]
        parsed = json.loads(val) if isinstance(val, str) else val
        return [str(t) for t in parsed if str(t).strip()] if isinstance(parsed, list) else []
    except Exception as e:  # noqa: BLE001 — 迁移前无列/查询失败按无记录处理
        logger.debug("[OntoSync] read synced_titles failed model=%s kb=%s: %s", model_id, kb_id, e)
        return []


def _owned_source_ids(sources: list[dict], model_id: int, model_name: str = "",
                      extra_titles=None, remove_legacy: bool = True) -> list[str]:
    """筛出属于本平台本模型的 source id（绝不匹配外部手工文档）。"""
    owned_titles = set()
    for t in (extra_titles or []):
        t = str(t or "")
        # 防御：只删平台同步标题前缀，外部同名标题也不会写进 synced_titles
        if t.startswith(SECTION_MARKER_PREFIX) or (model_id and t == f"{TITLE_PREFIX}{(model_name or '').strip()}.md"):
            owned_titles.add(t)
    marker = f"[m{int(model_id)}]" if model_id else ""
    legacy_title = f"{TITLE_PREFIX}{(model_name or '').strip()}.md" if (model_name or "").strip() else ""
    ids: list[str] = []
    seen: set[str] = set()
    for s in sources or []:
        title = str(s.get("title") or "")
        sid = str(s.get("id") or "")
        if not sid or sid in seen:
            continue
        hit = False
        if title in owned_titles and title.startswith((SECTION_MARKER_PREFIX, TITLE_PREFIX)):
            hit = True
        elif marker and title.startswith(SECTION_MARKER_PREFIX) and marker in title and title.endswith(".md"):
            hit = True
        elif remove_legacy and legacy_title and title == legacy_title:
            hit = True
        if hit:
            seen.add(sid)
            ids.append(sid)
    return ids


def _delete_model_sources(notebook_id: str, model_id: int, model_name: str = "",
                          extra_titles=None, remove_legacy: bool = True) -> int:
    sources = _list_notebook_sources(notebook_id)
    target_ids = _owned_source_ids(sources, model_id, model_name, extra_titles, remove_legacy)
    removed = 0
    for sid in target_ids:
        res = _run_cli(["source", "delete", "--nb", notebook_id, "--force", sid])
        if res is not None:
            removed += 1
    return removed


def _upload_sections_bounded(notebook_id: str, sections: list[dict],
                             max_workers: int = 3) -> list[tuple[str, bool, str]]:
    """有界并发上传互不重叠的 section 标题，按 sections 顺序返回 (title, ok, err)。"""
    from concurrent.futures import ThreadPoolExecutor

    def _one(sec: dict):
        ok, err = _upload_markdown(notebook_id, sec["source_title"], sec["markdown"])
        return (sec["source_title"], bool(ok), err or "")

    workers = max(1, min(int(max_workers or 3), len(sections)))
    if workers == 1:
        return [_one(s) for s in sections]
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="onto-kb-upload") as pool:
        return list(pool.map(_one, sections))


def _remove_from_targets(model_name: str, targets: list[dict], model_id: int = 0,
                         remove_legacy: bool = True) -> dict:
    """从给定目标库集合删除本模型全部分源文档（含 synced_titles / [m{id}] / legacy 标题）并落 removed 水位线。"""
    removed = 0
    last_err = ""
    for kb in targets:
        try:
            nb = str(kb.get("notebook_id") or "")
            if not nb:
                continue
            kb_id_val = int(kb.get("id") or 0)
            old_titles = _read_synced_titles(model_id, kb_id_val) if model_id else []
            removed += _delete_model_sources(nb, model_id, model_name,
                                             extra_titles=old_titles,
                                             remove_legacy=remove_legacy)
            if model_id:
                _write_state(model_id, kb.get("datasource_id") or 0, nb,
                             "", "removed", "", kb_id=kb_id_val, synced_titles="[]")
        except Exception as e:  # noqa: BLE001
            last_err = str(e)[:200]
            logger.warning("[OntoSync] remove from kb=%s error: %s", kb.get("id"), e)
    res = {"removed": removed}
    if last_err:
        res["error"] = _safe_err(last_err)
    return res


def remove_model_from_qmind(model_name: str, model: dict | None = None) -> dict:
    """模型删除/归档后, 清理目标知识库中的对应文档。

    传入 model 时按模型解析目标(业务本体只清自己绑定的库); 未传时沿用全局 sync_targets(系统库/旧调用兼容)。
    """
    targets = sync_targets_for_model(model) if model is not None else sync_targets()
    mid = int((model or {}).get("id") or 0)
    return _remove_from_targets(model_name, targets, model_id=mid)


def retire_model_doc(name: str, datasource_id) -> dict:
    """模型物理删除后: 若同名已无 active 版本, 下线知识库文档."""
    if _has_active_version_with_name((name or "").strip(), datasource_id):
        return {"removed": 0, "skipped": "other_active_version_exists"}
    return remove_model_from_qmind(name)


def trigger_sync_async(model_id: int):
    """后台线程触发同步(不阻塞 API 响应, 异常记日志不影响主链路)."""
    import threading

    def _run():
        try:
            sync_model_to_qmind(model_id)
        except Exception as e:  # noqa: BLE001
            logger.error("[OntoSync] async sync model=%s failed: %s", model_id, e)

    threading.Thread(target=_run, daemon=True, name=f"onto-kb-sync-{model_id}").start()


# 字典层变更→重推的 trailing 合并调度（默认窗口 60s）：
# 窗口内新请求进入 _DICT_SYNC_PENDING，绝不像旧实现那样直接 return 丢弃尾部变更；
# 同时按 bound_object_key/model_ids 精确解析受影响模型，不再 ds=0 就推全部模型。
_DICT_SYNC_LOCK = _threading.Lock()
_DICT_SYNC_LAST: dict = {}
_DICT_SYNC_GAP_SEC = 60
_DICT_SYNC_PENDING: set[int] = set()
_DICT_SYNC_TIMER = None


def _resolve_dict_dirty_models(datasource_id: int = 0, model_ids=None,
                               bound_object_key=None) -> set[int]:
    from backend.common.db import execute_query

    out: set[int] = set()
    for m in (model_ids or []):
        if int(m or 0) > 0:
            out.add(int(m))
    bok = str(bound_object_key or "").strip()
    if bok:
        rows = execute_query(
            "SELECT DISTINCT o.model_id FROM adh_ontology_objects o "
            "JOIN adh_ontology_models m ON m.id = o.model_id AND m.status = 'active' "
            "WHERE o.object_key = %s",
            (bok,),
        ) or []
        out.update(int(r["model_id"]) for r in rows if r.get("model_id"))
        # 已查到归属模型（含非 active 映射为空）时不再退化成全量重推
        return out
    if out:
        return out
    ds = int(datasource_id or 0)
    if ds > 0:
        rows = execute_query(
            "SELECT id FROM adh_ontology_models WHERE status='active' AND datasource_id=%s",
            (ds,)) or []
    else:
        rows = execute_query(
            "SELECT id FROM adh_ontology_models WHERE status='active'") or []
    return {int(r["id"]) for r in rows if r.get("id")}


def _schedule_dict_sync_timer_locked(delay_sec: float) -> None:
    global _DICT_SYNC_TIMER
    if _DICT_SYNC_TIMER is not None:
        return
    timer = _threading.Timer(max(0.0, float(delay_sec)), _flush_dict_sync)
    timer.daemon = True
    _DICT_SYNC_TIMER = timer
    timer.start()


def _flush_dict_sync() -> None:
    """到期冲刷 pending 模型集（各模型经自身 per-model 锁串行/互斥重推），随后补排窗口内新到任务。"""
    global _DICT_SYNC_TIMER
    with _DICT_SYNC_LOCK:
        batch = sorted(_DICT_SYNC_PENDING)
        _DICT_SYNC_PENDING.clear()
        _DICT_SYNC_TIMER = None
        now = time.time()
        _DICT_SYNC_LAST["global"] = now
    for mid in batch:
        try:
            sync_model_to_qmind(int(mid))
        except Exception as e:  # noqa: BLE001 — 单个模型失败不影响其余
            logger.error("[OntoSync] dict-change resync model=%s failed: %s", mid, e)
    with _DICT_SYNC_LOCK:
        if _DICT_SYNC_PENDING:
            _schedule_dict_sync_timer_locked(float(_DICT_SYNC_GAP_SEC))


def trigger_sync_for_dict_change(datasource_id: int = 0, model_ids=None,
                                 bound_object_key=None):
    """字典层变更后重推受影响模型（异步、串行、去重、trailing 不丢尾部变更）。

    - `model_ids` 或 `bound_object_key` 优先精确解析受影响 active 模型，不再全库盲推；
    - 无参兜底才按 datasource_id（ds>0 该源 active，ds=0 全部 active）解析；
    - 首次立即调度，窗口内后续请求合并为窗口到期后的一次 trailing 补推。
    """
    global _DICT_SYNC_TIMER
    try:
        dirty = _resolve_dict_dirty_models(datasource_id, model_ids, bound_object_key)
    except Exception as e:  # noqa: BLE001
        logger.error("[OntoSync] resolve dict dirty models failed: %s", e)
        return
    if not dirty:
        return
    now = time.time()
    with _DICT_SYNC_LOCK:
        _DICT_SYNC_PENDING.update(dirty)
        if _DICT_SYNC_TIMER is not None:
            return
        last = float(_DICT_SYNC_LAST.get("global") or 0)
        gap = max(0.0, float(_DICT_SYNC_GAP_SEC))
        if last and now - last < gap:
            _schedule_dict_sync_timer_locked(gap - (now - last))
        else:
            _schedule_dict_sync_timer_locked(0.0)


# ── 同步水位线与定时对账 (T9) ─────────────────────────────────────

def _write_state(model_id, datasource_id, notebook_id, version, status, error="", kb_id=0,
                 synced_titles=None):
    """写同步水位线(upsert, 键=(model_id, kb_id))。状态表未迁移时仅记 debug, 不影响同步主链路。

    P0-3：水位线按目标库各落一行（复合主键 model_id+kb_id）。
    `synced_titles` 传入时一并落库（分对象篇目标题清单，供下次先删后传与下线清理）；
    未传（如失败分支）不覆盖旧 `synced_titles`。迁移未执行时降级不带该列重试。
    """
    from backend.common.db import execute_query

    base_sql = (
        "INSERT INTO adh_ontology_kb_sync_state "
        "(model_id, kb_id, datasource_id, notebook_id, synced_version, status, error) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) "
        "ON DUPLICATE KEY UPDATE datasource_id=VALUES(datasource_id), "
        "notebook_id=VALUES(notebook_id), synced_version=VALUES(synced_version), "
        "status=VALUES(status), error=VALUES(error)"
    )
    base_params = (int(model_id or 0), int(kb_id or 0), int(datasource_id or 0),
                   str(notebook_id or ""), str(version or ""), status, str(error or "")[:512])
    if synced_titles is not None:
        sql_st = (
            "INSERT INTO adh_ontology_kb_sync_state "
            "(model_id, kb_id, datasource_id, notebook_id, synced_version, status, error, synced_titles) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE datasource_id=VALUES(datasource_id), "
            "notebook_id=VALUES(notebook_id), synced_version=VALUES(synced_version), "
            "status=VALUES(status), error=VALUES(error), synced_titles=VALUES(synced_titles)"
        )
        try:
            execute_query(sql_st, base_params + (str(synced_titles),))
            return
        except Exception as e:  # noqa: BLE001 — 列未迁移时降级旧 SQL
            logger.debug("[OntoSync] write synced_titles failed, fallback base: %s", e)
    try:
        execute_query(base_sql, base_params)
    except Exception as e:  # noqa: BLE001
        logger.debug("[OntoSync] write sync state failed (未迁移?): %s", e)


def reconcile() -> dict:
    """对账: 本地 active 模型版本与逐目标库水位不一致(含上次失败) → **只重推漂移/失败的目标库**。

    P0-3：水位线按 (model_id, kb_id) 逐目标落行，对账也必须逐 (model, kb) 判漂移——
    旧口径按 model_id 聚合「任一 success 版本对上即收敛」，3 库中 1 库失败时那个库
    永远不会再重推。现在逐目标比对：已收敛的库不重复打云，只推失败/滞后/缺行的库。
    返回 {checked, resynced, skipped|error}。对账本身失败不抛(不影响调用方)。
    """
    from backend.common.db import execute_query

    try:
        models = execute_query(
            "SELECT id, updated_at, kind, datasource_id, kb_ids "
            "FROM adh_ontology_models WHERE status = 'active'") or []
        states = execute_query(
            "SELECT model_id, kb_id, synced_version, status "
            "FROM adh_ontology_kb_sync_state") or []
    except Exception as e:  # noqa: BLE001 — 状态表缺失等: 降级不阻断
        logger.warning("[OntoSync] reconcile query failed: %s", e)
        return {"checked": 0, "resynced": 0, "error": str(e)[:200]}

    state_by_pair: dict[tuple[int, int], dict] = {}
    for s in states:
        state_by_pair[(int(s.get("model_id") or 0), int(s.get("kb_id") or 0))] = s

    resynced = 0
    for r in models:
        mid = int(r.get("id") or 0)
        ver = _model_version(r)
        try:
            targets = sync_targets_for_model(r)
        except Exception as e:  # noqa: BLE001 — 单个模型解析失败不影响其余
            logger.warning("[OntoSync] reconcile resolve targets model=%s failed: %s", mid, e)
            continue
        if not targets:
            # 无目标库: 不存在 (model, kb) 对，不做无谓的云调用
            continue
        drift_kbs: list[int] = []
        for t in targets:
            kid = int(t.get("id") or 0)
            st = state_by_pair.get((mid, kid)) or {}
            converged = (st.get("status") == "success"
                         and str(st.get("synced_version") or "") == ver)
            if not converged:
                drift_kbs.append(kid)
        if not drift_kbs:
            continue
        pushed = False
        for kid in drift_kbs:
            try:
                # 只重推漂移的单个目标库；其他已收敛的库不重复打云
                result = sync_model_to_qmind(mid, kb_id=kid)
                if result.get("synced") or result.get("removed"):
                    pushed = True
            except Exception as e:  # noqa: BLE001
                logger.error("[OntoSync] reconcile resync model=%s kb=%s failed: %s",
                             mid, kid, e)
        if pushed:
            resynced += 1
    if resynced:
        logger.warning("[OntoSync] reconcile 发现漂移并重推 %d 个模型", resynced)
    return {"checked": len(models), "resynced": resynced}


def start_reconciler(interval_sec: int = 600):
    """启动后台对账循环(daemon 线程, 首轮先等待 interval 再跑, 避免启动即打云)。

    对账属系统内置任务 kb_sync_reconcile：支持任务监控页人工暂停，运行结果落 adh_system_jobs。
    """
    import threading
    from backend.common import system_jobs

    def _loop():
        while True:
            try:
                time.sleep(max(60, int(interval_sec)))
                if not system_jobs.is_job_active("kb_sync_reconcile"):
                    logger.info("[OntoSync] 内置任务已人工暂停，本轮对账跳过")
                    continue
                result = reconcile()
                if result.get("error"):
                    system_jobs.record_run("kb_sync_reconcile", "failed", "对账未完成，详见服务端日志")
                else:
                    system_jobs.record_run("kb_sync_reconcile", "success",
                                           f"检查 {result.get('checked', 0)} 个模型，重推 {result.get('resynced', 0)} 个")
            except Exception as e:  # noqa: BLE001 — 循环永不因单次失败退出
                logger.warning("[OntoSync] reconcile loop error: %s", e)
                system_jobs.record_run("kb_sync_reconcile", "failed",
                                       f"对账失败（{type(e).__name__}），详见服务端日志")

    threading.Thread(target=_loop, daemon=True, name="onto-kb-reconcile").start()


def _parse_alias(value) -> list:
    """字典 aliases 归一（JSON 数组 / 逗号分隔字符串 / None）为 list。"""
    if isinstance(value, (list, tuple)):
        return [str(a).strip() for a in value if str(a).strip()]
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(a).strip() for a in parsed if str(a).strip()]
            except Exception:  # noqa: BLE001 — 脏 JSON 退回逗号切分
                pass
        return [a.strip() for a in raw.split(",") if a.strip()]
    return []


def _load_business_terms(source_ids=None) -> list:
    """取业务黑话术语（adh_business_terms）供 to_cloud_md 渲染「业务术语」段。

    为什么必须传：知识库是用户口语词的第一检索面，而术语表正是**尚未收编成
    对象/字典的纯业务黑话**（ontology-modeling §5 的缓冲区）。不传的话，
    用户用黑话/简称提问时云端文档里根本不存在这个词，检索必然落空。

    只取 term_cn / term_en / term_aliases / description：
    calculation 可能是含物理列的表达式（如 `COUNT(DISTINCT serial_number)`）、
    target_table/target_column 是物理定位，三者一律不上云（护栏 §7）。
    作用域按模型触达源集合收口（见 ``_ds_scope``），绝不空 scope 全表加载。
    取数失败返回空 list（不阻断同步主链路），但日志可见，不静默。
    """
    try:
        from backend.common.db import execute_query
        scope, params = _ds_scope(source_ids)
        rows = execute_query(
            "SELECT term_cn, term_en, term_aliases, description "
            f"FROM adh_business_terms WHERE is_active = 1{scope} "
            "ORDER BY usage_count DESC",
            params) or []
    except Exception as e:  # noqa: BLE001 — 不阻断同步主链路
        logger.warning("[OntoSync] load business terms failed: %s", e)
        return []
    return [{"term_cn": r.get("term_cn") or "",
             "term_en": r.get("term_en") or "",
             "term_aliases": r.get("term_aliases") or "",
             "description": r.get("description") or ""} for r in rows]


def _load_dict_metrics(source_ids=None) -> dict:
    """把字典口径指标（adh_metrics）按 bound_object_key 分组，供 to_cloud_md 渲染。

    为什么必须传：口径的认证状态（certified/owner）只存在于字典层；
    canonical 的 objects[].metrics 是**派生计算字段**（is_active 这类），不是口径。
    不传的话 to_cloud_md 只能渲染派生字段，认证就没有出口。

    只取「名称/英文名/别名/单位/聚合/分类/描述/认证/责任人」：不出 target_table、
    target_column、formula（口径计算式可能含物理列）。作用域按模型触达源集合收口
    （见 ``_ds_scope``），绝不空 scope 全表加载。取数失败返回空 dict
    （不阻断同步主链路），但日志可见，不静默。

    为什么别名必须上云（2026-11-25）：改用知识库替代向量检索后，用户口语词
    （PV/GMV/活跃设备）只能在文档文字上命中；只出规范名等于把检索入口堵死。
    """
    try:
        from backend.common.db import execute_query
        scope, params = _ds_scope(source_ids)
        rows = execute_query(
            "SELECT name, name_en, aliases, unit, agg_type, category, description, "
            "certified, owner, bound_object_key "
            f"FROM adh_metrics WHERE is_active = 1 AND COALESCE(bound_object_key,'') <> ''{scope}",
            params) or []
    except Exception as e:  # noqa: BLE001 — 不阻断同步主链路
        logger.warning("[OntoSync] load dict metrics failed: %s", e)
        return {}
    out: dict = {}
    for r in rows:
        out.setdefault(str(r.get("bound_object_key") or ""), []).append({
            "name": r.get("name") or "",
            "name_en": r.get("name_en") or "",
            "aliases": _parse_alias(r.get("aliases")),
            "unit": r.get("unit") or "",
            "agg_type": r.get("agg_type") or "",
            "category": r.get("category") or "",
            "description": r.get("description") or "",
            "certified": bool(r.get("certified")),
            "owner": r.get("owner") or "",
        })
    return out
