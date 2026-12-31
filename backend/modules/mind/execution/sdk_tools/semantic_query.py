"""semantic_query 工具组 — `run_semantic_query` (Phase 3 · 决策 A)。

LLM 侧只允许产出**声明式意图**(SemanticQuery)：{object, metrics[], dimensions[],
filters[], order[], limit, time_grain}；本工具在进程内直调语义层
(`backend.semantics.*`) 完成 intent -> binding -> plan -> 执行。

Phase 6 之前，实际执行仍复用 `execute_query_with_permission`(带权限 + 审计) 走
secured_sql；Phase 6.2 将切至 `backend.semantics.execution`（datafusion-python 内嵌引擎），
本工具的对外契约不变。对外失败文案/泄露过滤口径唯一真源在 `backend.semantics.contract`。

约定：任何 SQL 字段(sql/raw_sql/statement/…) 都会在 intent 层直接拒绝，
      从而强制 LLM 用"对象 + 指标 + 维度 + 过滤"表达查询意图。
"""

import asyncio
import json
import logging
import time
from typing import Annotated, Optional

from backend.modules.mind.execution.sdk_tools.catalog_tools import _text, record_execute_error
from backend.semantics.contract import (
    safe_warnings as _safe_warnings,
    safe_unresolved as _safe_unresolved,
    safe_governance_notes as _safe_governance_notes,
    sanitize_execute_reason as _sanitize_execute_reason,
)

logger = logging.getLogger(__name__)


_MAX_ROWS = 200
# 单次工具调用的**行载荷字符预算**（含批量：各条均分，见 run_semantic_query）。
# 为什么行数上限不够：_MAX_ROWS 只管条数，200 行高基数维度（如「页面URL」）序列化后仍是
# 6~7 万字符，被 agent 运行时判「输出过大」整份落盘换成文件指针 —— 模型拿到的是半本数据，
# 却以为自己拿到了全量（会话 1783069459337：73,446 / 62,406 字符两次截断后反复试错 11 步）。
# 预算咬住的行必须显式标注（truncated / rows_shown / truncated_note），不得静默少给。
_MAX_PAYLOAD_CHARS = 16000
_MIN_PAYLOAD_CHARS = 2000  # 批量均分下限；_MAX_BATCH=8 ⇒ 16000//8=2000，整次调用仍不超预算


def _record_semantic_phase(name: str, started_at: float, *, status: str,
                           output_text: str = "", error_text: str = "") -> None:
    """记录语义查询子阶段耗时；只写阶段、计数和安全错误，不写 SQL 或结果值。"""
    try:
        from backend import observability
        observability.record_span(
            kind="phase", name=name, status=status,
            duration_ms=max(0, int(round((time.perf_counter() - started_at) * 1000))),
            output_text=(output_text or "")[:500],
            error_text=(error_text or "")[:300],
        )
    except Exception as exc:  # noqa: BLE001 — 观测旁路不得影响查询
        logger.debug("[run_semantic_query] phase span ignored: %s", type(exc).__name__)


def _peek_intent_object(payload: dict) -> str:
    """从原始载荷里探出对象名（未定源提示要说清是哪个对象，并用于 ds=0 绑定探测）。

    只读不校验：载荷合法性仍由 parse_intent 裁决（这里不得提前吃掉它的错误口径）。
    """
    if not isinstance(payload, dict):
        return ""
    obj = str(payload.get("object") or "").strip()
    if obj:
        return obj
    raw = payload.get("intent_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except (json.JSONDecodeError, TypeError):
            return ""
    if isinstance(raw, dict):
        return str(raw.get("object") or "").strip()
    return ""


def unresolved_source_payload(ctx, object_key: str = "") -> dict:
    """会话没定出生效源时的可操作错误（不把“未选源”误报成“对象未绑定/未建模”）。

    护栏 no-silent-degradation §1：错因要可诊断。旧文案只说“未确定数据源”，
    不告诉模型“聚合态要逐站带 site”这个具体动作，模型就自己去试错。
    文案只含站点/源的业务名与参数名，不含物理表/主机/id（护栏 §7）。

    ``unresolved`` 里回 ``reason=no_source``：这是“没定源”，**不是**“没建模”，
    因此不产生任何候选工单（D4），只让 Chat 能机器可读地说准是哪一类失败。
    """
    gap = _safe_unresolved(reason="no_source", term=object_key, type="object") if object_key else []
    extra = getattr(ctx, "extra", None) or {}
    code = str(extra.get("site_code") or "").strip()
    from backend.core.site_service import get_site, is_aggregate_site
    site_label = (get_site(code) or {}).get("display_name") or code
    who = f"对象「{object_key}」" if object_key else "本次查询"
    if is_aggregate_site(code):
        return {
            "error": (f"{who} 需要先定数据源：当前会话站点是聚合态（全部站点），没有单一生效源；"
                      "业务本体按对象登记了部署源，聚合态下不会命中任何单站绑定。"
                      "请带 site（站点业务名）逐站编排、分站呈现；跨站/未归站的数据源改带 datasource（源业务名）。"
                      "这不代表数据未建模，也不可据此宣称该站点没有数据。"),
            "hint": ("请带 datasource（源业务名）或 site（站点业务名）指定其一后重试："
                     "跨站/未归站的数据源（如云平台聚合仓）只能带 datasource（它们不属任何站点）；"
                     "按站分布的业务对象带 site 逐站各调一次、分站呈现；用户明确要合计时再对已回的各站数字相加"
                     "（标注“各站之和，各站独立统计、非跨站去重值”），统一台账/跨站重复登记的主体不得相加。"
                     "可查站点与源业务名见「数据源拓扑」段；不确定就问用户，不要猜名称；"
                     "不得据未命中绑定向用户回答“该站点暂无数据”。"),
            "retry_with": "datasource 或 site",
            "unresolved": gap,
        }
    if code:
        return {
            "error": (f"{who} 需要先定数据源：会话站点「{site_label}」下有多个已授权数据源（或本站没有唯一默认源），"
                      "本次调用没有确定的生效源，因此没命中任何绑定。"
                      "请带上 site（站点业务名）或 datasource（「数据源拓扑」段里的源业务名）重试。"),
            "hint": ("站点内多源时 datasource 更准（观测类源与业务库常在同一站点下）；"
                     "不归属任何站点的源（如云平台聚合仓）只能用 datasource；不确定就问用户，不要猜名称。"),
            "retry_with": "site 或 datasource",
            "unresolved": gap,
        }
    return {
        "error": "当前会话未确定数据源，无法执行语义查询；请先在会话中选择一个已授权数据源后重试。",
        "hint": "可选站点/源业务名见「数据源拓扑」段（只回业务名与方言），或直接询问用户。",
        "retry_with": "datasource",
        "unresolved": gap,
    }


def _available_source_ids(ctx) -> list[int]:
    """当前角色授权集（服务端注入，供聚合态定源判定；不来自模型入参）。"""
    extra = getattr(ctx, "extra", None) or {}
    return sorted({int(i) for i in (extra.get("available_datasource_ids") or []) if int(i or 0) > 0})


def _object_source_candidates(ctx, object_key: str) -> list[dict]:
    """对象在**角色授权集内**的部署源（业务名，不含物理标识，护栏 §7）。

    聚合态/未定源时用来判定“能否按对象唯一部署定源”。0 候选（未建模/无权限）与
    多候选（跨站同名对象或同对象多源）都不得猜，交调用方 fail-loud。

    具体站点会话另按站点收口：只收**本会话站点的源**与**未归站源**（跨站聚合仓）。
    否则 cn 会话可能因某对象只在 jp 部署而静默查了日本库（结果错站）；带显式
    site/datasource 的逐站编排不经过这里，不受此限。
    """
    available = set(_available_source_ids(ctx))
    if not available or not object_key:
        return []
    from backend.core.site_service import (
        datasource_name_id_map, datasource_name_site_map, is_aggregate_site,
    )
    from backend.semantics.cross_site import object_deployments

    name_id = datasource_name_id_map()
    name_site = datasource_name_site_map()
    session_site = str((getattr(ctx, "extra", None) or {}).get("site_code") or "").strip()
    site_scoped = bool(session_site) and not is_aggregate_site(session_site)
    out: list[dict] = []
    for dep in object_deployments(object_key):
        name = str(dep.get("datasource") or "")
        ds_id = int(name_id.get(name) or 0)
        if not ds_id or ds_id not in available:
            continue
        src_site = str(name_site.get(name) or "").strip()
        if site_scoped and src_site and src_site != session_site:
            continue
        out.append({**dep, "datasource_id": ds_id})
    return out


def _auto_source_for_object(ctx, object_key: str) -> tuple[int, str, list[dict]]:
    """聚合态/未定源：对象仅在**一个**已授权源有部署时自动定源。

    返回 (datasource_id, note, candidates)。多部署源返回 (0, "", candidates) 由调用方
    回抛歧义（宁缺勿错，绝不串站）；0 部署源返回 (0, "", [])，沿用既有未定源/未绑定提示。

    为何不能靠站点：跨站聚合仓（如云平台 ES）不归属任何站点，站点推导永远得 0；
    它们的绑定事实才是唯一可校验的定源依据。
    """
    cands = _object_source_candidates(ctx, object_key)
    if len(cands) != 1:
        return 0, "", cands
    dep = cands[0]
    site = str(dep.get("site") or "")
    ds_name = str(dep.get("datasource") or "")
    where = f"{site}（{ds_name}）" if site and site != ds_name else ds_name
    note = (f"会话未选定单一数据源：对象「{object_key}」在已授权数据源中仅部署于 {where}，"
            "已按该源自动定源；如需按站点分报请显式带 site，未归站/跨站聚合源请直接用源业务名。")
    return int(dep["datasource_id"]), note, cands


def ambiguous_source_payload(object_key: str, candidates: list[dict]) -> dict:
    """对象在多个已授权源都有部署且会话未定源：回抛可选业务名，要求显式指定。

    只回业务名（站点/源），不含 id/host；不引用调用方可能未授权的 list_datasources。
    """
    names: list[str] = []
    for c in candidates:
        site = str(c.get("site") or "")
        ds_name = str(c.get("datasource") or "")
        label = f"{site}（{ds_name}）" if site and site != ds_name else ds_name
        if label and label not in names:
            names.append(label)
    listing = "、".join(names[:8])
    return {
        "error": (f"对象「{object_key}」在多个已授权数据源上都有部署（{listing}），"
                  "当前会话未选定单一数据源，无法确定本次取哪个源（跨站同名对象不得混算）。"),
        "hint": ("请带 datasource（源业务名，即上方括号内名称）或 site（站点业务名）指定其一后重试；"
                 "不确定就问用户，不要猜名称；用户明确要合计时按站点逐站取数后再相加（不得把不同源的同一对象混成一次查询）。"),
        "retry_with": "datasource 或 site",
        "candidate_sources": names[:8],
        # 歧义不是缺失：reason=no_source 且**不进候选队列**（D4），
        # candidates 只放源业务名，供 Chat 直接问“查哪个源”。
        "unresolved": _safe_unresolved(reason="no_source", term=object_key, type="object",
                                       candidates=names),
    }


def _effective_db_type(datasource_id) -> str:
    """生效源引擎类型（只读提示用）：口径复用 query_tools 唯一实现，不另写一份 SQL。"""
    from backend.modules.mind.execution.sdk_tools.query_tools import _datasource_db_type

    try:
        return _datasource_db_type(datasource_id) or ""
    except Exception as exc:  # noqa: BLE001 — 提示性字段取不到不影响取数，也不能反过来拦主路
        logger.debug("[run_semantic_query] db_type 提示加载失败: %s", exc)
        return ""


def _sanitize_execute_error(se, db_type: str = "") -> str:
    """执行阶段原始报错(可含 MySQL Access denied/IP)仅进服务端日志,对 LLM 回分类后的可操作文案。

    口径委托 `semantics.contract.sanitize_execute_reason`（唯一真源）；
    兼容 SemanticExecution（.reason）与 SemanticError（.message）。
    `db_type` 只用于文案里的“目标源类型”提示（与 list_datasources 同源，不属敏感细节），
    没它时分类仍会给“重试不会好”，但模型无从判断是选错源还是方言写错。
    """
    reason = getattr(se, "reason", "") or getattr(se, "message", "") or ""
    if (getattr(se, "detail", None) or {}).get("failure_category") == "mysql_partner":
        return reason
    return _sanitize_execute_reason(reason, getattr(se, "blocked_at", "") or "", db_type)


def _exec_failure_category(se, db_type: str = "") -> str:
    """取本次执行失败的错因类别（类别随异常带走，不做第二遍判定的原则同 governed_query）。

    为何必须单独交给 LLM：`error` 已是中文文案，模型（与 Chat 组件、用例）拿它反推
    类别必失配。旧写法语义路只回文本不回类别，而 `execute_sql`/`check_sql` 同族入口
    早已回 `failure_category`——同一个错在两条取数通道上一个可机器读、一个不可（口径漂移）。
    调用方不得拿译文再分类：`execute_plan` 已在原始异常仍在手上时把类别写进
    `detail['failure_category']`；只有真没带（旁路旧调用）才按原文就地判一次。
    """
    detail = getattr(se, "detail", None) or {}
    category = str(detail.get("failure_category") or "").strip()
    if category:
        return category
    if (getattr(se, "blocked_at", "") or "") != "execute":
        return ""
    from backend.semantics.contract import classify_exec_failure

    reason = getattr(se, "reason", "") or getattr(se, "message", "") or ""
    return classify_exec_failure(str(reason), db_type)[0]


def unbounded_join_probe_payload(q, join_refs: list[str]) -> dict:
    """未收窄的跨对象关联：不静默下发、也不静默拒绝，把“先确认量级”这一步交回模型。

    现网取证（会话 1783069459386）：`扫描作业会话 × Equipment.设备型号` 两次都进执行段
    并各烧满 30s 读超时（一次无过滤、一次把过滤加在 JOIN 右侧），对外文案是
    “连接/凭据暂不可用，建议稍后重试”，于是模型用**同一姿势**隔 1 分钟重发——60s 白耗。
    为什么不拿元数据 size_class 当闸门（用户 2026-12-15 拍板）：那是同步快照（实测
    9M 行表被标成 small/2274 行），拿它裁决等于用一个陈旧值去拦另一个错；取数策略的
    决策依据必须是**本次真实量级**。
    不降级：本门不回退旧形状、不给“看起来能用”的结果，只是要求多走一步显式确认
    （护栏 no-silent-degradation §1）。
    """
    refs = "、".join(join_refs[:5]) or "其他对象"
    return {
        "object": q.object,
        "needs_probe": True,
        "joined_objects": join_refs[:8],
        "error": (f"本次查询要把其他对象的字段（{refs}）关联进来聚合，但没有收窄范围："
                  "既无时间条件，过滤条件也全部落在关联侧而不是主对象自身维度上。"
                  "这种形状在明细表上必然全表扫，已拒绝对下发而不先确认数据量级"
                  "（这**不是**对象未建模、也**不是**数据源故障）。"),
        "hint": ("① 先调 probe_object_scale（object 传本对象，带同样的 site/datasource）拿真实量级；"
                 "② 根据量级选策略：补 time_window/time_range 收窄统计区间（最常用）、"
                 "或把 filters 落在主对象自己已登记的维度上、或分步取数（先拿主对象维度成员清单"
                 "再用 in 过滤）、或改走已把关联列冗余到主对象的预制数据集；"
                 "③ 探量结果确实可控（或用户明确要全量历史）时，在 intent 里带 "
                 "confirm_unbounded_join=true 重试本次意图（该标记会随意图落审计）。"),
        "retry_with": "probe_object_scale 后补 time_window/time_range，或 confirm_unbounded_join=true",
    }


async def _resolve_effective_source(payload: dict, ctx) -> tuple[str, dict | None]:
    """把 payload 的 `site`/`datasource`/会话源/对象部署事实 解析成生效 datasource_id（原地写回）。

    返回 `(auto_source_note, error_payload)`：`error_payload` 非空即调用方直接返回它。

    为何要抽出来共用：`probe_object_scale` 与 `run_semantic_query` 必须用**同一套定源
    口径**，否则会出现“探量探到 A 源、取数打到 B 源”的量级误判（探量的全部意义就没了）。

    数据源寻址(v0.6): `site`(站点业务名/代码) > `datasource`(源业务名) > 会话生效源。
    两者都由服务端在**角色授权集**内解析(waker-datasource-domain §2, 复用
    query_tools._resolve_datasource_arg / site_service.resolve_site_to_source)。
    禁止消费 LLM 传的数值 datasource_id(黑盒): 瞎猜的 id 会让 resolve_binding 扫错
    范围, 误报 "object 'case' 未绑定到任何物理表"。服务端内部调用(eval/playground)
    直传 id 不受限。多站点 = LLM 逐站编排(各带 site)。
    """
    from backend.semantics.binding_resolver import resolve_binding

    site_arg = str(payload.get("site") or "").strip()
    ds_arg = str(payload.get("datasource") or "").strip()
    if ctx is not None and (site_arg or ds_arg):
        from backend.modules.mind.execution.sdk_tools.query_tools import _resolve_datasource_arg
        try:
            payload["datasource_id"] = int(_resolve_datasource_arg(payload, ctx) or 0)
        except (ValueError, PermissionError) as exc:
            return "", {"error": str(exc),
                        "hint": "site 传「数据源拓扑」段里的站点业务名(如 '中国'/'日本'), "
                                "datasource 传该段（或 list_datasources，若已授权）里的源业务名; "
                                "不确定就问用户, 不要猜。"}
    elif ctx:
        payload["datasource_id"] = int(ctx.datasource_id or 0)
    if ctx:
        payload["workspace_id"] = int(ctx.workspace_id or 0)
        payload["user_id"] = int(ctx.user_id or 0)

    # 会话站点兼容：未点名站点/源且会话未锁定单一源（如中国站点挂了 mysql+SLS 多源）
    # 时，按会话站点再试一次（站点内唯一源才能定下来，多义不猜）。
    if not int(payload.get("datasource_id") or 0) and ctx is not None:
        extra = getattr(ctx, "extra", None) or {}
        session_site = str(extra.get("site_code") or "").strip()
        available = extra.get("available_datasource_ids") or []
        if session_site and available:
            from backend.core.site_service import session_source_for_site
            payload["datasource_id"] = int(session_source_for_site(session_site, available) or 0)

    # 聚合态/多源站点仍未定源：按**对象在角色授权集内的部署事实**定源。
    # 跨站聚合仓（如云平台 ES）不归属任何站点（site_code 为空），站点推导永远得 0，
    # 绑站点反而会把跨站数据当单站数据；这类源只能用其绑定事实定源。
    # 唯一部署源 → 自动采用并在结果里留痕；多部署源 → 回抛可选业务名，绝不串站。
    auto_source_note = ""
    if not int(payload.get("datasource_id") or 0) and ctx is not None:
        _probe_obj = _peek_intent_object(payload)
        if _probe_obj:
            _auto_id, auto_source_note, _cands = await asyncio.to_thread(
                _auto_source_for_object, ctx, _probe_obj)
            if _auto_id:
                payload["datasource_id"] = _auto_id
            elif len(_cands) > 1:
                return auto_source_note, ambiguous_source_payload(_probe_obj, _cands)

    # fail-loud: 业务会话未确定数据源时明确报错, 不下探 resolve_binding(datasource_id=0)
    # 把"未选源"误报成"对象未绑定"（系统域 ds=0 是合法系统域, 不拦）。
    #
    # 历史缺陷（会话 1783069459277）：旧写法用 `not system_scope(ctx)` 当守卫，而能力
    # 叠加后 admin 类 AS-BOT 都有 system 工具组 ⇒ 聚合态会话直接跳过这条提示，落到
    # resolve_binding(ds=0) 报出“object 'rum_event' 未绑定到任何物理表”——绑定其实好好
    # 地在 arms-prd-cn 上（physical_table=logstore-rum），真因是本次没带 site。模型据此
    # 放弃语义层去手写 SQL，最终三重失败。
    # 现在的判据是事实而非能力：“该对象在 ds=0 上到底有没有绑定”——系统域对象（绑定就
    # 在 ds=0）照常放行；业务对象在 ds=0 无绑定而会话未定源，就是“没定源”，必须给可操作提示。
    if not int(payload.get("datasource_id") or 0) and ctx is not None:
        from backend.modules.mind.execution.sdk_tools.scoped_metadata import system_scope
        if not system_scope(ctx):
            return auto_source_note, unresolved_source_payload(ctx, _peek_intent_object(payload))
        _probe_obj = _peek_intent_object(payload)
        if _probe_obj:
            _probe, _ = await asyncio.to_thread(resolve_binding, _probe_obj,
                                                datasource_id=0)
            if _probe is None:
                return auto_source_note, unresolved_source_payload(ctx, _probe_obj)

    return auto_source_note, None


async def _execute_single(raw_payload: dict, ctx, *, row_limit: int | None = _MAX_ROWS) -> tuple[dict, bool]:
    """执行单个 intent, 返回 (结果 payload, is_error). 由单发/批量入口共用.

    datasource_id 对 LLM 是黑盒: 一律以执行上下文(会话选定的数据源)为权威,
    仅当上下文缺失时才回落到显式入参(供非 chat 的程序化调用路径)。
    row_limit 为工具预览下发上限；传 None 时不做预览切片、不加截断提示（供
    export_query_file 导出完整结果用——语义七闸门自身上限仍由调用方核对）。
    """
    from backend.semantics.binding_resolver import resolve_binding
    from backend.semantics.intent import parse_intent
    from backend.semantics.planner import plan

    payload = dict(raw_payload or {})

    # 定源口径与 probe_object_scale 同一份实现（不得第二套）。
    site_arg = str(payload.get("site") or "").strip()
    ds_arg = str(payload.get("datasource") or "").strip()
    auto_source_note, src_err = await _resolve_effective_source(payload, ctx)
    if src_err is not None:
        return (src_err, True)

    q, err, notes = parse_intent(payload)
    if err:
        # 关键护栏：LLM 只允许声明式意图；SQL 旁路在这里被拒
        return ({
            "error": err,
            "notes": notes,
            "hint": "只允许 {object, metrics[], dimensions[], filters[], order[], limit}；禁止传任何 SQL 字段。",
        }, True)

    # v0.5: 服务端跨站展开已退役——全球/多站点由 LLM 按站点编排多次单站查询
    # (各带 site 或 datasource 名, 见 GLOBAL_SEMANTIC_LAYER_DESIGN.md §7/§8);
    # 站点维度已在 parse_intent 拒收, 勿再引入服务端展开/合并(防旧机制回潮)。

    # 取数路径（carrier）已下线：全球/多站点统一由 LLM 按站点逐站编排单站查询（各带 site
    # 或 datasource 名，见 GLOBAL_SEMANTIC_LAYER_DESIGN §7/§8），不再在服务端做跨源承载择路。
    binding, bind_warnings = await asyncio.to_thread(
        resolve_binding, q.object, datasource_id=q.datasource_id,
    )
    if binding is None and ctx is not None and not site_arg and not ds_arg:
        # 会话源上没有该对象的绑定：若对象在授权集内**只有一处**部署（含未归站的
        # 跨站聚合仓），改用该源重试一次并留痕。否则会报“未绑定”，把模型引向
        # “该对象未建模/该站无数据”（历史缺陷：cn 会话问云平台 ES 就撞在这）。
        # 只在本次**未显式点名** site/datasource 时兜底：点名了就该尊重调用方选择。
        _auto_id, auto_source_note, _cands = await asyncio.to_thread(
            _auto_source_for_object, ctx, q.object)
        if _auto_id and _auto_id != int(q.datasource_id or 0):
            binding, bind_warnings = await asyncio.to_thread(
                resolve_binding, q.object, datasource_id=_auto_id)
            if binding is not None:
                # 生效源随绑定切走：执行/RLS/敏感策略必须按同一源施力，不得
                # 用旧会话源的策略去跑新源的 SQL。
                q.datasource_id = _auto_id
            else:
                auto_source_note = ""
    if binding is None:
        return ({
            "error": f"object '{q.object}' 在本次生效数据源上未绑定到任何物理表",
            "warnings": bind_warnings,
            # unbound = 对象建模了、但本数据源没有它的绑定（≠ 无数据、≠ 无权限），
            # 这一支才允许进候选队列（binding_gap），D4 三分类不得混。
            "unresolved": _safe_unresolved(reason="unbound", term=q.object, type="object"),
            "hint": "未绑定 ≠ 无数据：这表示该数据源/站点尚未为此对象生成业务本体或绑定物理表，"
                    "并非库里没有数据，严禁据此向用户回答'该站点暂无数据'。"
                    "先用 get_metrics 带上对象名/业务关键词看本目录实际有哪些对象（不支持空关键词全量列举；聚合态已按授权站点纳入业务本体），"
                    "或如实告知用户该站点尚未建模、需先生成/部署业务本体。",
        }, True)

    from backend.modules.mind.execution.resource_guard import validate_binding
    try:
        # 传入本次调用生效源 q.datasource_id（跨站编排时=按 datasource 名在授权集内解析出的源），
        # 使"会话绑在 A 站、单次查询指向 B 站"的逐站编排不被误拒（GLOBAL_SEMANTIC_LAYER_DESIGN §7/§8）。
        await asyncio.to_thread(validate_binding, ctx, binding, int(q.datasource_id or 0))
    except PermissionError as exc:
        # forbidden 必须单独承载（旧实现只回裸 str(exc)，与“未建模”无法机器区分）：
        # term 用已被调用方点名的对象名（不是库里搜出来的），因此不构成权限探测；
        # 这一支**不进候选队列**，也绝不建议用户去建一个他本来就看不见的对象（D4）。
        return ({"error": str(exc),
                 "unresolved": _safe_unresolved(reason="forbidden", term=q.object, type="object")},
                True)

    plan_started = time.perf_counter()
    try:
        p = await asyncio.to_thread(plan, q, binding)
    except Exception as exc:  # noqa: BLE001 — 记录后保持既有失败语义
        _record_semantic_phase("semantic_plan", plan_started, status="error",
                               error_text=type(exc).__name__)
        raise
    plan_unresolved = (p.provenance or {}).get("unresolved_terms") or []
    _record_semantic_phase(
        "semantic_plan", plan_started,
        status="success" if p.sql else "blocked",
        output_text=(f"sql_ready={bool(p.sql)}; warnings={len(p.warnings or [])}; "
                     f"unresolved={len(plan_unresolved)}"),
    )

    # 自进化入口（2026-12-04 用户拍板：**不再自动收集**）：解析失败/近似被拒的词
    # 过去会直接落入进化候选队列，结果是聊天里任何黑话/错字都会变成待办，
    # "垃圾话"淹没真信号。现在只认用户主动提单（Chat 点踩必填类别+内容），
    # 工具层只把缺口回给模型（`unresolved`），由模型如实告知用户并可点踩提单。
    # 保留 `evolution_service.record_parse_fail_terms` 供脚本/人工补录，但不在主链路调用。

    # 本次的缺口（planner 产出，只做白名单裁剪）：三个下游分支共用同一份，
    # 保证“失败也能说清是哪个词”在护栏拒绝/ 闸门拒绝/ 部分成功三条路上口径一致。
    _gap = _safe_unresolved(p.provenance)

    # 护栏拒绝：planner 已经产出了空 SQL + warning。数据源对 LLM 是黑盒,
    # 这里只回声明式原因,不回 catalog_ref / provenance / 生成的 SQL。
    if not p.sql:
        return ({
            "error": "语义层护栏拒绝了本次查询",
            "reason": _safe_warnings(p.warnings) or ["查询被安全护栏拦截,请调整意图后重试"],
            # 被护栏拒但已解析出具体缺口时，必须把缺口一并交出：
            # 否则 Chat 只能拿到一段自然语言，无法说准“哪个词没认出来”。
            **({"unresolved": _gap} if _gap else {}),
            "guardrail": {
                "query_mode": p.guardrail.query_mode,
                "size_class": p.guardrail.size_class,
                "allow_full_scan": bool(p.guardrail.allow_full_scan),
            },
        }, True)

    # 未收窄的跨对象关联：先要量级（见 `unbounded_join_probe_payload` 的现网取证）。
    # 判据 = 编译产物里真的出现了 JOIN（resolved_tables > 1）+ 本次未收窄 + 调用方未显式
    # 确认。`dry_run` 不拦（预演不碰数据源，拿形状/合法性是本它的职责）。
    from backend.semantics.planner import _join_unbounded_scan

    if (len(getattr(p, "resolved_tables", None) or []) > 1 and not q.dry_run
            and not getattr(q, "confirm_unbounded_join", False)
            and _join_unbounded_scan(q, binding)):
        from backend.semantics.planner import _split_qualified
        join_refs: list[str] = []
        for _n in [*q.dimensions, *q.metrics, *[f.dim for f in q.filters]]:
            _o, _r = _split_qualified(_n)
            if _o and _o not in join_refs:
                join_refs.append(_o)
        _record_semantic_phase("semantic_execute", time.perf_counter(), status="blocked",
                               output_text="blocked_at=needs_probe")
        return unbounded_join_probe_payload(q, join_refs), True

    # Phase 6.4：执行段统一经 semantics.execute.execute_plan（护栏 §1 统一执行口）；
    # 上方 bind/plan 间的 L2 职责（资源护栏/别名回流）保持不变。
    from backend.semantics.contract import SemanticError
    from backend.semantics.execute import PolicyContext, execute_plan

    policy_ctx = PolicyContext(
        user_id=int((ctx.user_id if ctx else 0) or 0),
        username=(ctx.username if ctx else "") or "",
        workspace_id=int(((ctx.workspace_id if ctx else 0) or 0)),
        datasource_id=int(q.datasource_id or 0),
    )

    # intent 回显中剔除系统注入的基础设施标识(datasource/workspace/user id)。
    intent_echo = {k: v for k, v in q.model_dump().items()
                   if k not in ("datasource_id", "workspace_id", "user_id")}
    # 治理串脱敏口径：物理列 -> 业务名（binding.column_map 反向）+ 物理表名 redact。
    # 不回修服务端值（审计/评测仍消原始策略串），只修对 LLM 下发的这一份。
    gov_kwargs = {
        "label_map": {v: k for k, v in (binding.column_map or {}).items()},
        "redact": [binding.physical_table, binding.dataset_ref],
    }

    execution_started = time.perf_counter()
    try:
        result = await asyncio.to_thread(execute_plan, q, binding, p, policy_ctx, "")
    except SemanticError as e:
        # 执行阶段原始引擎错因写进管理端 trace(对外仍只回脱敏文案), 供区分
        # 编译缺陷/连接故障/权限拦截 —— 否则日志滚后无法回溯本轮问答。
        record_execute_error("run_semantic_query", e)
        _db_type = _effective_db_type(q.datasource_id)
        safe_error = _sanitize_execute_error(e, _db_type)
        _category = _exec_failure_category(e, _db_type)
        _record_semantic_phase(
            "semantic_execute", execution_started, status="error",
            output_text=f"blocked_at={str(e.blocked_at or '')[:80]}",
            error_text=safe_error,
        )
        payload_out = {
            "object": binding.object_key,
            "intent": intent_echo,
            "query_mode": binding.guardrail.query_mode,
            **_safe_governance_notes(
                list((e.detail or {}).get("applied_rls") or []),
                list((e.detail or {}).get("masked_columns") or []),
                **gov_kwargs,
            ),
            "warnings": _safe_warnings(p.warnings, bind_warnings,
                                       [auto_source_note] if auto_source_note else []),
            # 闸门/执行阶段失败也可能伴随未解析词（比如一维未解析导致 SQL 被拒），
            # 同样是“缺口”，不得只在成功分支下发。
            **({"unresolved": _gap} if _gap else {}),
            "columns": [], "rows": [], "row_count": 0, "execution_ms": None,
            "error": safe_error,
            "blocked_at": e.blocked_at,
            "needs_approval": bool((e.detail or {}).get("needs_approval")),
        }
        if (e.detail or {}).get("proposed_edit"):
            payload_out["proposed_edit"] = e.detail["proposed_edit"]
        if _category:
            # 与 query_tools（execute_sql/check_sql）同口径：错因类别随结果带走，
            # 模型据此改姿势（收窄区间/换源/改重写），不再拿中文文案反推事实。
            payload_out["failure_category"] = _category
        return payload_out, True
    except Exception as exc:  # noqa: BLE001 — 观测后仍交给现有上层异常处理
        _record_semantic_phase("semantic_execute", execution_started, status="error",
                               error_text=f"执行异常（{type(exc).__name__}）")
        raise

    _record_semantic_phase(
        "semantic_execute", execution_started, status="success",
        output_text=(f"row_count={int(result.row_count)}; "
                     f"engine_elapsed_ms={int(result.elapsed_ms or 0)}"),
    )

    names = [c.name for c in result.columns]
    rows_records = [dict(zip(names, row)) for row in result.rows]  # LLM 契约为 records
    rows_result = {
        "columns": names,
        "rows": rows_records,
        "row_count": int(result.row_count),
        "execution_ms": result.elapsed_ms,
    }
    if row_limit is not None and int(result.row_count) > row_limit:
        rows_result = {**rows_result, "truncated": True, "rows": rows_records[:row_limit]}

    # 无人值守采集点：定时任务的报告需要服务端受控结果（含待执行 SQL/生效源/方言）
    # 来登记来源权限快照；行数据同时照常下发 LLM（与 Chat 同口径，治理与脱敏已在
    # 编译期施加）。交互链路没有 sink，本调用 no-op。
    from backend.modules.mind.execution.sdk_tools.context import record_unattended_query
    record_unattended_query(ctx, sql=p.sql, datasource_id=int(binding.datasource_id or 0),
                            dialect=p.dialect, columns=names, rows=rows_records,
                            row_count=int(result.row_count),
                            truncated=bool(rows_result.get("truncated")),
                            source="run_semantic_query")

    # 数据源对 LLM 是黑盒：只回声明式结果 + 安全告警,
    # 剥离 base_sql / secured_sql / datasource_id / catalog_ref / provenance / 原始报错，
    # 并把治理串里的物理列名换成业务名（护栏 §7）。
    payload_out = {
        "object": binding.object_key,
        "intent": intent_echo,
        "query_mode": binding.guardrail.query_mode,
        **_safe_governance_notes(result.applied_rls, result.masked_columns, **gov_kwargs),
        "warnings": _safe_warnings(p.warnings, bind_warnings,
                                   [auto_source_note] if auto_source_note else []),
        # 部分成功：本次取数跑通了，但仍有词没认出来（比如过滤条件里的未建模维度被跳过）。
        # 不把这块带回去，Chat 就会把一份“看起来完整”的结果当全量交付。
        **({"unresolved": _gap} if _gap else {}),
        **{k: rows_result[k] for k in
           ("columns", "rows", "row_count", "execution_ms", "truncated") if k in rows_result},
    }
    if row_limit is not None and int(result.row_count) > row_limit:
        payload_out["aggregation_warning"] = (
            "结果已被截断展示：不要对截断后的行做求和/计数并当作全量值，"
            "改为让语义层直接算（metrics + 聚合）后输出。")
    return payload_out, False


_MAX_BATCH = 8

#: 探量的读超时预算（秒）。**故意低于**取数侧缺省 30s（`datasource_db.DEFAULT_READ_TIMEOUT_SEC`）：
#: 探量是“先看多大再决定怎么查”的辅助步骤，不能比取数本身更贵、更不能把天花板抬高
#: （护栏 §5：“分析面不得自带更长预算”）。传短值 = 收紧，不是批处理后门。
#: 25 是实测定出来的，不是拍的：prd-cn 上 9,155,280 行的会话影子表，
#: `COUNT(*) + 3 个时间分桶` 真实耗时 15.0s，单 `COUNT(*)` 冷跑 >45s 才超时；
#: 早先定 12s 会让“最该探的那张大表”必然超时——探量工具恰恰在它要解决的问题上失效，
#: 模型拿到 query_timeout 后只能猜。仍与取数天花板取小，只收紧不抬高。
_PROBE_TIMEOUT_SEC = 25


def _probe_guidance(total, buckets: dict, time_dim: str, reliable_total: bool) -> str:
    """根据实测量级给下一步策略（档位写死在文案里，不让模型自己编阈值）。"""
    if not reliable_total:
        return ("日志服务类源的全表计数不可信（无时间谓词时只返默认窗），已只给分桶数："
                "按分桶量级判断即可，不要拿它说“总共只有这么多”。")
    base = int(total if total is not None else (max(buckets.values()) if buckets else 0))
    if base <= 0:
        return ("计数为 0：先确认时间窗/站点选对了没有（按已登记时间维分桶也为 0 才可能是真没数据），"
                "不得直接对用户说“无数据”。")
    if base < 100_000:
        return (f"量级约 {base:,} 行：直接聚合可接受，按原意图取数即可（仍建议带上用户问到的时间条件）。")
    if base < 5_000_000:
        return (f"量级约 {base:,} 行：必须收窄后再聚合——带 time_window/time_range"
                + (f"（本对象已登记时间维：{time_dim}）" if time_dim else "（本对象未登记时间维，先确认时间列）")
                + "，或先用主对象低基数维度分组；跨对象 JOIN 请分步取（先拿维度成员再 in）。")
    return (f"量级约 {base:,} 行：单层聚合必须带时间窗 + 主对象谓词，跨对象 JOIN 在这种量级上必然超时；"
            "要么改成逐日/逐站分批取，要么如实告知用户该口径需先做物化/预制数据集。")


async def probe_object_scale(args):
    """探**实时**数据量级（总量 + 近 7/30/90 天分桶），供模型先确认量级再定取数策略。

    为何不能用元数据水位代替代：`adh_table_info.est_rows/size_class` 是同步快照（现网实测
    9M 行的会话影子表被标成 small/2274 行，sync_time 停在半年前），拿它当“能不能全表扫”
    的依据就是把陈旧值当事实。本工具只经**统一治理执行口**发一条聚合计数（护栏 §1/§2），
    不返数据行；表引用与时间谓词全复用编译层口径（`planner.build_scale_probe`）。
    失败不降级：探不到就说探不到（超时/无时间维/数据集不可改写），绝不回 0 冒充空表。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.semantics.binding_resolver import resolve_binding
    from backend.semantics.planner import build_scale_probe

    object_ref = str(args.get("object") or "").strip()
    if not object_ref:
        return _text({"error": "object 必填（对象 key 或业务显示名）；一次只能探一个对象。"},
                     is_error=True)

    ctx = get_execution_context()
    payload: dict = {"object": object_ref}
    for _k in ("site", "datasource"):
        if str(args.get(_k) or "").strip():
            payload[_k] = str(args.get(_k)).strip()
    auto_note, src_err = await _resolve_effective_source(payload, ctx)
    if src_err is not None:
        return _text(src_err, is_error=True)
    ds_id = int(payload.get("datasource_id") or 0)

    binding, bind_warnings = await asyncio.to_thread(
        resolve_binding, object_ref, datasource_id=ds_id)
    if binding is None:
        return _text({"error": f"object '{object_ref}' 在本次生效数据源上未绑定到任何物理表",
                      "warnings": bind_warnings,
                      "hint": "未绑定 ≠ 无数据：先用 get_metrics 带对象名看目录实际有哪些对象，"
                              "或如实告知用户该站点/源尚未建模；不要据此说“该站无数据”。"},
                     is_error=True)

    from backend.modules.mind.execution.resource_guard import validate_binding
    try:
        await asyncio.to_thread(validate_binding, ctx, binding, ds_id)
    except PermissionError as exc:
        return _text({"error": str(exc)}, is_error=True)

    spec = await asyncio.to_thread(build_scale_probe, binding)
    if not spec.get("ok"):
        return _text({"object": binding.object_key, "probed": False,
                      "reason": spec.get("reason") or "无法构造计数语句",
                      "hint": "如实告知用户探量未完成与原因，不得回“没有数据”，"
                              "也不得改拿元数据 est_rows/size_class 当量级结论。"},
                     is_error=True)

    uid = int((ctx.user_id if ctx else 0) or 0)
    ws = int((ctx.workspace_id if ctx else 0) or 0)
    uname = str((ctx.username if ctx else "") or "")
    from backend.core.governed_query import NoIdentityError, governed_execute
    from backend.common.db.datasource_db import DEFAULT_READ_TIMEOUT_SEC
    # 只收紧不抬高：探量预算与取数缺省天花板取小（governed_query 的分析面例外仅限这一处）。
    probe_timeout = min(_PROBE_TIMEOUT_SEC, int(DEFAULT_READ_TIMEOUT_SEC or _PROBE_TIMEOUT_SEC))
    try:
        res = await asyncio.to_thread(
            governed_execute, spec["sql"], ds_id, uid, ws, uname, probe_timeout)
    except NoIdentityError as exc:
        # 无可信身份 = 服务侧接线问题，不得回退到无过滤直连（护栏 §2）
        logger.error("[probe_object_scale] 无可信身份: %s", exc)
        return _text({"error": "探量需要可信用户身份，本次会话没有拿到（系统侧问题）。"},
                     is_error=True)
    except PermissionError as exc:
        return _text({"error": str(exc)}, is_error=True)
    except Exception as exc:  # noqa: BLE001 — 错因必须分类交出，不得一律说“稍后重试”
        from backend.semantics.contract import classify_exec_failure, failure_category_of, failure_hint_for
        # 类别优先从异常上取：`governed_execute` 已在原始引擎异常还在手上时判过一次并把
        # 类别写进 `exec_category`，而 `str(exc)` 此时已是翻译好的中文——拿译文再判会全
        # 部落到 unclassified（实机实测：COUNT(*) 跑超预算被说成“未分类的取数失败”）。
        category = failure_category_of(exc) or classify_exec_failure(str(exc), binding.db_type or "")[0]
        error_text = failure_hint_for(category, binding.db_type or "")
        record_execute_error("probe_object_scale", exc)
        if category == "query_timeout":
            next_step = ("连计数都跑不完本身就是一个结论：该对象在此范围上就是大，"
                         "取数只会更慢——请按时间窗分批取，或如实告知用户该口径需先做物化/预制数据集。")
        else:
            next_step = "按错因处置后重试；不得拿元数据 est_rows 充当量级结论。"
        return _text({"object": binding.object_key, "probed": False,
                      "failure_category": category, "error": error_text, "hint": next_step},
                     is_error=True)

    rows = res.get("rows") or []
    counts = {str(k).lower(): v for k, v in (rows[0].items() if rows else [])}
    total = counts.get("total_rows")
    buckets = {w: counts.get(f"last_{w}") for w in (spec.get("buckets") or [])}
    out = {
        "object": binding.object_key,
        "probed": True,
        "datasource": binding.datasource_name or "",
        "dialect": spec.get("dialect") or "",
        "time_dimension": spec.get("time_dim") or "",
        "total_rows": int(total) if total is not None else None,
        "total_reliable": bool(spec.get("total_reliable")),
        "buckets": {k: (int(v) if v is not None else None) for k, v in buckets.items()},
        "elapsed_ms": res.get("elapsed_ms"),
        "strategy_guidance": _probe_guidance(total, buckets, spec.get("time_dim") or "",
                                             bool(spec.get("total_reliable"))),
    }
    if auto_note:
        out["warnings"] = [auto_note]
    try:
        from backend import observability
        observability.record_span(kind="phase", name="probe_object_scale", status="success",
                                  output_text=f"total={out['total_rows']}; buckets={len(buckets)}")
    except Exception as exc:  # noqa: BLE001 — 观测旁路不得影响探量
        logger.debug("[probe_object_scale] phase span ignored: %s", type(exc).__name__)
    return _text(out)


def _rows_chars(rows: list) -> int:
    """行数组在工具信封里的真实字符数（与 `_text` 同一 dumper：ensure_ascii=False + indent=2）。

    必须按信封口径量：紧凑 JSON 比实际下发正文小一半以上，按紧凑长度定预算等于没设防。
    """
    return len(json.dumps(rows, ensure_ascii=False, indent=2, default=str))


def _fit_rows(rows: list, char_budget: int) -> list:
    """二分出「信封字符数 ≤ 预算」的最长前缀（单调：加行必变长）。

    首行无条件保留 —— 预算再小也要给出一条，空数组会被当成「查到了但没有」。
    """
    lo, hi = 1, len(rows) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _rows_chars(rows[:mid]) <= char_budget:
            lo = mid
        else:
            hi = mid - 1
    return rows[:lo]


def _apply_payload_budget(payload: dict, char_budget: int) -> None:
    """把单条结果的行载荷收进字符预算，截断事实**必须显式**（no-silent-degradation §1）。

    只动 LLM 信封里的 rows：`row_count` 仍是数据源真实行数（不得改成已回行数），
    服务端受控结果（unattended sink）与渲染机走各自通道，不经过这里。
    """
    if not isinstance(payload, dict):
        return
    rows = payload.get("rows")
    if not isinstance(rows, list) or not rows:
        return
    total_chars = _rows_chars(rows)
    kept = rows if total_chars <= char_budget else _fit_rows(rows, char_budget)
    payload["rows"] = kept
    payload["rows_shown"] = len(kept)
    reasons = []
    if payload.get("truncated"):  # 先被 _MAX_ROWS 咬过一道
        reasons.append(f"展示行数上限 {_MAX_ROWS} 行")
    if len(kept) < len(rows):
        reasons.append(f"单次返回字符预算 {char_budget}（本条 {len(rows)} 行共 {total_chars} 字符，"
                       f"只回得下前 {len(kept)} 行 / {_rows_chars(kept)} 字符）")
    if not reasons:
        return
    payload["truncated"] = True
    payload["truncated_note"] = (
        "行数据被截断展示，原因：" + "；".join(reasons) + "。"
        f"row_count={payload.get('row_count')} 是数据源真实行数，被砍掉的行**没有**下发；"
        "严禁对已回行做求和/计数/排名当全量结论，也不要据此断言“只有这些”。"
        "要全量口径就让语义层直接算（metrics + 聚合 + having/order），"
        "或去掉高基数维度（如逐条 URL/设备标识）、加 filters 收窄、调小 limit；"
        "确实要逐行明细就走导出/下载通道，而不是反复重取。")
    # 同一条“别拿截断行当全量”的告诫只留一份（_execute_single 在行数超限时已给过）。
    payload.setdefault("aggregation_warning",
                       "结果已被截断展示：不要对截断后的行做求和/计数并当作全量值，"
                       "改为让语义层直接算（metrics + 聚合）后输出。")


async def run_semantic_query(args):
    """LLM 面向语义层的主入口：intent -> binding -> plan -> (secured) SQL -> rows。

    支持两种入参(事二选一):
      intent_json:  单个 SemanticQuery JSON 字符串
      intents_json: JSON 数组(多个 intent 一次串行执行), 多维下钻/对比场景用,
                    返回 {results:[{intent摘要, ...各条结果}]}, 减少工具调用轮次。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    batch_raw = args.get("intents_json")
    batch_items: list | None = None
    if batch_raw and str(batch_raw).strip():
        try:
            items = json.loads(batch_raw) if isinstance(batch_raw, str) else batch_raw
        except (json.JSONDecodeError, TypeError):
            items = None
        if isinstance(items, dict):
            items = [items]  # LLM 误把单对象塞进 intents_json → 归一为 1 元素批, 不再报错白耗一轮推理
        if isinstance(items, list) and items:
            if len(items) > _MAX_BATCH:
                return _text({"error": f"批量上限 {_MAX_BATCH} 条, 当前 {len(items)} 条, 请拆分"}, is_error=True)
            batch_items = items
        # intents_json 解析失败/空但携了合法 intent_json 时, 不硬报错, 落到下方单 intent 路径(避免因参数形式耗额外一轮)
    if batch_items is not None:
        results: list[dict] = []
        err_count = 0
        # 预算是**整次调用**的：批量按条数均分（下限 _MIN_PAYLOAD_CHARS，8 条时正好等于均分值），
        # 否则多维下钻一次回 8 份 × 16K 字符照样撞穿运行时上限，退化成半本数据。
        per_result_budget = max(_MIN_PAYLOAD_CHARS, _MAX_PAYLOAD_CHARS // len(batch_items))
        for idx, it in enumerate(batch_items):
            if not isinstance(it, dict):
                results.append({"index": idx, "error": "批量元素必须是 intent 对象"})
                err_count += 1
                continue
            res, is_err = await _execute_single(it, ctx)
            _apply_payload_budget(res, per_result_budget)
            results.append({"index": idx, **res})
            if is_err:
                err_count += 1
        return _text(
            {"results": results, "total": len(results), "failed": err_count,
             "all_ok": err_count == 0},
            is_error=err_count == len(results),
        )

    raw = args.get("intent_json") or "{}"
    try:
        payload = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except json.JSONDecodeError as e:
        return _text({"error": f"intent_json 不是合法 JSON: {e}"}, is_error=True)
    res, is_err = await _execute_single(payload, ctx)
    _apply_payload_budget(res, _MAX_PAYLOAD_CHARS)
    return _text(res, is_error=is_err)


# 探量工具单列一份：TOOL_SPECS 的顺序即注册顺序，`run_semantic_query` 必须排首
# （tests/test_site_scope.py 的入参契约用例按 SEM[0] 取语义取数主路描述，锁“必须暴露 site 业务名”）。
_PROBE_SCALE_SPEC = {
    "name": "probe_object_scale",
    "description": (
        "Probe the **real-time row scale** of one ontology-bound object: total row count plus "
        "7d/30d/90d buckets, compiled server-side and executed through the governed query path "
        "(aggregate only — no data rows are returned). USE THIS BEFORE any heavy aggregate, and "
        "specifically when `run_semantic_query` answers `needs_probe=true` for an un-narrowed "
        "cross-object JOIN. The point is to decide the strategy from the ACTUAL size, not from "
        "stale catalog statistics (adh_table_info.est_rows/size_class is a sync snapshot and can "
        "be off by three orders of magnitude — it must not be used as the decision basis). "
        "Input: {object: <object_key or business display name>, site?: <site business name>, "
        "datasource?: <source business name>}. Never pass a numeric datasource id or any table "
        "name. If the probe fails (timeout / no registered time dimension / dataset-bound object), "
        "the tool says so with a reason — do NOT interpret a failed probe as 'no data', and do "
        "NOT fall back to metadata estimates as if they were the real size."
    ),
    "schema": {
        "object": Annotated[str, "Object key or business display name of the object to size-probe"],
        "site": Annotated[Optional[str], "Site business name/code (e.g. '中国'/'cn'); same as run_semantic_query"],
        "datasource": Annotated[Optional[str], "Source business name (for cross-site/ungrouped sources); never a numeric id"],
    },
    "handler": probe_object_scale,
}

TOOL_SPECS = [
    {
        "name": "run_semantic_query",
        "description": (
            "Execute a **declarative semantic query** against the ontology-bound datasource. "
            "You provide an Intent (JSON), the semantic layer resolves binding + guardrails + RLS "
            "and returns rows plus provenance. NEVER pass SQL — that field is rejected at parse time. "
            "Schema of intent_json: "
            '{"object": "<object_key or IRI>", '
            '"metrics": ["<measure_name>", ...], '
            '"dimensions": ["<dim_name>", ...], '
            '"filters": [{"dim": "...", "op": "eq|ne|gt|gte|lt|lte|in|like", "value": ...}], '
            '"having": [{"dim": "<resolved_metric_name>", "op": "gt|gte|lt|lte|eq", "value": ...}], '
            '"computed_metrics": [{"name": "<derived_name>", "expr": "{<m1>} / {<m2>}", "operands": ["<m1>", "<m2>"]}], '
            '"nest": {"inner": {"dimensions": [...], "metrics": [...], "filters": [...]}, '
            '"outer": {"metrics": [{"name": "...", "agg": "SUM|COUNT|AVG|MIN|MAX|COUNT_DISTINCT", "of": "<inner_col|*>"}], '
            '"dimensions": [...], "filters": [...], "having": [...]}}, '
            '"order": [{"by": "...", "desc": false}], '
            '"limit": 100, "time_grain": "day|week|month|null", "site": "<site business name or code, e.g. 中国/cn>", '
            '"datasource": "<source business name>", '
            '"dry_run": false, '
            '"time_window": "7d", "time_range": "last_week", "time_column": "<dim_name>", "params": {"<tpl_var>": ...}}. '
            "For multi-site/global questions: call this tool once per site with \"site\" "
            "(business name from the session '数据源拓扑' context; the server resolves it to that site's "
            "datasource within your authorized sources) and combine results yourself — sites are NOT a "
            "dimension and \"站点\" in dimensions is rejected. Never guess a site or source name. "
            "Extract all three elements (metrics / dimensions / time) from the question; NEVER drop a "
            "time expression. When the user gave no time range for a time-scoped question, ask_user for it "
            "(offer 7d/30d/90d/full-history) instead of silently aggregating over the whole table. "
            "A cross-object reference that compiles to a JOIN is refused while the query is not narrowed "
            "(no time condition AND every filter sitting on the joined side): the tool then answers "
            "`needs_probe=true` — call probe_object_scale for the REAL row scale, pick a strategy "
            "(add time_window/time_range, move the filter onto the main object's own dimension, split the "
            "query, or use a dataset), and only retry with `confirm_unbounded_join: true` once the probe "
            "shows the range is acceptable. Never use adh_table_info size_class/est_rows as that evidence. "
            "Relative rolling windows (e.g. last 7 days) MUST use time_window "
            "(Ns/Nm/Nh/Nd/Nw/NM like '7d','24h','2w','1M'); calendar ranges (e.g. last week / this month / "
            "last quarter) MUST use time_range (today|yesterday|this_week|last_week|this_month|last_month|"
            "this_quarter|last_quarter|this_year|last_year); never hand-computed absolute dates; "
            "time_column picks the event-time dimension (defaults to the bound time dimension). "
            "Cross-object references use qualified business names '<object_name>.<metric|dim_name>' "
            "(join paths are resolved from ontology links server-side; NEVER provide join/SQL). "
            "Structured window: {\"type\": \"rank|rolling|period_compare|share\", \"metric\": \"<measure_name>\"} "
            "compiles window functions server-side (free-form window SQL is not accepted). "
            "having filters AFTER aggregation; its dim MUST be an already-resolved metric name "
            "(never a raw physical column) and composes with GROUP BY. "
            "computed_metrics derive a NEW measure by CONTROLLED arithmetic over resolved metrics only: "
            "expr may contain {operand} placeholders, numbers, parentheses and + - * / (denominators are "
            "auto-guarded with NULLIF); ANY bare column/table/function name or SQL fragment is REJECTED. "
            "Conditional aggregates (e.g. completion-rate) belong in the metric dictionary formula, not here. "
            "nest is a fixed TWO-STAGE aggregate: inner groups by dimensions+metrics, outer re-aggregates "
            "over the inner output columns (of references an inner column name or '*'). nest takes over the "
            "projection: leave top-level metrics/dimensions/having/computed_metrics/window empty when using it. "
            "For multi-site/global questions: call this tool once per site with \"site\" "
            "(business name shown in the session '数据源拓扑' context) and present one row per site; sites are NOT a "
            "dimension — '站点' in dimensions is rejected with guidance. Default is per-site presentation; when the user "
            "explicitly asks for a total, SUM the per-site numbers already returned (do NOT re-query) and label it "
            "'各站之和（各站独立统计，非跨站去重值）'. Do NOT sum when the object is a shared global ledger (the same rows "
            "visible from every site) or when entities repeat across sites (users/companies) — give the reason and the per-site numbers. "
            "If the object is bound to a governed dataset (bind_kind=dataset), pass its declared "
            "variables via params — run knowledge_search first to see the dataset's parameter list. "
            "Rows are returned within a per-call character budget (`rows_shown` / `truncated` / "
            "`truncated_note` mark what was dropped while `row_count` stays the true source row count): "
            "never sum, count or rank truncated rows as if they were the whole result — ask the semantic "
            "layer for the aggregate instead (metrics + having/order), or drop high-cardinality dimensions. "
            "Use knowledge_search first to discover legal object/metric/dimension names. "
            "Prefer this over execute_sql for agent-mode queries."
        ),
        "schema": {
            "intent_json": Annotated[Optional[str], "SemanticQuery JSON string (see description for shape); single query"],
            "intents_json": Annotated[Optional[str], 'JSON ARRAY of intent objects for one-shot batch execution (max 8), e.g. \'[{"object":"case","dimensions":["医院"]},{"object":"case","dimensions":["下单渠道"]}]\'. PREFER this over calling the tool repeatedly when drilling down by multiple dimensions; returns {results:[...]} aligned with input order.'],
        },
        "handler": run_semantic_query,
    },
    _PROBE_SCALE_SPEC,
]

READONLY_ANNOTATIONS = {"readOnlyHint": True}


def build_semantic_query_server(backend: str = "qoder"):
    """构建 semantic_query 进程内 MCP server(qoder / claude)."""
    from backend.modules.mind.execution.sdk_tools.compat import make_server, make_tool

    tools = [
        make_tool(backend, s["name"], s["description"], s["schema"],
                  s["handler"], annotations=READONLY_ANNOTATIONS)
        for s in TOOL_SPECS
    ]
    return make_server(backend, "datahub_semantic_query", tools)
