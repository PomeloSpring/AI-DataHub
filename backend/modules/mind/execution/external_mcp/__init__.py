"""对外 MCP 网关：让外部 Agent 客户端（Codex / Qoder 等）接入本系统能力。

- `tokens`   令牌（PAT）：只做「token → 身份」，不承载权限；
- `profile`  身份 → 实时能力面（与 Chat / 定时分析同一裁决链）；
- `server`   标准 MCP Server（tools/list 按身份下发，tools/call 走同一条 guarded 链）；
- `app`      ASGI 端点：Bearer 鉴权 + Streamable HTTP（无状态）。

网关**不新增任何「谁能做什么」的判断**：授权、资源范围、出站脱敏全部复用
`tool_policy` / `resource_guard` / `sdk_tools.compat` 的既有实现。
"""
from backend.modules.mind.execution.external_mcp.app import (
    GatewayEndpoint,
    asgi_app,
    endpoint,
    lifespan,
    session_manager,
)
from backend.modules.mind.execution.external_mcp.profile import (
    ExternalMcpRuntime,
    ExternalScopeError,
    resolve_profile,
)
from backend.modules.mind.execution.external_mcp.server import (
    GATEWAY_TOOLS,
    SERVER_NAME,
    build_server,
    exposed_tools,
    tool_index,
)
from backend.modules.mind.execution.external_mcp.tokens import (
    SCOPE_FULL,
    SCOPE_READONLY,
    TokenError,
    authenticate,
    create_token,
    delete_token,
    is_active,
    list_tokens,
    revoke_token,
)

__all__ = [
    # 注意：不导出叫 `app` 的名字 —— 那会遮蔽同名子模块 `external_mcp.app`，
    # 让 `import ...external_mcp.app` / monkeypatch 拿到函数而不是模块。
    "asgi_app", "endpoint", "GatewayEndpoint", "lifespan", "session_manager",
    "ExternalMcpRuntime", "ExternalScopeError", "resolve_profile",
    "GATEWAY_TOOLS", "SERVER_NAME",
    "build_server", "exposed_tools", "tool_index",
    "SCOPE_FULL", "SCOPE_READONLY", "TokenError",
    "authenticate", "create_token", "delete_token", "is_active", "list_tokens", "revoke_token",
]
