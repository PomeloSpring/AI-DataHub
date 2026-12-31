"""功能能力工具组 — 把「菜单/权限码背后的平台功能」登记为 LLM 可调用动作。

与「系统数据工具」的区别（见 perm_link 模块顶部）：这里处理的是**平台功能操作**
（报表、看板、调度任务、质量检核、数据集…），不是 nl2sql / execute_sql /
知识库检索那类取数通道。授权从**角色权限码自动继承**（AS-BOT 仅做减法），
级别由 ``adh_perm_registry.ai_access`` 裁定，涉密项由 ``perm_link`` 硬收窄。

安全设计（三条，缺一不可）
--------------------------
1. **显式列白名单**：所有只读视图都写死 SELECT 列，绝不 ``SELECT *``。
   这样即使表结构后续加了 ``webhook_secret`` 之类的新列，也不会自动漏给 LLM。
   （实测：``ScheduledTaskService.list_tasks`` 就是 ``SELECT *`` 且不过滤
   ``webhook_token``/``webhook_secret``，直接复用必然泄密。）
2. **写动作薄委托**：写操作复用既有服务入口（``quality_engine.execute_single_rule`` /
   ``ScheduledTaskService.create_task``），不新建第二条写通道（fde-evolution §2）；
   返回值同样投影成安全摘要。
3. **出站兜底**：即使白名单写漏了，``outbound_guard.assert_no_sensitive``
   在 ``compat.make_tool`` 的收口处还会拦一道（fail-loud，不静默清空）。

身份一律服务端解析（``resolve_execution_owner``），不信任工具入参传来的
user_id / workspace_id（security-guardrails §2）。
"""

from __future__ import annotations
from backend.common.role_names import is_admin_role

import json
import logging
from dataclasses import replace

logger = logging.getLogger(__name__)

READONLY_ANNOTATIONS = {"readOnlyHint": True}

SERVER_NAME = "datahub_functions"

# ── 惰性接入：只向模型暴露两个壳工具 ────────────────────────────────────────
# 功能动作不再逐个注册（17 份 schema + 描述常驻上下文 = 每一轮白付 token，
# 且大部分会话根本不用平台功能）。改为：LLM 判断需要操作平台功能时先调
# ``list_platform_functions`` 拿**当前角色**可用清单，再用 ``run_platform_function`` 派发。
#
# 授权口径一个没变：动作精确名仍在 ``policy.allowed`` 里，run 内部逐动作走
# ``check_tool`` + ``validate_tool_resources``（与逐工具注册时同一条裁决线）；
# 清单直接取 ``policy.function_names`` / ``policy.unavailable``，不新建第二套判断。
DISCOVER_TOOL = "list_platform_functions"
INVOKE_TOOL = "run_platform_function"


# ── 共用小工具 ────────────────────────────────────────────────────────────────

#: 平台功能动作结果的单次下发预算（按模型实际收到的正文字符数度量）。
#: 与 ``catalog_tools.MAX_TOOL_PAYLOAD_CHARS`` 同值：留 1K 给工具边界技能细则
#: （``content-writer`` / ``process-freeze`` 的 ``requires_any`` 含两个壳名，
#: 首次调用壳工具时会把正文挂在结果尾部），整次输出仍受 compat 的
#: ``MAX_TOOL_RESULT_CHARS`` 约束。
MAX_FUNCTION_RESULT_CHARS = 15000


def _text(data, is_error: bool = False, *, compact: bool = False,
          max_chars: int | None = None) -> dict:
    """统一 CallToolResult 构造（content 块 + MCP 标准 isError 键）。

    ``compact=True`` 去掉 indent 空白 —— 实测同一份功能清单 indent=2 是 16451 字符、
    紧凑是 12362，indent 白占 33% 预算；不压掉它清单本身就超预算，**加了闸门等于把
    功能清单永久拒发**（比超限更糟）。``max_chars`` 是最后一道硬闸门：超限**显式拒绝**
    不完整结果，绝不交给运行时静默落盘成文件指针（模型读不到，只能去 bash 找文件，
    而沙箱路径与宿主机不同 —— 实测缺陷见 ``_enforce_result_budget``）。
    """
    if max_chars is not None and not isinstance(data, str):
        from backend.modules.mind.execution.sdk_tools.catalog_tools import enforce_payload_budget

        data = enforce_payload_budget(data, max_chars, "platform_function")
        is_error = is_error or bool(isinstance(data, dict)
                                    and data.get("code") == "TOOL_OUTPUT_BUDGET_EXCEEDED")
    if isinstance(data, str):
        body = data
    elif compact:
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    else:
        body = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    return {"content": [{"type": "text", "text": body}],
            **({"isError": True} if is_error else {})}


def _enforce_result_budget(result: dict, tool_name: str,
                           *, max_chars: int = MAX_FUNCTION_RESULT_CHARS) -> dict:
    """对**已构造好**的动作结果做最后一道硬闸门（壳与 P2 内部入口同一口径）。

    30 个动作 handler 各自返回 CallToolResult，此前没有统一预算口。实测缺陷：
    ``run_platform_function`` 回 139,274 字符 → SDK 报 ``exceeds maximum allowed
    tokens. Output has been saved to ...`` → 模型读不到正文，转去 bash 找文件又因
    沙箱路径与宿主机不同失败，整轮答非所问（用户看到的错误答案，不是超限提示）。

    超限换成**可操作**错误（怎么缩小范围写清楚），不静默截断成半份 JSON
    （no-silent-degradation §1：做不到要让人看见，不是伪装成「查到了」）。
    """
    if not isinstance(result, dict):
        return result
    content = result.get("content")
    if not isinstance(content, list):
        return result
    used = sum(len(str(b.get("text") or "")) for b in content if isinstance(b, dict))
    if used <= max_chars:
        return result
    logger.error("[%s] 动作结果 %s 字符，超过下发预算 %s", tool_name, used, max_chars)
    return _text({
        "error": f"功能「{tool_name}」本次结果 {used} 字符，超过单次下发预算 {max_chars}，"
                 "已停止发送不完整结果（不落盘成文件）。请缩小范围后重试："
                 "清单类功能传更小的 limit，并用 offset=next_offset 翻页（total 是真总数，"
                 "不是返回的条数）；"
                 f"功能清单本身过大时用 {DISCOVER_TOOL} 的 domain 参数只看某个能力域。",
        "code": "TOOL_OUTPUT_BUDGET_EXCEEDED",
        "truncated": True,
        "original_chars": used,
        "max_chars": max_chars,
    }, is_error=True)


def _identity():
    """服务端解析调用者身份，失败返回 None（fail-closed）。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.common.auth import resolve_execution_owner
    ctx = get_execution_context()
    if ctx is None:
        return None
    uid = int((ctx.user_id or 0))
    if uid <= 0:
        return None
    try:
        return resolve_execution_owner(uid, int((ctx.workspace_id or 0)))
    except Exception:  # noqa: BLE001
        logger.exception("[function_tools] 身份解析失败")
        return None


def _select(sql: str, params: tuple = ()) -> list[dict]:
    from backend.common.db import execute_query
    rows = execute_query(sql, params) or []
    return [dict(r) for r in rows]


def _iso(row: dict, *fields):
    for f in fields:
        v = row.get(f)
        if hasattr(v, "isoformat"):
            row[f] = v.isoformat()
    return row


def _limit(args, default: int = 50, cap: int = 200) -> int:
    try:
        return max(1, min(int(args.get("limit") or default), cap))
    except (TypeError, ValueError):
        return default


def _offset(args, default: int = 0, cap: int = 100_000) -> int:
    """分页起点（与 ``limit`` 成对，缺一不可）。

    实测缺陷（2026-12-10）：清单类动作只有 ``limit``、没有 ``total``/``offset``，
    用户问「有多少个」时模型只能把返回的条数当总数去数，三轮都在做不可能的事。
    分页三件套（total / limit / offset）必须一起给，且 total 是不受 limit 影响的真总数。
    """
    try:
        return max(0, min(int(args.get("offset") or default), cap))
    except (TypeError, ValueError):
        return default


def _count(sql: str, params: tuple = ()) -> int:
    """``SELECT COUNT(*) AS n`` 标量；与清单同 WHERE 口径，total 才是真总数。

    取不到整数直接抛（不吞成 0）：把「数不出来」伪装成「有 0 条」比报错危害大。
    """
    rows = _select(sql, params)
    return int(rows[0]["n"]) if rows else 0


def _page_meta(rows, total: int, limit: int, offset: int) -> dict:
    """清单统一分页信封：total=真总数，truncated=还有没翻到的，next_offset=下一页起点。"""
    total = int(total or 0)
    meta = {"total": total, "limit": int(limit), "offset": int(offset),
            "returned": len(rows), "truncated": int(offset) + len(rows) < total}
    if meta["truncated"]:
        meta["next_offset"] = int(offset) + len(rows)
    return meta


_PAGE_NOTE = ("total 是符合条件的总条数（不受 limit 影响，回答「有多少个」用它，"
              "不要去数返回的条数）；truncated=true 表示还有没翻到的，"
              "用 offset=next_offset 继续取。")

#: 清单类动作的 offset 入参说明（schema 里统一用这一句，避免各处口径漂移）。
_OFFSET_DESC = "分页起点，默认 0；配合返回里的 total / next_offset 翻页"


# ═════════════════════════════════════════════════════════════════════════════
# 只读安全视图 — 显式列白名单，绝不 SELECT *
# ═════════════════════════════════════════════════════════════════════════════

def _list_reports(args):
    """报表清单：只回自己创建的报表的标题/格式/状态/浏览次数。不含正文、分享令牌、证据摘要。

    报表是属主私有资源（列表/查看都按 owner_id fail-closed），AI 通道不得跨用户
    把别人的报表标题递出去。
    """
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    uid = int(ident["user_id"])
    where = "FROM adh_reports WHERE owner_id = %s"
    total = _count(f"SELECT COUNT(*) AS n {where}", (uid,))
    rows = _select(
        "SELECT id, title, format, generation_status, source_type, view_count, created_at "
        f"{where} ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (uid, limit, offset))
    return _text({"reports": [_iso(r, "created_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "仅含本人创建报表的业务摘要；报表正文与分享令牌不在 AI 可见范围内。"
                          + _PAGE_NOTE})


def _list_dashboards(args):
    """看板清单：可见范围复用 visible_dashboard_ids（角色授权唯一裁决）。

    ``visible_dashboard_ids`` 对 admin 返回 **None**（= 全可见），与空集（fail-closed）
    语义不同。历史缺陷（2026-11-17）：``if not ids`` 把 admin 的 None 当成「无可见看板」，
    admin 在「数据看板」页看得到全部看板，AI 通道却回「当前角色无可见看板」。
    """
    from backend.modules.viz.services.dashboard_service import visible_dashboard_ids
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    ws = int(ident.get("workspace_id") or 0)
    ids = visible_dashboard_ids(int(ident["user_id"]), ident.get("role") or "", ws)
    limit, offset = _limit(args), _offset(args)
    cols = "id, name, description, status, is_public, is_default, sort_order, updated_at"
    # 排序与服务端目录同口径(is_default→sort_order→id), 末尾 id 兜底保证 OFFSET 分页确定
    order = "ORDER BY is_default DESC, sort_order, id LIMIT %s OFFSET %s"
    if ids is None:                      # admin：全可见（与「数据看板」页同口径）
        total = _count("SELECT COUNT(*) AS n FROM adh_dashboards", ())
        rows = _select(f"SELECT {cols} FROM adh_dashboards {order}", (limit, offset))
        note = "管理员可见全部看板；布局与筛选参数不在 AI 可见范围内"
    elif not ids:                        # fail-closed：角色未获授任何看板
        return _text({"dashboards": [], **_page_meta([], 0, limit, offset),
                      "note": "当前角色未获授任何看板（角色授权为空即一律不可见）"})
    else:
        ph = ",".join(["%s"] * len(ids))
        total = _count(f"SELECT COUNT(*) AS n FROM adh_dashboards WHERE id IN ({ph})", tuple(ids))
        rows = _select(
            f"SELECT {cols} FROM adh_dashboards WHERE id IN ({ph}) {order}",
            (*ids, limit, offset))
        note = "可见范围以角色授权为准；布局与筛选参数不在 AI 可见范围内"
    return _text({"dashboards": [_iso(r, "updated_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": note + "。" + _PAGE_NOTE})


def _list_scheduled_tasks(args):
    """调度任务清单：只回自己创建的任务名称/周期/状态。不含 Webhook 密钥、任务配置、上次错误原文。

    任务调度跟随创建者（用户），不按角色/工作空间共享：同角色的两个人在同一工作空间里
    也不得经 AI 通道拿到对方的任务（与 REST 列表、报表清单同一口径）。
    """
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    uid = int(ident["user_id"])
    where = "FROM adh_scheduled_tasks WHERE owner_id = %s"
    total = _count(f"SELECT COUNT(*) AS n {where}", (uid,))
    rows = _select(
        "SELECT id, name, description, task_type, cron_expression, trigger_type, timezone, "
        "       is_active, last_run_at, last_status, run_count, created_at "
        f"{where} ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (uid, limit, offset))
    return _text({"tasks": [_iso(r, "last_run_at", "created_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "仅含本人创建的调度任务；Webhook 密钥与上次错误原文不在 AI 可见范围内。"
                          + _PAGE_NOTE})


def _list_quality_rules(args):
    """质量规则清单：只回名称/类型/严重程度。不含物理表列名与规则表达式。"""
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    ws = int(ident.get("workspace_id") or 0)
    where = "FROM adh_quality_rules WHERE workspace_id = %s"
    total = _count(f"SELECT COUNT(*) AS n {where}", (ws,))
    rows = _select(
        "SELECT id, rule_name, description, rule_type, severity, is_active, created_at "
        f"{where} ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (ws, limit, offset))
    return _text({"rules": [_iso(r, "created_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "物理表列名与规则表达式不在 AI 可见范围内。" + _PAGE_NOTE})


def _list_datasets(args):
    """数据集清单：只回名称/来源类型/预设图表/可用数据源业务名。不含 SQL 原 文与字段配置。

    数据源一律以**业务名**下发（护栏 §7：内部 datasource_id 是黑盒）——多源数据集
    要让 LLM 知道可以用 site/datasource 指定这次跑哪个源，否则它只能看见一个名字。

    可见范围与「数据集」页同口径（`dataset_service.dataset_visible_to`）：admin 全可见；
    其余 = 属主（含 private 个人产物）∪ workspace 行命中角色授权，**空授权不等于全量**。
    历史缺陷（2026-11-17）：这里不过角色过滤，AI 能列出用户在页面上看不到的数据集；
    反向缺陷（2026-11-20 修正）：直接短路空授权，会让用户看不到自己 chat 建的数据集。
    """
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    cols = ("d.id, d.name, d.description, d.source_type, d.object_key, d.chart_type, "
            "d.status, d.available_datasources, d.visibility, d.owner_id, "
            "COALESCE(u.username, '') AS owner_name, ds.name AS datasource_name, "
            "d.created_at, d.updated_at")
    base = ("FROM adh_datasets d "
            "LEFT JOIN adh_datasources ds ON ds.id = d.datasource_id "
            "LEFT JOIN adh_users u ON u.id = d.owner_id "
            "WHERE d.status = 'active'")
    # updated_at 同秒的行很多, 末尾 d.id 兜底保证 OFFSET 分页确定（list-pagination §2）
    order = "ORDER BY d.updated_at DESC, d.id DESC LIMIT %s OFFSET %s"
    if is_admin_role(ident.get("role")):
        total = _count(f"SELECT COUNT(*) AS n {base}", ())
        rows = _select(f"SELECT {cols} {base} {order}", (limit, offset))
    else:
        from backend.core.role_service import role_service

        allowed_ids = role_service.get_user_allowed_datasets(int(ident["user_id"]))
        ph = ",".join(["%s"] * len(allowed_ids)) if allowed_ids else ""
        scope = ("d.owner_id = %s OR (d.visibility = 'workspace'"
                 + (f" AND d.id IN ({ph})" if ph else " AND 1=0") + ")")
        scope_params = (int(ident["user_id"]), *sorted(allowed_ids))
        total = _count(f"SELECT COUNT(*) AS n {base} AND ({scope})", scope_params)
        rows = _select(f"SELECT {cols} {base} AND ({scope}) {order}",
                       (*scope_params, limit, offset))
    for r in rows:
        r["datasource"] = str(r.pop("datasource_name", "") or "") or "默认引擎"
        r["visibility"] = str(r.pop("visibility", "") or "workspace")
        r["is_owner"] = int(r.pop("owner_id", 0) or 0) == int(ident["user_id"])
        raw = r.pop("available_datasources", None)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                raw = []
        scope = [str(x).strip() for x in (raw or []) if str(x or "").strip()]
        names = list(dict.fromkeys([r["datasource"]] + scope if r["datasource"] else scope))
        if len(names) > 1:                     # 单源数据集不加噪声
            r["available_datasources"] = names
    note = ("清单 = 你创建的数据集 + 已按角色共享给你的数据集（他人私有集不可见不可用）；"
            "SQL 原文与字段配置不在 AI 可见范围内；数据源只给业务名，"
            "跨源数据集按 site/datasource 指定其一（不得传 id）。" + _PAGE_NOTE)
    return _text({"datasets": [_iso(r, "created_at", "updated_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": note})


def _list_registered_datasources(args):
    """数据源清单（安全视图）：只回名称/类型。

    这是**平台资源清单**（供按名选源），与 catalog 工具组的 ``list_datasources``
    （返回当前 AS-BOT 授权集内的查询候选）用途不同，不构成第二条取数通道。
    连接地址 / 账号 / 密码 / 连接串一律不查、不回（security-guardrails §7）。
    注：adh_datasources 无启用/停用状态列，只列已注册项。
    """
    limit, offset = _limit(args), _offset(args)
    total = _count("SELECT COUNT(*) AS n FROM adh_datasources", ())
    rows = _select(
        "SELECT name, db_type, created_at FROM adh_datasources "
        "ORDER BY name LIMIT %s OFFSET %s", (limit, offset))
    return _text({"datasources": [_iso(r, "created_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "仅含名称/类型；连接地址与凭据不在 AI 可见范围内。" + _PAGE_NOTE})


def _list_knowledge_bases(args):
    """知识库清单：只回名称/类型/状态。不含接入配置（notebook_id / 凭据）。"""
    limit, offset = _limit(args), _offset(args)
    where = "FROM adh_knowledge_bases WHERE status = 'active'"
    total = _count(f"SELECT COUNT(*) AS n {where}", ())
    rows = _select(
        "SELECT id, name, kb_type, status, created_at "
        f"{where} ORDER BY name, id LIMIT %s OFFSET %s", (limit, offset))
    return _text({"knowledge_bases": [_iso(r, "created_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "接入配置与凭据不在 AI 可见范围内。" + _PAGE_NOTE})


# ── 系统能力补齐（2026-12-11）：平台有登记、AI 通道看不到的只读能力 ──────────────
#
# 选入标准（三条同时成立才补，缺一即不补——补了就是空承诺）：
#   ① 表有真实写入方/有数据（不是零行孤儿表）；
#   ② 该能力的读权限码 ai_access=read 且归属菜单启用、菜单域对 AI 开放；
#   ③ 返回列能做成纯业务投影（不含 SQL 正文 / 物理表列 / 数据源 id / 规则与样式配置 / 正文）。
# 明确**不补**（本批已核）：知识库文档（adh_knowledge_documents 是零行孤儿表，
# 真值源是云端 qmind source list 且 HTTP 面 require_admin 把门，见 knowledge_bases.py）；
# 标签/术语（tags:read ai_access=none；术语已由 terminology_manager 在检索侧消费）；
# 数据产品（product_name/product_class 就是物理表名，会绕过语义投影边界）；
# 血缘（已有 get_lineage 工具走 B 维度逐工具授权，不再造第二条功能动作通道）；
# 站点（waker-datasource-domain §1：站点侧可见性只能收敛到 site_service.authorized_sites
# 派生口径 —— 另给一份「登记名册」就是第二套可见性，而派生视图已有 REST 与
# list_datasources 覆盖，不补功能动作）。
def _list_report_templates(args):
    """报告模板清单：只回名称/说明/格式/是否内置。不含模板正文。"""
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    ws = int(ident.get("workspace_id") or 0)
    where = "FROM adh_report_templates WHERE workspace_id IN (0, %s)"
    total = _count(f"SELECT COUNT(*) AS n {where}", (ws,))
    rows = _select(
        "SELECT id, name, description, format, is_system, created_at, updated_at "
        f"{where} ORDER BY is_system DESC, id LIMIT %s OFFSET %s", (ws, limit, offset))
    return _text({"templates": [_iso(r, "created_at", "updated_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "含系统内置与本工作空间模板；模板正文不在 AI 可见范围内。"
                          "生成报告时 template 传这里的 name。" + _PAGE_NOTE})


def _list_quality_results(args):
    """质量检核结果清单：通过率统计，不含失败明细采样（那是业务数据行）。"""
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    ws = int(ident.get("workspace_id") or 0)
    base = ("FROM adh_quality_results r "
            "LEFT JOIN adh_quality_rules q ON q.id = r.rule_id "
            "WHERE r.workspace_id = %s")
    total = _count(f"SELECT COUNT(*) AS n {base}", (ws,))
    rows = _select(
        "SELECT r.id, COALESCE(q.rule_name, '') AS rule_name, r.check_time, r.passed, "
        "       r.total_rows, r.failed_rows, r.pass_rate, r.elapsed_ms "
        f"{base} ORDER BY r.check_time DESC, r.id DESC LIMIT %s OFFSET %s",
        (ws, limit, offset))
    for r in rows:
        if not str(r.get("rule_name") or "").strip():
            r["rule_name"] = "（规则已删除）"
    return _text({"results": [_iso(r, "check_time") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "只含通过率统计；失败明细采样（业务数据行）与规则表达式不在 AI 可见范围内。"
                          + _PAGE_NOTE})


def _list_data_standards(args):
    """数据标准清单：名称/类型/说明/是否启用。不含规则配置（服务端校验用）。"""
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    ws = int(ident.get("workspace_id") or 0)
    where = "FROM adh_data_standards WHERE workspace_id = %s"
    total = _count(f"SELECT COUNT(*) AS n {where}", (ws,))
    rows = _select(
        "SELECT id, standard_type, name, description, is_active, created_at, updated_at "
        f"{where} ORDER BY updated_at DESC, id DESC LIMIT %s OFFSET %s", (ws, limit, offset))
    return _text({"standards": [_iso(r, "created_at", "updated_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "规则配置（校验表达式）不在 AI 可见范围内。" + _PAGE_NOTE})


def _list_vis_components(args):
    """UI 字模库清单：编码/名称/分类/适用图表类型。只列**在用**字模，不含样式配置与缩略图。

    状态谓词与 ``vis_library_service._build_filters`` 同口径（fail-closed）：
    下架（is_active=0）与禁用（is_enabled=0）的字模一律不外发。历史缺陷：本工具只按
    workspace 过滤，把管理员已停用的主题包（如 tp_tech）也发给了模型 —— 禁用=停用但保留、
    一律不可被选用，AI 拿到清单就会当成可选项推给用户，等于从另一条通道绕过禁用。
    """
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    ws = int(ident.get("workspace_id") or 0)
    where = ("FROM adh_vis_components WHERE workspace_id IN (0, %s) "
             "AND is_active = 1 AND is_enabled = 1")
    total = _count(f"SELECT COUNT(*) AS n {where}", (ws,))
    rows = _select(
        "SELECT id, code, name, category, chart_type, description, source, "
        "       is_active, is_enabled, is_builtin, sort_order, created_at, updated_at "
        f"{where} ORDER BY category, sort_order, id LIMIT %s OFFSET %s", (ws, limit, offset))
    return _text({"components": [_iso(r, "created_at", "updated_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "只含**在用**字模：已下架或已禁用的字模不会出现在清单里（不可选用），"
                          "因此不要把「清单里没有」当成「库里没有」。"
                          "样式配置与缩略图不在 AI 可见范围内；图表与控件样式分两个命名空间，"
                          "字模的 chart_type 必须是真实存在的图型。" + _PAGE_NOTE})


def _list_saved_queries(args):
    """已保存查询清单：只回本人保存的查询名称/说明/是否数据集。不含 SQL 正文与数据源标识。"""
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    uid = int(ident["user_id"])
    where = "FROM adh_saved_queries WHERE owner_id = %s"
    total = _count(f"SELECT COUNT(*) AS n {where}", (uid,))
    rows = _select(
        "SELECT id, name, description, is_dataset, dataset_keywords, created_at, updated_at "
        f"{where} ORDER BY updated_at DESC, id DESC LIMIT %s OFFSET %s", (uid, limit, offset))
    return _text({"queries": [_iso(r, "created_at", "updated_at") for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "仅含本人保存的查询；SQL 正文与数据源标识不在 AI 可见范围内。"
                          + _PAGE_NOTE})


def _list_dashboard_designs(args):
    """看板设计草稿清单：只回本人草稿的版本/状态/预览过期时间。不含设计内容与预览结果。"""
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    limit, offset = _limit(args), _offset(args)
    uid = int(ident["user_id"])
    where = "FROM adh_as_bot_dashboard_designs WHERE user_id = %s"
    total = _count(f"SELECT COUNT(*) AS n {where}", (uid,))
    rows = _select(
        "SELECT id, version, status, preview_expires_at, created_at, updated_at "
        f"{where} ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s", (uid, limit, offset))
    return _text({"designs": [_iso(r, "preview_expires_at", "created_at", "updated_at")
                              for r in rows],
                  **_page_meta(rows, total, limit, offset),
                  "note": "仅含本人的看板设计草稿；设计内容与预览结果不在 AI 可见范围内，"
                          "发布必须由人在看板设计页完成。" + _PAGE_NOTE})


# ═════════════════════════════════════════════════════════════════════════════
# 写动作 — 薄委托到既有服务入口，返回安全摘要
# ═════════════════════════════════════════════════════════════════════════════

def _run_quality_check(args):
    """触发一次质量检核（委托 quality_engine.execute_single_rule）。

    只回通过率统计。``target_table``（物理表名）、``execution``（内部标识）、
    ``detail_samples``（业务数据行采样）一律不下发（security-guardrails §7）。
    """
    from backend.modules.gov.services.quality_engine import execute_single_rule
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)

    try:
        rule_id = int(args.get("rule_id") or 0)
    except (TypeError, ValueError):
        return _text({"error": "rule_id 必须是整数"}, is_error=True)
    if rule_id <= 0:
        return _text({"error": "缺少 rule_id（请先用 list_quality_rules 取得规则ID）"}, is_error=True)

    rules = _select(
        "SELECT id, workspace_id, rule_name, rule_type, rule_config, target_table, "
        "       target_column, severity "
        "FROM adh_quality_rules WHERE id = %s", (rule_id,))
    if not rules:
        return _text({"error": f"质量检核规则 {rule_id} 不存在"}, is_error=True)

    try:
        # include_samples=False: 样本是业务数据行，不进 AI 视野
        result = execute_single_rule(rules[0], dict(ident),
                                     include_samples=False, persist=True)
    except PermissionError as exc:
        return _text({"error": str(exc)}, is_error=True)
    except Exception:  # noqa: BLE001
        logger.exception("[function_tools] 质量检核执行失败 rule_id=%s", rule_id)
        return _text({"error": "质量检核执行失败，详见服务端日志"}, is_error=True)

    # 显式投影：只留统计口径，物理表名/内部标识/采样全部剥除
    return _text({
        "rule_name": result.get("rule_name"),
        "rule_type": result.get("rule_type"),
        "passed": result.get("passed"),
        "total_rows": result.get("total_rows"),
        "failed_rows": result.get("failed_rows"),
        "pass_rate": result.get("pass_rate"),
        "elapsed_ms": result.get("elapsed_ms"),
        "check_time": result.get("check_time"),
    })


class _InlineBackgroundTasks:
    """给 report_service.submit_report 的 BackgroundTasks 替身。

    服务层按 ``ADH_TASK_EXECUTION_MODE`` 决定怎么跑：
      * ``celery``（默认）—— 不用 background_tasks，直接投递队列；
      * ``background`` —— 调 ``add_task``，在 HTTP 响应发送后执行。
    工具调用没有 HTTP 响应周期，所以这里**当场同步执行**，而不是把任务存起来
    永远不跑（那会变成假成功，违反 no-silent-degradation §1）。
    """

    def add_task(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


def _generate_report(args):
    """生成分析报告（委托 report_service.submit_report，唯一报告入口）。

    不新建第二条报告通道（fde-evolution §2）：submit_report 内部会做工作空间授权、
    保存可追踪运行记录、派发任务。分析来源三选一（dataset_id / intent /
    saved_query_id）由服务层校验；intent 里的裸 SQL 会被 parse_intent 拒收。
    返回值只含报告标识与状态，正文与安全上下文不下发。
    """
    from fastapi import HTTPException
    from backend.modules.viz.services import report_service
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)

    sources = {k: args.get(k) for k in ("dataset_id", "intent", "saved_query_id")
               if args.get(k) is not None}
    if len(sources) != 1:
        return _text({"error": "分析来源必须且只能指定一种：dataset_id / intent / saved_query_id"},
                     is_error=True)

    title = str(args.get("title") or "").strip()
    if not title:
        return _text({"error": "title 必填：报告标题不能为空"}, is_error=True)
    request = {"workspace_id": int(ident.get("workspace_id") or 0), "title": title}
    request.update(sources)
    # 报告模板按**业务名**收（AI 拿不到也不该猜字模 id，见 waker-datasource-domain §2）；
    # 模板读不到就带可用清单回错，不得静默按通用版式出一张"以为套了模板"的报告（§1）。
    tpl_name = str(args.get("template") or "").strip()
    if tpl_name:
        hit = report_service.resolve_report_template_by_name(tpl_name)
        if not hit.get("found"):
            avail = "、".join(hit.get("available") or []) or "（当前没有可用模板，可先到报告模板配置页新建）"
            return _text({"error": f"{hit.get('reason')}；可用模板：{avail}"}, is_error=True)
        request["template_key"] = hit["template_key"]
    # intent 来源必须带站点才能定生效数据源（业务对象绑定按站点登记，ds=0 解不出来）。
    # 会话站点由**服务端从执行上下文注入**（不让 LLM 传站点/源标识，守 waker-datasource-domain §2）；
    # 聚合态（全部站点）下 resolve_site_to_source 会回可操作错因，不静默选一个站充数。
    if sources.get("intent") is not None:
        from backend.modules.mind.execution.sdk_tools.context import get_execution_context

        _ctx = get_execution_context()
        _site = str((getattr(_ctx, "extra", None) or {}).get("site_code") or "").strip()
        if _site:
            request["site_code"] = _site

    try:
        result = report_service.submit_report(request, dict(ident), _InlineBackgroundTasks())
    except HTTPException as exc:
        return _text({"error": str(exc.detail)}, is_error=True)
    except (PermissionError, ValueError) as exc:
        return _text({"error": str(exc)}, is_error=True)
    except Exception:  # noqa: BLE001
        logger.exception("[function_tools] 报表生成提交失败")
        return _text({"error": "报表生成提交失败，详见服务端日志"}, is_error=True)

    # 显式投影：不回 content / security_context / evidence_summary / analysis_source
    return _text({
        "report_id": result.get("report_id"),
        "run_id": result.get("run_id"),
        "generation_status": result.get("generation_status"),
        "title": request["title"],
        "note": "已提交生成；正文与安全上下文不在 AI 可见范围内",
    })


def _save_report(args):
    """把已展示给用户的分析结论存为报表（内容型，同步入库，报告中心可管理）。

    与 ``_generate_report`` 的分工：那条是“按分析来源异步取数产出”（数据派生，
    带权限快照）；本工具不取数、不新建取数通道，只把会话里已经给用户看过的结论
    落为属主私有报表（fde-evolution §2：同一持久化入口 report_service）。
    正文过 outbound_guard：命中物理标识/凭据/生成 SQL 即拒写（fail-loud，不静默截删）。
    """
    from backend.modules.mind.execution import outbound_guard
    from backend.modules.viz.services import report_service
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    title = str(args.get("title") or "").strip()
    content = str(args.get("content") or "")
    fmt = str(args.get("format") or "markdown").strip().lower()
    if not title:
        return _text({"error": "缺少报表标题 title"}, is_error=True)
    if not content.strip():
        return _text({"error": "缺少报表正文 content（写用户已在本会话看到的结论）"}, is_error=True)
    hits = outbound_guard.find_sensitive_hits(content)
    if hits:
        return _text({"error": "报表正文包含不应归档的基础设施信息（命中: "
                     + ", ".join(hits) + "）。请改用业务名称重新表述结论，"
                       "不要写 SQL、物理表/列名、账号或地址。"}, is_error=True)
    try:
        result = report_service.create_content_report(
            title=title, content=content, format=fmt,
            workspace_id=int(ident.get("workspace_id") or 0), owner_id=int(ident["user_id"]),
            source_type="conversation", origin={"channel": "as_bot"})
    except (PermissionError, ValueError) as exc:
        return _text({"error": str(exc)}, is_error=True)
    except Exception:  # noqa: BLE001
        logger.exception("[function_tools] 保存报表失败")
        return _text({"error": "保存报表失败，详见服务端日志"}, is_error=True)
    return _text({
        "report_id": result.get("report_id"),
        "title": result.get("title"),
        "generation_status": result.get("generation_status"),
        "note": "已存入报告中心（仅本人可见与编辑）；告知用户可在「报告中心」实时查看",
    })


def _derive_process_from_conversation() -> tuple[dict, str]:
    """从**会话事实**派生既定执行过程，回 ``(process, 说明)``。

    为什么不收模型传的 process：模型自述的“过程”没有事实依据（可能编步骤、可能把别的
    会话的过程搬过来），而定时任务会拿它当既定口径反复跑。事实源只有一处：本会话里
    **真取过数**的那个助手回合（tracker 在原始入参上派生的业务层意图摘要 + 真送达过的技能）。

    取“最近一个真取过数的已落库回合”：任务是在本轮里建的，本轮 tool_calls 还没落库，
    所以事实源是上一条取数回合。找不到就回空（走 chat 口径的渐进披露，不凭空固化）；
    读会话失败**不掩藏**：回说明，由调用方如实告知用户“这次没固化过程、为什么”。
    """
    from backend.core import analysis_process
    from backend.core.conversation_store import load_messages
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.modules.viz.services import report_service

    ctx = get_execution_context()
    cid = int((getattr(ctx, "extra", None) or {}).get("conversation_id") or 0)
    if cid <= 0:
        return {}, "当前调用没有会话上下文，本次未固化执行过程（任务按通用分析口径执行）"
    try:
        messages = load_messages(cid, limit=40)
    except Exception as exc:  # noqa: BLE001 — 读不到会话不等于可以静默当“没有过程”
        logger.exception("[function_tools] 读取会话历史失败，无法固化执行过程")
        return {}, f"读取会话历史失败（{type(exc).__name__}），本次未固化执行过程，请如实告知用户"
    for turn in reversed([m for m in (messages or []) if isinstance(m, dict)]):
        if turn.get("role") != "assistant" or not report_service.data_work_evidence(turn):
            continue
        return analysis_process.build_process(turn), ""
    return {}, "本会话还没有已落库的取数回合，本次未固化执行过程（任务按通用分析口径执行）"


#: 「报告固化任务」技能名（`config/skills/process-freeze/SKILL.md`）。被可变量闸拦下时
#: 随拒收结果把它的正文送给模型 —— 不指望模型自觉去调 load_skill_guide（实测一次都没调过）。
FREEZE_SKILL = "process-freeze"


def _freeze_guide_block(note: str) -> str:
    """把「报告固化任务」作业细则**点名**送给模型；送达失败回空串（由调用方给显式说明）。

    为什么两条路径都要自己送：工具边界那条通道（`skill_tools.guide_block_for_tool`）
    只返回**第一个** `requires_any` 命中的技能，而 `content-writer` 声明了同一组
    `requires_any` 且未声明 `attach_scope`、绑定顺序在前 —— 平台功能壳第一次被调用时
    正文就被它占走，process-freeze 永远等不到那次附带。错误结果更是连工具边界都走不到
    （`compat.guarded` 对 `isError` 提前 return）。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.modules.mind.execution.sdk_tools import skill_tools

    try:
        return skill_tools.named_guide_block(get_execution_context(), FREEZE_SKILL, note=note)
    except Exception:  # noqa: BLE001 — 细则送达失败不得把结果退化成无口径的成功/失败
        logger.exception("[function_tools] 固化作业细则送达失败")
        return ""


def _freeze_need_confirm(pending: list[dict]) -> dict:
    """固化被可变量闸拦下时的可操作拒收：确认清单 + 怎么问 + 作业细则（**自足**）。

    为什么把清单与指引写这么全：这是模型唯一一次"确定会读到"的口径入口（错误结果
    走不到工具边界附带那条通道），写成一句"请确认时间"它就会自己编一个窗口。
    """
    items = [{
        "id": v.get("id"),
        "label": v.get("label"),
        "current": v.get("current"),
        "current_start": v.get("current_start") or "",
        "current_end": v.get("current_end") or "",
        "why": v.get("why"),
        "options": v.get("options") or [],
        "recommended": v.get("auto") or "",
    } for v in (pending or [])]
    payload = {
        "error": "还有参数必须由人确认后才能固化成定时任务，本次未创建任何任务",
        "need_confirm": items,
        "how": (
            "1) 用 ask_user 一次问清：把每项的 label 与 current 摆给用户，"
            "候选按 options 里的 label 显示（recommended 是与原区间等长的相对窗口），"
            "用户也可以直接给起止日期或要求沿用原区间；"
            "2) 拿到答复后重新调用本功能，arguments.variables 传 {变量 id: {mode, value}}："
            "选相对窗口用 mode=relative 且 value 取 options 里的值；指定区间或沿用原区间用 "
            "mode=absolute 并给 start 与 end（ISO 日期，沿用就回填 current_start/current_end）；"
            "3) 清单里的 id 就是 variables 的键，原样回传，不要自己编 id；"
            "4) 未确认前不得声称任务已创建，也不得替用户猜一个窗口。"
        ),
    }
    block = _freeze_guide_block(
        "本次固化被可变量闸拦下。以上是「报告固化任务」的作业细则（方法文字，"
        "**不是查询结果**）；请按它先向用户确认，再带 variables 重调。")
    if block:
        payload["guide"] = block
    else:
        payload["guide_note"] = (
            "「报告固化任务」作业细则未能随本次结果送达（未绑定当前助手、已送达过或读取失败）；"
            "请严格按上面 need_confirm 与 how 执行，不要凭印象猜口径。")
    return payload


def _create_scheduled_task(args):
    """创建定时 Agent 分析任务（委托 ScheduledTaskService.create_task）。

    Webhook Token / Secret 由服务端生成，**一律不回显**；返回值只留任务标识与状态。
    任务不持有 AS-BOT 与数据源：能力与可查范围每次执行按属主角色重解（服务层会剥除
    模型传入的内部键）。既定执行过程由服务端从**会话事实**派生，不收模型传值。

    固化前必须过可变量闸（`analysis_process.require_variables_confirmed_for_questions`）：
    把写死的绝对区间原样固化，等于让定时任务永远停在那一天（真机：报告
    1796641152202596 连续两版都写着"截至 11 月 17 日"）。闸拦下时**不创建任务**，
    把确认清单与作业细则一起回给模型。
    """
    from backend.modules.flow.services.scheduled_task_service import ScheduledTaskService
    from backend.core import analysis_process
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)

    name = str(args.get("name") or "").strip()
    cron = str(args.get("cron_expression") or "").strip()
    if not name:
        return _text({"error": "缺少任务名称"}, is_error=True)
    if not cron:
        return _text({"error": "缺少执行周期表达式 cron_expression"}, is_error=True)

    ws = int(ident.get("workspace_id") or 0)
    data = {
        "name": name,
        "description": str(args.get("description") or ""),
        "task_type": "agent",
        "cron_expression": cron,
        "timezone": str(args.get("timezone") or "Asia/Shanghai"),
        "is_active": 1,
    }
    # 任务配置只收问题清单与背景说明；SQL 列表/身份字段一律拒收（不开第二套取数调度）。
    config = args.get("task_config")
    if not isinstance(config, dict):
        return _text({"error": "task_config 必须是对象，至少包含 questions: [{title, question}]"}, is_error=True)
    data["task_config"] = {k: v for k, v in config.items()
                           if k in ("questions", "context", "site_code")}
    if not (data["task_config"].get("questions") or []):
        return _text({"error": "任务至少要有一个分析问题（questions）"}, is_error=True)
    # 既定执行过程：服务端从会话事实派生（不收模型传的 process —— 没事实依据的自述
    # 会变成反复执行的既定口径）。空过程不带，由服务层校验。
    process, process_note = _derive_process_from_conversation()
    # 可变量闸：过程里的写死区间 + 每个问题原文里的绝对日期都要先与人对齐。
    questions = data["task_config"].get("questions") or []
    q_texts = [str((q or {}).get("question") or "") if isinstance(q, dict) else str(q or "")
               for q in questions]
    try:
        process, q_texts, _var_notes = analysis_process.require_variables_confirmed_for_questions(
            process, q_texts, args.get("variables"))
    except analysis_process.VariablesUnconfirmed as exc:
        return _text(_freeze_need_confirm(exc.variables), is_error=True)
    except ValueError as exc:
        return _text({"error": f"可变量口径不合法：{exc}"}, is_error=True)
    # 改写后的问题原文写回任务配置（口径以属主确认为准；变更已留在 variables_note 里）
    for item, text in zip(questions, q_texts):
        if isinstance(item, dict):
            item["question"] = text
    if process:
        data["task_config"]["process"] = process

    try:
        task_id = ScheduledTaskService().create_task(
            data, owner_id=int(ident["user_id"]), workspace_id=ws)
    except (PermissionError, ValueError) as exc:
        return _text({"error": str(exc)}, is_error=True)
    except Exception:  # noqa: BLE001
        logger.exception("[function_tools] 创建调度任务失败")
        return _text({"error": "创建调度任务失败，详见服务端日志"}, is_error=True)

    note_text = str((process or {}).get("variables_note") or "").strip()
    # 成功也要送达作业细则：口径变更必须转述、哪些通道不可复跑都在里面；工具边界那份
    # 会被 content-writer 占走（见 _freeze_guide_block），不能指望它。已送达过则不重复。
    guide = _freeze_guide_block(
        "定时任务已创建。以上是「报告固化任务」的作业细则（方法文字，**不是查询结果**）；"
        "请按它把口径与本次变更如实转述给用户，不得静默改口径。")
    return _text({
        "created": True,
        "task_id": task_id,
        "name": name,
        "cron_expression": cron,
        "task_type": data["task_type"],
        # 固化事实必须让模型看得见（可诊断）：没固化就如实说没固化、为什么，
        # 不得宣称“已按刚才的分析过程编排”。
        "process_fixed": bool(process),
        **({"process_note": process_note} if process_note else {}),
        # 属主确认过的口径变更（时间换成相对窗口等）必须转述给用户，不得静默
        **({"variables_note": note_text} if note_text else {}),
        **({"guide": guide} if guide else {}),
        "note": "Webhook Token/Secret 由服务端生成并保存，不在 AI 可见范围内",
    })


# ═════════════════════════════════════════════════════════════════════════════
# 内容中心（资讯栏目）— 生成内容与管理内容
# ═════════════════════════════════════════════════════════════════════════════
#
# 授权口径（perm_link 的 A 维度，不另造第二套判断）：
#   * 六个动作全部挂 ``article:manage``（AI 级别 write）：能让 AI 代编的，就是能自己编的人；
#   * **发布 / 下架 / 审核不给 AI**：``article:publish`` 与 ``article:review`` 的
#     ``ai_access=none``（对外内容代表公司立场，必须有人负责）。被拒时如实说缺哪个码，
#     并指回「内容中心 → 内容管理」（审核与发布都在行上，旧「审核发布」页已并入），不得换工具绕过；
#   * **同步知识库语料不给 AI**：``kbdoc:write`` 的 ``ai_access=none``（改语料等于改 AI
#     自己的知识），需要时由人在内容管理页点「同步到知识库」。
# 标识口径（护栏 §7 + ui-resource-display §2）：入参与返回一律用**业务标识**
#   （slug / 栏目 key / 标签名）。条目 id、revision id、category_id 既不下发也不收 ——
#   让模型传它看不到的内部 id，只会换来猜值与被拒。

CONTENT_HIDDEN_KEYS = ("id", "category_id", "head_revision_id", "live_revision_id",
                       "source_ref", "cover_object_key")

# 这些字段不接受 AI 传值：发布态/编排态/身份字段都由页面动作与人决定（fail-loud 拒收，
# 不是"传了但忽略"——那会让模型以为已经发布成功了）。
# 版本策略与期次同属人的编排动作：给哪一期命名、“历史期次给不给读者看”都由人在内容中心
# 定（模型顺手传 latest_only 等于替读者做了“看不见历史”的决定，而且它自己发不了布）。
CONTENT_REJECTED_KEYS = frozenset({
    "id", "article_id", "category_id", "kb_id", "datasource_id", "workspace_id",
    "user_id", "created_by", "updated_by", "status", "state", "live",
    "published", "publish", "approved", "approve", "archived", "archive",
    "reviewed", "waive_review", "revision_id", "source_type",
    "versioning", "release", "release_label",
})


def _err(exc) -> str:
    """业务异常转可读文案（ContentError.detail 是给前端的那一份，原样递给模型）。"""
    return str(getattr(exc, "detail", "") or exc)


def _reject_forbidden_keys(args):
    hits = sorted({str(k).lower() for k in (args or {})} & CONTENT_REJECTED_KEYS)
    if hits:
        raise ValueError(
            "这些字段不接受 AI 传值：" + ", ".join(hits) +
            "。发布/下架/审核必须由人在「内容中心」操作（对应权限码未开放给 AI）；"
            "定位条目用 slug，栏目用 list_content_taxonomy 返回的 key。")


def _require_content_perm(label: str) -> None:
    """写动作直执行前的权限码把关（fail-closed，与策略注册同一口径的纵深）。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.core.perm_link import require_write_perm

    ctx = get_execution_context()
    require_write_perm(getattr(ctx, "user_id", 0) or 0,
                       getattr(ctx, "workspace_id", 0) or 0, "article:manage", label)


def _content_cat_keys() -> dict:
    """category_id → 栏目业务 key（AI 侧只认 key，不认 id）。"""
    from backend.modules.platform.services import content_service as cs
    return {int(c["id"]): str(c.get("key") or "") for c in cs.list_categories(include_inactive=True)}


def _content_out(a: dict, cat_keys: dict) -> dict:
    """内容条目的 AI 投影：剥内部 id，栏目补回业务 key。"""
    out = {k: v for k, v in (a or {}).items() if k not in CONTENT_HIDDEN_KEYS}
    key = cat_keys.get(int((a or {}).get("category_id") or 0), "")
    out["category"] = key
    if not key:
        out["category_hint"] = "该条目没有栏目（或栏目已不在名册里）：提交审核前必须选一个在用栏目"
    return out


def _content_payload(args, *, partial: bool = False) -> dict:
    """白名单收字段：只搬运内容本身的业务字段，其余一律不收。"""
    allowed = ("title", "slug", "summary", "body", "category", "tags", "kind",
               "link_url", "link_label", "refs", "pinned", "featured", "review_by",
               "change_note")
    payload = {k: args[k] for k in allowed if args.get(k) is not None}
    if not partial:
        if not str(payload.get("title") or "").strip():
            raise ValueError("缺少标题 title")
        if not str(payload.get("body") or "").strip():
            raise ValueError("缺少正文 body（站内正文形态必须有内容；外链条目请传 kind=link 与 link_url）")
    return payload


def _resolve_content_id(cs, slug: str) -> int:
    """slug → 条目 id（服务端解析，内部 id 不进 LLM 视野）。"""
    text = str(slug or "").strip()
    if not text:
        raise ValueError("缺少 slug（条目业务标识，可从 list_content_articles 取得）")
    return int(cs.get_article(slug=text, can_edit=True, revision="head")["id"])


def _list_content_articles(args):
    """内容清单（安全视图）：业务字段 + 同步状态，不含内部 id。"""
    from backend.modules.platform.services import content_service as cs
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    try:
        size = max(1, min(int(args.get("limit") or 20), 50))
    except (TypeError, ValueError):
        return _text({"error": "limit 必须是整数"}, is_error=True)
    offset = _offset(args)
    if offset % size:
        # 服务层按页取数：不对齐的 offset 会拿到「偏了的另一页」，宁可拒收也不给错窗口。
        return _text({"error": f"offset={offset} 不是 limit={size} 的整数倍：内容清单按页取数，"
                               "请直接用上一次返回的 next_offset 翻页"}, is_error=True)
    try:
        data = cs.list_articles(category=str(args.get("category") or ""),
                                kind=str(args.get("kind") or ""),
                                tag=str(args.get("tag") or ""),
                                q=str(args.get("q") or ""),
                                status=str(args.get("status") or "all"),
                                page=offset // size + 1, page_size=size)
    except cs.ContentError as e:
        return _text({"error": _err(e)}, is_error=True)
    keys = _content_cat_keys()
    return _text({"articles": [_content_out(a, keys) for a in data["items"]],
                  **_page_meta(data["items"], data["total"], size, offset),
                  "note": "定位条目请用 slug；正文要看得用 get_content_article。"
                          "发布/下架/审核不在 AI 可调用范围内，需由人在内容中心操作。"
                          + _PAGE_NOTE})


def _get_content_article(args):
    """单篇详情（含工作稿正文）+ 门禁预检结果，让模型知道还差什么才能提交。"""
    from backend.modules.platform.services import content_service as cs
    if not _identity():
        # revision=head 走的是 can_edit 通道（拿得到未发布工作稿），身份不明就不给
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    try:
        art = cs.get_article(slug=str(args.get("slug") or ""), can_edit=True,
                             revision=str(args.get("revision") or "head"))
    except cs.ContentError as e:
        return _text({"error": _err(e)}, is_error=True)
    keys = _content_cat_keys()
    out = _content_out(art, keys)
    body = str(art.get("body") or "")
    hard, warns = cs.gate_article(art, body)
    out["gate_hard"] = hard
    out["gate_warnings"] = warns
    out["note"] = ("body 是工作稿（head），已发布版本可能与它不同（看 is_live / has_pending_change）。"
                   "revision=head 取工作稿、live 取线上版；gate_hard 非空时提交审核会被拒。")
    return _text(out)


def _list_content_taxonomy(args):
    """栏目与标签名册：写作前先取合法取值，避免模型编造栏目名/标签。"""
    from backend.modules.platform.services import content_service as cs
    include = bool(args.get("include_inactive"))
    try:
        cats = [{"key": c.get("key"), "label": c.get("label"),
                 "description": c.get("description") or "", "is_active": c.get("is_active"),
                 "article_count": c.get("count")}
                for c in cs.list_categories(include_inactive=include)]
        tags = [{"name": t.get("tag"), "is_active": t.get("is_active"),
                 "published_count": t.get("count")} for t in cs.list_tags(include_inactive=include)]
    except cs.ContentError as e:
        return _text({"error": _err(e)}, is_error=True)
    return _text({"categories": cats, "tags": tags,
                  "note": "写内容时 category 只能取这里的 key（不要编造栏目名），tags 取 name。"
                          "栏目/标签的增删改属编排配置，请由人在「内容中心 → 栏目与标签」做。"})


def _create_content_draft(args):
    """新建内容草稿（只落 draft，永不发布）。"""
    from backend.modules.platform.services import content_service as cs
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    try:
        _reject_forbidden_keys(args)
        _require_content_perm("创建内容草稿")
        leaks = cs.body_leak_labels(str(args.get("body") or ""))
        if leaks:
            raise ValueError("正文含内部标识：" + "；".join(leaks) +
                             "。对外内容不得出现数据源/主机/连接串/生成 SQL/报错栈，"
                             "请改成业务名称后重写")
        payload = _content_payload(args)
        art = cs.create_article(payload, str(ident["username"]))
    except (PermissionError, ValueError, cs.ContentError) as e:
        return _text({"error": _err(e)}, is_error=True)
    keys = _content_cat_keys()
    hard, warns = cs.gate_article(art, str(art.get("body") or ""))
    return _text({"article": _content_out(art, keys), "gate_hard": hard, "gate_warnings": warns,
                  "note": "已存为草稿（draft），门户看不到。要上线请：修完 gate_hard → "
                          "submit_content_review 提交审核 → 由审核人/发布人在内容中心发布"
                          "（发布不开放 AI）。"})


def _update_content_draft(args):
    """改草稿或改已发布内容（改动只落工作稿，线上版不动）。"""
    from backend.modules.platform.services import content_service as cs
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    try:
        _reject_forbidden_keys(args)
        _require_content_perm("编辑内容草稿")
        leaks = cs.body_leak_labels(str(args.get("body") or ""))
        if leaks:
            raise ValueError("正文含内部标识：" + "；".join(leaks) + "，请改成业务名称后重写")
        if args.get("expected_version") is None:
            raise ValueError("缺少 expected_version（乐观锁）：请先 get_content_article 取回当前 version 再改，"
                             "避免覆盖别人的编辑")
        aid = _resolve_content_id(cs, str(args.get("slug") or ""))
        art = cs.update_article(aid, _content_payload(args, partial=True), str(ident["username"]),
                                expected_version=int(args["expected_version"]))
    except (PermissionError, ValueError, cs.ContentError) as e:
        return _text({"error": _err(e)}, is_error=True)
    keys = _content_cat_keys()
    hard, warns = cs.gate_article(art, str(art.get("body") or ""))
    return _text({"article": _content_out(art, keys), "gate_hard": hard, "gate_warnings": warns,
                  "note": "改动只落工作稿：已发布内容改完后线上仍是旧版，需重新提交审核并发布才生效。"})


def _submit_content_review(args):
    """提交审核（不发布）：门禁硬阻断会把逐条原因原样回传。"""
    from backend.modules.platform.services import content_service as cs
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    try:
        _reject_forbidden_keys(args)
        _require_content_perm("提交内容审核")
        aid = _resolve_content_id(cs, str(args.get("slug") or ""))
        out = cs.submit_review(aid, str(ident["username"]), channel="ai")
    except (PermissionError, ValueError, cs.ContentError) as e:
        return _text({"error": _err(e)}, is_error=True)
    return _text({**out,
                  "note": "已进入待审队列，但尚未发布：审核与发布是人的动作（article:review / "
                          "article:publish 未开放 AI 调用），请在「内容中心 → 内容管理」处理。"})


#: 提议类工具禁收的内部标识键（LLM 拿不到这些 id，只能猜；security-guardrails §7）
_PROPOSAL_REJECTED_KEYS = {"id", "kb_id", "source_id", "doc_id", "model_id",
                           "object_id", "datasource_id", "workspace_id", "user_id",
                           "scenario_id", "applied_ref"}


def _create_knowledge_proposal(args):
    """提交一条知识更新**提议**（只入进化中心待审队列，不直写任何资产）。

    为什么不让 AI 直接改：知识库语料写入是 `kbdoc:write` 且 `ai_access=none`
    （改语料等于改 AI 自己的知识，必须人负责）；本体改动要走两段式发布。
    所以这里的可写边界就是“把话记下来 + 说清为什么”，落库由人在进化中心确认。
    """
    from backend.modules.catalog.services import knowledge_update_service as kus
    from backend.core.perm_link import require_write_perm
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    ctx = get_execution_context()
    rejected = sorted({str(k).lower() for k in (args or {})} & _PROPOSAL_REJECTED_KEYS)
    if rejected:
        return _text({"error": "这些字段不接受传入：" + ", ".join(rejected) + "。"
                               "目标只用业务名（target_hint：知识库名/文档标题/场景标题/对象业务名），"
                               "具体落到哪一行由人在进化中心用选择框确认"}, is_error=True)
    try:
        require_write_perm(int(ctx.user_id or 0), int(ctx.workspace_id or 0),
                           "knowledge:manage", "提交知识更新提议")
        out = kus.create_proposal(
            source="chat",
            target_type=str(args.get("target_type") or ""),
            title=str(args.get("title") or ""),
            content=str(args.get("content") or ""),
            rationale=str(args.get("rationale") or ""),
            target_hint=str(args.get("target_hint") or ""),
            datasource_name=str(args.get("datasource") or ""),
            origin_conversation_id=int((ctx.extra or {}).get("conversation_id") or 0),
            origin_message_uuid=str((ctx.extra or {}).get("message_uuid") or ""))
    except (PermissionError, ValueError) as e:
        return _text({"error": _err(e)}, is_error=True)
    return _text({"submitted": True, "status": out.get("status"),
                  "target_type": args.get("target_type"),
                  "title": str(args.get("title") or ""),
                  "queue": "进化中心 → 知识更新（待人工确认）",
                  "note": "已入待审队列，当前没有修改任何本体/知识库/场景。"
                          "请在「进化中心 → 知识更新」逐条确认后再落库；"
                          "不要向用户声称已经改好了。"})


# ── 分析场景（quick_path）维护：Studio 与外部 MCP 共用同一条产品入口 ──────────
#
# 为什么不另写一套 service：`backend/modules/mind/api/scenes.py` 是分析场景的唯一写入口
# （属主服务端注入、可见范围归档、主体门 `_assert_subjects`、模板门 `_assert_template`、
# 缓存失效 `_invalidate` 全在那里）。AI 侧直接调端点函数 = 同一条校验链；另写一份必然
# 与页面漂移（product-capability-first §1/§3）。
#
# 权限码沿用已在册的两条（`adh_perm_registry` 里 label 就是「查看分析场景」/「编辑分析场景」，
# menu_key=`data:scenario`，manage 已标 ai_access=write）：读用 `knowledge:read`，
# 写用 `knowledge:manage` 并在执行期 `require_write_perm` 再裁一道。不新增码、不动菜单。
#
# 定位一律按场景标题（业务名）：雪花 id 不跨给 LLM（ui-resource-display / 护栏 §7），
# 同名不猜——回候选让人先重命名（宁缺勿错，与 `binding_resolver` 同口径）。

_SCENARIO_REJECTED_KEYS = frozenset({"datasource_id", "workspace_id", "owner_id",
                                     "scenario_id", "object_key", "subjects_key", "id"})


def _scenario_view(row: dict, *, with_content: bool = False) -> dict:
    """场景行 → AI 可读视图（只给业务名与形状，不给物理信息）。

    `related_tables` 存的是物理表名（历史字段），护栏 §7 禁止外泄 → 不下发，但留
    `has_legacy_related_tables` 告知“有但没下发”（不静默改口径）。
    """
    from backend.core import scenario_access

    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    triggers = list(meta.get("triggers") or [])
    vis = str(row.get("visibility") or "private")
    out = {
        "title": str(row.get("title") or ""),
        "scenario": str(meta.get("scenario") or row.get("scenario") or ""),
        "triggers": triggers[:20],
        "trigger_total": len(triggers),
        "report_template": str(meta.get("report_template") or ""),
        "subjects": [str(s) for s in (row.get("subject_names") or [])][:12],
        "subject_all": bool(row.get("subject_all") or meta.get("subject_all")),
        "visibility": vis,
        "visibility_label": scenario_access.VISIBILITY_LABELS.get(vis, vis),
        "is_active": bool(row.get("is_active")),
        "priority": int(row.get("priority") or 0),
        "usage_count": int(row.get("usage_count") or 0),
        "owner": str(row.get("owner_name") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "content_chars": len(str(row.get("content") or "")),
        "can_edit": bool(row.get("can_edit")),
    }
    if row.get("related_tables"):
        out["has_legacy_related_tables"] = True
    if row.get("visible_to_me") is False:
        out["visible_to_me"] = False
        out["visibility_note"] = str(row.get("visibility_note") or "")
    if with_content:
        out["content"] = str(row.get("content") or "")
    return out


def _resolve_scenario(user: dict, title: str) -> tuple[dict | None, str]:
    """按标题在「本人可编辑」集合里定位场景：回 ``(行, 原因)``。

    走 `list_scenarios` 的同一条可见性谓词（不在这里重写 SQL），再按 `can_edit`
    收可编辑集（属主或持 knowledge:manage）。命中 0/多条都不猜。
    """
    from backend.modules.mind.api import scenes

    want = str(title or "").strip()
    if not want:
        return None, "缺少 title（分析场景的业务名称）"
    out = scenes.list_scenarios(q=want, scope="all", subject_key="", is_active=None,
                                owner_id=None, sort="updated_at", page=1, size=100, user=user)
    exact = [r for r in (out.get("items") or []) if str(r.get("title") or "").strip() == want]
    if not exact:
        near = [str(r.get("title") or "") for r in (out.get("items") or [])][:8]
        return None, (f"没找到名为「{want}」的分析场景（当前身份可见范围内）"
                      + (f"；相近的有：{'、'.join(near)}" if near else "")
                      + "。先用 list_analysis_scenarios 看清单，不得自行新建同名场景代替。")
    editable = [r for r in exact if r.get("can_edit")]
    if not editable:
        return None, f"「{want}」不是本人创建且当前角色无编辑分析场景的权限，不得代改"
    if len(editable) > 1:
        owners = "、".join(f"{want}（{r.get('owner_name') or '未署名'}）" for r in editable)
        return None, f"同名场景有多个，无法定位改哪一条：{owners}。请先重命名再操作"
    return editable[0], ""


def _scenario_subject_keys(user: dict, names) -> tuple[list[str], str]:
    """主体**业务名** → object_key（只在本人可绑集合内解析）。返回 ``(keys, 错误)``。

    不猜：未命中回可绑定清单（前 15 个）；一名撞多对象也回候选。模型拿不到 object_key
    当入参（护栏 §7），但能在返回里看到已绑主体的业务名。
    """
    from backend.modules.mind.api import scenes

    wanted = [str(n or "").strip() for n in (names or []) if str(n or "").strip()]
    if not wanted:
        return [], ""
    items = (scenes.list_scenario_subjects(user=user) or {}).get("items") or []
    by_name: dict[str, list[str]] = {}
    by_key: dict[str, str] = {}
    for it in items:
        nm = str(it.get("name") or "").strip()
        key = str(it.get("key") or "").strip()
        if not key:
            continue
        if nm:
            by_name.setdefault(nm, []).append(key)
        by_key.setdefault(key.lower(), key)
    out: list[str] = []
    unknown: list[str] = []
    ambiguous: list[str] = []
    for nm in wanted:
        hit = by_name.get(nm)
        if len(hit or []) == 1:
            out.append(hit[0])
            continue
        if len(hit or []) > 1:
            ambiguous.append(nm)
            continue
        direct = by_key.get(nm.lower())
        if direct:
            out.append(direct)
            continue
        unknown.append(nm)
    if unknown or ambiguous:
        bag = "、".join(sorted({str(i.get("name") or i.get("key")) for i in items})[:15])
        parts = []
        if unknown:
            parts.append("不认识的主体业务名：" + "、".join(unknown))
        if ambiguous:
            parts.append("主体名撞多个对象（需先消歧）：" + "、".join(ambiguous))
        return [], ("; ".join(parts) + f"。可绑定主体（前 15 个）：{bag or '当前身份无可绑定主体'}"
                    + "——只绑自己看得见的主体，不得猜对象名。")
    return sorted(set(out)), ""


def _scenario_write_guard(args, label: str) -> tuple[dict | None, dict | None]:
    """写动作共用的前置：可信身份 + 执行期权限码 + 拒绝内部 id 字段。

    返回 ``(ident, 错误信封)``，两者只一个非空。权限读不到时 `require_write_perm`
    自己抛 PermissionError → 转可读错因（fail-closed，不降级）。
    """
    from backend.core.perm_link import require_write_perm
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ident = _identity()
    if not ident:
        return None, _text({"error": "无法确认调用者身份（分析场景维护需可信身份，属主服务端注入）"},
                           is_error=True)
    rejected = sorted({str(k).lower() for k in (args or {})} & _SCENARIO_REJECTED_KEYS)
    if rejected:
        return None, _text({"error": "这些字段不接受传入：" + ", ".join(rejected)
                            + "。分析场景按**标题**定位，主体用**业务名**；"
                              "工作空间/数据源/属主一律服务端派生。"}, is_error=True)
    ctx = get_execution_context()
    try:
        require_write_perm(int((ctx.user_id if ctx else 0) or 0),
                           int((ctx.workspace_id if ctx else 0) or 0),
                           "knowledge:manage", label)
    except PermissionError as exc:
        return None, _text({"error": _err(exc)}, is_error=True)
    return ident, None


def _scenario_content_check(text: str) -> dict | None:
    """场景正文会进后续每一轮的提示词 → 基础设施信息/凭据必须拒写（不是静默截删）。"""
    from backend.modules.mind.execution import outbound_guard

    hits = outbound_guard.find_sensitive_hits(text or "")
    if not hits:
        return None
    return _text({"error": "分析场景正文含不应进提示词的基础设施信息（命中: "
                    + ", ".join(hits) + "）。请改成业务名称表述（对象/指标/维度用业务名，"
                      "物理表与字段由平台自己解析），不得写 SQL、表名、账号或地址。"},
                  is_error=True)


def _list_analysis_scenarios(args):
    """分析场景清单（只读）：按当前身份的可见范围与分页，不返正文全文。"""
    from backend.modules.mind.api import scenes

    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    try:
        size = _limit(args, default=20, cap=50)
        page = max(1, int(args.get("page") or 1))
        raw_active = args.get("is_active")
        is_active = None if raw_active in (None, "") else (1 if int(raw_active) else 0)
        out = scenes.list_scenarios(
            q=str(args.get("keyword") or ""), scope=str(args.get("scope") or "all"),
            subject_key="", is_active=is_active, owner_id=None,
            sort=str(args.get("sort") or "updated_at"), page=page, size=size, user=ident)
    except Exception as exc:  # noqa: BLE001 — 参数非法（400/422）也要可读回传
        return _text({"error": _err(exc)}, is_error=True)
    items = [_scenario_view(r) for r in (out.get("items") or [])]
    total = int(out.get("total") or 0)
    return _text({"scenarios": items, "total": total, "page": int(out.get("page") or 1),
                  "size": size, "truncated": total > page * size,
                  "next_page": (page + 1) if total > page * size else None,
                  "note": "只列当前身份可见的场景（归属可见性已下推 SQL，total 是真总数）。"
                          "要全文用 get_analysis_scenario；要维护需「编辑分析场景」权限。"})


def _get_analysis_scenario(args):
    """取单个分析场景全文（含触发词与绑定主体业务名）。"""
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    try:
        row, reason = _resolve_scenario(ident, str(args.get("title") or ""))
    except Exception as exc:  # noqa: BLE001
        return _text({"error": _err(exc)}, is_error=True)
    if not row:
        return _text({"error": reason or "缺少 title（分析场景的业务名称）",
                      "hint": "用 list_analysis_scenarios 看清单"}, is_error=True)
    return _text({"scenario": _scenario_view(row, with_content=True)})


def _list_analysis_scenario_options(args):
    """维护前的候选清单：可绑主体业务名 / 可绑报告模板业务名 / 分析域。

    为什么要单独一个只读动作：写动作要求名称真实存在（主体名、模板名），没有候选清单
    就只能让模型猜名字或去页面翻（ui-resource-display §2：选择框而非手输）。
    """
    from backend.core import scenario_access
    from backend.modules.mind.api import scenes

    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    tpl_note = ""
    try:
        subjects = scenes.list_scenario_subjects(user=ident) or {}
        try:
            templates = (scenes.list_scenario_report_templates(user=ident) or {}).get("items") or []
        except Exception as tpl_exc:  # noqa: BLE001 — 模板面不可用不影响主体候选，但要如实标注
            templates = []
            tpl_note = f"报告模板候选不可用: {_err(tpl_exc)}"
    except Exception as exc:  # noqa: BLE001
        return _text({"error": _err(exc)}, is_error=True)
    items = subjects.get("items") or []
    out = {"subjects": [{"name": str(i.get("name") or ""),
                         "model_name": str(i.get("model_name") or "")} for i in items][:200],
           "subject_total": len(items),
           "can_bind_unscoped": bool(subjects.get("can_use_subject_all")),
           "report_templates": [str(t.get("name")) for t in templates if t.get("usable")],
           "domains": scenario_access.all_domains(),
           "note": "写场景时 subjects 与 report_template 只能从上面的名字里选（原样复制）；"
                   "分析域只是检索收窄维度，不是场景字段。"}
    if tpl_note:
        out["templates_note"] = tpl_note
    return _text(out)


def _create_analysis_scenario(args):
    """新建分析场景（写）：走页面同一个写入口，属主与可见范围服务端派生。"""
    from backend.modules.mind.api import scenes

    ident, denied = _scenario_write_guard(args, "新建分析场景")
    if denied:
        return denied
    title = str(args.get("title") or "").strip()
    content = str(args.get("content") or "")
    if not title:
        return _text({"error": "缺少 title（场景的业务名称，要能让人认出它管哪块分析）"}, is_error=True)
    if not content.strip():
        return _text({"error": "缺少 content（查询方案说明）：没正文的场景永不命中与注入，等于白建"},
                     is_error=True)
    bad = _scenario_content_check(content)
    if bad:
        return bad
    keys, subj_err = _scenario_subject_keys(ident, args.get("subjects") or [])
    if subj_err:
        return _text({"error": subj_err}, is_error=True)
    meta: dict = {"triggers": [str(t).strip() for t in (args.get("triggers") or []) if str(t).strip()]}
    if str(args.get("scenario") or "").strip():
        meta["scenario"] = str(args.get("scenario")).strip()
    if keys:
        meta["subjects"] = keys
    if bool(args.get("subject_all")):
        meta["subject_all"] = True
    if str(args.get("report_template") or "").strip():
        meta["report_template"] = str(args.get("report_template")).strip()
    raw_active = args.get("is_active")
    try:
        out = scenes.create_scenario(body=scenes.ScenarioCreate(
            title=title, content=content, metadata=meta,
            priority=int(args.get("priority") or 0),
            is_active=1 if raw_active in (None, "") else int(bool(int(raw_active))),
            visibility=(str(args.get("visibility")).strip().lower() if args.get("visibility") else None),
            workspace_id=int(ident.get("workspace_id") or 0), datasource_id=0), user=ident)
    except Exception as exc:  # noqa: BLE001 — 主体/模板/形状校验失败都回可读原因
        return _text({"error": _err(exc)}, is_error=True)
    return _text({"created": True, "title": title, "visibility": out.get("visibility"),
                  "bound_subjects": [str(s) for s in keys],
                  "note": "已落库并失效缓存（最多 60s 内全进程生效）。未绑主体且未勾「不限主体」的"
                          "场景对所有人生效不可见（fail-closed），请同时传 subjects。"})


def _update_analysis_scenario(args):
    """改分析场景（写）：按标题定位，metadata 是**合并**不是覆盖。"""
    from backend.modules.mind.api import scenes

    ident, denied = _scenario_write_guard(args, "修改分析场景")
    if denied:
        return denied
    title = str(args.get("title") or "").strip()
    try:
        row, reason = _resolve_scenario(ident, title)
    except Exception as exc:  # noqa: BLE001
        return _text({"error": _err(exc)}, is_error=True)
    if not row:
        return _text({"error": reason}, is_error=True)
    new_title = str(args.get("new_title") or "").strip()
    content = args.get("content")
    if isinstance(content, str) and not content.strip():
        return _text({"error": "content 传了空串：清空正文会让场景不再命中。"
                              "要停用它请用 toggle_analysis_scenario。"}, is_error=True)
    if isinstance(content, str):
        bad = _scenario_content_check(content)
        if bad:
            return bad
    meta = dict(row.get("metadata") or {}) if isinstance(row.get("metadata"), dict) else {}
    touched = False
    if args.get("triggers") is not None:
        meta["triggers"] = [str(t).strip() for t in (args.get("triggers") or []) if str(t).strip()]
        touched = True
    if args.get("scenario") is not None:
        meta["scenario"] = str(args.get("scenario") or "").strip()
        touched = True
    if args.get("subjects") is not None:
        keys, subj_err = _scenario_subject_keys(ident, args.get("subjects") or [])
        if subj_err:
            return _text({"error": subj_err}, is_error=True)
        if keys:
            meta["subjects"] = keys
        else:
            meta.pop("subjects", None)
        touched = True
    if args.get("report_template") is not None:
        tpl = str(args.get("report_template") or "").strip()
        if tpl:
            meta["report_template"] = tpl
        else:
            meta.pop("report_template", None)
        touched = True
    if args.get("subject_all") is not None:
        meta["subject_all"] = bool(args.get("subject_all"))
        touched = True
    body = scenes.ScenarioUpdate(
        title=new_title or None, content=content,
        metadata=meta if touched else None,
        priority=args.get("priority"), visibility=args.get("visibility"),
        is_active=args.get("is_active"))
    changed = [k for k, v in (("title", new_title), ("content", content),
                              ("triggers", args.get("triggers")), ("scenario", args.get("scenario")),
                              ("subjects", args.get("subjects")),
                              ("report_template", args.get("report_template")),
                              ("visibility", args.get("visibility")),
                              ("is_active", args.get("is_active")),
                              ("subject_all", args.get("subject_all"))) if v is not None]
    if not changed and body.priority is None and body.is_active is None:
        return _text({"error": "没有要改的字段（至少传 content/triggers/subjects/scenario/"
                              "report_template/visibility/new_title 中的一个）"}, is_error=True)
    try:
        scenes.update_scenario(item_id=int(row["id"]), body=body, user=ident)
    except Exception as exc:  # noqa: BLE001
        return _text({"error": _err(exc)}, is_error=True)
    return _text({"updated": True, "title": new_title or title, "changed": changed,
                  "note": "没传的字段保持原值（metadata 是合并不是覆盖）。"})


def _delete_analysis_scenario(args):
    """删除分析场景（写）：不可逆，必须显式 confirm。"""
    from backend.modules.mind.api import scenes

    ident, denied = _scenario_write_guard(args, "删除分析场景")
    if denied:
        return denied
    if not bool(args.get("confirm")):
        return _text({"error": "删除不可逆：请传 confirm=true（先向用户复述要删哪个场景再执行）"},
                     is_error=True)
    try:
        row, reason = _resolve_scenario(ident, str(args.get("title") or ""))
    except Exception as exc:  # noqa: BLE001
        return _text({"error": _err(exc)}, is_error=True)
    if not row:
        return _text({"error": reason}, is_error=True)
    try:
        scenes.delete_scenario(item_id=int(row["id"]), user=ident)
    except Exception as exc:  # noqa: BLE001
        return _text({"error": _err(exc)}, is_error=True)
    return _text({"deleted": True, "title": str(row.get("title") or ""),
                  "note": "已删除（不可恢复；想保留配置只是不再命中，应该用停用）。"})


# ═════════════════════════════════════════════════════════════════════════════
# 技能（SKILL.md）维护 —— 与技能管理页同源走 skill_loader 服务层，码 skill:read / skill:manage
# ═════════════════════════════════════════════════════════════════════════════

_SKILL_EDITABLE_TEXT_FIELDS = ("display_name", "description", "category", "body")


def _skill_triggers(cfg: dict) -> list[str]:
    raw = (cfg or {}).get("triggers") or []
    if isinstance(raw, str):
        return [t.strip() for t in raw.split(",") if t.strip()]
    return [str(t) for t in raw] if isinstance(raw, list) else []


def _skill_control_args(args: dict) -> dict:
    """提取显式传入的装载控制键（None 视为未提供；清除请传空串或空数组）。"""
    from backend.modules.mind.config import skill_loader

    return {k: args[k] for k in skill_loader.SKILL_CONTROL_KEYS
            if k in args and args.get(k) is not None}


def _skill_write_guard(label: str) -> tuple[dict | None, dict | None]:
    """技能写动作前置：可信身份 + 执行期 `skill:manage` 权限码（fail-closed）。"""
    from backend.core.perm_link import require_write_perm
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ident = _identity()
    ctx = get_execution_context()
    if not ident or ctx is None:
        return None, _text({"error": "无法确认调用者身份（技能维护需可信身份，身份由服务端注入）"},
                           is_error=True)
    try:
        require_write_perm(int(ctx.user_id or 0), int(ctx.workspace_id or 0),
                           "skill:manage", label)
    except PermissionError as exc:
        return None, _text({"error": _err(exc)}, is_error=True)
    return ident, None


def _skill_audit(action: str, name: str, detail: str, actor: dict | None) -> None:
    """技能变更审计（旁路 best-effort：失败只记服务端日志，不影响主链路）。"""
    try:
        from backend.common.auth import log_audit

        log_audit(int((actor or {}).get("user_id") or 0),
                  str((actor or {}).get("username") or ""),
                  action, target_type="skill", target_id=0,
                  detail=detail, module="mind")
    except Exception as exc:  # noqa: BLE001 — 审计是旁路
        logger.warning("[skills] 审计写入失败（不影响技能保存）: %s", exc)


def _skill_guard_precheck(label: str, *texts: str) -> str:
    """下发前自检：命中出站守卫时给出可修正指引（不直接撞通用拒发文案）。"""
    from backend.modules.mind.execution import outbound_guard

    hits = sorted({h for t in texts for h in outbound_guard.find_sensitive_hits(t or "")})
    if not hits:
        return ""
    return (f"{label}含出站守卫禁发形态（命中: {', '.join(hits)}），无法原样下发给模型。"
            "请先用 update_skill 改写 body/description 或对应参考文件，去掉带库表名的 SQL 示例、"
            "连接串或 password/token 赋值后再读取。")


def _list_skills(args):
    """技能清单（只读，不含正文）：供外部工作台与 Chat 查有哪些技能、按名取全文。"""
    from backend.modules.mind.config import skill_loader

    if not _identity():
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    category = str(args.get("category") or "").strip()
    keyword = str(args.get("keyword") or "").strip().lower()
    try:
        rows = skill_loader.list_skills(category=category or None)
    except Exception as exc:  # noqa: BLE001
        return _text({"error": _err(exc)}, is_error=True)
    items = []
    for s in rows or []:
        cfg = s.get("skill_config") or {}
        triggers = _skill_triggers(cfg)
        intent = str(cfg.get("intent") or "")
        if keyword:
            hay = " ".join([str(s.get("name") or ""), str(s.get("display_name") or ""),
                            str(s.get("description") or ""), intent, " ".join(triggers)]).lower()
            if keyword not in hay:
                continue
        items.append({
            "name": s.get("name"),
            "display_name": s.get("display_name"),
            "description": s.get("description"),
            "category": s.get("category"),
            "is_builtin": bool(s.get("is_builtin")),
            "intent": intent,
            "triggers": triggers,
            "ref_keys": [r["key"] for r in (s.get("refs") or [])],
        })
    limit = _limit(args, default=50, cap=100)
    offset = _offset(args)
    page = items[offset:offset + limit]
    bad = _skill_guard_precheck("技能元数据", *(str(p.get("description") or "") for p in page),
                                *(str(p.get("intent") or "") for p in page))
    if bad:
        return _text({"error": bad}, is_error=True)
    return _text({
        "skills": page, **_page_meta(page, len(items), limit, offset),
        "note": "只列元数据不列正文；看全文与参考文件清单用 get_skill（传 ref_key 读指定参考文件正文）。"
                "新建/修改用 create_skill / update_skill（需 skill:manage 且角色开放写级）；"
                "新建后须到 AS-BOT 配置给目标助手勾选才会注入该助手的会话。",
    })


def _get_skill(args):
    """取单个技能全文与装载配置；传 ref_key 时改取该参考文件正文。"""
    from backend.modules.mind.config import skill_loader

    if not _identity():
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    name = str(args.get("name") or "").strip()
    if not name or not skill_loader.skill_exists(name):
        return _text({"error": f"技能「{name}」不存在", "hint": "先用 list_skills 查看现有技能名"},
                     is_error=True)
    skill = skill_loader.load_skill(name) or {}
    ref_key = str(args.get("ref_key") or "").strip()
    refs = skill.get("refs") or []
    if ref_key:
        match = next((r for r in refs if r.get("key") == ref_key), None)
        if not match:
            return _text({"error": f"技能「{name}」下没有参考键 ref_key={ref_key!r}",
                          "available_ref_keys": [r.get("key") for r in refs]}, is_error=True)
        content = skill_loader.read_skill_ref(name, str(match.get("file") or ""))
        if content is None:
            return _text({"error": f"参考文件读取失败或不存在（key={ref_key}）：该引用当前不可读，"
                                   "可用 update_skill 修正 refs 或补齐参考文件"}, is_error=True)
        bad = _skill_guard_precheck(f"技能 {name} 参考文件 {ref_key}", content)
        if bad:
            return _text({"error": bad}, is_error=True)
        return _text({"name": name, "ref_key": ref_key, "when": match.get("when") or "",
                      "content": content})
    body = str(skill.get("system_prompt") or "")
    description = str(skill.get("description") or "")
    bad = _skill_guard_precheck(f"技能 {name}", body, description)
    if bad:
        return _text({"error": bad}, is_error=True)
    cfg = skill.get("skill_config") or {}
    control = {k: cfg[k] for k in skill_loader.SKILL_CONTROL_KEYS
               if k != "refs" and k in cfg and cfg[k] not in (None, "", [])}
    control["refs"] = refs
    versions = [{"version": v["version"], "size": v["size"]}
                for v in skill_loader.list_skill_versions(name)]
    return _text({
        "name": name, "display_name": skill.get("display_name"),
        "description": description, "category": skill.get("category"),
        "is_builtin": bool(skill.get("is_builtin")), "body": body,
        "control": control, "versions": versions,
        "note": "update_skill 只改显式传入的字段；refs 里的 file 需真实存在（新文件用 ref_files 同次写入）。"
                "参考文件正文用本工具传 ref_key 单独读取。",
    })


def _create_skill(args):
    """新建自定义技能（SKILL.md + 可选参考文件），直写生效并立即可被 AS-BOT 挂载。"""
    from backend.modules.mind.config import skill_loader

    ident, denied = _skill_write_guard("新建技能")
    if denied:
        return denied
    name = str(args.get("name") or "").strip()
    if skill_loader.skill_exists(name):
        return _text({"error": f"技能「{name}」已存在：修改请用 update_skill（若只是想复制后改，"
                               "请换一个未占用的 name）"}, is_error=True)
    try:
        saved = skill_loader.upsert_skill_document(
            name,
            display_name=args.get("display_name"), description=args.get("description"),
            category=args.get("category") or "custom", body=args.get("body"),
            control_meta=_skill_control_args(args), ref_files=args.get("ref_files"),
            custom=True, allow_builtin=False)
    except (ValueError, PermissionError) as exc:
        return _text({"error": _err(exc)}, is_error=True)
    _skill_audit("skill.create", name, f"新建技能 {name}（custom）", ident)
    return _text({
        "created": True,
        "skill": {k: v for k, v in saved.items() if k != "versions"},
        "note": ("技能文件已落盘并清缓存（60s TTL 内全端可读）。注意：技能需被目标 AS-BOT 的 skills 绑定"
                 "后才会注入它的会话——请到「AI 助手（AS-BOT）配置」为该助手勾选此技能；"
                 "AS-BOT 绑定不对 AI 开放（asbot:manage 涉密硬上界），本工具不会替你改绑定。"),
    })


def _update_skill(args):
    """修改既有技能：只改显式传入字段；内置技能保留内置标识并先快照旧版。"""
    from backend.modules.mind.config import skill_loader

    ident, denied = _skill_write_guard("修改技能")
    if denied:
        return denied
    name = str(args.get("name") or "").strip()
    if not name or not skill_loader.skill_exists(name):
        return _text({"error": f"技能「{name}」不存在，不能更新；新建请用 create_skill"},
                     is_error=True)
    text_kwargs = {k: args[k] for k in _SKILL_EDITABLE_TEXT_FIELDS
                   if k in args and args.get(k) is not None}
    control_meta = _skill_control_args(args)
    ref_files = args.get("ref_files")
    if ref_files is not None and not isinstance(ref_files, dict):
        return _text({"error": "ref_files 必须是对象映射（{\"references/x.md\": \"内容\"}）"},
                     is_error=True)
    if not text_kwargs and not control_meta and not ref_files:
        return _text({"error": "没有要改的字段：请传 body / display_name / description / category、"
                               "装载控制键或 ref_files 中至少一项（技能名不支持直接改）"},
                     is_error=True)
    existing = skill_loader.load_skill(name) or {}
    is_builtin = bool(existing.get("is_builtin"))
    try:
        saved = skill_loader.upsert_skill_document(
            name, **text_kwargs, control_meta=control_meta, ref_files=ref_files,
            custom=not is_builtin, allow_builtin=True)
    except (ValueError, PermissionError) as exc:
        return _text({"error": _err(exc)}, is_error=True)
    changed_keys = sorted(list(text_kwargs) + list(control_meta)
                          + [f"ref_files:{k}" for k in (ref_files or {})])
    _skill_audit("skill.update", name,
                 f"更新技能 {name}（builtin={is_builtin}）字段：{', '.join(changed_keys)}", ident)
    note = ("已保存并清缓存生效；未传字段与未列控制键保持原值。旧版 SKILL.md 已自动快照，"
            "可用 rollback_skill 回滚（注意：版本快照与回滚只覆盖 SKILL.md，不含参考文件）。")
    if is_builtin:
        note += ("本次修改的是内置技能：已保留内置标识；若运行环境未给 config/skills 挂持久卷，"
                 "镜像重建后内置文件会被镜像还原，长期定制建议复制为新技能或配置持久化。")
    return _text({
        "updated": True,
        "skill": {k: v for k, v in saved.items() if k != "versions"},
        "changed_fields": changed_keys, "note": note,
    })


def _rollback_skill(args):
    """回滚技能 SKILL.md 到指定历史快照（先快照当前版，可逆）。"""
    from backend.modules.mind.config import skill_loader

    ident, denied = _skill_write_guard("回滚技能")
    if denied:
        return denied
    name = str(args.get("name") or "").strip()
    version = str(args.get("version") or "").strip()
    if not name or not skill_loader.skill_exists(name):
        return _text({"error": f"技能「{name}」不存在"}, is_error=True)
    if not skill_loader.rollback_skill_version(name, version):
        versions = [v["version"] for v in skill_loader.list_skill_versions(name)]
        return _text({"error": f"回滚未执行：版本号 {version!r} 不存在或格式非法（形如 20261230-123045）。"
                               f"当前可选版本（新→旧）：{versions[:20] or '（暂无快照，先 update_skill 一次才会生成）'}"},
                     is_error=True)
    _skill_audit("skill.rollback", name, f"回滚技能 {name} 到快照 {version}", ident)
    skill = skill_loader.load_skill(name) or {}
    warn = _skill_guard_precheck(f"回滚后技能 {name}", str(skill.get("system_prompt") or ""))
    return _text({
        "rolled_back": True, "name": name, "version": version,
        "note": "已回滚 SKILL.md（当前版已先另存为新快照，可再次回滚撤销本次回滚）。",
        **({"warning": warn} if warn else {}),
    })


_SKILL_ACTION_PROPS = {
    "display_name": {"type": "string", "description": "显示名称（不传保持原值）"},
    "description": {"type": "string", "description": "适用场景一句话描述（不传保持原值；传空串清空）"},
    "category": {"type": "string", "description": "分类（如 analysis/report/content/custom；不传保持原值）"},
    "body": {"type": "string", "description": "SKILL.md 正文（Markdown 作业细则，不含 frontmatter；空正文会被拒）"},
    "intent": {"type": "string", "description": "技能意图说明（显式传空串清除该键）"},
    "triggers": {"type": "array", "items": {"type": "string"},
                 "description": "触发词列表（传了整体替换；空数组=清除）"},
    "requires_any": {"type": "array", "items": {"type": "string"},
                     "description": "工具条件：任一工具在本会话可用时技能才可展开（空数组=清除）"},
    "attach_scope": {"type": "array", "items": {"type": "string"},
                     "description": "作用域词列表：声明后只有用户问题命中其一才随工具附带正文（空数组=清除）"},
    "exclusive_group": {"type": "string", "description": "互斥组名（同组只展开一个技能；传空串清除）"},
    "starter": {"type": "string", "description": "Studio 空态技能卡片的预制对话起手模板（传空串清除）"},
    "refs": {"type": "array",
             "items": {"type": "object",
                       "properties": {"key": {"type": "string"}, "file": {"type": "string"},
                                      "when": {"type": "string"}},
                       "required": ["key", "file"]},
             "description": "参考剧本索引（传了整体替换，空数组=清空）：file 形如 references/xxx.md "
                            "或 _shared/...；新文件须同次在 ref_files 给出内容，key 不可重复"},
    "ref_files": {"type": "object", "additionalProperties": {"type": "string"},
                  "description": "要写入的参考文件：{\"references/xxx.md\": \"Markdown 内容\"}"
                                 "（仅 references/ 下 .md，单次≤20 个、单文件≤20 万字符）"},
}


# ═════════════════════════════════════════════════════════════════════════════
# 惰性接入的两个壳工具 —— 按当前角色下发功能清单 / 派发到具体动作
# ═════════════════════════════════════════════════════════════════════════════

def _live_function_policy():
    """取本次调用的实时生效策略（与 ``check_tool`` 同一入口，不另造裁决）。

    读不到可信会话返回 ``(None, None)``；策略解析失败（AS-BOT 未授权/模型未授权等）
    原样抛 PermissionError，由 compat 收口透传真因，不静默当“没功能”。
    """
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.modules.mind.execution.tool_policy import resolve_policy, live_ceiling
    ctx = get_execution_context()
    runtime = (ctx.extra or {}).get("secure_runtime") if ctx is not None else None
    if runtime is None:
        return None, None
    policy = resolve_policy(ctx, live_ceiling(ctx, runtime), use_cache=True, live=True)
    return ctx, policy


def _compact_len(data) -> int:
    """紧凑序列化后的字符数（与 ``_text(compact=True)`` 同一口径，量预算用）。"""
    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str))


def _menu_label_for(perm_code: str, role_perms: dict, menu_gates: dict) -> str:
    """权限点归属菜单的业务名（取不到回空串，不编造名称）。"""
    grant = (role_perms or {}).get(perm_code) or {}
    menu_key = str(grant.get("menu_key") or "").strip()
    if not menu_key:
        return ""
    menu = (menu_gates or {}).get(menu_key) or {}
    return str(menu.get("label") or menu_key)


def _param_brief(props: dict) -> dict:
    """参数简表：名字 → 类型（枚举直接列出可选值）。

    枚举值必须随**默认**清单下发：run 壳按 schema 严格校验，模型看不到值域就只能猜，
    猜错会被显式拒收（no-silent-degradation §1）—— 与其让它白耗一轮，不如把值域写进清单。
    """
    out = {}
    for name, prop in (props or {}).items():
        jtype = str((prop or {}).get("type") or "")
        enum = (prop or {}).get("enum") or []
        out[name] = f"{jtype}[{'|'.join(str(x) for x in enum)}]" if enum else jtype
    return out


def _arg_type_ok(value, jtype: str) -> bool:
    """schema 声明的类型是否被接受（与各 handler 既有取值方式对齐，不放宽也不误拒）。

    数值型允许数字字符串：handler 一律 ``int()``/``float()`` 转换，拒掉只会白耗一轮；
    但**非数字**字符串必须拒 —— 原来会被 ``_limit``/``_offset`` 静默吞成默认值
    （把「传错了」伪装成「按默认跑」，正是 no-silent-degradation §1 禁止的掩盖）。
    """
    if jtype == "string":
        return isinstance(value, str)
    if jtype == "boolean":
        # 只收真布尔：handler 用 ``bool(args.get(x))``，传字符串 "false" 会被当成 True。
        return isinstance(value, bool)
    if jtype == "object":
        return isinstance(value, dict)
    if jtype == "array":
        return isinstance(value, list)
    if jtype in ("integer", "number"):
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        if isinstance(value, float):
            return jtype == "number" or float(value).is_integer()
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return False
            try:
                int(text) if jtype == "integer" else float(text)
                return True
            except ValueError:
                return False
        return False
    return True  # 未声明类型：不猜，交 handler 自己判（不在壳里造第二套 schema）


def _validate_action_args(spec: dict, args: dict) -> str:
    """按该动作声明的 schema 校验入参；返回可操作错因（空串 = 通过）。

    为什么必须在壳里做：动作已不再逐个注册成工具，SDK 不会替我们按 schema 校验入参，
    未知参数此前被 handler **静默忽略** —— 模型以为传生效了，实际没有（no-silent-degradation §1）。
    本函数只拒**契约外**的入参，不改写、不补默认值（默认值仍由 handler 自己决定）。
    """
    label = spec.get("label") or spec.get("tool_name") or ""
    schema = spec.get("schema") or {}
    props = schema.get("properties") or {}
    required = list(schema.get("required") or [])
    problems: list[str] = []
    unknown = sorted(k for k in args if k not in props)
    if unknown:
        allowed = "、".join(sorted(props)) or "（该功能不接受任何参数）"
        problems.append(
            f"不接受参数 {', '.join(unknown)}（未知参数不会被忽略，传了也不生效）；"
            f"该功能只接受：{allowed}")
    missing = [k for k in required if args.get(k) is None]
    if missing:
        problems.append(f"缺少必填参数 {', '.join(missing)}（必填项：{'、'.join(required)}）")
    for name, value in args.items():
        if value is None or name not in props:
            continue  # 显式 null = 未提供，交 handler 自己判
        prop = props.get(name) or {}
        jtype = str(prop.get("type") or "")
        if jtype and not _arg_type_ok(value, jtype):
            problems.append(f"参数 {name} 类型不对：应为 {jtype}，实际收到 {type(value).__name__}")
        enum = prop.get("enum") or []
        if enum and value not in enum:
            problems.append(f"参数 {name} 取值不合法：{value!r} 不在可选值内，"
                            f"可选：{'、'.join(str(x) for x in enum)}")
    if not problems:
        return ""
    return (f"功能「{label}」入参未通过校验：" + "；".join(problems) +
            f"。参数说明见 {DISCOVER_TOOL}（传 detail=true 看逐项说明）。")


def _function_denial_detail(qualified: str) -> tuple[str, str]:
    """被拒时补上本次生效策略里的精确原因 → ``(补充文案, reason_code)``。

    只做**解释**，不参与裁决：``check_tool`` 仍是唯一权威；这里读不到就回空，
    调用方原样透传权威错因（读不到解释 ≠ 放行）。
    """
    try:
        _ctx, policy = _live_function_policy()
    except Exception as exc:  # noqa: BLE001 — 解释性信息读不到不得改写权威拒因
        logger.warning("[function_tools] 拒因补全失败（不影响裁决）: %s", exc)
        return "", ""
    if policy is None:
        return "", ""
    reason = str((getattr(policy, "unavailable", None) or {}).get(qualified) or "").strip()
    if not reason:
        return "", ""
    code = str((getattr(policy, "unavailable_codes", None) or {}).get(qualified) or "").strip()
    return f"；本次被裁原因：{reason}" + (f"（reason_code={code}）" if code else ""), code


def _list_platform_functions(args):
    """按【角色权限码 + 菜单功能权限】返回可用平台功能清单（域分组/场景/规则/参数/读写 + 不可用原因码）。

    清单数据源就是会话能力面板那一份（``policy.function_names`` / ``policy.unavailable``
    / ``policy.unavailable_codes``），所以“模型看到的功”与“管理员在面板上配出的功”天然同口径，
    不会两套真相。

    每项携带能力域标签（``domain``）与适用场景/规则提示（从系统本体反查投影）：
    解决“系统能力 vs 数据分析”分不清导致的工具误选——LLM 第一跳先按域缩小
    选择面（可选入参 ``domain``），再在域内挑功能。这只是选择引导，
    能不能做仍由 run 内的 check_tool/require_write_perm 按权限码裁决。

    **预算形状（实测 43 个动作全放行）**：逐项带 description 时紧凑序列化达 17,065 字
    （`description` 单项占 5,136 = 45%；存量 37 个动作时已顶到 14,552、余量只剩 448），
    而下发预算只有 `MAX_FUNCTION_RESULT_CHARS=15,000` —— 超限会被整份拒发（模型连有哪些
    功能都拿不到，比超限更糟）。因此默认走**名表形状**：
    只发 `function/domain/label/read_only/params/required/scenarios/rules_hint`（实测 11,338，余量 3,662），
    **不带 description**；要用途与边界拿 `detail=true`（整份取详仍会超预算并显式报错，故应配 `domain` 一起用）。
    `params` 保留在默认形状里是有意为之：枚举值不下发模型只能猜值，猜错会被显式拒收（白耗一轮）。
    超预算时显式报错并指路，不静默截断（no-silent-degradation §1）。
    """
    from backend.modules.mind.execution.capability_contracts import (
        action_context_index, action_domain,
    )

    try:
        _ctx, policy = _live_function_policy()
    except PermissionError as exc:
        return _text({"error": str(exc)}, is_error=True)
    if policy is None:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    domain_filter = str(args.get("domain") or "").strip().lower()
    detail = bool(args.get("detail"))
    allowed = set(policy.function_names or ())
    unavailable_codes = getattr(policy, "unavailable_codes", None) or {}
    # 权限依据（菜单业务名）取本次裁决读到的同一份事实；取不到就显式标注，
    # 不编造依据、也不因此少列功能（可用性仍以 policy 为唯一权威）。
    inputs = getattr(policy, "resolved_inputs", None) or {}
    role_perms = inputs.get("role_perms")
    menu_gates = inputs.get("menu_gates")
    basis_error = ""
    if not isinstance(role_perms, dict) or not isinstance(menu_gates, dict):
        basis_error = ("本次未取到角色权限码/菜单登记事实：清单仍按 AS-BOT 生效策略给出，"
                       "但逐项权限依据（菜单名）暂缺；被裁原因以 unavailable 为准")
        role_perms, menu_gates = {}, {}
    # 场景/规则反查索引：构建失败显式标注（不静默空清单装作“无约束”）
    context_error = ""
    try:
        ctx_index = action_context_index()
    except Exception as exc:  # noqa: BLE001 — 反查失败不得拖垮清单本身
        ctx_index = {}
        # 异常原文只进日志：DB/解析类异常的文案会带库表名甚至 SQL，拼进下发结果会被
        # 出站守卫整条拒发（护栏 §7「原始细节仅进服务端日志，对外回通用文案」）。
        # 对外保留异常**类型名**——可诊断，且不含任何值形态的敏感内容。
        logger.warning("action_context_index 构建失败，清单缺场景/规则提示: %s", exc)
        context_error = (f"场景/规则提示暂不可用（{type(exc).__name__}），"
                         "本次清单不含 scenarios/rules_hint；详见服务端日志")
    items = []
    for action_key, spec in FUNCTION_ACTION_SPECS.items():
        if spec["tool_name"] not in allowed:
            continue
        domain = action_domain(action_key)
        if domain_filter and domain != domain_filter:
            continue
        schema = spec.get("schema") or {}
        props = schema.get("properties") or {}
        item_ctx = ctx_index.get(action_key) or {}
        item = {
            "function": spec["tool_name"],
            "domain": domain,
            "label": spec.get("label") or spec["tool_name"],
            "read_only": bool(spec.get("read_only", True)),
            "params": ({k: str(v.get("description") or "") for k, v in props.items()} if detail
                       else _param_brief(props)),
            "required": list(schema.get("required") or []),
            "scenarios": list(item_ctx.get("scenarios") or []),
            "rules_hint": list(item_ctx.get("rules") or []),
        }
        if detail:
            # 描述只随明细下发：默认名表里它是最大单项（实测 43 个动作达 5,136 字），
            # 拿掉后预算余量从 448 字回到 3,662 字，才能继续往各域加动作。
            item["description"] = spec.get("description") or ""
            perm_code = str(spec.get("perm_code") or "")
            item["action_key"] = action_key
            item["perm_code"] = perm_code
            item["menu"] = _menu_label_for(perm_code, role_perms, menu_gates)
        items.append(item)
    items.sort(key=lambda x: (x["domain"], x["function"]))
    # functions 窗口分页：total 是**可用功能总数**（不受 limit 影响）。
    # 默认 limit 覆盖当前全部动作 —— 不靠默认分页把能力藏起来（模型不知道的功能等于不存在）。
    limit = _limit(args, default=200, cap=200)
    offset = _offset(args)
    page = items[offset:offset + limit]
    prefix = f"mcp__{SERVER_NAME}__"
    action_by_tool = _tool_action_map()
    unavailable = []
    for key, reason in (policy.unavailable or {}).items():
        name = str(key)
        if not name.startswith(prefix):
            continue
        tool_name = name.rsplit("__", 1)[-1]
        action_key = action_by_tool.get(tool_name, "")
        entry = {"function": tool_name, "reason": str(reason),
                 "reason_code": str(unavailable_codes.get(name) or "")}
        if action_key:
            perm_code = str(FUNCTION_ACTION_SPECS[action_key].get("perm_code") or "")
            entry["action_key"] = action_key
            entry["perm_code"] = perm_code
            menu = _menu_label_for(perm_code, role_perms, menu_gates)
            if menu:
                entry["menu"] = menu
        unavailable.append(entry)
    unavailable.sort(key=lambda r: r["function"])
    out = {
        "functions": page,
        **_page_meta(page, len(items), limit, offset),
        "unavailable": unavailable,
        "how_to_call": (f'用 {INVOKE_TOOL} 调用：{{"function": "<上面某个 function>", '
                        f'"arguments": {{...}}}}；无参数的功能 arguments 传 {{}}；'
                        f"arguments 只能填该功能 params 里声明过的参数（未知参数会被拒收）；"
                        f"默认清单不含用途描述，拿不准该用哪个时先调本工具传 detail=true 或 domain=<域> 取详"),
        # 字段名必须避开 outbound_guard.SENSITIVE_OUTPUT_KEYS：守卫按**完整键名**判定、
        # 不看值，`authorization` 正在黑名单里 → 整条清单被拒发（2026-12-11 事故，
        # 与 RAG 侧 `provenance` 撞名同型）。改字段名，不给守卫加白名单。
        "access_basis": {
            "basis": "角色权限码（adh_role_perms）+ 菜单功能权限（adh_menu_registry 可见性与域 "
                     "ai_access）+ 权限点 ai_access + 涉密硬上界",
            "detail": "functions 是上述口径全放行的；unavailable 逐项给出被裁原因与 reason_code",
        },
        "note": "清单按你当前角色的权限码与菜单功能权限实时裁剪，按能力域分组："
                "system=平台自身资源（含技能维护 list_skills/get_skill/create_skill/update_skill/rollback_skill），"
                "data=数据分析取数，modeling=本体/字典建模，"
                "content=内容/知识与分析场景维护（*_analysis_scenario），"
                "governance=治理/进化/评测，operations=调度/流程。"
                "选工具先看 domain 与 scenarios，不要跨域误用（如拿平台功能答取数问题）；"
                "rules_hint 是该功能的专属约束，调用前必须遵守。"
                "unavailable 里的功能对本会话不可用，原因需原样告知用户；"
                "不得凭记忆猜功能名或参数，也不得换工具绕过。"
                "params 默认只给类型与枚举可选值（run 会按 schema 严格校验：未知参数、类型不符、"
                "枚举越界一律显式拒收，不会静默忽略）；要看参数说明与逐项权限依据传 detail=true；"
                "truncated=true 时用 offset=next_offset 继续取（total 是可用功能总数）。",
    }
    if context_error:
        out["context_error"] = context_error  # 显式降级标注（no-silent-degradation）
    if basis_error:
        out["basis_error"] = basis_error
    size = _compact_len(out)
    if size > MAX_FUNCTION_RESULT_CHARS:
        hint = ("请改用 detail=false（默认，params 只给类型与枚举值）、domain 只看某个能力域，"
                "或 limit/offset 翻页" if detail else
                "请用 domain 只看某个能力域，或 limit/offset 分页取（total 是可用功能总数）")
        return _text({
            "error": f"{'detail=true 的全量' if detail else '本次'}清单 {size} 字符，"
                     f"超过单次下发预算 {MAX_FUNCTION_RESULT_CHARS}，已停止发送不完整结果。{hint}。",
            "code": "TOOL_OUTPUT_BUDGET_EXCEEDED",
            "truncated": True,
            "max_chars": MAX_FUNCTION_RESULT_CHARS,
        }, is_error=True)
    # 清单是全部动作的投影：indent=2 实测 16451 字符已超预算，必须紧凑序列化，
    # 否则加了预算闸门就等于把功能清单永久拒发（模型连有哪些功能都拿不到）。
    return _text(out, compact=True, max_chars=MAX_FUNCTION_RESULT_CHARS)


def _tool_action_map() -> dict[str, str]:
    """tool_name → action_key 预构建映射（壳参数是工具名，只在这里换算一次）。"""
    return {s["tool_name"]: k for k, s in FUNCTION_ACTION_SPECS.items()}


def run_action_by_key(action_key: str, args: dict, *, ctx=None, denial_detail=None):
    """按 action key 直接执行功能动作（P2 内部入口）。

    壳是**注册表直通**（``check_tool`` + ``validate_tool_resources`` + handler，
    与逐工具注册时同一条裁决线），不受 active 系统本体发布状态约束 ——
    保持 run 壳行为不变；流程/运行时的契约执行链（指纹、Schema、超时、
    输出校验、幂等）见 ``capability_runtime.execute_action``（P3 按步骤执行用）。

    ``denial_detail``：可选的 ``(qualified_name) -> (补充文案, reason_code)``，只在
    ``check_tool`` 拒绝时用来把“未授权该工具”换成**精确拒因**（菜单不可见 / 域未对 AI
    开放 / 角色无码 / AS-BOT 关闭）。它不参与裁决：``check_tool`` 仍是唯一权威。
    """
    spec = FUNCTION_ACTION_SPECS.get(action_key)
    if spec is None:
        return _text({"error": f"未知动作 key「{action_key}」（注册表无此功能动作）"},
                     is_error=True)
    label = spec.get("label") or action_key
    qualified = qualified_tool_name(action_key)
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.modules.mind.execution.tool_policy import check_tool
    from backend.modules.mind.execution.resource_guard import validate_tool_resources, ResourceScopeError
    runtime_ctx = ctx if ctx is not None else get_execution_context()
    try:
        check_tool(runtime_ctx, qualified)
    except (PermissionError, ValueError) as exc:
        # 拒因透传（可诊断），只补上业务功能名与精确拒因；不换成“联系管理员”兑底文案
        detail, code = denial_detail(qualified) if denial_detail else ("", "")
        out = {"error": f"功能「{label}」本次不可用：{exc}{detail}"}
        if code:
            out["reason_code"] = code
        return _text(out, is_error=True)
    try:
        call_args = validate_tool_resources(runtime_ctx, qualified, args or {})
    except (PermissionError, ResourceScopeError, ValueError) as exc:
        # 资源域拒绝自带可操作文案（只含业务名），不再叠加功能级拒因（那是另一回事）
        return _text({"error": f"功能「{label}」本次不可用：{exc}"}, is_error=True)
    # 动作结果统一过下发预算（壳与 P2 内部入口同口径，不留第二条无闸门的路）
    return _enforce_result_budget(spec["handler"](call_args), spec["tool_name"])


def _run_platform_function(args):
    """把一个功能调用派发给对应动作 handler（逐动作实时裁决 + 入参按 schema 严格校验）。

    这里不是新裁决点：派发经 ``run_action_by_key``（按 action key 直接执行，
    不在运行时按 tool_name 反查），``check_tool`` 按动作精确名重裁（角色权限码 +
    菜单功能权限 + 涉密上界 + AS-BOT 减法 + 执行层上限），``validate_tool_resources``
    与逐工具注册时同一资源门。handler 自己返回业务级错误文案（不抛），
    权限/资源类异常补上功能名，其余异常仍交给 compat 收口。

    入参校验是本层新增的**唯一**职责：动作不再逐个注册成工具，SDK 不会替我们按 schema
    校验，未知参数此前被 handler 静默忽略（模型以为传生效了）。校验只拒契约外的入参，
    不改写、不补默认值；顺序固定为 身份字段 → schema → 派发，身份字段必须先走
    ``reject_identity``，否则会被“未知参数”改写掉安全文案。
    """
    name = str(args.get("function") or "").strip()
    inner = args.get("arguments")
    if not name:
        return _text({"error": f"缺少 function（先用 {DISCOVER_TOOL} 取本角色可用清单）"},
                     is_error=True)
    if inner is None:
        inner = {}
    if not isinstance(inner, dict):
        return _text({"error": f"arguments 必须是对象（无参数传 {{}}；"
                               f"参数清单见 {DISCOVER_TOOL} 返回的 params）"}, is_error=True)
    action_key = _tool_action_map().get(name, "")
    if not action_key:
        return _text({"error": f"未知功能「{name}」，请先用 {DISCOVER_TOOL} 获取清单"},
                     is_error=True)
    spec = FUNCTION_ACTION_SPECS[action_key]
    label = spec.get("label") or action_key
    from backend.modules.mind.execution.resource_guard import reject_identity
    try:
        reject_identity(inner)
    except PermissionError as exc:
        return _text({"error": f"功能「{label}」本次不可用：{exc}"}, is_error=True)
    bad = _validate_action_args(spec, inner)
    if bad:
        return _text({"error": bad, "code": "INVALID_FUNCTION_ARGUMENTS"}, is_error=True)
    return run_action_by_key(action_key, inner, denial_detail=_function_denial_detail)


SHELL_TOOL_SPECS: list[dict] = [
    {"name": DISCOVER_TOOL, "read_only": True,
     "description": "拉取【当前用户角色 + 菜单功能权限】可用的平台功能清单（报表/看板/调度任务/"
                    "质量检核/数据集/内容等平台操作），按能力域分组，含每个功能的适用场景、"
                    "规则提示、参数（名称/类型/枚举可选值/必填项）与不可用原因及原因码。"
                    "需要操作平台功能时先调它，不要凭记忆猜功能名；取到后用 " + INVOKE_TOOL + " 执行。"
                    "已知问题属于哪个域时传 domain 过滤（system/data/modeling/content/"
                    "governance/operations），只看该域能力面；要看逐项参数说明与权限依据传 detail=true。",
     "schema": {"type": "object", "properties": {
         "domain": {"type": "string",
                    "description": "可选：只看某能力域的清单（system/data/modeling/"
                                   "content/governance/operations）"},
         "detail": {"type": "boolean",
                    "description": "可选：true 时展开逐项参数说明与权限依据（action_key/"
                                   "perm_code/菜单）；全量可能超下发预算，此时会显式报错并指路"},
         "limit": {"type": "integer",
                   "description": "可选：本次最多返回多少个可用功能（默认覆盖全部，"
                                  "不靠默认分页把能力藏起来）"},
         "offset": {"type": "integer", "description": _OFFSET_DESC}},
         "required": []},
     "handler": _list_platform_functions},
    {"name": INVOKE_TOOL, "read_only": False,
     "description": f"执行一个平台功能。function 必须来自 {DISCOVER_TOOL} 的返回，"
                    "arguments 按该功能声明的参数填写（未知参数、类型不符、枚举越界一律显式拒收，"
                    "不会被静默忽略）。写动作先向用户说明要做什么并取得确认再调；"
                    "功能不可用时把原因（含原因码）原样告知用户。",
     "schema": {"type": "object", "properties": {
         "function": {"type": "string",
                      "description": f"功能名（{DISCOVER_TOOL} 返回的 function 字段）"},
         "arguments": {"type": "object",
                       "description": "该功能的参数；无参数传 {}"}},
         "required": ["function"]},
     "handler": _run_platform_function},
]


# ═════════════════════════════════════════════════════════════════════════
# 决策建议（只读通道）—— AI 能查建议，不能改判断口径
#
# 为什么写面不接 AI：决策树的一行阈值就是全平台的行动标准（相当于指标口径），
# 被 prompt injection 诱导改一个字就会批量影响所有用户得到的建议。
# 所以 decision:manage / decision:publish 在权限表里 ai_access=none，本层只两个只读动作。
# ═════════════════════════════════════════════════════════════════════════

def _decision_eval_context(args):
    """从会话执行上下文造引擎上下文（生效源只取服务端已定的会话源，不接模型传 id）。

    返回 ``(ctx, None)`` 或 ``(None, 可操作错因)``：没定源/没授权时后者必须说清去哪补，
    不能回一个空建议把"没权限"伪装成"没风险"（no-silent-degradation §1）。
    """
    from backend.modules.decision.engine import EvalContext
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    if ctx is None or int(ctx.user_id or 0) <= 0:
        return None, "无法确认调用者身份"
    ds = int(getattr(ctx, "datasource_id", 0) or 0)
    if not ds:
        # 全球/多站会话下没定单站：逐站评估得由模型带 site 参数分站调用，不能合起来判
        # （跨国口径下合判会得到一个哪站都不是的数字）。
        site = str((ctx.extra or {}).get("site_code") or "").strip()
        if _is_aggregate_site(site):
            return None, ("当前会话是「全部站点」聚合态，决策树按分站口径判定；"
                          "请逐站带 site 参数各调一次，不要把多站合起来判")
        return None, ("本次会话还没选定数据源，无法取数评估；"
                      "请先用 list_datasources 看可查范围，并询问用户要查哪个站点")
    return EvalContext(
        mode="full",
        user_id=int(ctx.user_id or 0),
        username=ctx.username or "",
        role=ctx.user_role or "",
        workspace_id=int(ctx.workspace_id or 0),
        datasource_id=ds,
        site_code=str((ctx.extra or {}).get("site_code") or "").strip(),
        trigger_type="manual",
    ), ""


def _is_aggregate_site(site_code: str) -> bool:
    if not site_code:
        return False
    from backend.core.site_service import get_site
    site = get_site(site_code) or {}
    return bool(int(site.get("is_aggregate") or 0))


def _resolve_decision_site(args, base):
    """模型给了 site 业务名/代码时在已授权集内改写到本站；失败回可操作错因。"""
    want = str(args.get("site") or "").strip()
    if not want:
        return base, ""
    from backend.core.site_service import normalize_site_ref, resolve_site_to_source
    from backend.core.role_service import role_service
    allowed = sorted({int(i) for i in (role_service.get_user_allowed_datasources(
        base.user_id, base.workspace_id) or []) if str(i).strip() != ""})
    if not allowed:
        return None, "当前角色没有已授权数据源，无法评估；请联系管理员配置角色数据源授权"
    try:
        ds = resolve_site_to_source(want, allowed)
    except Exception as exc:  # noqa: BLE001 — SiteError 文案已只含站点名与源业务名
        return None, str(exc)
    code = normalize_site_ref(want)
    ctx = replace(base, datasource_id=int(ds or 0), site_code=code)
    return ctx, ""


def _list_decision_trees(args):
    """决策树清单：只列已发布生效的，且只回业务摘要（不回阈值与判定结构）。"""
    from backend.modules.decision import service as decision_service
    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    rows = decision_service.active_trees(int(ident.get("workspace_id") or 0))
    limit, offset = _limit(args), _offset(args)
    items = []
    for r in rows[offset:offset + limit]:
        sites = [s.get("site_code") for s in (r.get("apply_sites") or []) if isinstance(s, dict)]
        items.append({"name": r.get("name"), "tree": r.get("tree_key"),
                      "description": r.get("description") or "",
                      "applies_to_sites": sites or ["按角色授权站点派生"],
                      "version": int(r.get("version") or 0)})
    return _text({
        "decision_trees": items, **_page_meta(items, len(rows), limit, offset),
        "note": "只含已发布的决策树（草案未生效不列出）。具体阈值与判定结构不在 AI 可见范围，"
                "需要看口径请到「决策中心」由有权限的人查看；要拿建议请用 run_decision_evaluation。"
                + _PAGE_NOTE,
    })


def _run_decision_evaluation(args):
    """跑一次评估：命中/未命中/未完整/未评估四种结果都带原因回传，不折叠成空清单。"""
    from backend.modules.decision import service as decision_service
    ctx, err = _decision_eval_context(args)
    if err:
        return _text({"error": err, "hint": "不要猜站点或数据源；可先用 list_datasources 看可查范围"},
                     is_error=True)
    ctx, err = _resolve_decision_site(args, ctx)
    if err:
        return _text({"error": err}, is_error=True)
    if ctx is None:
        return _text({"error": "无法确定生效站点"}, is_error=True)

    if args.get("all"):
        out = decision_service.evaluate_all(int(ctx.workspace_id or 0), ctx)
        return _text(_decision_brief(out["items"], extra_errors=out.get("errors")))

    ref = str(args.get("tree") or "").strip()
    if not ref:
        return _text({"error": "请传 tree（决策树名称或标识，可先用 list_decision_trees 取得），"
                               "或传 all=true 评估全部"}, is_error=True)
    row = decision_service.get_tree(ref)
    if not row:
        named = next((r for r in decision_service.active_trees(int(ctx.workspace_id or 0))
                      if (r.get("name") or "") == ref), None)
        if not named:
            return _text({"error": f"未找到决策树「{ref}」", "hint": "请用 list_decision_trees 取业务名后重试"},
                         is_error=True)
        row = named
    if row.get("status") != "active":
        # 草案不得被拿来回答用户：那等于把未上线的判断标准当结论递出去
        return _text({"error": f"决策树「{row.get('name')}」是「{row.get('status')}」状态，未生效不可评估",
                      "hint": "只有已发布的决策树会给出建议；草案请提示用户去决策中心评审发布"},
                     is_error=True)
    one = decision_service.evaluate(str(row.get("tree_key")), ctx)
    return _text(_decision_brief([one]))


def _decision_brief(items, extra_errors=None):
    """把评估结果压成 AI 可读、且不含内部标识的摘要（出站前再过一道收口）。"""
    brief = []
    for it in items:
        entry = {
            "tree": it.get("tree_name") or it.get("tree_key"),
            "verdict": it.get("verdict"),
            "hit_path": it.get("hit_path") or [],
            "advice": [{"action": a.get("action") or "", "severity": a.get("severity") or "",
                        "rationale": a.get("rationale") or "", "note": a.get("note") or ""}
                       for a in (it.get("advice") or [])],
            "evidence": [{"metric": e.get("metric"), "comparator": e.get("comparator"),
                          "threshold": e.get("threshold"), "measured": e.get("measured"),
                          "unit": e.get("unit") or "", "note": e.get("note") or ""}
                         for e in (it.get("evidence") or [])],
        }
        if it.get("reason"):
            entry["reason"] = it["reason"]
        if it.get("missing_metrics"):
            entry["missing_metrics"] = it["missing_metrics"]
        if it.get("unresolved"):
            entry["unresolved"] = [{"term": u.get("term"), "reason": u.get("reason"),
                                    "candidates": u.get("candidates") or []}
                                   for u in it["unresolved"]]
        brief.append(entry)
    skipped = [b for b in brief if b.get("verdict") in ("skipped", "partial")]
    out = {"evaluations": brief,
           "note": "建议来自已发布的决策树（确定性判定，不是模型生成）；verdict=skipped/partial "
                   "时必须把 reason 原样告知用户，不得说成“数据显示没有问题”。"}
    if extra_errors:
        out["errors"] = extra_errors
    if skipped:
        out["attention"] = f"有 {len(skipped)} 棵树未能完整评估，原因见各项 reason"
    return out


# ═════════════════════════════════════════════════════════════════════════
# 进化中心审批（Chat 内处置语义缺口与知识更新提议）—— 双闸
#
# 口径（用户拍板「双闸」）：
#   * 能力面：能看审批队列 = ``evolution:read``；能执行处置 = ``evolution:manage``
#     （两者的 ai_access 由 none 抬到 read/write，见
#     docker/mysql/evolution_ai_review_migration.sql）；
#   * 动作面：每个出口**仍按它本来所属域**的权限码裁决（与 HTTP 端点同一把尺、不扩权）：
#       收编别名 / 转术语 / 驳回候选 → ``ontology:save``
#       建指标/维度草稿            → ``metrics:manage``
#       知识更新提议 标记/驳回      → ``knowledge:manage``
#       立即执行归纳               → ``evolution:manage``
#   两道闸都过才执行，少一道即拒且原因可解释（fail-closed）。
#
# 为什么可以给 AI：候选与提议的处置是**对既有事实的确认**（这个词是不是那个口径的别名、
# 这条提议该不该收），落点仍是各域既有写入（本体草案/字典草稿/提议状态机），
# 且 AI 改本体只落草案、发布仍需人；真正的标尺（eval:*）依旧 ai_access='none'。
#
# 标识口径（护栏 §7 + ui-resource-display §2）：入参只收**业务名**
#   （候选的业务词 term / 对象的业务名或 key / 属性的业务名 / 提议标题 title /
#   数据源业务名 datasource）；候选与提议在这里按业务名解析成内部行，
#   内部 id 与物理列名（维度草稿的 target_column）既不下发也不让模型传。
# decided_by 由服务端身份注入，绝不从入参取（护栏 §2）。handler 只是薄适配：
# 业务名入参 → evolution_query_service / evolution_decision_service（P1-4 统一
# 决策链：状态机、版本仲裁、幂等账本、领域写入）→ 安全投影输出，不在这里做
# 查找、权限和状态转换。
# ═════════════════════════════════════════════════════════════════════════

#: 审批类工具禁收的内部标识键（LLM 拿不到这些 id，只能猜；security-guardrails §7）
_EVO_REJECTED_KEYS = {
    "id", "candidate_id", "proposal_id", "datasource_id", "bound_object_key",
    "object_key", "workspace_id", "user_id", "physical_table", "column_name",
    "target_column", "status", "decision",
}

_EVO_KIND_LABELS = {
    "new_metric": "待建指标", "new_dimension": "待建维度", "alias": "待收编别名",
    "binding_gap": "绑定缺口（待复核）", "term": "待转术语",
}


def _evo_context():
    """(ctx, actor)：身份与审核人只取服务端解析结果（护栏 §2）。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    if ctx is None or int(getattr(ctx, "user_id", 0) or 0) <= 0:
        return None, ""
    ident = _identity()
    if not ident:
        return None, ""
    return ctx, str(ident.get("username") or ident.get("user_id") or "")


def _evo_query_context():
    """(exec_ctx, evo_ctx, actor)：执行上下文 → 可信 EvolutionContext（角色域唯一来源）。"""
    from backend.modules.catalog.services import evolution_query_service as queries

    ctx, actor = _evo_context()
    if ctx is None:
        return None, None, ""
    workspace_id = int(getattr(ctx, "workspace_id", 0) or 0)
    if workspace_id <= 0:
        from backend.common.auth import resolve_user_default_workspace_id
        workspace_id = int(resolve_user_default_workspace_id(
            int(getattr(ctx, "user_id", 0) or 0)) or 0)
    evo_ctx = queries.EvolutionContext.create(
        user_id=int(getattr(ctx, "user_id", 0) or 0), workspace_id=workspace_id,
        actor=actor, channel="ai")
    return ctx, evo_ctx, actor


def _evo_decision_error(e) -> dict:
    """决策/查询错误的安全投影：原因 + 错误码 + （半态时）领域落点。"""
    out = {"error": _err(e), "code": str(getattr(e, "code", "") or "")}
    ref = str(getattr(e, "domain_ref", "") or "")
    if ref:
        out["domain_ref"] = ref
    return out


def _evo_rejected(args) -> str:
    """拒收内部标识入参（fail-loud，不是「传了但忽略」）。"""
    hits = sorted({str(k).lower() for k in (args or {})} & _EVO_REJECTED_KEYS)
    if not hits:
        return ""
    return ("这些字段不接受 AI 传值：" + ", ".join(hits) +
            "。定位一律用业务名：候选用 term（业务词）、收编目标用 target（业务名）、"
            "归属对象用 object（业务名或对象 key）、属性用 property（业务名）、"
            "提议用 title（标题）、数据源用 datasource（业务名）；"
            "内部 id、物理列名与状态字段由服务端解析/裁决。")


def _evo_audit(ctx, action: str, target_type: str, detail: str,
               target_id: int = 0, actor: str = "") -> None:
    """审批留痕（best-effort：审计失败不影响主链路，但会落服务端日志）。"""
    try:
        from backend.common.auth import log_audit

        log_audit(int(getattr(ctx, "user_id", 0) or 0), actor, action,
                  target_type=target_type, target_id=int(target_id or 0),
                  detail=detail, module="catalog")
    except Exception as exc:  # noqa: BLE001 — 审计是旁路，不阻断处置
        logger.warning("[evolution] 审计写入失败（不影响主链路）: %s", exc)


def _list_evolution_review_queue(args):
    """列出进化中心待办（待处置候选 + 待审知识更新提议），只读。

    与人用列表共用 evolution_query_service：同一角色域、同一真分页与安全 DTO，
    只回业务投影（内部 id/版本/物理字段已在服务层剥离）。
    """
    from backend.modules.catalog.services import evolution_query_service as queries
    from backend.modules.catalog.services import evolution_service as evo

    bad = _evo_rejected(args)
    if bad:
        return _text({"error": bad}, is_error=True)
    kind = str(args.get("kind") or "").strip()
    datasource = str(args.get("datasource") or "").strip()
    try:
        limit = _limit(args, default=30, cap=queries.MAX_PAGE_SIZE)
        offset = _offset(args)
        if offset % limit:
            raise ValueError(f"offset={offset} 不是 limit={limit} 的整数倍："
                             "待办清单按页取数，请直接用上一次返回的 next_offset 翻页")
        page_no = offset // limit + 1
        if kind and kind not in evo.KINDS:
            raise ValueError(f"kind 不合法（{kind!r}），应为 {list(evo.KINDS)}")
        _, evo_ctx, _ = _evo_query_context()
        if evo_ctx is None:
            return _text({"error": "无法确认调用者身份"}, is_error=True)
        page = queries.list_candidates(evo_ctx, status="pending", kind=kind,
                                       datasource_name=datasource,
                                       page=page_no, page_size=limit)
        prop_page = queries.list_proposals(
            evo_ctx, status="pending", page=page_no, page_size=limit)
        overview = queries.overview(evo_ctx)
    except ValueError as exc:
        return _text({"error": _err(exc)}, is_error=True)
    candidates = []
    for c in page.get("items") or []:
        view = queries.candidate_for_ai(c)
        view["kind_label"] = _EVO_KIND_LABELS.get(str(view.get("kind") or ""), "")
        candidates.append(view)
    proposals = [queries.proposal_for_ai(p) for p in prop_page.get("items") or []]
    cand_total = int(page.get("total") or 0)
    prop_total = int(prop_page.get("total") or 0)
    has_more = (offset + len(candidates) < cand_total
                or offset + len(proposals) < prop_total)
    out = {
        "candidates": candidates,
        "candidate_total": cand_total,
        "proposals": proposals,
        "proposal_total": prop_total,
        "limit": limit, "offset": offset, "truncated": has_more,
        "candidate_counts": overview.get("pending_by_kind") or {},
        "proposal_counts": overview.get("proposal_counts") or {},
        "how_to_act": (
            "候选：收编别名 adopt_evolution_alias(term,target_type,target)；"
            "转术语 move_evolution_to_term(term,description)；"
            "驳回 reject_evolution_candidate(term)；"
            "建指标草稿 create_metric_from_evolution(term,object,formula)；"
            "建维度草稿 create_dimension_from_evolution(term,object,property)。"
            "提议：先在各域真正落库，再 mark_evolution_proposal_done(title,applied_ref)；"
            "驳回 reject_evolution_proposal(title,note)。"),
        "note": ("这里只有待处置项；term/title 必须与清单里的业务名一字不差，"
                 "不得批量臆测、不得替用户挑目标。收编目标与对象/属性必须来自清单，"
                 "查不到就把可选清单原样给用户，不猜。驳回类动作先征得用户确认。"
                 "candidate_total/proposal_total 是全部待处置条数（回答「有多少个」用它，"
                 "不要去数返回的条数）；truncated=true 时用 offset=next_offset 继续取。"),
    }
    if has_more:
        out["next_offset"] = offset + limit
    return _text(out)


def _adopt_evolution_alias(args):
    """把候选的业务词收编为既有字典行/本体对象的别名（双闸在决策服务内）。"""
    from backend.modules.catalog.services import evolution_decision_service as decide

    bad = _evo_rejected(args)
    if bad:
        return _text({"error": bad}, is_error=True)
    try:
        _, evo_ctx, _ = _evo_query_context()
        if evo_ctx is None:
            return _text({"error": "无法确认调用者身份"}, is_error=True)
        result = decide.decide_candidate_by_name(
            evo_ctx, term=str(args.get("term") or ""),
            datasource_name=str(args.get("datasource") or ""),
            action_key="evolution_candidate.adopt",
            input_data={"target_type": str(args.get("target_type") or ""),
                        "target": str(args.get("target") or "")})
    except (PermissionError, ValueError) as e:
        return _text(_evo_decision_error(e), is_error=True)
    if not result.get("changed"):
        # 目标缺行不是失败，是「该走另一个出口」：如实回指引，不假装已收编
        return _text({"adopted": False, "term": str(args.get("term") or ""),
                      "reason": result.get("reason"),
                      "next_action": result.get("next_action"),
                      "message": result.get("message")})
    return _text({"adopted": True, "term": result.get("term"),
                  "target_type": str(args.get("target_type") or ""),
                  "target": result.get("domain_ref"),
                  "note": "已把该词收编为目标的别名，候选转为已处置；"
                          "本体对象别名落的是草案，发布仍需人在本体建模页执行。"})


def _move_evolution_to_term(args):
    """把候选转入按数据源分桶的业务术语缓冲区（双闸在决策服务内）。"""
    from backend.modules.catalog.services import evolution_decision_service as decide

    bad = _evo_rejected(args)
    if bad:
        return _text({"error": bad}, is_error=True)
    try:
        _, evo_ctx, _ = _evo_query_context()
        if evo_ctx is None:
            return _text({"error": "无法确认调用者身份"}, is_error=True)
        result = decide.decide_candidate_by_name(
            evo_ctx, term=str(args.get("term") or ""),
            datasource_name=str(args.get("datasource") or ""),
            action_key="evolution_candidate.to_term",
            input_data={"description": str(args.get("description") or "")})
    except (PermissionError, ValueError) as e:
        return _text(_evo_decision_error(e), is_error=True)
    return _text({"moved": True, "term": result.get("term"),
                  "datasource": result.get("datasource") or "（全局）",
                  "created": bool(result.get("created")),
                  "message": result.get("message")})


def _reject_evolution_candidate(args):
    """驳回候选（不删行：反复被驳的信号本身是数据）。双闸在决策服务内。"""
    from backend.modules.catalog.services import evolution_decision_service as decide

    bad = _evo_rejected(args)
    if bad:
        return _text({"error": bad}, is_error=True)
    try:
        _, evo_ctx, _ = _evo_query_context()
        if evo_ctx is None:
            return _text({"error": "无法确认调用者身份"}, is_error=True)
        result = decide.decide_candidate_by_name(
            evo_ctx, term=str(args.get("term") or ""),
            datasource_name=str(args.get("datasource") or ""),
            kind=str(args.get("kind") or "").strip(),
            action_key="evolution_candidate.reject",
            note=str(args.get("note") or ""))
    except (PermissionError, ValueError) as e:
        return _text(_evo_decision_error(e), is_error=True)
    return _text({"rejected": True, "term": result.get("term"),
                  "note": "已驳回并留痕（不删行）；若用户认为驳回错了，需到下一条新证据里重新提出。"})


def _create_metric_from_evolution(args):
    """从候选建指标草稿（双闸在决策服务内：evolution:manage + metrics:manage）。"""
    from backend.modules.catalog.services import evolution_decision_service as decide

    bad = _evo_rejected(args)
    if bad:
        return _text({"error": bad}, is_error=True)
    try:
        _, evo_ctx, _ = _evo_query_context()
        if evo_ctx is None:
            return _text({"error": "无法确认调用者身份"}, is_error=True)
        result = decide.decide_candidate_by_name(
            evo_ctx, term=str(args.get("term") or ""),
            datasource_name=str(args.get("datasource") or ""),
            action_key="evolution_metric.create",
            input_data={"object": str(args.get("object") or ""),
                        "display_name": str(args.get("display_name") or ""),
                        "agg_type": str(args.get("agg_type") or "COUNT"),
                        "formula": str(args.get("formula") or ""),
                        "unit": str(args.get("unit") or ""),
                        "description": str(args.get("description") or "")})
    except (PermissionError, ValueError) as e:
        return _text(_evo_decision_error(e), is_error=True)
    return _text({"created": True, "metric": result.get("domain_ref"),
                  "is_active": result.get("is_active"),
                  "needs_completion": result.get("needs_completion") or [],
                  "message": result.get("message"),
                  "note": "草稿未启用：语义层不会广告它。补齐口径后需在指标中心启用，"
                          "不得向用户声称指标已生效。"})


def _create_dimension_from_evolution(args):
    """从候选建维度草稿（双闸在决策服务内；物理列由服务端映射，不外露）。"""
    from backend.modules.catalog.services import evolution_decision_service as decide

    bad = _evo_rejected(args)
    if bad:
        return _text({"error": bad}, is_error=True)
    try:
        _, evo_ctx, _ = _evo_query_context()
        if evo_ctx is None:
            return _text({"error": "无法确认调用者身份"}, is_error=True)
        result = decide.decide_candidate_by_name(
            evo_ctx, term=str(args.get("term") or ""),
            datasource_name=str(args.get("datasource") or ""),
            action_key="evolution_dimension.create",
            input_data={"object": str(args.get("object") or ""),
                        "property": str(args.get("property") or ""),
                        "display_name": str(args.get("display_name") or ""),
                        "category": str(args.get("category") or "属性"),
                        "description": str(args.get("description") or "")})
    except (PermissionError, ValueError) as e:
        return _text(_evo_decision_error(e), is_error=True)
    # target_column 是物理列名：不外露（护栏 §7），这里只回业务属性名
    return _text({"created": True, "dimension": result.get("domain_ref"),
                  "object": str(args.get("object") or ""),
                  "property": result.get("property"),
                  "message": result.get("message")})


def _mark_evolution_proposal_done(args):
    """把知识更新提议标记为已处理（双闸在决策服务内）。

    必须带 ``applied_ref``：提议只是备忘录，先在各域**真正落库**再回写落点业务名，
    否则「标记已处理」就是一句谎话（no-silent-degradation §1）。
    """
    from backend.modules.catalog.services import evolution_decision_service as decide

    bad = _evo_rejected(args)
    if bad:
        return _text({"error": bad}, is_error=True)
    try:
        _, evo_ctx, _ = _evo_query_context()
        if evo_ctx is None:
            return _text({"error": "无法确认调用者身份"}, is_error=True)
        applied_ref = str(args.get("applied_ref") or "").strip()
        result = decide.decide_proposal_by_name(
            evo_ctx, title=str(args.get("title") or "").strip(),
            target_type=str(args.get("target_type") or "").strip(),
            action_key="evolution_proposal.applied", applied_ref=applied_ref)
    except (PermissionError, ValueError) as e:
        return _text(_evo_decision_error(e), is_error=True)
    return _text({"marked": bool(result.get("changed")),
                  "title": result.get("title"),
                  "status": result.get("status"),
                  "applied_ref": applied_ref,
                  "message": result.get("message") or "已标记为已处理（留痕不删行）。"})


def _reject_evolution_proposal(args):
    """驳回知识更新提议（必须给理由）。双闸在决策服务内。"""
    from backend.modules.catalog.services import evolution_decision_service as decide

    bad = _evo_rejected(args)
    if bad:
        return _text({"error": bad}, is_error=True)
    try:
        _, evo_ctx, _ = _evo_query_context()
        if evo_ctx is None:
            return _text({"error": "无法确认调用者身份"}, is_error=True)
        result = decide.decide_proposal_by_name(
            evo_ctx, title=str(args.get("title") or "").strip(),
            target_type=str(args.get("target_type") or "").strip(),
            action_key="evolution_proposal.reject",
            note=str(args.get("note") or ""))
    except (PermissionError, ValueError) as e:
        return _text(_evo_decision_error(e), is_error=True)
    return _text({"rejected": bool(result.get("changed")),
                  "title": result.get("title"),
                  "status": result.get("status"),
                  "message": result.get("message") or "已驳回并留痕（不删行）。"})


def _run_evolution_digest(args):
    """立即执行一轮进化归纳（异步 job 同步等结果；失败显式暴露，不吞成「没有新待办」）。"""
    from backend.modules.catalog.services import evolution_decision_service as decide

    ctx, evo_ctx, actor = _evo_query_context()
    if evo_ctx is None:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    bad = _evo_rejected(args)
    if bad:
        return _text({"error": bad}, is_error=True)
    try:
        job = decide.submit_digest_job(evo_ctx, run_inline=True)
    except (PermissionError, ValueError) as e:
        return _text(_evo_decision_error(e), is_error=True)
    if str(job.get("status") or "") == "failed":
        return _text({"error": f"归纳未完成：{job.get('error_message') or '作业失败'}"},
                     is_error=True)
    out = job.get("result") or {}
    _evo_audit(ctx, "evolution.digest.run", "evolution_candidate",
               str(out.get("summary") or "")[:500], 0, actor)
    return _text({"summary": out.get("summary"),
                  "pending_by_kind": out.get("pending_by_kind") or {},
                  "feedback": out.get("feedback") or {},
                  "recheck": out.get("recheck") or {},
                  "verification": out.get("verification") or {},
                  "job_id": job.get("job_id"),
                  "note": "归纳已完成并落作业记录；「没有新待办」与「作业失败」是两件事，"
                          "失败时本工具会显式报错，不得把失败说成没有发现。"})


# ═══════════════════════════════════════════════════════════════════════
# 能力流程（P3）：受控 auto 场景的发起入口（编排权限 capability:run 把关）
# ═══════════════════════════════════════════════════════════════════════

def _run_capability_flow(args):
    """发起受控能力流程（P3）：auto 三条件 + 创建前全步权限预检 + 自动推进。

    人工步骤停在 waiting_human（AI 不得代做）；完成复核读内容服务状态，
    不信任客户端“已完成”。同步/DAG/UDF/物化动作永远进不了流程。
    """
    import hashlib

    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.modules.platform.services import capability_flow_service as flows

    ctx = get_execution_context()
    if ctx is None or int(getattr(ctx, "user_id", 0) or 0) <= 0:
        return _text({"error": "无法确认调用者身份"}, is_error=True)
    scenario = str(args.get("scenario") or "").strip()
    payload = args.get("input") or {}
    if not scenario:
        return _text({"error": "缺少 scenario（场景 key，如 ops_content_publish）"}, is_error=True)
    if not isinstance(payload, dict):
        return _text({"error": "input 必须是对象（场景 input_schema 声明的业务参数）"},
                     is_error=True)
    idem = str(args.get("idempotency_key") or "").strip()
    if not idem:
        # 缺省按 scenario+input 派生：重复调用天然幂等，返回首次运行
        raw = json.dumps({"s": scenario, "i": payload}, sort_keys=True,
                         ensure_ascii=False, default=str)
        idem = f"ai:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]}"
    try:
        # AI 通道：服务端按 AS-BOT 场景白名单（tools.scenarios）再裁编排层域边界；
        # as_bot 只从可信执行上下文取，不接受入参传身份
        _rt = getattr(ctx, "extra", {}).get("secure_runtime") if ctx is not None else None
        _as_bot = getattr(getattr(_rt, "policy", None), "as_bot", None)
        run = flows.create_run(
            scenario_key=scenario, input_payload=payload, idempotency_key=idem,
            user_id=int(getattr(ctx, "user_id", 0) or 0),
            username=str(getattr(ctx, "username", "") or ""),
            workspace_id=int(getattr(ctx, "workspace_id", 0) or 0),
            channel="ai", as_bot=_as_bot if isinstance(_as_bot, dict) else {})
    except flows.FlowError as e:
        return _text({"error": str(e), "code": e.code}, is_error=True)
    steps = run.get("steps") or []
    return _text({
        "run_id": run.get("run_id"),
        "scenario": run.get("scenario"),
        "status": run.get("status"),
        "current_step": run.get("current_step"),
        "steps": [{"step_no": s.get("step_no"), "label": s.get("label"),
                   "channel": s.get("channel"), "status": s.get("status")}
                  for s in steps],
        "replayed": bool(run.get("replayed")),
        "note": ("人工步骤（channel=human）停在 waiting_human：发布由人在内容中心完成，"
                 "完成后调用复核推进；不得向用户声称人工步骤已完成。"),
    })


def _update_ontology_section(args):
    """M2/M3/M4 段级变更点（行为/规则/场景/状态流转/长尾边界）→ 按条目身份局部合并，只落草案。

    为什么走功能动作而不是新增一个 sdk 工具：功能动作清单由 `list_platform_functions`
    按当前角色**实时下发**，可达性 = 角色持 `ontology:save` ∩ 菜单 ∩ 涉密上界，
    不需要进对外 MCP 网关的静态工具名单（用户口径：继承角色权限，不是白名单）。
    授权也不在本 handler 重做：`run_action_by_key` 已先过 `check_tool` + `validate_tool_resources`，
    与逐工具注册同一条裁决线。

    只写草案、不级联（两段式第一段）；服务层拒写时转成可操作错文案（带该段必填字段
    与现有条目清单），不回退成“部分成功”（no-silent-degradation）。
    """
    from backend.modules.catalog.services import ontology_service

    ident = _identity()
    if not ident:
        return _text({"error": "无法确认调用者身份"}, is_error=True)

    try:
        model_id = int(args.get("model_id") or 0)
    except (TypeError, ValueError):
        return _text({"error": "model_id 必须是整数"}, is_error=True)
    if model_id <= 0:
        return _text({"error": "缺少 model_id（先用 list_ontology_models 取模型 ID）"}, is_error=True)

    sections = list(ontology_service.SECTION_SPECS)
    section = str(args.get("section") or "").strip().lower()
    if section not in ontology_service.SECTION_SPECS:
        return _text({"error": f"section 必须是 {', '.join(sections)} 之一",
                      "section_hints": {s: ontology_service.SECTION_SPECS[s]["hint"] for s in sections}},
                     is_error=True)

    def _as_list(val, kind):
        """LLM 常把数组传成 JSON 字符串 → 只解包不猜内容；解不出即拒。"""
        if val is None or isinstance(val, list):
            return val
        if isinstance(val, str):
            raw = val.strip()
            if not raw:
                return []
            try:
                got = json.loads(raw)
            except ValueError:
                if kind == "remove":   # 逗号分隔的身份清单是确定形态，可拆
                    return [x.strip() for x in raw.split(",") if x.strip()]
                return None
            return got if isinstance(got, list) else None
        return None

    items = _as_list(args.get("items"), "items")
    if items is None:
        return _text({"error": "items 必须是对象数组（可直接传数组或 JSON 字符串）"}, is_error=True)
    remove = _as_list(args.get("remove"), "remove")
    if remove is None:
        return _text({"error": "remove 必须是字符串数组（要删条目的身份值）"}, is_error=True)
    if not items and not remove:
        return _text({"error": "items 与 remove 至少传一个（都不传等于空提交）"}, is_error=True)

    try:
        out = ontology_service.patch_model_section(
            model_id, section, items=items,
            object_key=str(args.get("object_key") or ""), remove=remove,
            # 身份只信服务端解析（安全护栏 §2），绝不从入参取 user_id/role
            created_by=f"ai:{ident.get('username') or ident.get('user_id')}")
    except ValueError as e:
        return _text({"error": str(e),
                      "section_hint": ontology_service.SECTION_SPECS[section]["hint"]},
                     is_error=True)
    return _text(out)


# ═════════════════════════════════════════════════════════════════════════════
# 动作注册表 — 只有登记在此的 action 才会生成 LLM 工具
# ═════════════════════════════════════════════════════════════════════════════
#
# perm_code  : 授权来源（角色权限码，自动继承）
# object_key : 系统本体对象（语义 grounding；声明目录真源 = system_ontology_catalog.py，
#              落库走 ops/refresh_system_ontology.py；动作的 object_key 悬空会被目录自检拒）
# read_only  : 是否只读；写动作必须 ai_access='write' 才会注册
# handler    : 工具实现（已做安全投影）

FUNCTION_ACTION_SPECS: dict[str, dict] = {
    "report.list": {
        "tool_name": "list_reports",
        "label": "查看报表清单",
        "description": "列出当前工作空间的分析报表摘要（标题/格式/状态/浏览次数）。"
                       "不返回报表正文与分享令牌。",
        "perm_code": "report:read", "object_key": "report", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_reports,
    },
    "dashboard.list": {
        "tool_name": "list_dashboards",
        "label": "查看看板清单",
        "description": "列出当前角色可见的可视化看板（名称/说明/状态）。"
                       "可见范围以角色授权为准（管理员可见全部看板）；"
                       "不返回布局与筛选参数。",
        "perm_code": "dashboard:read", "object_key": "dashboard", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_dashboards,
    },
    "scheduled_task.list": {
        "tool_name": "list_scheduled_tasks",
        "label": "查看调度任务",
        "description": "列出本人创建的调度任务（名称/执行周期/状态）。"
                       "任务跟随创建者，不含他人任务；不返回 Webhook 密钥与上次错误原文。",
        "perm_code": "scheduled:read", "object_key": "scheduled_task", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_scheduled_tasks,
    },
    "quality_rule.list": {
        "tool_name": "list_quality_rules",
        "label": "查看质量检核规则",
        "description": "列出当前工作空间的数据质量检核规则（名称/类型/严重程度）。"
                       "不返回物理表列名与规则表达式。",
        "perm_code": "quality:read", "object_key": "quality_rule", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_quality_rules,
    },
    "dataset.list": {
        "tool_name": "list_datasets",
        "label": "查看数据集",
        "description": "列出可访问的平台数据集（名称/来源类型/可见范围）。"
                       "不返回 SQL 原文与字段配置。",
        "perm_code": "dataset:read", "object_key": "dataset", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_datasets,
    },
    "datasource.list_safe": {
        "tool_name": "list_registered_datasources",
        "label": "查看数据源清单",
        "description": "列出已注册的数据源（名称/类型），供按名选源。"
                       "这是平台资源清单，不返回连接地址、账号与凭据。",
        "perm_code": "datasource:read", "object_key": "datasource", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_registered_datasources,
    },
    "knowledge_base.list": {
        "tool_name": "list_knowledge_bases",
        "label": "查看知识库清单",
        "description": "列出启用中的知识库（名称/类型/状态）。不返回接入配置与凭据。",
        "perm_code": "kb:read", "object_key": "knowledge_base", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_knowledge_bases,
    },
    # ── 系统能力补齐（2026-12-11）：平台有登记、AI 通道看不到的只读能力 ──────────
    # 选入标准与**明确不补**的清单见上方 handler 区的注释块。每个动作必须同批挂到
    # 系统本体的对应对象上（system_ontology_catalog.OBJECTS 的 actions[]），
    # 否则目录自检会判「动作绑定引用了不存在的动作」。
    "report_template.list": {
        "tool_name": "list_report_templates",
        "label": "查看报告模板",
        "description": "列出可用的报告版式模板（名称/说明/输出格式/是否内置），含系统内置与本工作空间模板。"
                       "不返回模板正文。generate_report 的 template 传这里的 name。",
        "perm_code": "report-template:read", "object_key": "report_template", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_report_templates,
    },
    "quality_result.list": {
        "tool_name": "list_quality_results",
        "label": "查看质量检核结果",
        "description": "列出质量检核结果（规则业务名/检核时间/是否通过/总行数/失败行数/通过率/耗时）。"
                       "只含通过率统计，不含失败明细采样与规则表达式。",
        "perm_code": "quality:read", "object_key": "quality_result", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_quality_results,
    },
    "data_standard.list": {
        "tool_name": "list_data_standards",
        "label": "查看数据标准",
        "description": "列出当前工作空间的数据标准（名称/类型/说明/是否启用）。不含校验规则配置。",
        "perm_code": "standard:read", "object_key": "data_standard", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_data_standards,
    },
    "vis_component.list": {
        "tool_name": "list_vis_components",
        "label": "查看字模库",
        "description": "列出 UI 字模库**在用**组件（编码/名称/分类/适用图表类型）。"
                       "已下架或已禁用的字模不在清单里（不可选用）；不含样式配置与缩略图。",
        "perm_code": "vis:read", "object_key": "vis_component", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_vis_components,
    },
    "saved_query.list": {
        "tool_name": "list_saved_queries",
        "label": "查看已保存查询",
        "description": "列出本人保存的查询/查询数据集（名称/说明/是否数据集）。不含 SQL 正文与数据源标识；"
                       "generate_report 的 saved_query_id 取这里的 id。",
        "perm_code": "playground:read", "object_key": "saved_query", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_saved_queries,
    },
    "dashboard_design.list": {
        "tool_name": "list_dashboard_designs",
        "label": "查看看板设计草稿",
        "description": "列出本人的看板设计草稿（版本/状态/预览过期时间）。不含设计内容与预览结果；"
                       "发布必须由人在看板设计页完成。",
        "perm_code": "dashboard:read", "object_key": "dashboard_design", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_dashboard_designs,
    },
    "quality_rule.run_check": {
        "tool_name": "run_quality_check",
        "label": "执行质量检核",
        "description": "按规则 ID 触发一次数据质量检核，返回通过率统计。"
                       "不返回失败明细采样与物理表名。请先用 list_quality_rules 取得规则ID。",
        "perm_code": "quality:manage", "object_key": "quality_rule", "read_only": False,
        "schema": {"type": "object", "properties": {
            "rule_id": {"type": "integer", "description": "质量检核规则 ID"}},
            "required": ["rule_id"]},
        "handler": _run_quality_check,
    },
    "scheduled_task.create": {
        "tool_name": "create_scheduled_task",
        "label": "创建调度任务",
        "description": "创建一个定时 Agent 分析任务（任务只携带分析问题清单与执行周期）。"
                       "不选 AS-BOT、不选数据源：能力与可查范围按任务创建者的角色实时继承。"
                       "Webhook 密钥由服务端生成，不会返回。"
                       "把一次分析变成可重复执行的任务前，写死的时间区间等可变量必须先与用户对齐："
                       "首次调用若被拒收（回 need_confirm），先向用户确认再带 variables 重调。",
        "perm_code": "scheduled:manage", "object_key": "scheduled_task", "read_only": False,
        "schema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "任务名称"},
            "cron_expression": {"type": "string", "description": "Cron 表达式，如 0 8 * * *"},
            "description": {"type": "string", "description": "任务说明"},
            "timezone": {"type": "string", "description": "时区，默认 Asia/Shanghai"},
            "task_config": {"type": "object", "description":
                            "只接受 {questions: [{title, question}], context: 可选补充说明}；"
                            "不接受 as_bot_key/datasource_id 等内部标识（会被剥除）"},
            "variables": {"type": "object", "description":
                          "属主确认过的可变量口径，形如 {变量 id: {mode, value}}。"
                          "mode=relative 时 value 取相对窗口（如 30d/3M/1y）；"
                          "mode=absolute 时给 start 与 end（ISO 日期）；"
                          "mode=set 时给 value（站点/条数上限/过滤取值）。"
                          "不带它时，若固化内容里有写死的绝对区间，服务端会拒收并回 need_confirm 清单，"
                          "清单里的 id 原样回传即可"}},
            "required": ["name", "cron_expression", "task_config"]},
        "handler": _create_scheduled_task,
    },
    "report.generate": {
        "tool_name": "generate_report",
        "label": "生成分析报告",
        "description": "提交一次分析报告生成任务（异步产出，可用 list_reports 查看状态）。"
                       "分析来源三选一：dataset_id（数据集）/ intent（声明式分析意图，不接受裸 SQL）"
                       " / saved_query_id（已保存查询）。不返回报告正文。",
        "perm_code": "report:manage", "object_key": "report", "read_only": False,
        "schema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "报告标题"},
            "dataset_id": {"type": "integer", "description": "分析来源：数据集 ID"},
            "intent": {"type": "object", "description": "分析来源：声明式分析意图（不含裸 SQL）"},
            "saved_query_id": {"type": "integer", "description": "分析来源：已保存查询 ID"},
            "template": {"type": "string", "description":
                         "报告模板的业务名（可选，取「报告模板」配置里的名称）；"
                         "名称不存在时会被拒回并附可用清单，不会静默换成通用版式"}},
            "required": ["title"]},
        "handler": _generate_report,
    },
    "report.save": {
        "tool_name": "save_report",
        "label": "保存分析报表",
        "description": "把本轮已完成并展示给用户的分析结论直接保入报告中心（同步入库，"
                       "不排队、不重新取数）。content 只写用户已经在本会话看到的业务结论（Markdown），"
                       "不得写 SQL、物理表/列名、账号或地址；报表仅本人可见。"
                       "需要按数据源重新取数的报告请改用 generate_report。",
        "perm_code": "report:manage", "object_key": "report", "read_only": False,
        "schema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "报表标题（业务可读名）"},
            "content": {"type": "string", "description": "报表正文（Markdown，仅业务结论）"},
            "format": {"type": "string", "enum": ["markdown", "html"],
                       "description": "正文格式，默认 markdown"}},
            "required": ["title", "content"]},
        "handler": _save_report,
    },
    # ── 内容中心（资讯栏目）：生成内容与管理内容 ──────────────────────────────
    # object_key 必须与系统本体（kind='system'，目录见
    # `backend/modules/catalog/services/system_ontology_catalog.py`）里登记的对象一致：
    # 悬空 key 会让 AS-BOT 的语义 grounding 找不到对象。内容类动作对应
    # content_article / content_category，决策类对应 decision_advice；
    # 本体侧改名/下线时同批回填这里（tests/test_system_ontology_catalog.py 把门）。
    "content_article.list": {
        "tool_name": "list_content_articles",
        "label": "查看内容清单",
        "description": "列出内容中心（资讯栏目）的条目：slug/标题/摘要/栏目/状态/标签/阅读数/"
                       "是否在线/语料同步状态。可按状态、栏目 key、标签、形态与关键词过滤。"
                       "不返回条目内部 id；正文请用 get_content_article。",
        "perm_code": "article:manage", "object_key": "content_article", "read_only": True,
        "schema": {"type": "object", "properties": {
            "status": {"type": "string", "enum": ["all", "draft", "in_review", "approved",
                                                  "published", "archived"],
                       "description": "工作流状态，默认 all（含草稿）"},
            "category": {"type": "string", "description": "栏目 key（取自 list_content_taxonomy）"},
            "tag": {"type": "string", "description": "标签名"},
            "kind": {"type": "string", "enum": ["markdown", "link", "file"],
                     "description": "内容形态：站内正文 / 外链 / 附件"},
            "q": {"type": "string", "description": "标题或摘要关键词"},
            "limit": {"type": "integer", "description": "返回条数上限，默认 20，最大 50"},
            "offset": {"type": "integer", "description":
                       _OFFSET_DESC + "（本功能按页取数，offset 必须是 limit 的整数倍）"}},
            "required": []},
        "handler": _list_content_articles,
    },
    "content_article.get": {
        "tool_name": "get_content_article",
        "label": "查看内容正文",
        "description": "按 slug 取一篇内容的正文与元信息，并带回门禁预检结果（gate_hard / "
                       "gate_warnings）。revision=head 取工作稿（未发布改动），live 取线上版。"
                       "改稿前必须先调本工具取 version，供 update_content_draft 做乐观锁。",
        "perm_code": "article:manage", "object_key": "content_article", "read_only": True,
        "schema": {"type": "object", "properties": {
            "slug": {"type": "string", "description": "条目业务标识（不是内部 id）"},
            "revision": {"type": "string", "enum": ["head", "live"],
                         "description": "取哪一版，默认 head（工作稿）"}},
            "required": ["slug"]},
        "handler": _get_content_article,
    },
    "content_taxonomy.list": {
        "tool_name": "list_content_taxonomy",
        "label": "查看栏目与标签名册",
        "description": "列出可用栏目（key/label/说明/在用状态/已发布篇数）与标签（名称/命中篇数）。"
                       "写作前必须先调本工具：category 只能取返回的 key，tags 只能取返回的名称，"
                       "不得编造。栏目与标签的增删改属编排配置，由人在页面做。",
        "perm_code": "article:manage", "object_key": "content_category", "read_only": True,
        "schema": {"type": "object", "properties": {
            "include_inactive": {"type": "boolean", "description": "是否带出已停用项，默认 false"}},
            "required": []},
        "handler": _list_content_taxonomy,
    },
    "content_draft.create": {
        "tool_name": "create_content_draft",
        "label": "创建内容草稿",
        "description": "新建一篇内容**草稿**（状态固定为 draft，门户看不到，也不会自动进知识库）。"
                       "正文写 Markdown，标题是唯一事实源（正文不要再写 H1）；数字与结论要在 refs 里"
                       "登记出处（标题/链接），没有出处就写定性描述，不得编造数据。"
                       "正文含内部标识（连接串/生成 SQL/主机/报错栈）会被当场拒写。"
                       "发布与审核不开放给 AI：写完请提示用户去「内容中心」走审核发布。",
        "perm_code": "article:manage", "object_key": "content_article", "read_only": False,
        "schema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "标题（必填，业务可读）"},
            "body": {"type": "string", "description": "正文 Markdown（站内正文形态必填）"},
            "summary": {"type": "string", "description": "摘要（列表与检索展示用）"},
            "category": {"type": "string", "description": "栏目 key（必须来自 list_content_taxonomy）"},
            "tags": {"type": "array", "items": {"type": "string"},
                     "description": "标签名清单（必须来自 list_content_taxonomy）"},
            "kind": {"type": "string", "enum": ["markdown", "link"],
                     "description": "形态；附件（file）请由人在编辑器上传，AI 不写附件"},
            "link_url": {"type": "string", "description": "外链地址（kind=link 时必填，http(s) 开头）"},
            "link_label": {"type": "string", "description": "外链显示名"},
            "refs": {"type": "array", "items": {"type": "object"},
                     "description": "外部出处 [{title, url}]：数字/结论的来源，门禁会检查"},
            "slug": {"type": "string", "description": "建议传英文短横线标识（如 scan-accuracy-metric，与现有条目同风格）；不传则按标题生成 —— 中文标题会得到中文 slug，链接与语料文档名都不友好"}},
            "required": ["title", "body"]},
        "handler": _create_content_draft,
    },
    "content_draft.update": {
        "tool_name": "update_content_draft",
        "label": "编辑内容草稿",
        "description": "按 slug 修改一篇内容（只改传了的字段）。**必须**带 expected_version"
                       "（先 get_content_article 取 version），否则拒绝写入 —— 防覆盖他人编辑。"
                       "改动只落工作稿：已发布内容改完线上仍是旧版，需重新走审核与发布才生效。"
                       "不接受 status/published/approved 等发布态字段（发布不开放 AI）。",
        "perm_code": "article:manage", "object_key": "content_article", "read_only": False,
        "schema": {"type": "object", "properties": {
            "slug": {"type": "string", "description": "条目业务标识"},
            "expected_version": {"type": "integer",
                                 "description": "乐观锁：get_content_article 返回的 version"},
            "title": {"type": "string"}, "summary": {"type": "string"}, "body": {"type": "string"},
            "category": {"type": "string", "description": "栏目 key"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "refs": {"type": "array", "items": {"type": "object"}},
            "change_note": {"type": "string", "description": "本次改动说明（进版本清单）"}},
            "required": ["slug", "expected_version"]},
        "handler": _update_content_draft,
    },
    "content_review.submit": {
        "tool_name": "submit_content_review",
        "label": "提交内容审核",
        "description": "按 slug 把稿件提交到待审队列（**不是发布**）。门禁硬阻断项会逐条回传原因"
                       "（占位未填、没选栏目、正文为空、外链缺地址等），修完才能提交成功。"
                       "审核通过与发布/下架都由人操作（article:review / article:publish 未开放 AI）。",
        "perm_code": "article:manage", "object_key": "content_article", "read_only": False,
        "schema": {"type": "object", "properties": {
            "slug": {"type": "string", "description": "条目业务标识"}},
            "required": ["slug"]},
        "handler": _submit_content_review,
    },
    "knowledge_proposal.create": {
        "tool_name": "create_knowledge_proposal",
        "label": "提交知识更新提议",
        "description": "把用户在对话里给出的业务知识纠正/补充（口径说明、文档要补的一段、"
                       "某类分析的做法、对象说明或别名）提交到**进化中心待审队列**。"
                       "这只是提议：**不会立即修改本体、知识库或分析场景**，需要人到"
                       "「进化中心 → 知识更新」逐条确认后才落库；不要向用户声称已经改好了。"
                       "target_type 选落点：kb_doc=知识库文档正文、scenario=分析场景、"
                       "ontology_object=本体对象说明/别名。target_hint 只给**业务名**"
                       "（知识库名或文档标题 / 场景标题 / 对象业务名），不传任何内部 id。"
                       "用户没明确说清落点时可省略或问一句，不要自己编内部标识。",
        "perm_code": "knowledge:manage", "object_key": "knowledge_proposal", "read_only": False,
        "schema": {"type": "object", "properties": {
            "target_type": {"type": "string", "enum": ["kb_doc", "scenario", "ontology_object"],
                            "description": "落点域：知识库文档 / 分析场景 / 本体对象"},
            "title": {"type": "string", "description": "标题（文档标题、场景标题或对象业务名）"},
            "content": {"type": "string",
                        "description": "建议的正文/说明（Markdown；对象类可写一段业务描述）"},
            "rationale": {"type": "string",
                          "description": "为什么提这条（用户纠正了什么、口径依据），供人工判断"},
            "target_hint": {"type": "string",
                            "description": "目标业务名提示（知识库名/文档标题/场景标题/对象业务名）；不要传 id"},
            "datasource": {"type": "string",
                           "description": "所属数据源业务名（仅本体对象类需要，其它可空）"}},
            "required": ["target_type", "title", "content"]},
        "handler": _create_knowledge_proposal,
    },
    # ── 分析场景维护（Studio 与外部 MCP 同一入口）─────────────────────────────
    # 权限码就用角色页里的现成两条：knowledge:read=「查看分析场景」、
    # knowledge:manage=「编辑分析场景」（menu_key=data:scenario，ai_access 已分别为 read/write）。
    # 不新增权限码、不动菜单：否则会出现“角色页两个入口管同一件事”的双口径。
    # 每个动作都绑在系统能力本体对象 `analysis_scenario` 上（作为对象已连同权限码一起
    # 登进 system_ontology_catalog.CAPABILITY_PERM_CODES）：`as_bots` 的功能面板直接取
    # spec["object_key"]，不声明会 KeyError；而本体侧没这个对象则会被目录自检拦（悬空 key）。
    "scenario.list": {
        "tool_name": "list_analysis_scenarios",
        "label": "分析场景清单",
        "description": "列出**分析场景**（管理员维护的业务分析玩法）：标题/适用场景/触发词/"
                       "绑定主体业务名/可见范围/是否启用/命中次数/正文长度。不返正文全文"
                       "（取全文用 get_analysis_scenario）。只读，不会创建或修改任何场景。",
        "perm_code": "knowledge:read", "object_key": "analysis_scenario", "read_only": True,
        "schema": {"type": "object", "properties": {
            "keyword": {"type": "string", "description": "命中标题/正文/触发词（可空）"},
            "scope": {"type": "string", "enum": ["all", "mine", "private", "role", "public"],
                      "description": "可见范围筛选，默认 all（只列当前身份可见的）"},
            "is_active": {"type": "integer", "enum": [0, 1], "description": "1=启用 0=停用；不传=全部"},
            "sort": {"type": "string", "enum": ["priority", "updated_at", "usage_count", "created_at"],
                     "description": "默认 updated_at"},
            "page": {"type": "integer", "description": "页码，从 1 起"},
            "limit": {"type": "integer", "description": "每页条数，默认 20，上限 50"}}},
        "handler": _list_analysis_scenarios,
    },
    "scenario.get": {
        "tool_name": "get_analysis_scenario",
        "label": "查看分析场景详情",
        "description": "按**场景标题**（业务名，不是 id）取一份分析场景的完整正文与配置。"
                       "改之前先看它，不得凭记忆改；同名会报错并列出属主候选，不会猜。",
        "perm_code": "knowledge:read", "object_key": "analysis_scenario", "read_only": True,
        "schema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "分析场景标题（原样复制清单里的 title）"}},
            "required": ["title"]},
        "handler": _get_analysis_scenario,
    },
    "scenario.options": {
        "tool_name": "list_analysis_scenario_options",
        "label": "分析场景候选清单",
        "description": "写场景前的候选面：**可绑定主体业务名**（只能绑自己有权的）、**可用报告模板名**、"
                       "**分析域清单**、能不能勾「不限主体」。subjects 与 report_template 的名字必须"
                       "从这里原样复制，不得自编。",
        "perm_code": "knowledge:read", "object_key": "analysis_scenario", "read_only": True,
        "schema": {"type": "object", "properties": {}},
        "handler": _list_analysis_scenario_options,
    },
    "scenario.create": {
        "tool_name": "create_analysis_scenario",
        "label": "新建分析场景*",
        "description": "新建一条分析场景（**直写生效**，需「编辑分析场景」权限）。正文只写**本系统"
                       "特有**的落点与编排（用哪个对象/数据集、该抽哪些维度、下钻顺序、不能混算什么），"
                       "不写 SQL/表名/字段名/具体数值（命中后整段进提示词，含基础设施信息会被拒写）。"
                       "不绑主体又不勾「不限主体」= 对所有人生效不可见。只是建议改口径、内容拿不准"
                       "→ 用 create_knowledge_proposal 走待审队列，不要直写。",
        "perm_code": "knowledge:manage", "object_key": "analysis_scenario", "read_only": False,
        "schema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "场景业务名"},
            "content": {"type": "string",
                        "description": "查询方案说明（不写表名字段名与具体数值）"},
            "triggers": {"type": "array", "items": {"type": "string"},
                         "description": "命中触发词（用户真会这么问的词，8~30 个）"},
            "scenario": {"type": "string", "description": "适用场景一句话"},
            "subjects": {"type": "array", "items": {"type": "string"},
                         "description": "绑定主体的**业务名**（取自 list_analysis_scenario_options）"},
            "subject_all": {"type": "boolean", "description": "不限主体（扩权动作，仅管理员）"},
            "report_template": {"type": "string", "description": "报告模板**业务名**（可选）"},
            "visibility": {"type": "string", "enum": ["private", "role", "public"],
                           "description": "可见范围，不传=private"},
            "priority": {"type": "integer", "description": "同分优先级，默认 0"}},
            "required": ["title", "content"]},
        "handler": _create_analysis_scenario,
    },
    "scenario.update": {
        "tool_name": "update_analysis_scenario",
        "label": "修改分析场景*",
        "description": "按**标题**定位并修改一条分析场景（属主或持「编辑分析场景」码）。只改显式"
                       "传来的字段，**没传的保持原值**（metadata 是合并不是覆盖）。正文传空串会被拒"
                       "（清空=不再命中）；**is_active=0 就是停用**（不再命中与注入但保留配置，"
                       "不想让它生效时优先用它而不是删除）。new_title 用于改名。",
        "perm_code": "knowledge:manage", "object_key": "analysis_scenario", "read_only": False,
        "schema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "现有场景标题（定位用）"},
            "new_title": {"type": "string", "description": "改名时传新标题（可选）"},
            "content": {"type": "string", "description": "新正文（不传则不改）"},
            "triggers": {"type": "array", "items": {"type": "string"},
                         "description": "新的完整触发词清单（传了即整体替换这一项）"},
            "scenario": {"type": "string", "description": "适用场景一句话"},
            "subjects": {"type": "array", "items": {"type": "string"},
                         "description": "绑定主体**业务名**（传空数组=解除绑定）"},
            "subject_all": {"type": "boolean", "description": "不限主体（仅管理员）"},
            "report_template": {"type": "string", "description": "报告模板业务名；传空串=解绑"},
            "visibility": {"type": "string", "enum": ["private", "role", "public"]},
            "is_active": {"type": "integer", "enum": [0, 1],
                          "description": "1=启用 0=停用（停用可逆，比删除安全）"}},
            "required": ["title"]},
        "handler": _update_analysis_scenario,
    },
    "scenario.delete": {
        "tool_name": "delete_analysis_scenario",
        "label": "删除分析场景*",
        "description": "按标题**不可逆**删除一条分析场景。必须传 confirm=true，且执行前先向用户"
                       "复述要删哪个场景并拿到同意。只是不想让它生效 → 用 update_analysis_scenario"
                       " 传 is_active=0（可逆）。需「编辑分析场景」权限。",
        "perm_code": "knowledge:manage", "object_key": "analysis_scenario", "read_only": False,
        "schema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "要删除的场景标题"},
            "confirm": {"type": "boolean",
                        "description": "用户已确认删除才传 true（不传会被拒）"}},
            "required": ["title"]},
        "handler": _delete_analysis_scenario,
    },
    # ── 技能维护（与「系统配置 → 技能配置」同一 skill_loader 事实源；码 skill:read/skill:manage）──
    "skill.list": {
        "tool_name": "list_skills",
        "label": "查看技能清单",
        "description": "列出文件夹技能元数据（名称/显示名/描述/分类/是否内置/触发词/参考键，不含正文），"
                       "支持 category 过滤与 keyword 模糊匹配（含触发词）。要看某技能完整正文与"
                       "装载配置用 get_skill。按角色 skill:read 与菜单可见性裁决。",
        "perm_code": "skill:read", "object_key": "skill", "read_only": True,
        "schema": {"type": "object", "properties": {
            "category": {"type": "string", "description": "按分类精确过滤（可选）"},
            "keyword": {"type": "string", "description": "关键词，匹配名称/显示名/描述/意图/触发词（可选）"},
            "limit": {"type": "integer", "description": "每页条数，默认 50，上限 100"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_skills,
    },
    "skill.get": {
        "tool_name": "get_skill",
        "label": "查看技能详情",
        "description": "按技能标识读取完整 SKILL.md 正文、装载控制配置（intent/triggers/refs 等）与历史快照版本列表。"
                       "传 ref_key 时改为返回该参考文件的 Markdown 正文（参考文件较大时分次取）。改技能前先读。",
        "perm_code": "skill:read", "object_key": "skill", "read_only": True,
        "schema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "技能标识（list_skills 返回的 name）"},
            "ref_key": {"type": "string", "description": "可选：只读取该参考键对应的参考文件正文"}},
            "required": ["name"]},
        "handler": _get_skill,
    },
    "skill.create": {
        "tool_name": "create_skill",
        "label": "新建技能",
        "description": "新建一个自定义文件夹技能（写 config/skills/<name>/SKILL.md 及可选 references/ 参考文件），"
                       "直写生效。name 不可与现有技能重复（改已有的用 update_skill）。正文与参考文件不得包含"
                       "带库表名的 SQL 示例、连接串或凭据赋值（会被出站守卫拒发，写前显式拦截）。需 skill:manage。",
        "perm_code": "skill:manage", "object_key": "skill", "read_only": False,
        "schema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "新技能标识：字母/数字/下划线/连字符 1~64 位，不能下划线开头"},
            **_SKILL_ACTION_PROPS},
            "required": ["name", "body"]},
        "handler": _create_skill,
    },
    "skill.update": {
        "tool_name": "update_skill",
        "label": "修改技能",
        "description": "修改既有技能：只改显式传入的字段（未传保留原值，body 不能传空串）。支持改正文、展示字段、"
                       "装载控制键与 references/*.md 参考文件；内置技能也可改但保留内置标识并自动快照旧版。"
                       "不支持改名；恢复旧版用 rollback_skill。已绑定该技能的 AS-BOT 自动读到新版。需 skill:manage。",
        "perm_code": "skill:manage", "object_key": "skill", "read_only": False,
        "schema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "要修改的技能标识（list_skills/get_skill 的 name）"},
            **_SKILL_ACTION_PROPS},
            "required": ["name"]},
        "handler": _update_skill,
    },
    "skill.rollback": {
        "tool_name": "rollback_skill",
        "label": "回滚技能版本",
        "description": "把技能的 SKILL.md 回滚到 versions 列表里的某个历史快照（先把当前版另存快照，可逆）。"
                       "version 取自 get_skill 返回的 versions[].version。参考文件不在快照范围内。需 skill:manage。",
        "perm_code": "skill:manage", "object_key": "skill", "read_only": False,
        "schema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "技能标识"},
            "version": {"type": "string", "description": "快照版本号（UTC 时间戳，形如 20261230-123045）"}},
            "required": ["name", "version"]},
        "handler": _rollback_skill,
    },
    # ── 进化中心审批（双闸：evolution:manage + 各出口原本所属域码）──────────
    # 候选/提议是「对既有事实的确认」，处置落点仍是各域既有写入（本体草案 / 字典草稿 /
    # 提议状态机）；eval:* 仍不接 AI（评价 AI 的标尺不能由 AI 自己写）。
    "evolution_queue.list": {
        "tool_name": "list_evolution_review_queue",
        "label": "查看进化中心待办",
        "description": "列出进化中心的**待处置**项：语义缺口候选（缺别名/待建指标/待建维度/"
                       "待转术语/绑定缺口，带服务端重算的处置建议与置信度）与待审知识更新提议"
                       "（标题/落点域/理由）。只回业务词与建议，不含内部 id。处置前先调它拿准业务名。",
        "perm_code": "evolution:read", "object_key": "alias_suggestion", "read_only": True,
        "schema": {"type": "object", "properties": {
            "kind": {"type": "string",
                     "enum": ["new_metric", "new_dimension", "alias", "binding_gap", "term"],
                     "description": "只看某一类候选（缺省全部）"},
            "datasource": {"type": "string",
                           "description": "数据源业务名（缺省全部；多源同名时用来限定）"},
            "limit": {"type": "integer", "description": "候选返回条数上限，默认 30，最大 100"},
            "offset": {"type": "integer", "description":
                       _OFFSET_DESC + "（本功能按页取数，offset 必须是 limit 的整数倍）"}},
            "required": []},
        "handler": _list_evolution_review_queue,
    },
    "evolution_candidate.adopt": {
        "tool_name": "adopt_evolution_alias",
        "label": "收编别名（审批候选）",
        "description": "把一个候选的业务词收编为**既有**指标/维度字典行或本体对象的别名，"
                       "候选转为已处置。target_type=metric|dimension 时 target 填字典名，"
                       "=object 时填对象业务名；目标必须来自 list_evolution_review_queue 或"
                       "清单里的在用口径（不得手造）。目标不存在时不报错而回「下一步出口」指引"
                       "（new_metric/new_dimension），照实转述给用户，不得说成已收编。"
                       "本体对象别名落的是草案，发布仍需人操作。",
        "perm_code": "evolution:manage", "object_key": "alias_suggestion",
        "read_only": False,
        "schema": {"type": "object", "properties": {
            "term": {"type": "string", "description": "候选的业务词（与清单一字不差）"},
            "target_type": {"type": "string", "enum": ["metric", "dimension", "object"],
                            "description": "收编到指标字典/维度字典/本体对象"},
            "target": {"type": "string", "description": "目标业务名（字典名或对象业务名）"},
            "datasource": {"type": "string",
                           "description": "数据源业务名（多源同名候选时用来限定）"}},
            "required": ["term", "target_type", "target"]},
        "handler": _adopt_evolution_alias,
    },
    "evolution_candidate.to_term": {
        "tool_name": "move_evolution_to_term",
        "label": "候选转业务术语",
        "description": "把候选转入按数据源分桶的业务术语缓冲区（尚未绑定任何对象/字典的纯黑话）。"
                       "已存在的同源同词不会重复建（created=false）。后续映射到对象/字典仍需人在页面确认。",
        "perm_code": "evolution:manage", "object_key": "business_term", "read_only": False,
        "schema": {"type": "object", "properties": {
            "term": {"type": "string", "description": "候选的业务词（与清单一字不差）"},
            "datasource": {"type": "string", "description": "数据源业务名（多源同名时限定）"},
            "description": {"type": "string", "description": "术语说明（可选）"}},
            "required": ["term"]},
        "handler": _move_evolution_to_term,
    },
    "evolution_candidate.reject": {
        "tool_name": "reject_evolution_candidate",
        "label": "驳回进化候选",
        "description": "驳回一条候选（不删行，留痕才能看出这类信号被反复判为无效）。"
                       "驳回前必须先征得用户确认；仅在确实不成立（不是真实业务问法/已有正确叫法）时用。",
        "perm_code": "evolution:manage", "object_key": "alias_suggestion",
        "read_only": False,
        "schema": {"type": "object", "properties": {
            "term": {"type": "string", "description": "候选的业务词（与清单一字不差）"},
            "kind": {"type": "string",
                     "enum": ["new_metric", "new_dimension", "alias", "binding_gap", "term"],
                     "description": "同类多词时用来缩小范围（可选）"},
            "note": {"type": "string", "description": "驳回理由（必填，会落审计）"},
            "datasource": {"type": "string", "description": "数据源业务名（多源同名时限定）"}},
            "required": ["term", "note"]},
        "handler": _reject_evolution_candidate,
    },
    "evolution_metric.create": {
        "tool_name": "create_metric_from_evolution",
        "label": "从候选建指标草稿",
        "description": "把候选建成本体对象上的指标草稿（is_active=0，未启用）。object 必须是"
                       "该数据源下已存在的业务对象（可用业务名或对象 key）；口径（formula）缺省"
                       "时返回 needs_completion=['formula']，必须如实告知用户“草稿已建但缺公式、"
                       "未启用”，不得声称指标已可用。",
        "perm_code": "evolution:manage", "object_key": "metric", "read_only": False,
        "schema": {"type": "object", "properties": {
            "term": {"type": "string", "description": "候选的业务词（与清单一字不差）"},
            "object": {"type": "string", "description": "归属对象：业务名或对象 key"},
            "formula": {"type": "string",
                        "description": "指标公式/口径（如 COUNT(id)、SUM(amount)）；缺省则草稿缺口径"},
            "agg_type": {"type": "string",
                         "description": "聚合方式（COUNT/SUM/AVG/MIN/MAX/COUNT_DISTINCT，缺省 COUNT）"},
            "unit": {"type": "string", "description": "单位（可选）"},
            "display_name": {"type": "string", "description": "业务显示名（缺省用候选词）"},
            "description": {"type": "string", "description": "口径说明（可选）"},
            "datasource": {"type": "string", "description": "数据源业务名（多源同名时限定）"}},
            "required": ["term", "object"]},
        "handler": _create_metric_from_evolution,
    },
    "evolution_dimension.create": {
        "tool_name": "create_dimension_from_evolution",
        "label": "从候选建维度草稿",
        "description": "把候选建成本体对象属性上的维度草稿。object 用归属对象业务名，"
                       "property 用对象主表上的**业务属性名**（来自清单；物理列名由服务端映射，"
                       "不得传也不回显）。属性名查不到时回可选业务属性清单，照实转述。",
        "perm_code": "evolution:manage", "object_key": "dimension", "read_only": False,
        "schema": {"type": "object", "properties": {
            "term": {"type": "string", "description": "候选的业务词（与清单一字不差）"},
            "object": {"type": "string", "description": "归属对象：业务名或对象 key"},
            "property": {"type": "string", "description": "对象主表上的业务属性名（不是物理列名）"},
            "display_name": {"type": "string", "description": "业务显示名（缺省用候选词）"},
            "category": {"type": "string", "description": "维度分类（缺省「属性」）"},
            "description": {"type": "string", "description": "口径说明（可选）"},
            "datasource": {"type": "string", "description": "数据源业务名（多源同名时限定）"}},
            "required": ["term", "object", "property"]},
        "handler": _create_dimension_from_evolution,
    },
    "evolution_proposal.applied": {
        "tool_name": "mark_evolution_proposal_done",
        "label": "标记知识更新已处理",
        "description": "把一条**待审**知识更新提议标记为已处理。提议只是备忘录：必须先在目标域"
                       "（知识库文档/分析场景/本体对象）真正落库，再回写落点业务名（applied_ref）；"
                       "没有落库不得标记。非待处理状态不会覆盖既有结论（marked=false 并回当前状态）。",
        "perm_code": "evolution:manage", "object_key": "knowledge_proposal",
        "read_only": False,
        "schema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "提议标题（与清单一字不差）"},
            "applied_ref": {"type": "string",
                            "description": "落点业务名（如「知识库名 · 文档标题」/场景标题/对象业务名）"},
            "target_type": {"type": "string",
                            "enum": ["kb_doc", "scenario", "ontology_object"],
                            "description": "落点域（同名多条时用来指定）"}},
            "required": ["title", "applied_ref"]},
        "handler": _mark_evolution_proposal_done,
    },
    "evolution_proposal.reject": {
        "tool_name": "reject_evolution_proposal",
        "label": "驳回知识更新提议",
        "description": "驳回一条待审知识更新提议，必须给出理由（note，会落审计）。不删行；"
                       "驳回前先征得用户确认，并说明“被驳的信号本身是数据”。"
                       "只有待处理状态可以驳回，已处置行不会被改回去。",
        "perm_code": "evolution:manage", "object_key": "knowledge_proposal",
        "read_only": False,
        "schema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "提议标题（与清单一字不差）"},
            "note": {"type": "string", "description": "驳回理由（必填，会落审计）"},
            "target_type": {"type": "string",
                            "enum": ["kb_doc", "scenario", "ontology_object"],
                            "description": "落点域（同名多条时用来指定）"}},
            "required": ["title", "note"]},
        "handler": _reject_evolution_proposal,
    },
    "evolution_digest.run": {
        "tool_name": "run_evolution_digest",
        "label": "立即执行进化归纳",
        "description": "立即跑一轮进化归纳（反馈→候选、候选复核、闭环复查），不等次日定时作业。"
                       "返回本轮汇总与待办分布。归纳失败会显式报错（可能耗时较长），"
                       "不得把「没有新待办」与「作业失败」混为一谈。",
        "perm_code": "evolution:manage", "object_key": "alias_suggestion",
        "read_only": False,
        "schema": {"type": "object", "properties": {}, "required": []},
        "handler": _run_evolution_digest,
    },
    "capability.run_flow": {
        "tool_name": "run_capability_flow",
        "label": "运行能力流程",
        "description": "按系统能力本体的场景发起受控流程（仅限声明 auto 且在服务端白名单内的场景）："
                       "传场景 key 与运行输入，自动步骤按序执行且逐步过权限码；"
                       "人工步骤停在 waiting_human，由人在界面完成后复核推进（AI 不得代做）。"
                       "缺任一步权限时创建前即拒，不会建半截运行。",
        "perm_code": "capability:run", "object_key": "capability_flow", "read_only": False,
        "schema": {"type": "object", "properties": {
            "scenario": {"type": "string",
                         "description": "场景 key（如 ops_content_publish）"},
            "input": {"type": "object",
                      "description": "运行输入（场景 input_schema 声明的业务参数）"},
            "idempotency_key": {"type": "string",
                                "description": "幂等键（可选；缺省按 scenario+input 派生）"}},
            "required": ["scenario", "input"]},
        "handler": _run_capability_flow,
    },
    "decision.list": {
        "tool_name": "list_decision_trees",
        "label": "查看决策树清单",
        "description": "列出当前已**发布生效**的决策建议树（名称/说明/严重级/适用站点/最近一次评估结果）。"
                       "只回业务摘要，不回条件阈值与判定结构（那是口径资产，由人在决策中心看）；"
                       "草案状态的树不出现（草案未生效，拿它回答用户等于报未上线的判断标准）。",
        "perm_code": "decision:read", "object_key": "decision_advice", "read_only": True,
        "schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
            "offset": {"type": "integer", "description": _OFFSET_DESC}},
            "required": []},
        "handler": _list_decision_trees,
    },
    "decision.evaluate": {
        "tool_name": "run_decision_evaluation",
        "label": "跑一次决策建议评估",
        "description": "按已发布的决策树重新取数并判定，返回命中路径、建议动作与**脱敏后**的依据"
                       "（只给指标业务名、阈值与实测值，不给物理表列、SQL 与数据源标识）。"
                       "用于用户问「现在该怎么办」且本轮分析结果不够支撑判定时；"
                       "未命中/未评估都会带原因回来，不得把「没有建议」说成「数据正常」。",
        "perm_code": "decision:read", "object_key": "decision_advice", "read_only": True,
        "schema": {"type": "object", "properties": {
            "tree": {"type": "string", "description": "决策树业务名或标识（先调 list_decision_trees 取名字）"},
            "site": {"type": "string", "description": "可选站点业务名/代码；不传用会话生效站点"},
            "all": {"type": "boolean", "description": "true=评估全部已发布树（用户问「最近有什么要处理的」时用）"}},
            "required": []},
        "handler": _run_decision_evaluation,
    },
    "ontology.update_section": {
        "tool_name": "update_ontology_section",
        "label": "提交本体建模段变更点",
        "description": "按条目身份**局部合并**本体的行为/规则/场景/状态流转/长尾边界，只落草案不级联。"
                       "只传要改的条目：同身份条目做浅合并（未提交的字段保留，不会丢 uses_*/flow），"
                       "新身份条目追加；未点名的条目与其他段一律不动，所以**不需要先读全文再回提**。"
                       "删除必须显式传 remove=[身份值…]，不提交不等于删除。"
                       "actions/state_machines/edge_cases 是对象级声明，必须带 object_key；"
                       "rules/scenarios 是模型级，不传 object_key。"
                       "场景的 uses_objects/uses_actions/uses_rules 与 flow 步骤 action 只能指本模型已有 key"
                       "（跨模型引用会被校验拒）；引用悬空/格式非法会在写入前被拒并回具体错因，"
                       "不会留下“存好了却发不出去”的半截草案。生效需 publish_ontology_model（由人执行）。"
                       "系统能力本体不可用本动作（它由声明目录全量重算）。",
        "perm_code": "ontology:save", "object_key": "ontology_model", "read_only": False,
        "schema": {"type": "object", "properties": {
            "model_id": {"type": "integer", "description": "目标本体模型 ID（先用 list_ontology_models 取）"},
            "section": {"type": "string",
                        "description": "rules(规则) | scenarios(场景/任务流) | actions(行为) | "
                                       "state_machines(状态流转) | edge_cases(长尾边界)"},
            "object_key": {"type": "string",
                           "description": "对象级段必填（actions/state_machines/edge_cases）；"
                                          "rules/scenarios 不传"},
            "items": {"type": "array", "items": {"type": "object"},
                      "description": "要新增或修改的条目数组。身份字段：rules/scenarios/actions 用 key，"
                                     "state_machines 用 dimension，edge_cases 用 name。"
                                     "规则带 type/statement/trigger；场景带 title/goal/uses_*/flow[]；"
                                     "行为带 label/nature；长尾边界带 situation/handling"},
            "remove": {"type": "array", "items": {"type": "string"},
                       "description": "要显式删除的条目身份值（不传=不删）"}},
            "required": ["model_id", "section"]},
        "handler": _update_ontology_section,
    },
}


def action_tool_names() -> list[str]:
    """全部功能动作对应的工具名（供 tool_catalog / 测试核对）。"""
    return [s["tool_name"] for s in FUNCTION_ACTION_SPECS.values()]


def tool_name_for(action_key: str) -> str:
    spec = FUNCTION_ACTION_SPECS.get(action_key)
    return spec["tool_name"] if spec else ""


def qualified_tool_name(action_key: str) -> str:
    """``mcp__datahub_functions__<tool>`` —— 注册与执行授权共用的精确名。"""
    name = tool_name_for(action_key)
    return f"mcp__{SERVER_NAME}__{name}" if name else ""


def shell_tool_names() -> list[str]:
    """两个壳工具名（供 tool_policy 授权与 sdk_tools 注册共用一份清单）。"""
    return [s["name"] for s in SHELL_TOOL_SPECS]


def qualified_shell_name(tool_name: str) -> str:
    return f"mcp__{SERVER_NAME}__{tool_name}"


def is_action_qualified_name(name) -> bool:
    """是否为**动作**精确名（只能经 run_platform_function 派发，不可直接调）。

    动作名留在 ``policy.allowed``/``policy.unavailable`` 里是授权事实（逐动作裁决 +
    面板展示），但它们不再是可直接调用的工具：提示词的「实际工具权限」清单
    必须滤掉它们，否则等于告诉模型“只可用下列工具”又列了一批调不了的入口。
    """
    full = str(name or "")
    if not full.startswith(f"mcp__{SERVER_NAME}__"):
        return False
    bare = full.rsplit("__", 1)[-1]
    return any(spec["tool_name"] == bare for spec in FUNCTION_ACTION_SPECS.values())


def build_function_server(backend: str = "qoder", tool_names=None):
    """构建功能能力的进程内 MCP server —— **只注册两个壳**。

    ``tool_names`` = 本次角色可用的动作工具名（由 ``tool_policy.compile_policy`` 按角色
    权限码裁定后传入）：
      * 空列表 / None → 本会话没有任何功能能力，**连壳也不注册**
        （返回 None）—— 提示词不会宣称能操作，也不留一个“调了只会报错”的空入口；
      * 非空 → 注册 list/run 两个壳，具体可用功能由 ``list_platform_functions`` 实时下发。

    动作本身不再逐个注册（17 份 schema 常驻上下文 = 每轮白付 token）；但动作精确名
    仍在 ``policy.allowed`` 里，``run_platform_function`` 逐动作 ``check_tool`` 用的就是它。
    """
    from backend.modules.mind.execution.sdk_tools.compat import make_server, make_tool

    selected = set(tool_names or ())
    if not selected:
        return None
    unknown = selected - {s["tool_name"] for s in FUNCTION_ACTION_SPECS.values()}
    if unknown:
        raise ValueError(f"存在未知功能工具: {sorted(unknown)}")

    tools = [
        make_tool(backend, s["name"], s["description"], s["schema"], s["handler"],
                  annotations=READONLY_ANNOTATIONS if s["read_only"] else None,
                  qualified_name=qualified_shell_name(s["name"]))
        for s in SHELL_TOOL_SPECS
    ]
    return make_server(backend, SERVER_NAME, tools)
