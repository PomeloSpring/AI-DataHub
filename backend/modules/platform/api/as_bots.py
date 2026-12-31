"""AS-BOT API — 统一"角色化智能体"配置管理.

表: adh_as_bots（角色-AS-BOT 一对一绑定，adh_as_bots.role_id）
一个 AS-BOT 内联 persona/系统提示词/工具集/skills/图表开关,引用共享 MCP 与数据源。
AS-BOT 只绑定到用户角色，不绑定到工作空间。
"""

from backend.common.role_names import is_admin_role
import json
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel, StrictInt

from backend.common.db import execute_query, execute_insert, execute_write
from backend.common.auth import get_current_user

logger = logging.getLogger(__name__)
router = APIRouter()


def _invalidate_config_cache(reason: str) -> None:
    """AS-BOT 配置写入口同批调用：失效配置事实缓存（轮次档 + live 档）。

    口径见 `backend/common/as_bot_config_cache.py`：只缓存配置事实（persona/工具授权
    /知识库清单）。工具级裁决（tool_policy.check_tool）走 live 短 TTL 档，漏挂本钩子
    最多造成一个 TTL 窗口（默认 5s）的旧配置，且表现为一次可见重发（digest 不一致），
    不会多授权。
    """
    from backend.common.as_bot_config_cache import invalidate
    invalidate(reason)


# ── Request models ─────────────────────────────────────────────────

class AsBotPayload(BaseModel):
    as_bot_key: str = ""
    name: str = ""
    display_name: str = ""
    description: str = ""
    category: str = "custom"
    system_prompt: str = ""
    persona: dict = {}
    tools: dict = {}
    mcp_server_ids: list = []
    knowledge_base_ids: list = []
    skills: list = []
    models: list = []
    execution_layer_id: int = 0
    # 回合时限覆盖（NULL/不传 = 沿用 Harness 配置）。值域在 _validate_turn_limits 把关，
    # 消费点 secure_sdk.resolve_turn_limits 同一组常量，不做静默回落。
    turn_timeout_s: Optional[StrictInt] = None
    max_tool_rounds: Optional[StrictInt] = None
    chart_enabled: bool = True
    permission_mode: str = "inherit"
    # 会话表面：chat=问数界面 / studio=Studio 界面。**与授权来源无关**（grant_source 是
    # 可达性，本字段是界面归属），所以新域的问数型助手不会继承 Studio 外壳。
    chat_surface: str = "chat"
    workspace_id: int = 0
    is_active: bool = True
    # 双语：{field: {locale: text}}；仅 display_name/description 支持 en-US
    i18n: dict = {}


class AsBotUpdate(BaseModel):
    as_bot_key: Optional[str] = None
    name: Optional[str] = None
    display_name: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    system_prompt: Optional[str] = None
    persona: Optional[dict] = None
    tools: Optional[dict] = None
    mcp_server_ids: Optional[list] = None
    knowledge_base_ids: Optional[list] = None
    skills: Optional[list] = None
    models: Optional[list] = None
    # 历史缺陷：本模型原先**没有** execution_layer_id，而前端保存时整行回传 ——
    # pydantic 静默丢弃未知字段，结果「AS-BOT 配置」页改 Harness 绑定永远保存不生效
    # （配置面有、写不进去）。补上字段并按 model_fields_set 处理显式 null（= 跟随默认层）。
    execution_layer_id: Optional[int] = None
    # 回合时限覆盖：显式 null = 清空回“沿用 Harness”（与“不传”不是一回事）
    turn_timeout_s: Optional[StrictInt] = None
    max_tool_rounds: Optional[StrictInt] = None
    chart_enabled: Optional[bool] = None
    permission_mode: Optional[str] = None
    chat_surface: Optional[str] = None
    workspace_id: Optional[int] = None
    is_active: Optional[bool] = None
    # 双语覆盖层（更新时不合并、直接替换：编辑器提交的就是当前完整值）
    i18n: Optional[dict] = None



# ── helpers ────────────────────────────────────────────────────────

# 这些 JSON 列 GET 时必须反序列化成对象再下发：前端表单把整行铺进 payload 原样回传，
# 若这里漏掉某列，它就会以 JSON 字符串 round-trip，保存时被 pydantic(dict)拒收。
# （历史缺陷：i18n 漏解析 → "Input should be a valid dictionary"）
_JSON_FIELDS = ("persona", "tools", "mcp_server_ids", "knowledge_base_ids", "skills", "models", "i18n")
_LIST_FIELDS = ("mcp_server_ids", "knowledge_base_ids", "skills", "models")


CHAT_SURFACES = ("chat", "studio")
#: 只能有一个 AS-BOT 承担的表面。Studio 界面（暗色壳 / `@` 目标域 / 历史隔离）按「唯一」设计：
#: 出现两个会让一次会话落在哪个界面取决于查询顺序（用户视角=串界面），所以写入口当场拒。
SINGLE_SURFACE = ("studio",)


def _validate_chat_surface(value: str, bot_key: str = "") -> str:
    """值域 + 唯一性校验：非法值与"第二个 Studio 表面"都当场 422，不留到运行时猜。"""
    surface = str(value or "chat").strip().lower()
    if surface not in CHAT_SURFACES:
        raise HTTPException(422, "会话表面只能是 chat 或 studio（收到 " + repr(value) + "）")
    if surface in SINGLE_SURFACE:
        placeholders = ", ".join(["%s"] * len(SINGLE_SURFACE))
        rows = execute_query(
            f"SELECT as_bot_key FROM adh_as_bots WHERE chat_surface IN ({placeholders}) "
            "AND as_bot_key <> %s", (surface, bot_key or "")) or []
        if rows:
            raise HTTPException(
                422, f"已有一个 Studio 表面的智能体「{rows[0]['as_bot_key']}」："
                       "Studio 界面只认一个归属，请把新助手设为 chat 或先改另一个")
    return surface


def _ensure_columns():
    """幂等确保 adh_as_bots 含 knowledge_base_ids / models 列(镜像 knowledge_bases 的建表自愈).

    旧库未跑对应 migration 时自动补列,避免 INSERT/UPDATE 报错。
    """
    for ddl in (
        "ALTER TABLE adh_as_bots ADD COLUMN knowledge_base_ids JSON "
        "COMMENT '引用的共享知识库 ID 列表' AFTER datasource_ids",
        "ALTER TABLE adh_as_bots ADD COLUMN models JSON "
        "COMMENT 'Chat 端可选模型列表(model_ref 字符串数组)' AFTER skills",
        "ALTER TABLE adh_as_bots ADD COLUMN chat_surface VARCHAR(16) NOT NULL DEFAULT 'chat' "
        "COMMENT '会话表面: chat=问数界面 / studio=Studio 界面' AFTER permission_mode",
    ):
        try:
            execute_write(ddl)
            logger.info("[AS-BOTs] applied: %s", ddl.split("ADD COLUMN")[1].split(" ")[0])
        except Exception as e:  # noqa: BLE001  (1060 duplicate column 等,视为已存在)
            logger.debug("[AS-BOTs] ensure column skipped: %s", e)


# 服务加载即自愈列结构
_ensure_columns()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _normalize(row: dict) -> dict:
    for f in _JSON_FIELDS:
        val = row.get(f)
        default = [] if f in _LIST_FIELDS else {}
        if isinstance(val, str):
            try:
                row[f] = json.loads(val)
            except (json.JSONDecodeError, TypeError):
                row[f] = default
        elif val is None:
            row[f] = default
    for k in ("created_at", "updated_at"):
        if hasattr(row.get(k), "isoformat"):
            row[k] = row[k].isoformat()
    return row


# ── AS-BOT CRUD ─────────────────────────────────────────────────────

@router.get("/")
def list_as_bots():
    """列出所有 AS-BOT（AS-BOT 只绑定到角色，不绑定到工作空间）。"""
    try:
        rows = execute_query("SELECT * FROM adh_as_bots ORDER BY name")
        return [_normalize(dict(r)) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.error("List as-bots failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/roles")
def list_roles():
    """角色列表(供 AS-BOT 角色绑定下拉)."""
    try:
        rows = execute_query("SELECT id, name, display_name FROM adh_roles ORDER BY id")
        return [dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.error("List roles failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


# 工具目录展示元数据(供 AS-BOT 编辑器渲染): 以 TOOL_SERVER_TOOLS 为权威工具 清单,
# 这里只补中文标签; 新增工具未登记标签时回退原始名(仍会展示, 不丢失)。
# 元组第三位是能力类别(category): data=数据查询工具(答数据问题)/ platform=平台操作工具
# (建模/看板/资产/系统，操作平台用，不用于答数据问题) / aux=辅助机制。配置页按此分区，
# 与 LLM 发现清单的 domain 路由同口径（选工具先定域：数据问题不拿平台工具答）。
_TOOL_GROUP_META = {
    "catalog": ("元数据检索", "数据目录类工具(物理表/列/数据源, 对 LLM 相对敏感)", "data"),
    "semantic": ("业务语义", "统一语义层主路(发现对象/指标/知识 + 声明式查询)", "data"),
    "query": ("SQL 执行", "nl2sql 受治理旁路: check_sql 预检 + execute_sql 只读 执行(均经权限/RLS/审计)", "data"),
    "ontology": ("本体模型", "本体建模与元数据管理工具 + 指标/维度字典写(口径唯 一权威; 本体写按权限码裁决、改动落草案需发布)", "platform"),
    "screen": ("可视化大屏", "直建/管理数据大屏 + 字模库(逐图落数据集再挂图, 取 数走治理入口)", "platform"),
    "system": ("系统运营", "本系统只读运营/可观测能力(仅管理员)", "platform"),
    "assets": ("工作空间资产", "会话产物与磁盘治理(资产清单/归档收藏/配额用量/两步确认清理)", "platform"),
    "lineage": ("血缘链路", "查平台已算好的血缘：上游取自哪张表、下游影响谁、数 据新不新"
                            "（答案来自 DAG 编排/执行期 SQL/元数据关系，禁止模型自编图谱）", "data"),
    "memory": ("用户记忆", "个人跨会话稳定偏好/口径纠错的读写(仅作用于本人记忆行, 不返回业务数据行; 严禁存会话上下文)", "aux"),
    "render": ("交付渲染机", "交付形态渲染机(模型在单图/整份文档间自选): 正文落 受管文档对象、消息内只留引用;"
                          " 服务端只把能力硬门与 HTML 体检, 不替模型判“该不该用 整页文档”", "aux"),
    # skills 组（技能细则按需加载）不登记标签：它是机制组，不在本目录渲染（见
    # sdk_tools.MECHANISM_GROUPS）；登记了却没消费方就是配了看不见的空承诺。
}
_TOOL_LABELS = {
    "search_metadata": "元数据搜索", "get_table_schema": "表结构", "list_datasources": "数据源列表",
    "explore_lakehouse": "湖仓目录浏览",
    "knowledge_search": "知识检索", "get_metrics": "指标", "get_glossary": "术语",
    "query_by_tags": "标签查询", "run_semantic_query": "语义查询",
    # 多跳业务网络：与知识检索/语义查询同卡（category 跟组=data），不归 _TOOL_CATEGORY_OVERRIDES
    "traverse_business_network": "业务网络",
    # 查询数据集（预制 SQL + field_config）：序列型问题（会话内页面序列/用户级沉默分层/
    # 同期群留存/窗口漏斗）唯一通道，与语义查询同属取数主路（category 跟组=data）。
    "list_datasets": "数据集清单", "query_dataset": "查询数据集",
    # 实时探量（总量+分桶）：与 needs_probe 回抛成对，取数策略靠真实量级而非元数据快照
    "probe_object_scale": "数据量级探量",
    # 分析场景按需检索（只读）：与触发词自动注入同门控，只是把“按域检一下”交给模型按需发起
    "search_analysis_scenarios": "分析场景检索",
    "check_sql": "SQL 校验", "execute_sql": "执行 SQL", "export_query_file": "导出文件",
    "convert_workspace_file": "工作区文件转换",
    "search_ontology": "搜索本体", "get_ontology_model": "模型详情", "list_ontology_models": "模型列表",
    "get_metadata_summary": "元数据摘要", "generate_ontology_draft": "取归纳素材", "save_ontology_draft": "提交草案*",
    "save_ontology_model": "保存模型*", "activate_ontology_model": "激活模型*", "import_ontology_yaml": "导入YAML*",
    "save_metric": "存指标字典*", "save_dimension": "存维度字典*",
    # 本体写权限化（2026-10-26）：不补中文标签会在 AS-BOT 编辑器里显示成裸英文、像不可选项
    "add_ontology_objects": "新增本体对象*", "update_ontology_object": "修改本体对象*",
    "publish_ontology_model": "发布本体草案*",
    "create_data_screen": "创建大屏*", "get_data_screen": "查看大屏", "update_data_screen_chart": "更新图表*",
    # 板级入口：按名找板 → 原地改板（改名/加图/删图/重排）→ 确认后删板（不可逆）
    "list_data_screens": "看板清单", "update_data_screen": "修改看板*", "delete_data_screen": "删除看板*",
    "list_dashboard_groups": "看板组合", "manage_dashboard_groups": "管理看板组合*",
    "list_vis_components": "字模列表", "get_vis_component": "字模详情", "save_vis_component": "存为字模*",
    "system_usage": "用量统计", "system_overview": "系统概览",
    "system_capability_plan": "任务流计划",
    "asset_list": "资产清单", "asset_get": "读取资产", "asset_archive": "归档收藏*",
    "disk_status": "磁盘用量", "cleanup_candidates": "清理候选", "cleanup_execute": "执行清理*",
    "get_lineage": "血缘链路",
    "save_memory": "保存记忆*", "list_memory": "记忆列表", "delete_memory": "删除记忆*",
    "render_html": "交付 HTML 报告*", "render_chart": "交付图表*", "render_report": "交付结构化报告*",
    "render_diagram": "交付画布图*",
}


# 逐工具类别覆盖（默认跟组）：语义组里的「目录查询」三件（指标定义/术语/标签查询）
# 2026-11-27 拍板归系统工具（操作指标/术语/标签时查定义、看口径、维护字典用），
# 取数问答不调用（prompt SEMANTIC_QUERY_RULES「系统工具边界」同口径）。配置页与
# LLM 域路由看到同一份分类，避免“指标定义”被当成取数链工具。
_TOOL_CATEGORY_OVERRIDES = {
    "get_metrics": "platform",
    "get_glossary": "platform",
    "query_by_tags": "platform",
}


@router.get("/tools/catalog")
def tool_catalog(user: dict = Depends(get_current_user)):
    """AS-BOT 编辑器的工具目录 —— **两个正交维度分区返回**。

    ``groups`` (source=as_bot_config)：系统数据工具（nl2sql / execute_sql /
    知识库检索 / 语义查询…），由 ``as_bot.tools.mcp`` 逐工具勾选。
    ``functions`` (source=role_inherited)：菜单/权限码背后的平台功能动作，
    **从角色权限码自动继承**，这里只能做减法（不能开），每项附不可用原因。

    两个维度分开是为了避免把「看板页能读指标」误当成「可以执行 SQL」。
    """
    from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS, MECHANISM_GROUPS
    from backend.modules.mind.execution.tool_catalog import TOOL_CATALOG
    from backend.core import perm_link
    from backend.modules.mind.execution import function_tools
    from backend.core.role_service import role_service

    # 机制组不在授权面渲染（渐进披露等平台机制不是管理员可调的能力开关，见
    # sdk_tools.MECHANISM_GROUPS）：面板里出现一个“默认生效但显示未勾”的复选框，
    # 只会诱导人随手勾一下把默认策略变成显式配置。
    groups = [
        {"group": g,
         "source": "as_bot_config",
         "label": _TOOL_GROUP_META.get(g, (g, "", "aux"))[0],
         "desc": _TOOL_GROUP_META.get(g, (g, "", "aux"))[1] or "按实际工具名授权，未勾 选即禁止",
         "category": _TOOL_GROUP_META.get(g, (g, "", "aux"))[2],
         "tools": [{"name": n, "label": _TOOL_LABELS.get(n, n),
                   "category": _TOOL_CATEGORY_OVERRIDES.get(
                       n, _TOOL_GROUP_META.get(g, (g, "", "aux"))[2])} for n in names]}
        for g, (_, names) in TOOL_SERVER_TOOLS.items() if g not in MECHANISM_GROUPS
    ]

    try:
        perms = role_service.get_user_role_ai_perms(
            int(user.get("user_id") or 0), int(user.get("workspace_id") or 0))
    except Exception as e:  # noqa: BLE001
        logger.error("读取角色权限码失败: %s", e)
        # 不静默返回空清单：宁可让编辑器显式报错，也不让人以为"没功能可用"
        raise HTTPException(status_code=500, detail="读取功能能力清单失败，请稍后重试") from e

    try:
        menu_gates = role_service.get_menu_ai_gates()
    except Exception as e:  # noqa: BLE001
        logger.error("读取菜单功能权限失败: %s", e)
        # 与权限码同口径：不静默当成“无菜单限制”，否则面板会显示得比实际裁决宽。
        raise HTTPException(status_code=500, detail="读取菜单功能权限失败，请稍后重试") from e

    allowed, denied, denied_codes = perm_link.resolve_function_actions(
        function_tools.FUNCTION_ACTION_SPECS, perms, menu_gates=menu_gates)
    functions = {
        "source": "role_inherited",
        "desc": "平台功能动作，从角色权限码自动继承（同时受菜单功能权限裁剪）；此处只能关闭（减法），不能开启",
        "items": [
            {"action_key": action,
             "name": spec["tool_name"],
             "label": spec["label"],
             "desc": spec["description"],
             "object_key": spec["object_key"],
             "perm_code": spec["perm_code"],
             "read_only": bool(spec["read_only"]),
             "available": action in allowed,
             "level": allowed.get(action, "none"),
             "reason": denied.get(action, ""),
             "reason_code": denied_codes.get(action, "")}
            for action, spec in sorted(function_tools.FUNCTION_ACTION_SPECS.items())
        ],
    }
    return {"standard": TOOL_CATALOG, "groups": groups, "functions": functions}


# ── 角色级额外授权（Studio / Quest 双模式）───────────────────────────
#
# 必须登记在 `GET /{as_bot_id}` **之前**：FastAPI 按注册顺序匹配，
# `/role-grants` 否则会被 `/{as_bot_id}` 抢先命中（as_bot_id="role-grants" → 422）。

def _invalidate_grant_caches(reason: str) -> None:
    """授权写入口同批失效两层缓存。

    1. `as_bot_config_cache` —— 轮次起点/工具级裁决的解析事实（失效后 digest 不一致即显式重发）；
    2. `conversation_cache` 的 `as_bots:` 前缀 —— Chat 端模式切换器候选清单
       （TTL 30s；不失效则撤权后切换器仍展示已撤的 AS-BOT，表现为「点了报未授权」）。
    """
    _invalidate_config_cache(reason)
    from backend.common.ttl_cache import conversation_cache
    conversation_cache.invalidate_prefix("as_bots:")


class RoleAsBotGrantPayload(BaseModel):
    role_id: int
    as_bot_key: str


@router.get("/role-grants")
def list_role_as_bot_grants(role_id: int = Query(0, description="按角色过滤；0 = 全部")):
    """列出角色级额外 AS-BOT 授权，以及**可被授权**的 AS-BOT 清单。

    可授权清单给 UI 选择框用（ui-resource-display：选 name，不手填 as_bot_key）；
    同时带 `bound_role_display_name` 作为次要信息，提示该 AS-BOT 是否已 1:1 绑定某个角色。
    """
    try:
        sql = (
            "SELECT g.id, g.role_id, g.as_bot_key, g.created_at, "
            "       r.name AS role_name, r.display_name AS role_display_name, "
            "       b.name AS as_bot_name, b.display_name AS as_bot_display_name, "
            "       b.description AS as_bot_description, b.is_active AS as_bot_is_active "
            "  FROM adh_role_as_bot_grants g "
            "  LEFT JOIN adh_roles r ON r.id = g.role_id "
            "  LEFT JOIN adh_as_bots b ON b.as_bot_key = g.as_bot_key"
        )
        params: tuple = ()
        if role_id:
            sql += " WHERE g.role_id = %s"
            params = (int(role_id),)
        rows = execute_query(sql + " ORDER BY r.id, b.name", params) or []
        grants = []
        for r in rows:
            row = dict(r)
            if hasattr(row.get("created_at"), "isoformat"):
                row["created_at"] = row["created_at"].isoformat()
            grants.append(row)

        grantable = [
            {
                "as_bot_key": r["as_bot_key"],
                "name": r.get("name") or r["as_bot_key"],
                "display_name": r.get("display_name") or r.get("name") or r["as_bot_key"],
                "description": r.get("description") or "",
                "role_id": r.get("role_id"),
                "bound_role_display_name": r.get("bound_role_display_name") or "",
            }
            for r in (execute_query(
                "SELECT b.as_bot_key, b.name, b.display_name, b.description, b.role_id, "
                "       r.display_name AS bound_role_display_name "
                "  FROM adh_as_bots b LEFT JOIN adh_roles r ON r.id = b.role_id "
                " WHERE b.is_active = 1 ORDER BY b.name") or [])
        ]
        return {"grants": grants, "grantable": grantable}
    except Exception as e:  # noqa: BLE001
        logger.error("List role as-bot grants failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/role-grants")
def create_role_as_bot_grant(req: RoleAsBotGrantPayload):
    """把一个 AS-BOT 额外授予某个角色（Studio 模式入口）。

    写时就校存在性：授权给不存在的角色 / 停用或不存在的 AS-BOT，症状是「切换器里
    根本不出现」，原因藏在配置里；这里把它挡在入口并说清怎么改。
    """
    role = execute_query("SELECT id, name, display_name FROM adh_roles WHERE id = %s",
                         (int(req.role_id),), fetchone=True)
    if not role:
        raise HTTPException(422, f"角色不存在（id={req.role_id}），请刷新后重新选择。")
    bot = execute_query("SELECT as_bot_key, name, display_name, is_active FROM adh_as_bots "
                        "WHERE as_bot_key = %s", (req.as_bot_key,), fetchone=True)
    if not bot:
        raise HTTPException(422, f"AS-BOT「{req.as_bot_key}」不存在，请刷新后重新选择。")
    if not bot.get("is_active"):
        raise HTTPException(422, f"AS-BOT「{bot.get('display_name') or bot.get('name')}」已停用，"
                                 "请先启用它再授权。")
    try:
        grant_id = execute_insert(
            "INSERT INTO adh_role_as_bot_grants (role_id, as_bot_key, created_at) "
            "VALUES (%s, %s, %s)",
            (int(req.role_id), req.as_bot_key, _now()),
        )
    except Exception as e:  # noqa: BLE001
        # uk_role_as_bot 冲突 = 重复授权；其余错误不吞成 500 以外的假象
        if "Duplicate" in str(e) or "1062" in str(e):
            raise HTTPException(400, "该角色已获得这个 AS-BOT 的额外授权，无需重复授权。") from e
        logger.error("Create role as-bot grant failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    _invalidate_grant_caches(f"create_role_as_bot_grant role={req.role_id} key={req.as_bot_key}")
    return {"id": grant_id, "success": True}


@router.delete("/role-grants/{grant_id}")
def delete_role_as_bot_grant(grant_id: int):
    """撤销一条角色级额外授权（撤权后已绑定该 AS-BOT 的会话会因 digest 不一致被显式重发）。"""
    row = execute_query("SELECT id, role_id, as_bot_key FROM adh_role_as_bot_grants WHERE id = %s",
                        (int(grant_id),), fetchone=True)
    if not row:
        raise HTTPException(status_code=404, detail="授权记录不存在")
    try:
        execute_write("DELETE FROM adh_role_as_bot_grants WHERE id = %s", (int(grant_id),))
    except Exception as e:  # noqa: BLE001
        logger.error("Delete role as-bot grant failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    _invalidate_grant_caches(
        f"delete_role_as_bot_grant role={row.get('role_id')} key={row.get('as_bot_key')}")
    return {"success": True}


@router.get("/{as_bot_id}")
def get_as_bot(as_bot_id: int):
    row = execute_query("SELECT * FROM adh_as_bots WHERE id = %s", (as_bot_id,), fetchone=True)
    if not row:
        raise HTTPException(status_code=404, detail="AS-BOT not found")
    return _normalize(dict(row))


def _check_execution_layer(layer_id) -> None:
    """AS-BOT 绑定的执行层在写时就校存在性与启用状态（错配置当场报 422）。

    为什么不等到问答时才发现：绑一条不存在/已停用的层，症状是“每次对话都起不来”，
    而原因藏在执行层页里。写时校验把问题挡在配置入口，文案直接说清怎么改。
    健康检查（心跳 / CLI 可达）仍留给运行时裁决，不在保存时跑子进程探测。
    工作空间绑定关系也在运行时裁决（`service.pick_layer_for_as_bot`），
    因为 AS-BOT 本身可以跨工作空间复用，此处无法确定“哪个工作空间”。
    """
    lid = int(layer_id or 0)
    if not lid:
        return  # 0/None = 跟随工作空间默认执行层，是合法状态
    from backend.modules.mind.execution import service as exec_service

    row = exec_service.get_layer(lid)
    if not row:
        raise HTTPException(422, f"Harness 不存在（id={lid}）。请重新选择，或置空以跟随工作空间默认 Harness。")
    if row.get("status") != "active":
        raise HTTPException(
            422, f"Harness「{row.get('display_name') or row.get('name')}」已停用，"
                 "请先在「Harness」页启用它再绑定。")


def _validate_turn_limits(turn_timeout_s, max_tool_rounds) -> None:
    """回合时限覆盖在**写入口**把关（与 Harness 侧 `_validate_layer_config` 同一纪律）。

    消费点 `secure_sdk.resolve_turn_limits` 只认同一组常量，0 / 负数 / 越界 / 非整数
    在那里是显式报错而非静默回落；这里提前拒，是为了让管理员在配置页就看到原因，
    而不是等某个回合跑不起来才去查日志。留空（None）= 不覆盖，沿用 Harness 配置。
    """
    from backend.modules.mind.execution import secure_sdk

    checks = (
        ("回合时长上限(turn_timeout_s)", turn_timeout_s,
         secure_sdk.TURN_TIMEOUT_MIN_S, secure_sdk.TURN_WALL_CEILING_S),
        ("单轮工具调用上限(max_tool_rounds)", max_tool_rounds,
         secure_sdk.MAX_TOOL_ROUNDS_MIN, secure_sdk.MAX_TOOL_ROUNDS_MAX),
    )
    for label, value, low, high in checks:
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise HTTPException(
                422, f"{label}必须是 {low}~{high} 的整数，当前值 {value!r}；"
                     "留空表示沿用 Harness 配置")


@router.post("/")
def create_as_bot(req: AsBotPayload):
    if not req.name and not req.as_bot_key:
        raise HTTPException(status_code=400, detail="name / as_bot_key 至少填一个")
    from backend.modules.mind.execution.tool_policy import compile_policy
    try:
        compile_policy(req.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    key = req.as_bot_key or req.name
    existing = execute_query("SELECT id FROM adh_as_bots WHERE as_bot_key = %s", (key,), fetchone=True)
    if existing:
        raise HTTPException(status_code=400, detail=f"as_bot_key '{key}' 已存在")
    _check_execution_layer(req.execution_layer_id)  # 在 try 外：配置错误要报 422，不能裹成 500
    _validate_turn_limits(req.turn_timeout_s, req.max_tool_rounds)
    _validate_tools_payload(req.tools or {})
    now = _now()
    try:
        as_bot_id = execute_insert(
            """INSERT INTO adh_as_bots
               (as_bot_key, name, display_name, description, category, system_prompt,
                persona, tools, mcp_server_ids, knowledge_base_ids, skills, models,
                execution_layer_id, turn_timeout_s, max_tool_rounds, chart_enabled,
                permission_mode, chat_surface, is_active, workspace_id, i18n,
                created_at, updated_at, created_by)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'admin')""",
            (
                key, req.name or key, req.display_name, req.description, req.category,
                req.system_prompt,
                json.dumps(req.persona or {}, ensure_ascii=False),
                json.dumps(req.tools or {}, ensure_ascii=False),
                json.dumps(req.mcp_server_ids or [], ensure_ascii=False),
                json.dumps(req.knowledge_base_ids or [], ensure_ascii=False),
                json.dumps(req.skills or [], ensure_ascii=False),
                json.dumps(req.models or [], ensure_ascii=False),
                int(req.execution_layer_id or 0) or None,
                req.turn_timeout_s,
                req.max_tool_rounds,
                1 if req.chart_enabled else 0,
                req.permission_mode,
                _validate_chat_surface(req.chat_surface, req.as_bot_key or req.name),
                1 if req.is_active else 0,
                req.workspace_id or 0,
                json.dumps(req.i18n or {}, ensure_ascii=False),
                now, now,
            ),
        )
        _invalidate_config_cache(f"create_as_bot key={key} id={as_bot_id}")
        return {"id": as_bot_id, "as_bot_key": key, "success": True}
    except Exception as e:  # noqa: BLE001
        logger.error("Create as-bot failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


def _validate_tools_payload(tools: dict) -> None:
    """工具面写入前校验（包含新的 `tools.delegates`），失败回 422。

    为何不拖到运行时：委派 key 写错名字或超上限时，运行侧只会表现为“提示词里没这一段、
    模型从不委派”——那类静默不生效比直接报错难排得多（与角色授权写时校 bot 存在同一取向）。
    目标不存在/已停用同样当场拒：一个不存在的子智能体永远进不了生效集，留着就是空气承诺。
    """
    from backend.modules.mind.execution.tool_policy import normalize_tools
    try:
        normalized = normalize_tools(tools)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    delegates = normalized.get("delegates") or []
    if not delegates:
        return
    placeholders = ", ".join(["%s"] * len(delegates))
    rows = execute_query(
        f"SELECT as_bot_key, is_active FROM adh_as_bots WHERE as_bot_key IN ({placeholders})",
        tuple(delegates)) or []
    found = {str(r["as_bot_key"]): bool(r["is_active"]) for r in rows}
    missing = [k for k in delegates if k not in found]
    if missing:
        raise HTTPException(422, "可协调智能体不存在：" + "、".join(missing)
                            + "（请先到「AS-BOT 配置」创建该助手，或从清单里移除）")
    inactive = [k for k in delegates if not found.get(k)]
    if inactive:
        raise HTTPException(422, "可协调智能体已停用：" + "、".join(inactive)
                            + "（启用后才能委派，不得配一个调不到的入口）")
    # key 形状必须能当 CLI 侧的 agent 名：实测只能取字母/数字开头 + [._-]。
    # 不在此拒的话，带空格的 key（历史 AS-BOT 里确实存在）会整行通过校验，
    # 到运行时才被 `build_agent_definition` 丢掉 —— 那就是本函数注释想防的“空气承诺”。
    from backend.modules.mind.execution import agent_skills_compat as asc
    bad_name = []
    for k in delegates:
        try:
            asc.validate_agent_key(k)
        except ValueError:
            bad_name.append(k)
    if bad_name:
        raise HTTPException(422, "可协调智能体的 key 不能作为子智能体名：" + "、".join(bad_name)
                            + "（只能由字母/数字开头，后接字母、数字、下划线、点或短横）。"
                              "请在「AS-BOT 配置」把该助手的 key 改成合规写法，或从清单里移除。")


@router.put("/{as_bot_id}")
def update_as_bot(as_bot_id: int, req: AsBotUpdate, user: dict = Depends(get_current_user)):
    # 系统内置 AS-BOT 仅 admin 可编辑
    existing = execute_query("SELECT * FROM adh_as_bots WHERE id = %s", (as_bot_id,), fetchone=True)
    if not existing:
        raise HTTPException(status_code=404, detail="AS-BOT not found")
    if existing.get("is_builtin") and not is_admin_role(user.get("role")):
        raise HTTPException(status_code=403, detail="系统内置 AS-BOT 仅管理员可编辑")
    data = req.model_dump(exclude_none=True)
    # 工具授权形状校验（外部工具与 MCP 绑定必须自洽）：改工具面时按"合并后的整行"编译，
    # 不能只看这次传进来的片段 —— 片段合法但与存量 mcp_server_ids 冲突同样要当场拒。
    if "tools" in data or "mcp_server_ids" in data:
        from backend.modules.mind.execution.tool_policy import compile_policy
        try:
            merged = {**_normalize(dict(existing)), **data}
            compile_policy(merged)
            _validate_tools_payload(merged.get("tools") or {})
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    # 显式传了 null 的字段（清空回“沿用上层”）不能被 exclude_none 吞掉：清空与“没传”是两件事。
    explicit = set(req.model_fields_set)
    limit_fields = explicit & {"turn_timeout_s", "max_tool_rounds"}
    if "execution_layer_id" in explicit:
        # 写时就校可用性：错 id 存进去只会在以后每一次问答才爆，排查成本高
        _check_execution_layer(req.execution_layer_id)
    if limit_fields:
        _validate_turn_limits(
            req.turn_timeout_s if "turn_timeout_s" in explicit else None,
            req.max_tool_rounds if "max_tool_rounds" in explicit else None)
    if not data and not (explicit & {"execution_layer_id", "turn_timeout_s", "max_tool_rounds"}):
        return {"success": True, "message": "No changes"}
    updates, params = [], []
    for field in ("as_bot_key", "name", "display_name", "description", "category",
                  "system_prompt", "permission_mode", "workspace_id"):
        if field in data:
            updates.append(f"{field} = %s")
            params.append(data[field])
    # chat_surface 不进上面的裸写循环：值域与「Studio 只认一个」必须当场校。
    if "chat_surface" in data:
        updates.append("chat_surface = %s")
        params.append(_validate_chat_surface(data["chat_surface"],
                                             existing.get("as_bot_key") or ""))
    if "execution_layer_id" in explicit:
        updates.append("execution_layer_id = %s")
        params.append(int(req.execution_layer_id or 0) or None)
    for field in ("turn_timeout_s", "max_tool_rounds"):
        if field in explicit:
            updates.append(f"{field} = %s")
            params.append(getattr(req, field))  # None = 清空回“沿用 Harness”
    for field in ("persona", "tools", "mcp_server_ids", "knowledge_base_ids", "skills", "models",
                  "i18n"):
        if field in data:
            updates.append(f"{field} = %s")
            params.append(json.dumps(data[field], ensure_ascii=False))
    if "chart_enabled" in data:
        updates.append("chart_enabled = %s")
        params.append(1 if data["chart_enabled"] else 0)
    if "is_active" in data:
        updates.append("is_active = %s")
        params.append(1 if data["is_active"] else 0)
    updates.append("updated_at = %s")
    params.append(_now())
    params.append(as_bot_id)
    try:
        execute_write(f"UPDATE adh_as_bots SET {', '.join(updates)} WHERE id = %s", params)
        _invalidate_config_cache(f"update_as_bot id={as_bot_id}")
        return {"success": True}
    except Exception as e:  # noqa: BLE001
        logger.error("Update as-bot failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{as_bot_id}")
def delete_as_bot(as_bot_id: int):
    row = execute_query("SELECT is_builtin, name, role_id FROM adh_as_bots WHERE id = %s", (as_bot_id,), fetchone=True)
    if not row:
        raise HTTPException(status_code=404, detail="AS-BOT not found")
    # 角色-AS-BOT 一对一绑定: AS-BOT 不允许直接删除，必须通过删除角色联动删除
    raise HTTPException(
        status_code=400,
        detail=f"AS-BOT「{row.get('name')}」与角色绑定，不允许直接删除。请通过删除对应角色来联动删除 AS-BOT。"
    )
