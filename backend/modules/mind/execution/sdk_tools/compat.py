"""SDK 兼容层 — 按后端加载 agent SDK 的工具构造器.

qoder-agent-sdk(Global) / qodercn-agent-sdk(CN) / claude-agent-sdk 的 @tool /
create_sdk_mcp_server 接口对称, 本模块屏蔽 import 细节, 使工具 handler 只写一份。
"""

import logging
import types
import typing

logger = logging.getLogger(__name__)

SDK_BACKENDS = ("qoder", "claude")

# 后端 → 凭据与计费口径（可观测/对外提示共用，避免两处各写一份）
#   qoder  : Qoder 网关账号裁决，按 Credits 计量，BYOK 受组织策略开关约束;
#   claude : Anthropic 协议直连模型供应商（凭据来自模型中心），不依赖 Qoder 账号。
SDK_BACKEND_CHANNELS = {"qoder": "qoder-gateway", "claude": "anthropic-direct"}

# 语义是「查物理表/列结构」的工具：走业务本体投影等于答非所问
# （get_table_schema 会回 {"objects":[], "view":"business_ontology"}）。
# 这两个工具是否走原始 handler 由 _as_bot_can_read_physical_metadata 判定。
PHYSICAL_METADATA_TOOLS = {"search_metadata", "get_table_schema"}


def _as_bot_can_write_sql(runtime) -> bool:
    policy = getattr(runtime, "policy", None)
    allowed = getattr(policy, "allowed", None) or ()
    return any(str(t).endswith("__execute_sql") for t in allowed)


def _as_bot_can_read_physical_metadata(runtime) -> bool:
    """本 AS-BOT 能否读**物理元数据**（表名/列名/类型/注释）—— 与能否执行 SQL 是两件事。

    历史缺陷（会话 1783069459411）：判据只看「能不能写 SQL」，于是系统能力面 AS-BOT
    （admin：system 组已授权、query 组为空）被归成语义层 BOT，search_metadata /
    get_table_schema 全部被换成业务本体投影 —— 查物理表名 ``t_design`` 在业务投影里
    当然查不到，模型看到空目录，元数据能力「凭空消失」。

    为什么系统能力面必须能读物理元数据：
      - 读 catalog 元数据（adh_table_info / adh_column_metadata 的表名/列名/类型/注释）
        **不返回数据行**，不经取数治理入口，与 execute_sql 无关；
      - 本体建模的必需输入就是物理形状（primary_table / column_map / 属性业务名对齐），
        「元数据更新了、本体要补什么」这类需求没有物理元数据根本做不了；
      - 系统能力面 AS-BOT 的 query 组为空 → 调不到 execute_sql → 给物理元数据不构成取数旁路。

    语义层 AS-BOT（既无 execute_sql 也无 system 组）仍走业务投影 —— 护栏 §6
    「nl2sql 不得绕过本体去查已治理建模对象」的防线不变。判据统一读工具授权（policy），
    不另写第二套（waker-datasource-domain §3）。
    """
    if _as_bot_can_write_sql(runtime):
        return True
    policy = getattr(runtime, "policy", None)
    if policy is None or not hasattr(policy, "selection"):
        # 判据仍统一在 is_system_scope（读 policy.selection）；测试替身等无该属性时
        # 按「无系统能力」处理 —— fail-closed 方向，宁可窄不可宽。
        return False
    from backend.modules.mind.execution.tool_policy import is_system_scope
    return bool(is_system_scope(policy))


def load_sdk(backend: str):
    """按后端加载 SDK 模块；未安装时抛 ImportError（**不静默换另一个后端**）。

    - ``qoder``: qodercn-agent-sdk —— 走 Qoder 网关与账号 Credits；
    - ``claude``: claude-agent-sdk —— Anthropic 协议直连供应商（百炼等），
      凭据由 `anthropic_direct.resolve_direct_channel` 从模型中心解析后注入子进程 env。
    """
    if backend == "qoder":
        import qodercn_agent_sdk as sdk
        return sdk
    if backend == "claude":
        import claude_agent_sdk as sdk
        return sdk
    raise ValueError(f"不支持的 SDK 后端: {backend}（仅允许 {'、'.join(SDK_BACKENDS)}）")


def sdk_options_class(sdk):
    """取 SDK 的 options 类（两个后端类名不同，字段集也不同）。"""
    cls = getattr(sdk, "QoderAgentOptions", None) or getattr(sdk, "ClaudeAgentOptions", None)
    if cls is None:
        raise ImportError(f"{getattr(sdk, '__name__', sdk)} 未导出 AgentOptions 类")
    return cls


def sdk_options_fields(sdk) -> set:
    """options 类真实接受的字段名（供跨后端裁剪时判定“哪些字段该后端不支持”）。"""
    import dataclasses
    return {f.name for f in dataclasses.fields(sdk_options_class(sdk))}


def sdk_client_class(sdk):
    """取 SDK 的长会话客户端类（两个后端只在此命名上不同：QoderSDKClient / ClaudeSDKClient）。"""
    cls = getattr(sdk, "QoderSDKClient", None) or getattr(sdk, "ClaudeSDKClient", None)
    if cls is None:
        raise ImportError(f"{getattr(sdk, '__name__', sdk)} 未导出 SDKClient 类")
    return cls


def _tool_error_text(result) -> str:
    """从工具结果里取人可读的错因文本（handler 已加工成业务文案）。"""
    content = (result or {}).get("content") or []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text") or "").strip()
            if text:
                return text
    return ""


def _is_optional(py_type) -> bool:
    """Optional[X] / X | None 判定 —— 决定该参数是否可不传。"""
    origin = typing.get_origin(py_type)
    if origin is typing.Annotated:
        args = typing.get_args(py_type)
        return bool(args) and _is_optional(args[0])
    # NotRequired[X] 也算可选
    if getattr(origin, "_name", None) == "NotRequired":
        return True
    if origin is typing.Union or isinstance(py_type, types.UnionType):
        return any(a is type(None) for a in typing.get_args(py_type))
    return False


def _prop_schema(py_type) -> dict:
    """单个参数的 JSON Schema（描述取 Annotated 元数据）。"""
    description = ""
    origin = typing.get_origin(py_type)
    while origin is typing.Annotated:
        args = typing.get_args(py_type)
        for meta in args[1:]:
            if isinstance(meta, str) and meta:
                description = meta
                break
        py_type, origin = args[0], typing.get_origin(args[0])
    # NotRequired[X] / Required[X] 解包
    if getattr(origin, "_name", None) in ("NotRequired", "Required", "ReadOnly"):
        inner = _prop_schema(typing.get_args(py_type)[0])
        return {**inner, **({"description": description} if description else {})}
    if origin is typing.Union or isinstance(py_type, types.UnionType):
        non_none = [a for a in typing.get_args(py_type) if a is not type(None)]
        node = _prop_schema(non_none[0]) if len(non_none) == 1 else {
            "anyOf": [_prop_schema(a) for a in non_none]}
        return {**node, **({"description": description} if description else {})}
    if origin in (list, typing.List):
        item = typing.get_args(py_type)
        node = {"type": "array", "items": _prop_schema(item[0])} if item else {"type": "array"}
        return {**node, **({"description": description} if description else {})}
    if origin in (dict, typing.Dict):
        node = {"type": "object"}
        return {**node, **({"description": description} if description else {})}
    node = {"type": {str: "string", int: "integer", float: "number", bool: "boolean",
                     list: "array", dict: "object"}.get(py_type, "string")}
    return {**node, **({"description": description} if description else {})}


def to_json_schema(spec: dict) -> dict:
    """把 {参数名: Annotated[类型, 描述]} 转成带**正确 required** 的 JSON Schema。

    背景（历史缺陷）：qodercn_agent_sdk 对 dict 形态 schema 直接
    `"required": list(properties.keys())`，把所有键一律当必填，完全忽略 Optional ——
    导致 save_dimension 的可选 `id` 被判为必填，**新建维度/指标永远失败**
    （报 "params must have required property 'id'"）。SDK 对已是 JSON Schema 的输入
    会原样透传，所以在这里先转好再交给它，不必改 vendored 依赖。
    """
    if not isinstance(spec, dict):
        return {"type": "object", "properties": {}}
    # 已是 JSON Schema：原样透传（调用方自己声明了 required）
    if "type" in spec and "properties" in spec and isinstance(spec.get("type"), str):
        return spec
    properties = {name: _prop_schema(t) for name, t in spec.items()}
    required = [name for name, t in spec.items() if not _is_optional(t)]
    schema: dict = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def build_guarded_handler(name: str, handler, qualified_name: str = ""):
    """工具调用的**唯一**守卫链：check_tool → 资源范围 → handler → 复检 → 出站收口。

    两条入口共用这一份实现，不得各写一套：
    - 进程内 SDK 工具（`make_tool`，Chat / 定时分析经 qodercli 调）；
    - 对外 MCP 网关（`external_mcp`，外部 Agent 客户端经 Streamable HTTP 调）。

    授权（`check_tool`）、资源范围（`validate_tool_resources`）、出站脱敏
    （`assert_no_sensitive`）都只有这一条链 —— 网关若自己再判一次「谁能调什么」，
    就会与交互链路漂移成两套口径（security-guardrails §1/§2）。
    """
    import asyncio
    from backend.modules.viz.services.dashboard_design_service import DesignError
    from backend.modules.mind.execution.resource_guard import ResourceScopeError
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    from backend.modules.mind.execution.outbound_guard import assert_no_sensitive
    from backend.modules.mind.execution.tool_policy import check_tool
    from backend.modules.mind.execution.session_workspace import run_owned_sync
    from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS
    if not qualified_name:
        qualified_name = next((f"mcp__{server}__{name}" for server, names in TOOL_SERVER_TOOLS.values() if name in names), "")
    if not qualified_name:
        raise ValueError("工具未登记授权名称")

    async def guarded(args):
        ctx = get_execution_context()
        runtime = ctx.extra.get("secure_runtime")
        current = asyncio.current_task()
        # 子 agent 归属随参数到达（PreToolUse 从 hook 的 agent_type 经 updatedInput 注入）：
        # 必须在进资源校验与 handler **之前**剔掉，否则它会被当成未知参数、还会留在工具
        # 入参记账里。登记成任务局部 contextvar 后，技能正文的“已送达”判定才能按线程分桶。
        from backend.modules.mind.execution.agent_skills_compat import extract_agent_scope
        from backend.modules.mind.execution.sdk_tools.context import set_agent_scope
        scope_token = set_agent_scope(extract_agent_scope(args if isinstance(args, dict) else None))
        if runtime is not None and current is not None:
            runtime.tool_tasks.add(current)
            # 任务名只为“终止回合”时能点名（secure_sdk._cancel_inflight_tools 的日志/span），
            # 不给工具行任何能力；SDK 侧任务名无消费方。
            try:
                current.set_name(f"mcp-tool:{qualified_name}")
            except Exception:  # noqa: BLE001 — 取名失败不得影响工具调用
                pass
        try:
            await run_owned_sync(check_tool, ctx, qualified_name)
            from backend.modules.mind.execution.resource_guard import validate_tool_resources
            args = await run_owned_sync(validate_tool_resources, ctx, qualified_name, args)
            from backend.modules.mind.execution.sdk_tools import scoped_metadata
            use_projection = (name in scoped_metadata.NAMES
                              and not (name in PHYSICAL_METADATA_TOOLS
                                       and _as_bot_can_read_physical_metadata(runtime)))
            if qualified_name.startswith(("mcp__datahub_catalog__", "mcp__datahub_ontology__", "mcp__datahub_semantic__")) and use_projection:
                from backend.modules.mind.execution.sdk_tools.catalog_tools import (
                    MAX_TOOL_PAYLOAD_CHARS, compact_json, enforce_payload_budget,
                )
                data = await run_owned_sync(scoped_metadata.execute, name, args, ctx)
                data = enforce_payload_budget(data, MAX_TOOL_PAYLOAD_CHARS, name)
                result = {"content": [{"type": "text", "text": compact_json(data)}]}
                if isinstance(data, dict) and data.get("code") == "TOOL_OUTPUT_BUDGET_EXCEEDED":
                    result["isError"] = True
            else:
                import inspect
                if inspect.iscoroutinefunction(handler):
                    result = await handler(args)
                else:
                    # function_tools 等同步 handler：跑线程池，防阻塞事件循环（兼容双形态）
                    result = await run_owned_sync(handler, args)
            await run_owned_sync(check_tool, ctx, qualified_name)
            if result.get("isError") and qualified_name not in (
                    "mcp__datahub_semantic__run_semantic_query", "mcp__datahub_workspace__bash"):
                logger.error("工具返回执行错误: %s: %s", qualified_name, str(result)[:2000])
                # 透传工具自己回的错因，**不得**换成通用文案：handler 给的是可操作的业务提示
                # （如「数据源 X 无有效表元数据，请先执行元数据同步」），换成“联系管理员”
                # 就把可诊断信息丢了（no-silent-degradation §1）。敏感收口由下方 assert_no_sensitive 负责。
                detail = _tool_error_text(result) or "工具执行失败，未返回具体原因。"
                # 错误文案同样要出站收口：handler 把 DB 异常原文装进 error 时，
                # 物理表/列名会直接下发 LLM（护栏 §7）。历史缺陷：此处直接 return 绕开守卫。
                return assert_no_sensitive(
                    {"isError": True, "content": [{"type": "text", "text": detail}]},
                    qualified_name)
            # 出站收口：任何工具结果下发 LLM 前过敏感信息守卫。
            # 放在 isError 归一化之后，否则守卫给出的具体命中类别会被通用文案盖掉。
            # 命中即拒发（fail-loud），不静默清空字段（no-silent-degradation §1）。
            result = assert_no_sensitive(result, qualified_name)
            # 技能正文的**工具边界披露**（放在守卫之后：细则是我们自己的静态剧本，不是待收口的
            # 工具输出；反过来若放在之前，一份含表名的细则会把整条业务结果连带拒发）。
            # 与"常驻系统提示词"二选一：正文只在真正用到该域动作的回合到达，未用到零开销。
            from backend.modules.mind.execution.sdk_tools.skill_tools import attach_to_result
            from backend.modules.mind.execution.sdk_tools.catalog_tools import MAX_TOOL_RESULT_CHARS
            # 两个壳工具也在内：content-writer / process-freeze 的 requires_any 含壳名，
            # 首次调用会把正文挂在结果尾部；不给总预算就是「业务结果 + 细则」一起撞上限。
            # （壳自己的动作结果另有 function_tools._enforce_result_budget 把关，这里管总和。）
            budgeted = name in {"knowledge_search", "get_metrics", "search_metadata",
                                "search_ontology", "get_ontology_model", "list_ontology_models",
                                "list_platform_functions", "run_platform_function"}
            return attach_to_result(ctx, name, result,
                                    max_chars=MAX_TOOL_RESULT_CHARS if budgeted else None)
        except ResourceScopeError as exc:
            logger.warning("工具资源范围校验拒绝: %s: %s", qualified_name, exc)
            # 范围拒绝的真因要透传（可诊断），但同样过出站守卫：文案里可能带数据源内部标识。
            return assert_no_sensitive(
                {"isError": True, "content": [{"type": "text", "text": str(exc)}]}, qualified_name)
        except DesignError as exc:
            import json
            logger.warning("设计工具拒绝: %s code=%s", qualified_name, exc.code)
            # 异常文案也会进 LLM，同样过出站守卫。
            return assert_no_sensitive({"isError": True, "content": [{"type": "text", "text": json.dumps(
                {"error": str(exc), "code": exc.code}, ensure_ascii=False)}]}, qualified_name)
        except PermissionError as exc:
            # 授权/域拒绝的 PermissionError 必须透传真因（当前 AS-BOT 未授权该工具 /
            # 执行层已停用 等），不得坠入下方兜底换成“联系管理员”——那会把可诊断信息丢光
            # （no-silent-degradation §1）。敏感收口仍由 assert_no_sensitive 负责。
            logger.warning("AS-BOT 工具权限/域拒绝: %s: %s", qualified_name, exc)
            return assert_no_sensitive(
                {"isError": True, "content": [{"type": "text", "text": str(exc)}]}, qualified_name)
        except Exception:
            logger.exception("AS-BOT 工具被拒绝或执行失败: %s", qualified_name)
            # 权限/资源/设计类拒绝已在上面各自的分支透传真因，能坠到这里的都是**未归因的内部异常**
            # （历史缺陷 2026-11-17：建大屏时 `adh_charts.query_source` 枚举缺 `dataset` 报 1265，
            # 被这条兜底说成“权限、资源或执行环境不满足”，用户以为 chat 被权限卡住）。
            # 所以这里不得再以“权限”为首因描述，也不能编造一个具体原因（no-silent-degradation）。
            return {"isError": True, "content": [{"type": "text", "text": (
                "工具执行未完成：服务端内部异常（不是权限/授权拒绝）。真实错误已记录在服务端日志，"
                "请勿向用户猜测原因，也不要让用户去改权限，先让管理员按日志核对处理。")}]}
        finally:
            from backend.modules.mind.execution.sdk_tools.context import reset_agent_scope
            reset_agent_scope(scope_token)
            if runtime is not None and current is not None:
                runtime.tool_tasks.discard(current)

    return guarded


def make_tool(backend: str, name: str, description: str, input_schema: dict,
              handler, annotations: dict = None, qualified_name: str = ""):
    """用指定 SDK 的 @tool 包装 handler.

    annotations(如 readOnlyHint)在个别 SDK 不支持时自动降级忽略。
    """
    guarded = build_guarded_handler(name, handler, qualified_name)
    sdk = load_sdk(backend)
    # 必须先转成带正确 required 的 JSON Schema：SDK 对 dict 形态会把所有键当必填
    return sdk.tool(name, description, to_json_schema(input_schema))(guarded)


def make_server(backend: str, name: str, tools: list):
    """用指定 SDK 构建进程内 MCP server."""
    return load_sdk(backend).create_sdk_mcp_server(name=name, tools=tools)
