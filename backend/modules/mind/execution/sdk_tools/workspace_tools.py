"""标准工具的受控实现，不向模型暴露宿主机原生工具。"""
import asyncio
import ipaddress
import json
import socket
from typing import Optional
from urllib.parse import urlsplit, urljoin

from backend.modules.mind.execution.sdk_tools.compat import make_server, make_tool


async def fetch_public_url(url):
    import aiohttp
    from aiohttp.abc import AbstractResolver

    class PublicResolver(AbstractResolver):
        async def resolve(self, host, port=0, family=socket.AF_INET):
            rows = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            result = []
            for fam, _, _, _, address in rows:
                ip = ipaddress.ip_address(address[0])
                if not ip.is_global:
                    raise PermissionError("禁止访问本机、私网及云元数据地址")
                result.append({"hostname": host, "host": str(ip), "port": port, "family": fam,
                               "proto": 0, "flags": socket.AI_NUMERICHOST})
            if not result:
                raise ValueError("网页域名无法解析")
            return result

        async def close(self):
            pass

    connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
    async with aiohttp.ClientSession(connector=connector, trust_env=False,
                                    timeout=aiohttp.ClientTimeout(total=20)) as client:
        for _ in range(5):
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
                raise PermissionError("仅允许无凭据的 HTTP/HTTPS 网页地址")
            if parsed.port not in (None, 80, 443):
                raise PermissionError("网页抓取仅允许标准端口")
            try:
                ip = ipaddress.ip_address(parsed.hostname)
            except ValueError:
                ip = None
            if ip and not ip.is_global:
                raise PermissionError("禁止访问本机、私网及云元数据地址")
            async with client.get(url, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        raise ValueError("网页重定向缺少目标")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                data = bytearray()
                while len(data) <= 100_000:
                    chunk = await response.content.read(100_001 - len(data))
                    if not chunk:
                        break
                    data.extend(chunk)
                return {"text": data[:100_000].decode("utf-8", errors="replace"), "truncated": len(data) > 100_000}
        raise ValueError("网页重定向次数过多")


_RUN_SEMANTIC_QUALIFIED = "mcp__datahub_semantic__run_semantic_query"

SPECS = {
    "read": ("读取当前会话的文本文件", {"path": str}),
    "write": ("写入当前会话工作区文件（自定义脚本、中间数据或交付产物；文本 ≤200KB，路径限 /workspace 内）", {"path": str, "content": str}),
    "edit": ("唯一匹配后编辑当前会话文件（迭代修改脚本与文本文件）", {"path": str, "old_string": str, "new_string": str}),
    "glob": ("在当前会话中按模式检索文件", {"path": str, "pattern": str}),
    "grep": ("在当前会话中搜索文件内容", {"path": str, "pattern": str}),
    "bash": ("在当前会话沙箱中执行自定义脚本与命令（Python/DuckDB/shell 等，自由完成清洗、关联计算、统计建模、格式转换、生成图表或报表文件等本地任务；沙箱 IP 断网无凭据、仅限访问 /workspace，timeout 秒数 1~120 默认 60；stdout/stderr 超 10 万字符会截断，大结果请写入文件）",
             {"command": str, "timeout": Optional[int]}),
    "webfetch": ("抓取公网网页，禁止私网、本机与元数据地址", {"url": str}),
}


def _bridge_note_for_bash() -> str:
    return (
        "本助手已授权语义查询，因此本次沙箱 bash 期间会挂载唯一的受治理语义查询窄通道："
        "预置纯标准库模块 /workspace/.adh_sdk/adh_semantic.py（用法：import sys; "
        "sys.path.insert(0, '/workspace/.adh_sdk') 后 from adh_semantic import semantic_query, "
        "iter_semantic_pages, fetch_all, SemanticQueryError）。可在 Python 脚本循环内调语义查询"
        "（单批 limit<=2000、默认 1000，多页用 iter_semantic_pages/fetch_all 自动分页，不要手拼游标/offset），"
        "结果留在脚本内存/本地文件不过模型上下文；stdout 只打印聚合摘要。"
        "沙箱 IP 网络仍全断，该通道只提供 run_semantic_query（无 SQL/写工具）。"
    )


def build_workspace_server(backend, runtime):
    if "task" in runtime.policy.standard:
        raise ValueError("当前子代理隔离契约尚未验证，暂不能启用子任务；请移除该授权")
    allowed = set(getattr(runtime.policy, "allowed", None) or set())
    semantic_bridge_allowed = (
        _RUN_SEMANTIC_QUALIFIED in allowed or "run_semantic_query" in allowed)
    tools = []
    for name in runtime.policy.standard:
        description, schema = SPECS[name]
        if name == "bash" and semantic_bridge_allowed:
            description = description + _bridge_note_for_bash()

        async def handler(args, name=name):
            from backend.modules.mind.execution.sdk_tools.context import get_execution_context
            if name == "webfetch":
                result = await fetch_public_url(args["url"])
                return {"isError": False,
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}

            from backend.modules.platform.services.sandbox_executor import SessionToolSandbox
            if name != "bash" or not semantic_bridge_allowed:
                # 未授权 run_semantic_query：不启动桥、不写 SDK、不挂 socket，bash 保持原有本地离线加工
                result = await SessionToolSandbox.run(runtime, name, args)
            else:
                import anyio
                from backend.modules.mind.execution.sdk_tools.sandbox_semantic_bridge import (
                    SandboxSemanticBridge,
                    write_sdk_file,
                )
                base_ctx = get_execution_context()
                await asyncio.to_thread(write_sdk_file, runtime.workspace)
                bridge = SandboxSemanticBridge(base_ctx)
                result = None
                try:
                    await bridge.start()
                    result = await SessionToolSandbox.run(runtime, name, args, gw_dir=bridge.gw_dir)
                finally:
                    with anyio.CancelScope(shield=True):
                        await bridge.close()
                bridge_stats = bridge.stats
                if isinstance(result, dict) and bridge_stats["calls"] > 0:
                    result["semantic_bridge"] = bridge_stats
                    try:
                        from backend import observability
                        observability.record_span(
                            kind="phase", name="sandbox_semantic_bridge", status="success",
                            duration_ms=int(bridge_stats["elapsed_ms"]),
                            output_text=(f"calls={bridge_stats['calls']}; "
                                         f"rows={bridge_stats['rows_fetched']}; "
                                         f"budget_exceeded={bridge_stats['budget_exceeded']}"),
                        )
                    except Exception:
                        pass
            return {"isError": name == "bash" and result.get("exit_code", 0) != 0,
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}

        tools.append(make_tool(backend, name, description, schema, handler,
                               qualified_name=f"mcp__datahub_workspace__{name}"))
    return make_server(backend, "datahub_workspace", tools)
