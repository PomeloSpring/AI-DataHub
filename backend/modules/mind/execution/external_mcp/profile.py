"""对外 MCP 网关的运行身份：token → 身份 → 该身份**实时**被授权的能力面。

口径与无人值守分析（`scheduled_analysis.load_profile`）逐条一致，只换掉「身份从哪来」：
- 身份 = 令牌行里的 `user_id` / `workspace_id` / `as_bot_key`（服务端事实，不信请求体）；
- 有效性 = `tool_policy.resolve_policy` 内的 `resolve_execution_owner`
  （用户须 active、工作空间须授权，否则 fail-closed）；
- 工具面 = `resolve_policy`（角色权限码继承 + AS-BOT 逐工具授权）∩ 执行层 ceiling；
- 数据范围 = `resource_guard.bind_resources`（角色数据源授权，唯一裁决层）。

本模块**不新增任何「谁能做什么」的判断**：网关若自己再判一次，就会与交互链路漂移。
"""
import logging
from dataclasses import dataclass, field

from backend.modules.mind.execution.models import ExecutionContext

logger = logging.getLogger(__name__)

SDK_BACKEND = "qoder"


class ExternalScopeError(PermissionError):
    """对外网关的授权/范围拒绝（可操作文案，不含内部标识）。"""

    def __init__(self, message, code="EXTERNAL_SCOPE_DENIED"):
        super().__init__(message)
        self.code = code


@dataclass
class ExternalMcpRuntime:
    """对外网关一次调用的可信运行时替身。

    只满足 `check_tool` / `validate_tool_resources` 需要的接口面（policy、ceiling、
    layer_id/backend、tool_tasks、verify()），**不做会话认领**：外部客户端没有 SDK 会话，
    也就没有 `adh_agent_sessions` 行与目录归属。裁决口径仍走交互链路那一份实现。
    """

    user_id: int
    workspace_id: int
    token_id: int = 0
    as_bot_key: str = ""
    layer_id: int = 0
    backend: str = SDK_BACKEND
    ceiling: object = None
    user_role: str = ""
    policy: object = None
    tool_tasks: set = field(default_factory=set, repr=False)
    closed: bool = False
    closing: bool = False
    unsafe: bool = False

    def verify(self):
        """每次工具调用实时复核：令牌未吊销/未过期 + 角色 AS-BOT 绑定未漂移。

        与 `UnattendedRuntime.verify` 等价（配置漂移立即拦住，而不是静默换身份跑完），
        额外多一条「令牌仍有效」—— 吊销必须在下一次工具调用就生效，不能等到重连。
        """
        if self.closed or self.closing or self.unsafe:
            raise ExternalScopeError("本次外部调用已终止，不再执行工具", "RUN_CLOSED")
        from backend.modules.mind.execution.external_mcp import tokens
        if self.token_id and not tokens.is_active(self.token_id):
            raise ExternalScopeError("访问令牌已吊销或过期，本次调用中止", "TOKEN_REVOKED")
        from backend.modules.mind.execution import as_bots
        current = as_bots.default_as_bot(as_bots.resolve_as_bots(
            self.workspace_id, self.user_role, self.as_bot_key, self.user_id,
            use_cache=True, live=True))
        bound = str(((self.policy.as_bot or {}) if self.policy else {}).get("as_bot_key") or "")
        if not current or str(current.get("as_bot_key") or "") != bound:
            raise ExternalScopeError(
                "令牌所属角色的 AS-BOT 绑定已变化，本次调用中止；请重新连接获取最新工具清单",
                "ASBOT_REQUIRED")


def resolve_profile(identity: dict) -> dict:
    """按令牌身份实时解析能力面与可查范围（每个请求一遍，工具边界再由 check_tool 复核）。

    Args:
        identity: `tokens.authenticate` 的返回值（服务端事实）。
    """
    from backend.modules.mind.execution.tool_policy import resolve_policy
    from backend.modules.mind.execution.resource_guard import bind_resources
    from backend.modules.mind.execution import scheduled_analysis
    from backend.core.site_service import authorized_sites

    user_id = int((identity or {}).get("user_id") or 0)
    workspace_id = int((identity or {}).get("workspace_id") or 0)
    as_bot_key = str((identity or {}).get("as_bot_key") or "").strip()
    token_id = int((identity or {}).get("token_id") or 0)
    if user_id <= 0:
        raise ExternalScopeError("令牌缺少可信用户身份", "OWNER_REQUIRED")

    ctx = ExecutionContext(user_id=user_id, workspace_id=workspace_id, datasource_id=0,
                           extra={"as_bot_key": as_bot_key,
                                  # 外部 MCP 能力面 = 用户角色可达 AS-BOT（角色绑定 ∪ 额外授权）并集；
                                  # external_mcp_token_key 固定保存令牌原 key（后续 ctx.extra["as_bot_key"]
                                  # 会被改写为锚点 key，token 校验必须仍读原 key）。
                                  "external_mcp_union": True,
                                  "external_mcp_token_key": as_bot_key})
    try:
        # 先不带 ceiling 解析一次，只为拿到 AS-BOT —— 它可能绑了执行层，而层的
        # allowed_tools 就是 ceiling 的来源（不先定层就无法算上限）。与无人值守同口径。
        probe = resolve_policy(ctx, None)
    except PermissionError as exc:
        raise ExternalScopeError(
            f"令牌身份无法继承任何 AS-BOT 能力：{exc}（请管理员在「AS-BOT 配置」为该角色绑定 AS-BOT）",
            "ASBOT_REQUIRED") from exc
    try:
        layer = scheduled_analysis._execution_layer(workspace_id, probe.as_bot)
    except scheduled_analysis.ScheduledScopeError as exc:
        raise ExternalScopeError(f"外部调用不可用：{exc}", getattr(exc, "code", "LAYER_UNAVAILABLE")) from exc

    runtime = ExternalMcpRuntime(user_id=user_id, workspace_id=workspace_id, token_id=token_id,
                                 as_bot_key=as_bot_key, layer_id=layer["layer_id"],
                                 backend=layer["backend"], ceiling=layer["ceiling"])
    ctx.extra["secure_runtime"] = runtime
    try:
        # 第二次按真实 ceiling 重编译，并用 inputs 复用同一批 DB 事实
        # （owner/AS-BOT/角色权限码）—— 不复用就是每请求多三组往返。
        policy = resolve_policy(ctx, layer["ceiling"],
                                inputs=getattr(probe, "resolved_inputs", None) or None)
    except PermissionError as exc:
        raise ExternalScopeError(f"令牌身份无法继承 AS-BOT 能力：{exc}", "ASBOT_REQUIRED") from exc
    runtime.policy = policy
    runtime.user_role = ctx.user_role
    runtime.as_bot_key = str(policy.as_bot.get("as_bot_key") or "")
    ctx.extra["as_bot_key"] = runtime.as_bot_key
    ctx.extra["external_mcp"] = {"token_id": token_id,
                                 "tool_scope": str((identity or {}).get("tool_scope") or "readonly"),
                                 "token_name": str((identity or {}).get("name") or "")}

    # 多站且令牌没指定站点 → 落聚合态（与无人值守同口径）：datasource_id 合法为 0，
    # 由工具按 site/datasource 业务名逐查询自解析；单站自动选定，不猜源。
    sites = authorized_sites(user_id, workspace_id) or []
    concrete = [s for s in sites if isinstance(s, dict) and s.get("site_code")
                and not int(s.get("is_aggregate") or 0)]
    site = ""
    if len(concrete) >= 2:
        aggregate = next((s for s in sites if int(s.get("is_aggregate") or 0)), None)
        site = str((aggregate or {}).get("site_code") or "")
    elif len(concrete) == 1:
        site = str(concrete[0].get("site_code") or "")
    ctx.extra["site_code"] = site

    sources = bind_resources(ctx, policy)          # 唯一裁决层：角色数据源授权
    ctx.extra["available_datasource_ids"] = sorted(int(x) for x in sources)
    if not sources:
        raise ExternalScopeError(
            "令牌所属角色没有已授权数据源，无法取数；请联系管理员配置角色数据源授权",
            "SOURCE_REQUIRED")
    return {"context": ctx, "policy": policy, "runtime": runtime, "sources": sources,
            "site_code": site,
            "as_bot_name": str(policy.as_bot.get("display_name") or policy.as_bot.get("name")
                               or policy.as_bot.get("as_bot_key") or ""),
            "union_bots": list(ctx.extra.get("mcp_union_bots") or []),
            "site_labels": [str(s.get("display_name") or s.get("site_code")) for s in concrete],
            "layer": layer}
