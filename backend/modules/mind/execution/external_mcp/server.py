"""对外 MCP 网关的标准 MCP Server —— 工具面完全由令牌身份的**实时授权**决定。

与进程内 SDK 工具（Chat / 定时分析）共用同一条守卫链（`compat.build_guarded_handler`），
本模块只做三件事，不新增任何权限判断：
1. `tools/list`：按身份解析 policy，只列该身份被授权、且网关登记在册的工具；
2. `tools/call`：把调用交给同一条 guarded 链（check_tool → 资源范围 → handler →
   复检 → 出站收口），网关不绕过、不重判；
3. 把 guarded 的 `{content, isError}` 结果转成 MCP 的 `CallToolResult`（保留 isError，
   不让 SDK 把 dict 当成 structuredContent 吞掉错误语义）。

**只给查询/检索**（2026-12-15 收窄）：网关面固定为「语义检索 + 语义查询 + 元数据/本体/血缘查询」，
工作空间与 AI 层一律不暴露，理由写在常量旁、不静默少给：
- 会话工作区文件/命令执行（`mcp__datahub_workspace__*`）：依赖会话目录归属与人在场；
- 资产/磁盘/看板/大屏/字模（assets、screen 组）：工作空间产物与工作台，不是查询面；
- 记忆、平台功能动作、系统能力（memory、functions、system 组）：AI 层能力；
- 渲染产出（render 组）与**一切写动作**：网关不开写入口，令牌范围固定只读；
- 裸 SQL（query 组 check_sql/execute_sql）：外部只走语义层与预制数据集，不给写 SQL 的入口；
- 外部 MCP 服务（`mcp__external_*`）：那是本系统当客户端的方向，与网关无关；
- `ask` / `skills` 机制组：前者没有可回答的用户，后者是平台内部的技能装载机制。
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
# 「本轮可查哪些站点」属于身份事实，由 list_datasources / 取数工具的返回告诉模型。
INSTRUCTIONS = (
    "AI-DataHub 数据中台查询网关：只提供语义检索、语义查询与元数据/本体/血缘查询；"
    "不提供工作空间（会话工作区、资产、看板/大屏）、AI 层（记忆、平台功能动作、系统能力）"
    "与任何写动作。\n"
    "工具清单由令牌所属身份的实时授权决定，调用结果与 Chat 走同一条治理与脱敏链路。\n"
    "选数据源只用业务名（site / datasource），不要猜内部标识；先用 list_datasources 看候选。\n"
    "取数前先用语义层工具确认口径；网关没有写入口，不要承诺或尝试写操作。")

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


# ── 网关登记面：只给查询/检索 ─────────────────────────────────────────────
# 组名 → 提供 TOOL_SPECS 的模块（显式映射，不能按组名拼 import）。一组可以有多份
# spec 清单 —— 必须与各 `build_*_server` 的取法一致：semantic 组的 `run_semantic_query`
# 在 `semantic_query` 里，只读 `semantic_tools.TOOL_SPECS` 会把语义取数主路漏掉。
_GROUP_MODULES = {
    "catalog": ("catalog_tools",),
    "semantic": ("semantic_tools", "semantic_query"),
    "ontology": ("ontology_tools",),
    "lineage": ("lineage_tools",),
}

# 网关工具白名单（**唯一真值源**）：只放查询与检索。
# 授权仍由 policy.allowed 决定，这里是网关面本身 —— 不在名单里的工具即使被授权也不会
# 出现在 tools/list、也调不到（tests/test_external_mcp_gateway.py 锁定这份名单，
# 新增工具忘记归类会让用例变红，而不是悄悄按写动作或工作空间能力放行）。
GATEWAY_TOOLS = frozenset({
    # catalog：元数据检索与选源
    "search_metadata", "get_table_schema", "list_datasources",
    # semantic：语义检索与语义查询
    "get_metrics", "get_glossary", "query_by_tags", "knowledge_search",
    "run_semantic_query", "traverse_business_network", "list_datasets", "query_dataset",
    # ontology：本体读面（语义层的权威入口）
    "search_ontology", "get_ontology_model", "list_ontology_models", "get_metadata_summary",
    # lineage：血缘查询
    "get_lineage",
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
                    # 同源，白名单之外的（写动作 / 工作空间 / AI 层）一律不进网关面。
                    continue
                index[f"mcp__{server}__{bare}"] = {
                    "bare": bare, "group": group,
                    "description": spec.get("description") or bare,
                    "schema": to_json_schema(spec.get("schema") or {}),
                    "handler": spec["handler"],
                }
    _index_cache = index
    return index


def exposed_tools(policy, tool_scope: str = SCOPE_READONLY) -> list[dict]:
    """该身份在本次请求里可被调用的工具（policy.allowed ∩ 网关白名单）。

    `tool_scope` 保留在签名里只为兼容既有调用方：网关面已无写动作，readonly 与历史
    full 令牌拿到的工具完全相同 —— full 不再带来任何额外能力（不是静默降级：
    签发侧对 full 显式拒签，历史 full 令牌的能力面由白名单统一裁决）。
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
