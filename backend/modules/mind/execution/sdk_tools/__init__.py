"""SDK 进程内自定义工具 — 通过 qodercn-agent-sdk @tool 注册.

工具 handler 运行在 datamind 进程内,直接调用现有 service 层,
不走网络;工作空间/用户上下文由 SDK 适配器派发时经
ExecutionContextVar 注入(见 context.py)。

工具组(由 AS-BOT 能力按"逐个工具"粒度勾选控制启用):
- catalog:  search_metadata / get_table_schema / list_datasources
- semantic: get_metrics / get_glossary / query_by_tags / knowledge_search / run_semantic_query
- query:    check_sql(治理预检) / execute_sql(受治理只读执行;由 AS-BOT 显式授权)
- ontology: 本体建模工具 + 指标/维度字典写(save_metric / save_dimension)
            (本体写只可作用于系统本体 kind='system';字典写受 ontology:save 权限码把关,
             只落库+审计, 图谱/上云级联由用户在建模页显式触发)
- memory:   save_memory / list_memory / delete_memory
            (用户记忆: 只读写本人行的稳定偏好/口径, 不返回业务数据行, 严禁存会话上下文)
- render:   render_html / render_chart / render_report / render_diagram
            (交付形态**渲染机**: 模型自选通道, 服务端只拒「HTML 做不到/会泄露」的能力硬门,
             不替模型判「该不该用整份文档」; 正文落 adh_render_documents, 消息内只留引用块;
             render_diagram 只存拓扑 spec、**不存主题快照**，画布样式渲染时从字模库解析)
- skills:   load_skill_guide
            (技能作业细则的**按需加载口** = 渐进披露第二层: 「已绑定技能」清单常驻一句话
             description，本轮触发词命中里**得分最高的一份正文照常常驻**，其余由模型判断需要时
             自己取回正文（实测全交给模型自觉不可靠：三轮重问零调用）。它是**机制组**
             （MECHANISM_GROUPS）: 不进 AS-BOT 授权面，绑定≥2 个技能时由 tool_policy 按事实
             自动接入；关掉渐进披露只能直接写 AS-BOT JSON 的 `mcp.skills: []`（应急回退阀）。
             未接入时 prompt_composer 回到“按触发词自动展开正文”，不会丢细则)
- ask:      ask_user
            (向用户提问并给 2~4 个候选选项：口径缺失/多义时"先问再取数"的结构化出口。
             问题与候选经执行层 ask_user 事件**立刻**下发成前端选项卡，工具调用同流挂起，
             用户点选后作答作为该次调用的返回值直接回到本轮推理（不新开一轮）；
             等待有上限（默认 120s），超时/取消同样把事实回给模型。它同样是
             **机制组**：判据是"该助手本来就配了工具"，不新增第二套授权面；关闭写
             AS-BOT JSON 的 `mcp.ask: []`。无人值守链路不注册它——那里用 needs_clarification)

平台内置的 MCP 服务（如 Elasticsearch）**不归入本文件的工具组**，而是作为
adh_mcp_servers 的内置行在 AS-BOT「引用 MCP 服务」里绑定与逐工具授权，
由 sdk_tools/external_tools.py 分派到进程内 handler（注册表见 execution/builtin_mcp.py）。
同一能力只保留一个配置入口，避免“数据工具组 + MCP 服务”双口径。

设计理念:代码不再硬删任何工具组,工具的去留完全下放到 AS-BOT 的"工具权限"粒度配置
(as_bot.tools.mcp 逐工具勾选)。未选中的工具不会被注册进 MCP server,LLM 无从调用。
统一语义层仍是主路:prompt_composer 的 SEMANTIC_QUERY_RULES 引导 LLM 优先用
run_semantic_query;execute_sql 仅在 AS-BOT 显式勾选后才出现。

handler 只写一份(SDK 无关),经 compat.py 用指定后端
(qoder / claude)的 @tool 包装;见 build_tool_servers()。
"""

import logging

from backend.modules.mind.execution.sdk_tools.ask_tools import build_ask_server
from backend.modules.mind.execution.sdk_tools.catalog_tools import build_catalog_server
from backend.modules.mind.execution.sdk_tools.asset_tools import build_assets_server
from backend.modules.mind.execution.sdk_tools.context import (
    ExecutionContextVar,
    get_execution_context,
    set_execution_context,
)
from backend.modules.mind.execution.sdk_tools.ontology_tools import build_ontology_server
from backend.modules.mind.execution.sdk_tools.lineage_tools import build_lineage_server
from backend.modules.mind.execution.sdk_tools.memory_tools import build_memory_server
from backend.modules.mind.execution.sdk_tools.query_tools import build_query_server
from backend.modules.mind.execution.sdk_tools.render_tools import build_render_server
from backend.modules.mind.execution.sdk_tools.screen_tools import build_screen_server
from backend.modules.mind.execution.sdk_tools.semantic_tools import build_semantic_server
from backend.modules.mind.execution.sdk_tools.skill_tools import build_skill_server
from backend.modules.mind.execution.sdk_tools.system_tools import build_system_server

logger = logging.getLogger(__name__)

# 工具组名 → 构建函数(backend 参数选择 SDK,默认 qoder)
# 全部三组均可被 AS-BOT 逐工具粒度启用;是否注册由 as_bot.tools 决定。
TOOL_SERVER_BUILDERS = {
    "catalog": build_catalog_server,
    "semantic": build_semantic_server,
    "query": build_query_server,
    "ontology": build_ontology_server,
    "screen": build_screen_server,
    "system": build_system_server,
    "assets": build_assets_server,
    "lineage": build_lineage_server,
    "memory": build_memory_server,
    "render": build_render_server,
    "skills": build_skill_server,
    "ask": build_ask_server,
}

# 工具组名 → server 名与工具名(用于 allowed_tools 精确预授权)
TOOL_SERVER_TOOLS = {
    "catalog": ("datahub_catalog", [
        "search_metadata", "get_table_schema", "list_datasources",
        # Doris 湖仓/外部 Catalog 实时元数据浏览（仅 Chat；handler 内另按物理元数据权限分域）
        "explore_lakehouse",
    ]),
    "query": ("datahub_query", [
        "check_sql", "execute_sql", "export_query_file",
        # 会话工作区本地文件多格式互转（仅 Chat，不连库取数）
        "convert_workspace_file",
    ]),
    "semantic": ("datahub_semantic", [
        "get_metrics", "get_glossary", "query_by_tags", "knowledge_search",
        # Phase 3: 声明式语义查询工具（与 retrieval 同层，LLM 主路）
        "run_semantic_query",
        # 多跳业务网络（结构理解，与知识检索/语义查询同卡）：知识库只给 1 跳关系语义，
        # 跨对象/多跳问题靠它；只读结构、不返回数据行。
        "traverse_business_network",
        # 查询数据集（预制 SQL + field_config mini-MDL）：语义层单层/两层聚合表达不了的
        # 序列型问题（会话内页面序列、用户级最后活跃/沉默分层、同期群留存、13 步窗口漏斗）
        # 只能走这条通道 —— 实现与 resource_guard 的「逐查询自解析源」处理早已就位，
        # 此前只差授权面登记：未登记时 tool_policy.normalize_tools 直接抛
        # 「存在未知业务工具」，任何 AS-BOT 都授权不到，模型于是只能说「语义层没有这个指标」。
        "list_datasets", "query_dataset",
        # 实时探量（总量 + 7/30/90 天分桶）：取数策略的决策依据必须是**本次真实量级**，
        # 不是 `adh_table_info.est_rows/size_class`（同步快照，现网实测 9M 行表被标成
        # small/2274 行）。与 `run_semantic_query` 的 `needs_probe` 回抛成对：后者拦下
        # 未收窄的跨对象 JOIN（现网两轮各烧满 30s 读超时），本工具给模型判断所需的数字。
        # 只经统一治理执行口发聚合计数、不返数据行（护栏 §1/§2）。
        "probe_object_scale",
        # 分析场景按需检索（只读、不返数据行）：`data-analysis` 指导书里“不知道该抽哪些维度时
        # 先去分析域检一下”的那一跳。与每轮自动注入（match_quick_paths）互补而非替代：
        # 触发词只能命中“字面撞上”的场景，场景一多就要靠 BM25 按域检。可见性门控与自动注入
        # 同源（主体授权 + 归属可见性），结果是参考不是强制、也不是名称权威。
        # 未登记时 tool_policy.normalize_tools 抛「存在未知业务工具」，任何 AS-BOT 都授权不到。
        "search_analysis_scenarios",
    ]),
    "ontology": ("datahub_ontology", [
        "search_ontology", "get_ontology_model", "list_ontology_models",
        "get_metadata_summary", "generate_ontology_draft", "save_ontology_draft",
        "save_ontology_model", "activate_ontology_model", "import_ontology_yaml",
        # 指标/维度字典写（口径唯一权威；权限码 ontology:save 把关）
        "save_metric", "save_dimension",
        # 本体写权限化（2026-10-26 拍板）：只增不删 + 发布草案
        # 必须在此登记，否则 make_tool 报“工具未登记授权名称”、工具不会到 AS-BOT 手上
        "add_ontology_objects",   # 权限码 ontology:create
        "update_ontology_object",  # 权限码 ontology:save（服务端按 key 合并，不需全量 JSON）
        "publish_ontology_model",  # 权限码 ontology:publish（发布前需 ask_user 确认）
    ]),
    "screen": ("datahub_screen", [
        "create_data_screen", "get_data_screen", "update_data_screen_chart",
        # 板级入口（改板不新建 / 删除）：按业务名定位、原地改、确认后删
        "list_data_screens", "update_data_screen", "delete_data_screen",
        # 看板组合（仪表盘组）= 编排维度：查清单 / 管理员改组
        "list_dashboard_groups", "manage_dashboard_groups",
        "list_vis_components", "get_vis_component", "save_vis_component",
    ]),
    # system：系统运营只读面。system_capability_plan 把系统能力本体的任务流
    # （scenario → 有序步骤 → 动作/规则门/权限码）交给模型逐步执行，不新增执行裁决点。
    "system": ("datahub_system", ["system_usage", "system_overview",
                                   "system_capability_plan"]),
    "assets": ("datahub_assets", [
        "asset_list", "asset_get", "asset_archive", "disk_status",
        "cleanup_candidates", "cleanup_execute",
    ]),
    # lineage: 平台已算好的血缘链路（不是让模型自编图谱）。答案来自
    # adh_lineage_nodes/edges（事实源 = DAG 编排 + 执行期 SQL + 元数据关系），
    # 出站只给业务名形态 + 新鲜度，不出 datasource_id/生成 SQL/内部 id（护栏 §7）。
    "lineage": ("datahub_lineage", ["get_lineage"]),
    "memory": ("datahub_memory", ["save_memory", "list_memory", "delete_memory"]),
    # 交付形态渲染机（模型自选通道，服务端只设能力硬门）：四个形态都已接线。
    # render_diagram = 画布图（流程/状态机/架构/时序/脑图），与 render_chart 同为**片段**（不占主交付物名额）。
    "render": ("datahub_render", ["render_chart", "render_html", "render_report", "render_diagram"]),
    # 技能细则按需加载（渐进披露）：只读方法文字，不返回数据行。
    "skills": ("datahub_skills", ["load_skill_guide"]),
    # 向用户提问并给候选选项：不读数据源、不返回数据行、不做写动作。
    "ask": ("datahub_ask", ["ask_user"]),
}

# 机制组（不是能力开关）：**不在 AS-BOT 授权面渲染**，由 compile_policy 按事实自动接入。
#
# 为何要单独声明：渐进披露是平台的技能装载机制，与“能不能查数据/能不能写本体”不同类。
# 把它做成复选框会诱导误操作：管理员看到未勾选会以为“没启用”而随手勾一下，从此该助手
# 被一条显式配置钉住，未来改默认策略时顶不动它（同一先例：平台功能惰性壳 list/run 也不在
# 授权面，只随角色权限码自动接入）。
# 应急回退阀仍可用：直接在 AS-BOT JSON 里写 `"mcp": {"skills": []}` 即关闭渐进披露，
# 回到“按触发词自动展开正文”的老行为（判定在 tool_policy.compile_policy，只此一处）。
#
# ask_user 同理：它是"问用户"这个交互机制，不是"能不能查数据/能不能写本体"的能力开关，
# 做成复选框同样会诱导误操作（管理员看到未勾选就随手勾上，把一条显式配置钉死）。
# 自动接入的判据是"该助手本来就配了工具"（有工具面才有澄清的意义）——空配置 AS-BOT
# 仍然零授权，不变量见 tests/test_as_bot_security.py::test_empty_as_bot_never_grants_tools。
# 关闭写 `"mcp": {"ask": []}`；无人值守链路在 scheduled_analysis._profile 侧剔除该组。
MECHANISM_GROUPS = frozenset({"skills", "ask"})


def build_tool_servers(backend: str, enabled, selection=None, function_names=None) -> dict:
    """构建进程内自定义工具 server.

    Args:
        backend: SDK 后端("qoder" / "claude")
        enabled: 粗粒度工具组名列表(["catalog","semantic"] 或 "all"/None 全部启用);
                 selection 为空时按组整组注册(向后兼容)。
        selection: 细粒度 {group: [tool_name, ...]} 选择;非空时按"逐工具"注册,
                 只把被勾选的工具塞进对应 server, 并从 allowed_tools 精确生成。
                 这是 **B 维度(系统数据工具)**, 授权来自 adh_as_bots.tools.mcp。
        function_names: **A 维度(功能能力)** 的工具名清单, 授权来自角色权限码
                 自动继承(tool_policy.compile_policy 经 perm_link 裁定后传入),
                 **不走** as_bot.tools 配置 —— AS-BOT 仅能做减法。

    Returns:
        {"servers": {server 名: McpSdkServerConfig},
         "allowed_tools": [mcp__server__tool 精确名...]}
    """
    servers: dict = {}
    allowed_tools: list[str] = []

    # A 维度：功能能力（角色权限码自动继承）。与 B 维度的数据工具**分开注册**，
    # 互不干扰 —— 故意不把它塞进 TOOL_SERVER_TOOLS，避免被 as_bot.tools.mcp 勾选
    # （那就变成“每个 AS-BOT 自己开功能”而不是“跟角色权限走”了）。
    if function_names:
        from backend.modules.mind.execution.function_tools import (
            build_function_server, qualified_shell_name, shell_tool_names)
        try:
            cfg = build_function_server(backend, tool_names=list(function_names))
            if cfg:
                servers[cfg["name"]] = cfg
                # 只注册两个壳（list/run）：具体功能清单由 list_platform_functions
                # 按当前角色实时下发，避免 N 份动作 schema 常驻模型上下文。
                # 逐动作的授权仍在 policy.allowed 里，由 run 内部 check_tool 把关。
                allowed_tools.extend(qualified_shell_name(t) for t in shell_tool_names())
        except Exception as e:
            logger.exception("[sdk_tools] 功能能力工具初始化失败")
            raise RuntimeError("已授权功能工具初始化失败") from e

    if selection is not None:
        # 显式空选择不得回退到整组注册。
        for group, tools in selection.items():
            names = [t for t in (tools or []) if t]
            builder = TOOL_SERVER_BUILDERS.get(group)
            if not builder or set(names) - set(TOOL_SERVER_TOOLS[group][1]):
                raise ValueError("不允许的 AS-BOT 工具配置")
            if not names:
                continue
            try:
                cfg = builder(backend, tool_names=names)
                servers[cfg["name"]] = cfg
                srv_name, _ = TOOL_SERVER_TOOLS[group]
                allowed_tools.extend(f"mcp__{srv_name}__{t}" for t in names)
            except Exception as e:
                logger.exception("[sdk_tools] 工具初始化失败: %s", group)
                raise RuntimeError("已授权工具初始化失败") from e
        return {"servers": servers, "allowed_tools": allowed_tools}

    # 整组隐式注册已停用：工具一律按"逐工具"显式授权（selection）。
    # 整组注册表达不了"组里只开一个工具"，很容易被误配成整组放开；
    # 且它在生产已无调用方（secure_sdk 恒传 selection）。保留空入参向后兼容。
    if enabled not in (None, "", []):
        raise ValueError("禁止整组注册工具，请使用逐工具授权（selection）")
    return {"servers": servers, "allowed_tools": allowed_tools}


__all__ = [
    "TOOL_SERVER_BUILDERS",
    "TOOL_SERVER_TOOLS",
    "build_tool_servers",
    "build_catalog_server",
    "build_query_server",
    "build_semantic_server",
    "build_ontology_server",
    "build_screen_server",
    "build_render_server",
    "build_system_server",
    "build_assets_server",
    "build_lineage_server",
    "build_ask_server",
    "build_memory_server",
    "ExecutionContextVar",
    "get_execution_context",
    "set_execution_context",
]
