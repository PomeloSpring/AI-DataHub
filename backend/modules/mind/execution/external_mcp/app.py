"""对外 MCP 网关的 ASGI 端点：Bearer 令牌鉴权 + Streamable HTTP（无状态）。

`/mcp` 不在 `api_permission` 中间件的 `/api/` 覆盖范围内（该中间件对非 `/api/` 路径
直接放行），所以**这里就是唯一鉴权点** —— 不能把"内网可达"当安全边界。

无状态（`stateless=True`）：每个 HTTP 请求独立解析令牌与授权，不维护会话。
这样撤权、吊销在下一个请求就生效，不存在"握手时拿到的能力一直用下去"的窗口。
"""
import asyncio
import contextlib
import json
import logging

from backend.modules.mind.execution.external_mcp import server as gateway_server
from backend.modules.mind.execution.external_mcp import tokens as token_store

logger = logging.getLogger(__name__)

_session_manager = None


def _new_session_manager():
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    return StreamableHTTPSessionManager(
        app=gateway_server.build_server(),
        json_response=False,      # 用 SSE 流返回，客户端兼容性最好
        stateless=True,           # 每请求独立解析身份与授权
    )


def session_manager():
    """当前在跑的 Streamable HTTP 会话管理器（进程内唯一）。"""
    global _session_manager
    if _session_manager is None:
        _session_manager = _new_session_manager()
    return _session_manager


@contextlib.asynccontextmanager
async def lifespan():
    """挂进 web 的 lifespan：会话管理器需要自己的 task group。

    SDK 约束「一个实例只能 run 一次」，所以每次进入 lifespan 都换新实例、退出即弃：
    进程内重建 app（测试多次起停）不会撞 `run() can only be called once`。
    """
    global _session_manager
    _session_manager = _new_session_manager()
    try:
        async with _session_manager.run():
            yield
    finally:
        _session_manager = None


def _bearer_token(scope) -> str:
    for raw_key, raw_value in scope.get("headers") or []:
        if raw_key.decode("latin-1").lower() == "authorization":
            value = raw_value.decode("latin-1").strip()
            if value.lower().startswith("bearer "):
                return value[7:].strip()
    return ""


async def _plain_response(send, status: int, body: bytes, extra_headers=()):
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), *extra_headers]})
    await send({"type": "http.response.body", "body": body})


async def _unauthorized(send, reason: str):
    await _plain_response(
        send, 401,
        json.dumps({"error": "unauthorized", "detail": reason}, ensure_ascii=False).encode("utf-8"),
        extra_headers=[(b"www-authenticate", b"Bearer")])


async def asgi_app(scope, receive, send):
    """ASGI 入口：鉴权 → 注入身份 → 交给 MCP 传输层。"""
    if scope["type"] != "http":
        raise RuntimeError("对外 MCP 网关只处理 HTTP 请求")
    if scope.get("method") == "OPTIONS":
        await _plain_response(send, 204, b"")
        return
    token = _bearer_token(scope)
    if not token:
        await _unauthorized(send, "缺少 Authorization: Bearer <令牌>")
        return
    # 鉴权要查库，放线程池，别阻塞事件循环。
    identity = await asyncio.to_thread(token_store.authenticate, token)
    if not identity:
        # 无效/吊销/过期一律同一个 401：不区分原因，避免成为令牌探测面。
        logger.warning("[external_mcp] 令牌鉴权失败 path=%s", scope.get("path"))
        await _unauthorized(send, "令牌无效、已吊销或已过期")
        return
    scope.setdefault("state", {})["adh_mcp_identity"] = identity
    identity_token = gateway_server.bind_identity(identity)
    try:
        await session_manager().handle_request(scope, receive, send)
    finally:
        gateway_server.reset_identity(identity_token)


class GatewayEndpoint:
    """把 ASGI 函数包成实例。

    Starlette 的 `Route` 只把**非函数**端点当 ASGI app（函数会被包成 request→response），
    所以挂精确路径 `/mcp` 必须包一层实例；`app.mount()` 会剥掉路径前缀且把裸 `/mcp`
    变成 307 跳转（不少 MCP 客户端不跟随 POST 跳转），因此不用 mount。
    """

    async def __call__(self, scope, receive, send):
        await asgi_app(scope, receive, send)


endpoint = GatewayEndpoint()
