"""对外 MCP 网关的标准 MCP Server —— 工具面完全由令牌身份的**实时授权**决定。

与进程内 SDK 工具（Chat / 定时分析）共用同一条守卫链（`compat.build_guarded_handler`），
本模块只做三件事，不新增任何权限判断：
1. `tools/list`：按身份解析 policy，只列该身份被授权、且网关登记在册的工具；
2. `tools/call`：把调用交给同一条 guarded 链（check_tool → 资源范围 → handler →
   复检 → 出站收口），网关不绕过、不重判；
3. 把 guarded 的 `{content, isError}` 结果转成 MCP 的 `CallToolResult`（保留 isError，
   不让 SDK 把 dict 当成 structuredContent 吞掉错误语义）。

**能力面 = 查询 + 建设**（2026-12-15 拍板放开）：外部 Agent 客户端可以在自己的智能体上
建本体 / 指标 / 维度 / 知识 / 看板，产出直接进入本系统的查询面，实现反向赋能。
授权唯一裁决点仍是 `tool_policy.resolve_policy`（角色权限码 + AS-BOT 逐工具授权）与各写
动作自己的 `require_write_perm` —— **网关不做第二套判断**，所以「能不能写」完全由令牌绑定
的那个用户身份决定，与 Chat 里的 Studio AS-BOT 同一把尺。

**query 组（`check_sql` / `execute_sql`）自 2026-12-16 同批开放**：外部客户端拿到的是与 Chat
同一条**受治理只读 SQL 旁路**（`semantics.execute` → `execute_query_with_permission`：敏感基线 /
RBAC / 列级 / RLS 改写 + 审计），不是裸连数据源。两点如实记账：
- SOLO 的「人工审批闸门」依赖人在场（`ctx.extra.chat_mode`），外部链路没有会话模式 →
  **不引入审批**；但 `validate_sql`（只读 SELECT/WITH、禁 DDL/DML/多语句、自动补 LIMIT、
  huge 无谓词全扫硬拒）与逐表 `check_access` 仍在链上，故调用方必须**先 `check_sql` 预检
  再 `execute_sql`**（护栏 §6），该要求写进 `INSTRUCTIONS` 与工具描述，不靠网关另造拦截。
- 授权面不变：只有 AS-BOT 逐工具勾了 query 组、且角色数据源已授权的身份才列得出这两个工具。

仍然不暴露的面（理由写在常量旁，不静默少给）：
- 会话工作区文件/命令执行（`mcp__datahub_workspace__*`）：依赖会话目录归属与人在场；
- 资产/磁盘（assets 组）：个人产物与磁盘清理，不是能力面；
- 记忆（memory 组）：用户个人记忆，跨会话私密内容不出网；
- 渲染产出（render 组）：交付形态由客户端自己渲染；
- 外部 MCP 服务（`mcp__external_*`）：那是本系统当客户端的方向，与网关无关；
- `ask` / `skills` 机制组：前者没有可回答的用户，后者是平台内部的技能装载机制。

令牌**不设范围档位**：`tool_scope` 列是历史遗留，网关不再据此过滤工具面（能力只由身份
授权决定）；签发接口显式拒收该入参，不做「传了没反应」的静默丢弃。
"""
import asyncio
import contextvars
import logging

from mcp import types
from mcp.server.lowlevel import Server

from backend.modules.mind.execution.external_mcp.profile import ExternalScopeError, resolve_profile
from backend.modules.mind.execution.external_mcp.tokens import SCOPE_READONLY

logger = logging.getLogger(__name__)

SERVER_NAME = "adh-external-gateway"

# 握手说明：Server 实例被所有令牌共用，所以这里只能写与身份无关的通用口径；
# 「本轮可查哪些站点」「本轮能不能写」属于身份事实，由 tools/list 与工具返回告诉模型。
INSTRUCTIONS = (
    "AI-DataHub 数据中台能力网关：外部 Agent 客户端可在此查询，也可在授权范围内建设 —— "
    "建本体对象 / 指标 / 维度、写知识库文档、做看板与大屏，产出直接进入本系统的查询面，"
    "实现反向赋能。\n"
    "能不能做完全由令牌绑定用户的角色授权决定（角色权限码 + 角色可达 AS-BOT 并集的逐工具授权，"
    "含角色绑定与额外授权模式 bot 的知识库与技能并集），与本系统内的 Chat 同一把尺："
    "tools/list 的结果就是本次可用的全部能力，不在清单里的工具不要尝试，也不要承诺。\n"
    "调用结果与 Chat 走同一条治理与脱敏链路；选数据源只用业务名（site / datasource），"
    "不要猜内部标识，先用 list_datasources 看候选。\n"
    "取数主路是语义层 run_semantic_query；语义层表达不了的形状（多表 JOIN、窗口函数、"
    "未建模对象）可走受治理只读 SQL，但**必须先 check_sql 预检再 execute_sql**，"
    "且只读 SELECT/WITH —— 预检 verdict=blocked 时不得再执行，也不得改走别的数据源。\n"
    "跨数据源问题用分步衔接：先在 A 侧按业务键聚合/过滤收敛候选，再把业务键集合作为过滤条件"
    "去 B 侧查询；若已授权 search_analysis_scenarios，跨域或不知从何拆维度时先检索分析场景作参考。\n"
    "技能（skills）与分析场景的维护走功能动作壳：先调 list_platform_functions（可按 domain="
    "'system' 或 'content' 过滤）查 function 名与参数，再用 run_platform_function(function=<清单里的"
    " function 名>, arguments={...}) 执行（如 list_skills / get_skill / create_skill / update_skill /"
    " rollback_skill 与 list_analysis_scenarios / get_analysis_scenario / create_analysis_scenario /"
    " update_analysis_scenario）；未出现在 list_platform_functions 里的动作即当前角色未授权，不得尝试。\n"
    "写动作前先说明要做什么；本体发布 / 激活这类生效动作会立即改变本系统查询面，"
    "确认无误再调。取数前先用语义层工具确认口径。")

_identity_var: contextvars.ContextVar = contextvars.ContextVar(
    "adh_external_mcp_identity", default=None)


def bind_identity(identity: dict):
    """ASGI 层注入本请求的令牌身份；返回 token 供 reset。"""
    return _identity_var.set(identity)


def reset_identity(token) -> None:
    _identity_var.reset(token)


def current_identity(server=None):
    """本请求的令牌身份：优先 contextvar，兼读 ASGI scope.state 作兵底。

    兵底不是重复注入：MCP 传输层会在自己的 task 里跑 handler，
    若某一版 SDK 的任务启动方式不复制调用点 context，只靠 contextvar 就会把
    「已鉴权」误报成「无身份」（那会变成假 403）。scope.state 是 ASGI 层写的
    请求事实，不受任务上下文影响。
    """
    identity = _identity_var.get()
    if identity:
        return identity
    if server is not None:
        try:
            request = server.request_context.request
            if request is not None:
                return (request.scope.get("state") or {}).get("adh_mcp_identity")
        except Exception:  # noqa: BLE001 — 拿不到就按无身份处理，由调用方显式拒绝
            logger.debug("[external_mcp] request_context 不可用", exc_info=True)
    return None


# ── 网关登记面：查询 + 建设 ─────────────────────────────────────────────
# 组名 → 提供 TOOL_SPECS 的模块（显式映射，不能按组名拼 import）。一组可以有多份
# spec 清单 —— 必须与各 `build_*_server` 的取法一致：semantic 组的 `run_semantic_query`
# 在 `semantic_query` 里，只读 `semantic_tools.TOOL_SPECS` 会把语义取数主路漏掉。
_GROUP_MODULES = {
    "catalog": ("catalog_tools",),
    "semantic": ("semantic_tools", "semantic_query"),
    # query：受治理只读 SQL 旁路（check_sql 预检 + execute_sql 执行），与 Chat 同一 handler
    "query": ("query_tools",),
    "ontology": ("ontology_tools",),
    "lineage": ("lineage_tools",),
    "system": ("system_tools",),
    "screen": ("screen_tools",),
}

# 网关工具白名单（**唯一真值源**）：查询 + 建设。
# 授权仍由 policy.allowed 决定，这里是网关面本身 —— 不在名单里的工具即使被授权也不会
# 出现在 tools/list、也调不到（tests/test_external_mcp_gateway.py 锁定这份名单，
# 新增工具忘记归类会让用例变红，而不是悄悄按未审过的面放行）。
GATEWAY_TOOLS = frozenset({
    # catalog：元数据检索与选源
    "search_metadata", "get_table_schema", "list_datasources",
    # semantic：语义检索与语义查询（`probe_object_scale` 与 `run_semantic_query` 的
    # needs_probe 回抛成对：不登记它，外部 agent 收到的「先探量」指引就是死胡同）
    "get_metrics", "get_glossary", "query_by_tags", "knowledge_search",
    "run_semantic_query", "traverse_business_network", "list_datasets", "query_dataset",
    "probe_object_scale", "search_analysis_scenarios",
    # query：受治理只读 SQL（2026-12-16 开放）—— 经 execute_query_with_permission 施加
    # 敏感基线/RBAC/列级/RLS 并落审计，不是绕过治理的裸执行通道；先预检后执行。
    "check_sql", "execute_sql",
    # ontology：读面（语义层的权威入口）+ 建设面（对象 / 指标 / 维度 / 草案 / 发布）
    "search_ontology", "get_ontology_model", "list_ontology_models", "get_metadata_summary",
    "generate_ontology_draft", "save_ontology_draft", "save_ontology_model",
    "activate_ontology_model", "import_ontology_yaml",
    "save_metric", "save_dimension",
    "add_ontology_objects", "update_ontology_object", "publish_ontology_model",
    # lineage：血缘查询
    "get_lineage",
    # system：系统运营只读面 + 任务流导航（capability_plan 告诉外部「按什么顺序做、
    # 哪步 AI 能执行」，是反向赋能的导航面，本身不含写动作）
    "system_usage", "system_overview", "system_capability_plan",
    # screen：看板 / 大屏 / 字模（对标 Studio 设计面）
    "create_data_screen", "get_data_screen", "update_data_screen_chart",
    "list_data_screens", "update_data_screen", "delete_data_screen",
    "list_dashboard_groups", "manage_dashboard_groups",
    "list_vis_components", "get_vis_component", "save_vis_component",
    # functions：平台功能动作壳（知识库文档 / 数据集 / 报表等），登记见 tool_index
    "list_platform_functions", "run_platform_function",
})

_index_cache: dict | None = None


def tool_index() -> dict:
    """qualified name → {bare, group, description, schema, handler}（静态事实，缓存一次）。"""
    global _index_cache
    if _index_cache is not None:
        return _index_cache
    import importlib
    from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS
    from backend.modules.mind.execution.sdk_tools.compat import to_json_schema

    index: dict = {}
    for group, module_names in _GROUP_MODULES.items():
        if group not in TOOL_SERVER_TOOLS:
            continue
        server, names = TOOL_SERVER_TOOLS[group]
        for module_name in module_names:
            module = importlib.import_module(
                f"backend.modules.mind.execution.sdk_tools.{module_name}")
            for spec in getattr(module, "TOOL_SPECS", []):
                bare = spec["name"]
                if bare not in names or bare not in GATEWAY_TOOLS:
                    # 只登记「授权面声明过 且 在网关白名单里」的名字：授权面与工具面必须
                    # 同源，白名单之外的一律不进网关面。
                    continue
                index[f"mcp__{server}__{bare}"] = {
                    "bare": bare, "group": group,
                    "description": spec.get("description") or bare,
                    "schema": to_json_schema(spec.get("schema") or {}),
                    "handler": spec["handler"],
                }
    # 平台功能动作壳（datahub_functions）：不在 `TOOL_SERVER_TOOLS` 里 —— 它按角色动作
    # 惰性注册（只注册 list/run 两个壳，具体动作清单由 list_platform_functions 实时下发）。
    # 壳只在身份有 ≥1 个可用动作时才进 `policy.allowed`（tool_policy.compile_policy），
    # 所以没动作的身份在这里登记了也列不出来，不会多出空入口。
    from backend.modules.mind.execution import function_tools
    for spec in function_tools.SHELL_TOOL_SPECS:
        bare = spec["name"]
        if bare not in GATEWAY_TOOLS:
            continue
        index[function_tools.qualified_shell_name(bare)] = {
            "bare": bare, "group": "functions",
            "description": spec.get("description") or bare,
            "schema": to_json_schema(spec.get("schema") or {}),
            "handler": spec["handler"],
        }
    _index_cache = index
    return index


def exposed_tools(policy, tool_scope: str = SCOPE_READONLY) -> list[dict]:
    """该身份在本次请求里可被调用的工具（policy.allowed ∩ 网关白名单）。

    `tool_scope` 保留在签名里只为兼容既有调用方：网关**不设令牌范围档位**，工具面只由
    身份授权（`policy.allowed`）决定，该列是历史遗留、不参与任何裁决 —— 传什么值都
    拿到同一份清单（不是静默降级：签发接口对 `tool_scope` 入参显式拒收）。
    """
    index = tool_index()
    return [{"qualified": qualified, **index[qualified]}
            for qualified in sorted(policy.allowed) if qualified in index]


def build_server() -> Server:
    """构建网关 MCP Server（handler 每次请求都重新按身份解析，不缓存授权）。"""
    server = Server(SERVER_NAME, instructions=INSTRUCTIONS)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        identity = current_identity(server)
        if not identity:
            raise ExternalScopeError("缺少可信令牌身份", "TOKEN_REQUIRED")
        profile = await asyncio.to_thread(resolve_profile, identity)
        tool_scope = str((identity or {}).get("tool_scope") or SCOPE_READONLY)
        return [types.Tool(name=item["qualified"], description=item["description"],
                           inputSchema=item["schema"])
                for item in exposed_tools(profile["policy"], tool_scope)]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
        try:
            identity = current_identity(server)
            if not identity:
                raise ExternalScopeError("缺少可信令牌身份", "TOKEN_REQUIRED")
            profile = await asyncio.to_thread(resolve_profile, identity)
            tool_scope = str((identity or {}).get("tool_scope") or SCOPE_READONLY)
            allowed = {item["qualified"] for item in exposed_tools(profile["policy"], tool_scope)}
            if name not in allowed:
                # 不告诉调用方"存在但没授权"——工具清单本身就是授权事实。
                raise ExternalScopeError("当前身份未授权该工具；请以 tools/list 的结果为准",
                                         "TOOL_NOT_ALLOWED")
            entry = tool_index()[name]
            from backend.modules.mind.execution.sdk_tools.compat import build_guarded_handler
            from backend.modules.mind.execution.sdk_tools.context import (
                ExecutionContextVar, set_execution_context)

            # SDK 的 `_tool_cache` 在 Server 实例上跨令牌共用，但它只用于入参校验；
            # 授权的**唯一**裁决点是上面那次按身份重算的 allowed —— 缓存命中不等于放行。
            guarded = build_guarded_handler(entry["bare"], entry["handler"], qualified_name=name)
            ctx_token = set_execution_context(profile["context"])
            try:
                result = await guarded(arguments or {})
            finally:
                ExecutionContextVar.reset(ctx_token)
            return _to_call_result(result)
        except ExternalScopeError as exc:
            logger.warning("[external_mcp] 授权/范围拒绝: %s: %s", name, exc)
            return _error_result(str(exc))
        except Exception:  # noqa: BLE001 — 未归因异常不得把内部细节回给外部客户端
            logger.exception("[external_mcp] 工具调用未完成: %s", name)
            return _error_result(
                "工具执行未完成：服务端内部异常（不是权限拒绝）。真实错误已记录在服务端日志，"
                "请勿猜测原因，请联系管理员按日志核对处理。")

    return server


def _to_call_result(result) -> types.CallToolResult:
    """guarded 的 `{content, isError}` → MCP CallToolResult（isError 语义必须保留）。"""
    if isinstance(result, types.CallToolResult):
        return result
    blocks: list = []
    for block in (result or {}).get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            blocks.append(types.TextContent(type="text", text=str(block.get("text") or "")))
    if not blocks:
        blocks.append(types.TextContent(type="text", text=""))
    return types.CallToolResult(content=blocks, isError=bool((result or {}).get("isError")))


def _error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)],
                                isError=True)
