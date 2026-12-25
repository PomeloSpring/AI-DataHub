"""子智能体（委派）与 SDK 原生技能装载的双 Harness 兼容层。

本模块是**唯一**知道「qoder 与 claude 两个 CLI 在 agents / skills 上怎么对齐」的地方：
路径解析、名字校验、AgentDefinition 字段取交集、内置工具授权、能力探测都只在这里实现一份。
调用点（`secure_sdk.build_options` / `before_tool` / `prompt_composer`）一律经本模块取事实，
不得各拼一次路径、各写一份红线文案 —— 那是第二套真值源。

实测前提（qodercli 1.1.65 / protocol 1.5.0、qodercn_agent_sdk 1.0.15、
claude_agent_sdk 0.2.157；探针 `temp/_probe_sdk_agents_skills.py`）：

* F1 `agents={}` **不关**内置子 agent（initialize 清单里仍有 `general-purpose`/`Explore`/`Plan`）
  —— 真正的开关是 `tools`，所以本模块从不靠"少传 agents"来表达关闭。
* F2 `tools=["Agent","Skill","Read"]` → init.tools 精确等于这三项，可定向开最小基础工具集。
* F3 委派形状 `Agent({description, prompt, subagent_type})`，返回只有结论，子线程独立 init
  —— 上下文隔离是原生的，不需要自起子进程。
* F6 🔴 **内置工具不走 `can_use_tool`**（全程零回调，而 `Read` 真的执行了）
  → 唯一的拦截点是 `PreToolUse` hook（见 :func:`authorize_builtin`）。
* F7 子线程的 `PreToolUse` 带 `agent_type` / `agent_id`（主线程 absent）→ 归属可按 agent 分桶。
* F11 🔴 **`AgentDefinition.tools` 不是收窄手段**：声明 `["mcp__probe__ping","Read"]` 后，
  qoder 子线程 init 回报的工具面与主线程**逐字相同**（连没声明的 `Agent`/`Skill` 都在）。
  → 「只能收窄」由 :func:`authorize_delegate_tool` 在 PreToolUse 上强制，发给 CLI 的那份
  只是给模型看的提示；未登记的子线程（F1 那几个内置 agent）也一律拿不到业务工具。
* F12 claude 侧 `init.skills` 会**额外带上 CLI 自带的 15 项**（deep-research / dataviz /
  verify …），`init.agents` 带 `general-purpose`/`Explore`/`Plan`/`claude`/`statusline-setup`；
  qoder 侧只列我们物化的那一份。裁决不受影响（可见集仍是服务端算的那份），但差集必须
  留档：见 :func:`record_harness_face`（阶段门 C 要拿它区分"我们的细则没被读"与
  "上下文里全是别人的清单"）。
* F13 claude 的委派工具在 init 清单里叫 **`Task`**，但 `PreToolUse` 回报的 `tool_name`
  仍是 **`Agent`**（`Skill` 亦然）→ 授权词汇表两侧同字，不分叉（写错会表现为"某一侧委派
  恒被拒"或"恒不被管"，所以这条必须由探针而不是类型定义来定）。
* F14 `agent_id` 形状两侧不同：qoder 是 `<agent_type>-<hex>`（含名字），claude 是不含名字
  的一串 hex → 归属只能**观测**（hook 的 `agent_type` + 回填 `agent_id`），不能拼出来。
  F7 在 claude 侧同样成立：子线程的 `PreToolUse` 带 `agent_type`（实测 'zz-probe-agent'），
  所以分桶判据两侧都用 `agent_type`，不按 id 前缀猜。
* F15 两侧 SDK 模块级都有 `list_subagents` / `get_subagent_messages(session_id, agent_id,
  directory, limit, offset)` → 子转录明细按需取，平台不自己抄第二份（见
  :func:`subagent_transcript`）。
* F16 子智能体**能**装载原生技能：给它下的任务要求调 `Skill` 时，子线程的 PreToolUse 里
  出现了 `{'tool': 'Skill', 'agent_type': 'zz-probe-agent'}`，子 init.skills 只含被物化的那份。
  由于物化目录本身就是服务端算出的可见集，子线程的可装载集天然 ⊆ 可见集，而
  :func:`authorize_builtin` 又按同一份可见集裁决 → 委派不需要另算一套技能口径，
  `AgentDefinition.skills` 同样只是提示（与 F11 同因）。装载记录按线程分桶见
  :func:`mark_native_loaded`。
* ② 不点名时的自发调用率（qoder，8 题）：**Skill 4/8、Agent 4/8**。够高，但远不是"必然"，
  所以阶段 C 是"原生装载 + pinned 强制展开"双轨，而不是把旧通道一次性删掉。
* ⑤ 体积：红线段 6,963 字节，每份额外 agent 定义 ≈7.3KB → 3 份合计 ≈26KB（远低于历史
  E2BIG 的 ≈180KB argv 量级）；`MAX_DELEGATES=3` / `MAX_AGENT_PAYLOAD_BYTES=60000` 有余量。
* F9 两侧 `options.skills` 文档一致：它是 **context filter / not a security boundary**
  —— 未列入的技能文件仍在盘上可被 Read/Bash 读到，所以「不开 Read/Bash」是这条边界的
  唯一封堵点，由 :func:`authorize_builtin` 的恒拒分支兜住（纵深防御，即使 `tools` 未开）。

两条纪律贯穿全模块：
1. **只能收窄、不能扩权**：子 agent 的工具面必须 ⊆ 主 AS-BOT 的 `policy.allowed`
   （越界项丢弃并记原因，不静默保留）。
2. **fail-loud**：能力不支持、名字非法、体积超限一律显式回原因，不静默降级成"没有这个能力"。
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import shutil
from pathlib import Path
from types import SimpleNamespace

logger = logging.getLogger(__name__)

#: CLI 侧的委派入口工具名（两个后端一致；实测 F3 的 `subagent_type` 即它的选择器）。
AGENT_TOOL_NAME = "Agent"
#: CLI 侧的原生技能装载入口工具名（`Skill({"skill": <name>})` 真正把正文送进上下文）。
SKILL_TOOL_NAME = "Skill"
#: 内置工具白名单：**只有**这两项可能被放行，其余 CLI 内置工具一律恒拒（F9 的封堵点）。
BUILTIN_ALLOW = frozenset({AGENT_TOOL_NAME, SKILL_TOOL_NAME})
#: 委派深度硬禁：子 agent 定义里永远不给委派与文件读写出入口（不给 `Agent` = 不能再生孙）。
SUBAGENT_EXTRA_TOOLS: tuple[str, ...] = ()
#: 单个主 AS-BOT 最多登记几个可协调子智能体。上限来自 E2BIG 的历史教训
#: （无人值守 180,943 字节撞 argv 单参数上限）：N 份子 prompt 进 initialize 载荷是乘法。
MAX_DELEGATES = 3
#: 子智能体定义合计 prompt 体积上限（字节）。超限**整批不开**委派并写明原因（显式、不截断）：
#: 只注册前几个会让“配了 3 个只能调 1 个”变成静默掉档，比不开更难排查。
MAX_AGENT_PAYLOAD_BYTES = 60000
#: 主线程的归属桶名（`agent_type` 缺席时的取值，见 F7）。
MAIN_AGENT_BUCKET = "__main__"
#: 归属注入参数名：`before_tool` 从 hook 的 `agent_type` 拿到归属后经 `updatedInput` 注入，
#: 由 `sdk_tools.compat.build_guarded_handler` 在进 handler 前剥掉并写进 contextvar。
#: 为什么走这条路：MCP handler 只收 `args`（SDK `@tool` 签名如此），拿不到 tool_use_id，
#: 而并行子 agent 下"最近一次 hook"的全局指针必然串号 —— 只有随参数走才一对一。
AGENT_SCOPE_ARG = "__adh_agent_scope"

#: claude 侧 `_validate_skill_name` 的非法字符集（括号/逗号/控制字符/BOM）。
#: 技能名会被拼进 `--allowedTools` 的 `Skill(<name>)` 规则，CLI 在括号外按逗号与空格切分，
#: 且该切分器不认转义 —— 带分隔符的名字到底切成什么取决于上下文。qoder 侧**无此校验**
#: （静默拼字符串），claude 侧**在 connect() 抛错**（整个会话起不来）。
#: 兼容做法：宽松侧服从严格侧，服务端在写入口与物化点提前按同一规则拒。
_SKILL_NAME_INVALID_RE = re.compile(r"[(),\u0000-\u001f\u007f-\u009f\ufeff]")
#: agent key 只允许「目录名形态」：子 agent 名同样要进 argv/规则串，且 claude 侧对
#: `agents` 的键名做同类约束，这里统一取严格侧。
_AGENT_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MCP_PREFIX = "mcp__"


# ── 特性开关（阶段门 C/D 的双轨入口）────────────────────────────────────
def _flag(name: str) -> bool:
    return str(os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")


def native_skills_enabled() -> bool:
    """是否用 SDK 原生技能装载（`options.skills` + `Skill` 工具）替代自建下发通道。

    默认关闭：阶段门 C 要求「同一 eval 集上正文实际装载率 ≥ 现状」才推进，
    开关置 1 即进入双轨（旧通道仍在工作，物化与授权已就位）。
    """
    return _flag("NATIVE_SKILLS_ENABLED")


def delegation_enabled() -> bool:
    """是否允许把垂直领域 AS-BOT 注册成子智能体并开 `Agent` 入口。

    默认关闭：阶段门 B（授权接线 + 负向用例）必须先落地，才允许把 `tools` 里的
    `Agent` 打开 —— 反序就是把内置工具裸奔一次。
    """
    return _flag("AGENT_DELEGATION_ENABLED")


# ── 能力探测（换 Harness 不得静默掉档）────────────────────────────────
def capabilities_supported(sdk) -> set[str]:
    """探测该 SDK 后端支持哪些本模块依赖的项，作为开关的前置条件。

    只回**字段存在性**级别的事实（不猜语义）：调用方据此决定能否开启原生装载/委派，
    并把缺失项在 manifest 里如实标注，而不是"配了但模型看不到"。
    """
    out: set[str] = set()
    try:
        from backend.modules.mind.execution.sdk_tools.compat import sdk_options_fields

        fields = sdk_options_fields(sdk)
    except Exception:  # noqa: BLE001 — options 类取不到就是不支持，交调用方显式报错
        return out
    for name in ("agents", "skills", "setting_sources", "tools"):
        if name in fields:
            out.add(name)
    if getattr(sdk, "AgentDefinition", None) is not None:
        out.add("agent_definition")
    ctx_cls = getattr(sdk, "ToolPermissionContext", None)
    if ctx_cls is not None and dataclasses.is_dataclass(ctx_cls):
        if any(f.name == "agent_id" for f in dataclasses.fields(ctx_cls)):
            out.add("agent_attribution")
    return out


def agent_definition_fields(sdk) -> set[str]:
    """该后端 `AgentDefinition` 真实接受的字段名（两侧字段集不同，取交集用）。"""
    cls = getattr(sdk, "AgentDefinition", None)
    if cls is None or not dataclasses.is_dataclass(cls):
        return set()
    return {f.name for f in dataclasses.fields(cls)}


# ── 路径与名字（唯一解析点）──────────────────────────────────────────
def sdk_config_dir(backend: str, home) -> Path:
    """会话隔离目录下的 CLI 配置根（与 env 里那份**必须同源**，否则装载与运行两套口径）。

    * qoder  : `QODERCN_CONFIG_DIR=<home>/qoder-cn`（见 secure_sdk.build_options 的 env）;
    * claude : `CLAUDE_CONFIG_DIR=<home>`（见 anthropic_direct.apply_direct_channel）。
    """
    home = Path(home)
    if backend == "qoder":
        return home / "qoder-cn"
    if backend == "claude":
        return home
    raise ValueError(f"未知 Harness 后端: {backend}")


def sdk_skill_dir(backend: str, home) -> Path:
    """原生技能发现目录 = `<config_dir>/skills`（**唯一**解析点，禁止两处各拼路径）。"""
    return sdk_config_dir(backend, home) / "skills"


def validate_skill_name(name) -> str:
    """按 claude 的严格规则校验技能名，非法即 :class:`ValueError`（宽松侧服从严格侧）。

    不在运行时爆：`connect()` 抛错会让整个会话起不来，所以校验点放在写入口与物化点。
    """
    if not isinstance(name, str):
        raise ValueError(f"技能名必须是字符串，收到 {type(name).__name__}")
    if not name.strip():
        raise ValueError("技能名不能为空")
    if name != name.strip():
        raise ValueError(f"技能名不得含首尾空白（Skill 工具会 trim，永远匹配不上）: {name!r}")
    if _SKILL_NAME_INVALID_RE.search(name):
        raise ValueError(f"技能名含非法字符（括号/逗号/控制字符/BOM）: {name!r}")
    if name == "*":
        raise ValueError("技能名不能是 '*'（要全量请显式用 skills=\"all\"）")
    if name.endswith(":*") or name.endswith(" *"):
        raise ValueError(f"技能名不得使用通配后缀: {name!r}")
    if name.startswith("/"):
        raise ValueError(f"技能名不得以 '/' 开头（那是路径不是名字）: {name!r}")
    return name


def validate_agent_key(key) -> str:
    """子智能体登记名（= as_bot_key）合法性；非法即 :class:`ValueError`。"""
    name = str(key or "").strip()
    if not name:
        raise ValueError("子智能体名不能为空")
    if not _AGENT_KEY_RE.match(name):
        raise ValueError(f"子智能体名只允许字母/数字/下划线/点/短横且以字母数字开头: {key!r}")
    return name


# ── 原生技能物化 ────────────────────────────────────────────────────
def materialize_skills(backend: str, home, skills: list[dict]) -> dict:
    """把「服务端算出的本轮可见技能集」落到 `<config_dir>/skills/<name>/SKILL.md`。

    内容**原样复制** `config/skills/` 那份唯一事实源（含 `references/`），不生成新内容：
    生成一份副本就等于把「技能正文」变成两处可改的地方。

    先整目录清空再写：可见集每轮不同，留下的旧文件既不会被 `options.skills` 列出，
    也不该在盘上存在 —— F9 说了 filter 不是安全边界，唯一的封堵是"文件根本不在"。

    返回 ``{"materialized": [name...], "skipped": [{"name", "reason"}]}``；
    skipped 不为空时调用方必须如实透出（no-silent-degradation），不得伪装成"没有这个技能"。
    """
    from backend.modules.mind.config import skill_loader

    root = sdk_skill_dir(backend, home)
    result: dict = {"materialized": [], "skipped": [], "root": str(root)}
    if root.exists():
        shutil.rmtree(root, ignore_errors=False)
    if not skills:
        return result
    root.mkdir(parents=True, exist_ok=True)
    for skill in skills:
        name = str((skill or {}).get("name") or "").strip()
        if not name:
            result["skipped"].append({"name": name, "reason": "技能记录缺少技术名，无法物化"})
            continue
        try:
            validate_skill_name(name)
        except ValueError as exc:
            result["skipped"].append({"name": name, "reason": str(exc)})
            continue
        if not skill_loader.skill_exists(name):
            result["skipped"].append({"name": name,
                                      "reason": "config/skills 下找不到该技能目录（唯一事实源缺失）"})
            continue
        src = (skill_loader.SKILLS_DIR / name).resolve()
        if src.parent != skill_loader.SKILLS_DIR.resolve() or not src.is_dir():
            # 目录名解析后必须仍住在 skills 根下：防符号链接/路径穿越把会话目录外的事物的复制进来。
            result["skipped"].append({"name": name, "reason": "技能目录不在事实源根内，拒绝物化"})
            continue
        dst = root / name
        shutil.copytree(src, dst, symlinks=False, ignore=shutil.ignore_patterns("_versions"))
        result["materialized"].append(name)
    if result["skipped"]:
        logger.warning("[agent_skills] 技能物化跳过 %d 份: %s", len(result["skipped"]),
                       "; ".join(f"{s['name']}({s['reason']})" for s in result["skipped"]))
    return result


# ── 子智能体定义 ────────────────────────────────────────────────────
def redline_section() -> str:
    """子 agent 必须复用的**常驻红线段**（唯一来源，禁止另写一份）。

    为什么必须复用而不是"子 agent 有自己的 prompt"：子 agent 同样直面数据源黑盒与
    敏感列（它拿的是主 policy 的子集），另写一份就等于让「吐物理表名」这类硬约束在
    子线程里消失，而子线程的输出会以"结论"形式进主上下文（比主线程更容易被直接引用）。
    双写漂移的代价在这里是数据安全事故，不是文案不一致。
    """
    from backend.modules.mind.config import loader as prompt_loader
    from backend.modules.mind.execution.prompt_composer import (
        COMPLIANCE_RULES, DATA_SOURCE_BLACKBOX_RULES)

    return "\n\n".join([DATA_SOURCE_BLACKBOX_RULES, COMPLIANCE_RULES,
                        prompt_loader.load_platform_rules()])


def subagent_description(as_bot: dict) -> str:
    """`description` = 展示名 + 何时该用（**禁止写数据范围/数据源**，见基线 3）。

    数据可查范围始终由角色授权经 resource_guard 裁决，写在这里既会被模型当成授权事实
    复述，也会把内部标识带进 LLM 视野（护栏 security-guardrails / waker-datasource-domain）。
    """
    display = str(as_bot.get("display_name") or as_bot.get("name") or as_bot.get("as_bot_key") or "").strip()
    desc = str(as_bot.get("description") or "").strip().replace("\n", " ")
    parts = [f"「{display}」专项子智能体"]
    if desc:
        parts.append(desc)
    parts.append("需要该领域的作业口径与结论时委派给它；它会返回结论摘要，不代替你答复用户。")
    return "；".join(parts)[:600]


def subagent_prompt(as_bot: dict, redline: str) -> str:
    """子 agent 的 system prompt = 域定位（persona + 自定义提示词）+ 复用的红线段。"""
    persona = as_bot.get("persona") or {}
    lines = [f"# 你是「{as_bot.get('display_name') or as_bot.get('name')}」（子智能体）"]
    for key, label in (("responsibility", "职责"), ("style", "风格"), ("boundary", "边界")):
        val = str(persona.get(key) or "").strip()
        if val:
            lines.append(f"- {label}: {val}")
    system_prompt = str(as_bot.get("system_prompt") or "").strip()
    if system_prompt:
        lines.append(system_prompt)
    lines.append("- 你只负责被委派的那一段，产出**可直接引用的结论**（含关键数字与口径），"
                 "不要向用户直接说话；主助手会合并你的结论并负责答复与交付。")
    lines.append("- 你的工具面是主助手授权面的**子集**：调不到的工具就如实说做不到，"
                 "不得假设自己有更广的权限，也不得改用绕路通道。")
    return "\n".join(lines) + "\n\n" + redline


def _suffix(name: str) -> str:
    return str(name or "").rsplit("__", 1)[-1]


def build_agent_definition(sdk, as_bot: dict, main_policy, *, model: str = "",
                           redline: str | None = None,
                           native_skill_names: list | tuple = ()):
    """一个 delegate AS-BOT 行 → 一个 `AgentDefinition`（字段取两侧交集、工具只收窄）。

    返回 ``(definition, note)``：``definition`` 为 None 时 ``note["reason"]`` 给出**显式**
    原因（不静默不注册）；成功时 note 带 `dropped`（越界被丢弃的工具名）供 manifest 标注。
    """
    note: dict = {"as_bot_key": str(as_bot.get("as_bot_key") or ""), "dropped": [], "reason": ""}
    cls = getattr(sdk, "AgentDefinition", None)
    if cls is None:
        note["reason"] = "该 Harness SDK 不提供 AgentDefinition，无法注册子智能体"
        return None, note
    supported = agent_definition_fields(sdk)
    main_allowed = set(getattr(main_policy, "allowed", ()) or ())
    # 工具面 = 主 allowed 的 MCP 精确名（子 agent 只能收窄）。CLI 内置工具一律不给：
    # `Agent` 不给 = 委派深度锁死在一层；Read/Bash 不给 = F9 的封堵点不被子线程绕过。
    tools = sorted(n for n in main_allowed if str(n).startswith(_MCP_PREFIX))
    if native_skill_names:
        # 子 agent 的技能走它自己的 `skills` 字段（claude 已弃用在 tools 里写 "Skill"）。
        tools = [t for t in tools if _suffix(t) != SKILL_TOOL_NAME]
    # 实测（阶段 A ③）：CLI **不拿这个字段当收窄** —— 子线程 init 回报的工具面与主线程
    # 逐字相同（连没声明的 Agent/Skill 都在）。所以这份清单同时是服务端 hook 的强制口径
    # （见 :func:`authorize_delegate_tool`），不能只当提示发给 CLI 就算收窄完成。
    note["tools"] = tools
    payload: dict = {
        "description": subagent_description(as_bot),
        "prompt": subagent_prompt(as_bot, redline if redline is not None else redline_section()),
    }
    if "tools" in supported:
        payload["tools"] = tools
    elif tools:
        note["dropped"].append("<all>")
        note["reason"] = "该 Harness 的 AgentDefinition 不支持 tools 字段，无法收窄子智能体工具面"
        return None, note
    if "maxTurns" in supported:
        rounds = _optional_positive(as_bot.get("max_tool_rounds"))
        if rounds:
            payload["maxTurns"] = rounds
    if "model" in supported and model:
        payload["model"] = model
    if "skills" in supported and native_skill_names:
        payload["skills"] = list(native_skill_names)
    if "permissionMode" in supported:
        # 一律 default：真正的裁决在 PreToolUse hook（内置工具不走 can_use_tool）。
        payload["permissionMode"] = "default"
    unknown = set(payload) - supported
    if unknown:
        raise ValueError(f"AgentDefinition 多出未知字段（需人工确认语义后再接）: {sorted(unknown)}")
    try:
        key = validate_agent_key(as_bot.get("as_bot_key"))
    except ValueError as exc:
        note["reason"] = str(exc)
        return None, note
    return cls(**payload), note


def _optional_positive(raw):
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


# ── 授权接线（安全命门）──────────────────────────────────────────────
def builtin_turn_state(ctx) -> tuple[dict, dict]:
    """本轮生效集：``(delegates, native_skills)``（由 build_options 在轮次起点写入）。

    取不到就是**空集**（fail-closed）：宁可不给委派，也不给一个没经过裁决的入口。
    """
    extra = getattr(ctx, "extra", None) or {}
    delegates = extra.get("_delegates") or {}
    skills = extra.get("_native_skills") or {}
    return (delegates if isinstance(delegates, dict) else {},
            skills if isinstance(skills, dict) else {})


def is_builtin_tool(name: str) -> bool:
    """CLI 内置工具判定：不带 `mcp__` 前缀的就是内置（我们的工具全带该前缀）。"""
    return bool(name) and not str(name).startswith(_MCP_PREFIX)


def authorize_builtin(ctx, tool_name: str, tool_input=None, agent_type: str = "") -> tuple[bool, str]:
    """内置工具的唯一裁决入口（挂在既有 `before_tool`/PreToolUse 上）。

    为什么必须挂在 hook 而不是既有的 `permit`(can_use_tool)：实测 F6 证明内置工具
    **根本不回调 can_use_tool**（`Read` 全程没被问过就返回了文件全文）。MCP 工具维持
    `compat.guarded → check_tool` 原链不动，两条链共用同一份 policy，不新增第二套真值源。

    返回 ``(allowed, reason)``：
    * ``Agent`` → `subagent_type` ∈ 本轮生效委派集，否则拒并给候选**业务名**（不裸 key）；
      子线程内的二次委派一律拒（深度硬禁）。
    * ``Skill`` → `tool_input.skill` ∈ 本轮可见集，否则拒并说明原因。
    * 其它内置工具名 → **恒拒**（纵深防御：即使 `tools` 没开、即使 CLI 自己列出了它）。
    """
    name = str(tool_name or "")
    args = tool_input if isinstance(tool_input, dict) else {}
    delegates, skills = builtin_turn_state(ctx)
    if name == AGENT_TOOL_NAME:
        if agent_type and agent_type != MAIN_AGENT_BUCKET:
            return False, ("子智能体不得再向下委派：本平台的委派只有一层，"
                           "请把结论回给主助手由它合并答复用户。")
        if not delegates:
            return False, ("当前助手未配置可协调的子智能体，不得委派。"
                           "请直接用自己的工具完成，或如实告诉用户该领域需要管理员在"
                           "「AS-BOT 配置 · 可协调智能体」里授权。")
        want = str(args.get("subagent_type") or args.get("agent") or "").strip()
        if not want:
            return False, ("委派必须指明子智能体名。可协调："
                           + "、".join(str(v.get("display_name") or k) for k, v in delegates.items()))
        hit = delegates.get(want)
        if hit is None:
            # 名字写法归一：模型常把展示名当 key 传（与 load_skill_guide 同一历史缺陷）。
            for k, v in delegates.items():
                if want in (str(v.get("display_name") or ""), str(v.get("name") or "")):
                    hit = {**v, "as_bot_key": k}
                    break
        if hit is None:
            return False, (f"「{want}」不在本会话可协调的智能体清单里（未授权或未启用），不猜。"
                           "可协调：" + "、".join(str(v.get("display_name") or k)
                                                for k, v in delegates.items()))
        return True, ""
    if name == SKILL_TOOL_NAME:
        visible = [str(x) for x in (skills.get("visible") or [])]
        if not visible:
            return False, ("本轮没有可原生装载的技能（未绑定或未过能力门控）。"
                           "请按已下发的口径作答，不要臆造技能细则。")
        want = str(args.get("skill") or args.get("name") or "").strip()
        if want in visible:
            return True, ""
        return False, (f"技能「{want}」本轮不可装载（未绑定当前助手或未过能力门控）。"
                       "可用：" + "、".join(visible))
    listed = "、".join(sorted(BUILTIN_ALLOW))
    return False, (f"内置工具「{name}」不在本平台的执行面内（只开放 {listed}）。"
                   "请改用已授权的业务工具完成任务，不得读写会话磁盘或执行命令。")


def delegate_agent_key(ctx, agent_type: str) -> str:
    """把 PreToolUse 回报的 `agent_type` 归一到本轮生效委派集里的 as_bot_key。

    主线程（空 / `__main__`）返回空串 = 不参与子智能体口径。注册名就是我们自己的
    as_bot_key（`validate_agent_key` 已保证两侧同字、且不含 CLI 的分隔符），匹配不到
    就按主线程处理：宁可少判一次，也不要把陌生线程误钉成某个 delegate。
    """
    bucket = str(agent_type or "").strip()
    if not bucket or bucket == MAIN_AGENT_BUCKET:
        return ""
    delegates, _skills = builtin_turn_state(ctx)
    if bucket in delegates:
        return bucket
    for key in delegates:
        if key and (bucket.endswith(key) or key.endswith(bucket)):
            return key
    return ""


def authorize_delegate_tool(ctx, tool_name: str, agent_type: str) -> tuple[bool, str]:
    """子线程的 MCP 工具调用必须落在**该子智能体注册时声明的工具面**内（基线 4 的执行力）。

    为什么要在授权链上再判一次：`AgentDefinition.tools` 实测不生效（见
    :func:`build_agent_definition` 的注释），CLI 只把它当提示；不服务端强制就等于
    “声明了收窄、实际整组开放”。主线程不经本判定，仍走 `check_tool` 原链。

    工具面缺失（注册与记账之间对不上）时**拒**：给一个没经过裁决的入口比不给更糟；
    带归属但认不出是哪个 delegate 的线程同样**拒**（见实现内注释，F1 那条实测）。
    """
    bucket = str(agent_type or "").strip()
    if not bucket or bucket == MAIN_AGENT_BUCKET:
        return True, ""          # 主线程：原链（check_tool）裁决，这里不掺第二套判据
    key = delegate_agent_key(ctx, bucket)
    delegates, _skills = builtin_turn_state(ctx)
    if not key:
        # 有归属但不在本轮生效委派集 = 这个线程不是我们注册的。实测 F1：agents={} 不关
        # CLI 内置子 agent（general-purpose / Explore / Plan 恒在清单里），而委派入口只在
        # hook 上被 authorize_builtin 拦住 —— 兜住"模型换了个写法绕过点名"这一层。
        return False, (f"「{bucket}」不是本轮登记过的子智能体，不得使用业务工具 {tool_name}。"
                       "需要该领域口径时请由主助手按可协调清单委派，或直接用主助手的工具完成。")
    row = delegates.get(key) or {}
    label = str(row.get("display_name") or row.get("name") or key)
    if "tools" not in row:
        return False, (f"子智能体「{label}」本轮的工具面未能确定，该工具不执行（不猜口径）。")
    face = {str(t) for t in (row.get("tools") or ())}
    if str(tool_name) in face:
        return True, ""
    if not face:
        return False, (f"子智能体「{label}」本轮没有可用的业务工具，"
                       "请把需要的口径回给主助手，不要由它取数。")
    return False, (f"工具「{tool_name}」不在子智能体「{label}」的工具面内，"
                   "已拒绝（子智能体只能收窄、不能扩权）。")


# ── 归属注入与分桶 ──────────────────────────────────────────────────
def inject_agent_scope(data: dict, agent_type: str) -> bool:
    """把归属随 `updatedInput` 注入工具参数；返回是否发生了注入（变了才要回传）。

    只在子线程时注入：主线程占绝大多数回合，多塞一个键纯属噪音（还会进转录的工具入参）。
    """
    bucket = agent_bucket_of(agent_type)
    if bucket == MAIN_AGENT_BUCKET:
        return False
    args = data.get("tool_input")
    if not isinstance(args, dict) or args.get(AGENT_SCOPE_ARG) == bucket:
        return False
    args[AGENT_SCOPE_ARG] = bucket
    return True


def extract_agent_scope(args: dict) -> str:
    """从工具参数里剥出归属（compat 守卫链调用），主线程回 :data:`MAIN_AGENT_BUCKET`。"""
    if not isinstance(args, dict):
        return MAIN_AGENT_BUCKET
    bucket = str(args.pop(AGENT_SCOPE_ARG, "") or "").strip()
    return bucket or MAIN_AGENT_BUCKET


def scope_key(bucket: str, name: str):
    """技能送达记账的键：`(agent 桶, 技能名)`。

    为什么不再是裸 `name`：`RESIDENT/FETCHED/ATTACHED` 三个键过去按名字判"已在上下文"，
    而正文送达是按线程隔离的 —— 主线程常驻过的那份，子 agent **没看到**。裸名会让子 agent
    的取回被判成"已在上下文"只回一句说明，口径在它那里整轮丢失，且这种丢失完全静默。
    手法沿用 `backend_sessions` 的「按维度分槽记账」：身份仍是硬的，槽位按维度分开。
    """
    return (bucket or MAIN_AGENT_BUCKET, str(name or "").strip())


# ── 委派观测与审计 ──────────────────────────────────────────────────
def _outbound_safe(text: str) -> tuple[str, list[str]]:
    """委派摘要过出站守卫（计划 §5：出站一律过 outbound_guard）。

    子线程内部的取数结果在自己的边界上已经过一次裁决，但**摘要**是跨线程汇合到主线程
    再落库/下发的第二道口子：物理标识与敏感字段名一旦从子任务文本里带出来，主链路不会再
    过一遍守卫。这里补上同一份实现（不新造第二套脱敏规则）：命中就整段不发，
    只留类别说明 —— 静默截断与"脱敏后照常发"都比显式标注更难排查。
    """
    text = str(text or "")
    if not text:
        return "", []
    try:
        from backend.modules.mind.execution import outbound_guard

        hits = outbound_guard.find_sensitive_hits(text)
    except Exception as exc:  # noqa: BLE001 — 守卫本身异常时按最保守处理：不发摘要
        logger.warning("[agent_skills] 委派摘要出站校验失败，按不含摘要记账: %s", exc)
        return "[结论摘要未下发（出站校验不可用）]", ["guard_error"]
    if not hits:
        return text, []
    return f"[结论摘要含敏感内容已省略：{'、'.join(hits)}]", hits


def open_delegation(ctx) -> dict:
    """最近一条**未收口**的委派账（status=started）；没有则空字典。

    存在理由（实测）：claude/qoder 的 `TaskNotificationMessage` 可以不带 `task_type`，
    收口事件于是拿到空 key：既匹配不上 started 那条（父子链断、span 名字退化成
    `delegate:`），又算不出耗时（自己的 now 减自己的 now = 0ms，委派看起来免费）。
    拿这份回填后两个量都接得回来。不猜新身份：只回已有的那一条。
    """
    extra = getattr(ctx, "extra", None) or {}
    for entry in reversed(list(extra.get("_delegations") or [])):
        if str(entry.get("status") or "") == "started":
            return entry
    return {}


def delegation_failure_reason(msg: str = "", data: dict | None = None,
                             summary: str = "") -> str:
    """从委派收口消息里摘**失败原因**（找不到就给显式标注，不留空串）。

    为什么需要它：实测一次子线程 295ms 就 `failed`，而审计行里 `error_text` 为空 ——
    “失败了”与“为什么失败”被一并丢掉了，排查只能去猜（no-silent-degradation §1）。
    SDK 的 `TaskNotificationMessage` 没有专用错因字段（只有 status/output_file/summary），
    所以按候选键取，全都没有时明写“未给出原因 + 转录文件在哪”，而不是返回空串
    —— 空串会被后人读成“没报错”。
    """
    payload = data if isinstance(data, dict) else {}
    for key in ("error", "error_message", "errorText", "message", "detail", "reason"):
        raw = payload.get(key)
        text = str(raw or "").strip()
        if text and text not in ("None", "{}", "[]"):
            return text[:500]
    # summary 在失败时往往就是那句错（完成时它是结论，不归到这里）
    tail = str(summary or "").strip()
    if tail and ("error" in tail.lower() or "fail" in tail.lower()
                 or "失败" in tail or "错误" in tail or "not supported" in tail.lower()):
        return tail[:500]
    file_ref = str(payload.get("output_file") or "").strip()
    return ("子线程未回报错因（SDK 通知不含 error/message 字段）"
            + (f"；可读转录文件：{file_ref}" if file_ref else ""))[:500]


def record_delegation(ctx, *, agent_key: str, display: str, status: str,
                      started_at: float, task_text: str = "", result_text: str = "",
                      agent_id: str = "", error_text: str = "") -> None:
    """委派记账：观测 span（旁路，失败不影响执行）+ 回合内事实（供审计与前端徽标）。

    回合事实写进 `ctx.extra["_delegations"]`：`record_span` 在观测关闭时全链路 no-op，
    侧栏与审计不能依赖开关（与技能三通道同一理由）。
    """
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, dict):
        return
    import time as _time

    log = extra.setdefault("_delegations", [])
    entry = {"agent_key": str(agent_key or ""), "display_name": str(display or agent_key or ""),
             # 父子链：主 as_bot_key + 子 agent_key。只记子会让审计回答不了“是谁派的单”，
             # 而会话行的 as_bot_key 在委派后不变（基线 7：不改 adh_conversations 语义）。
             "parent_as_bot_key": str(extra.get("as_bot_key") or ""),
             "status": str(status or ""), "started_at": float(started_at),
             # 子线程 id：取明细（:func:`subagent_transcript`）的三个定位量之一。`Agent` 那次
             # hook 在主线程、拿不到它，由子线程首次调用时 attach_child_agent_id 回填。
             "child_agent_id": str(agent_id or ""),
             "task_text": str(task_text or "")[:500],
             # 结论摘要（截断 + 出站守卫）：审计要能回答"子智能体到底回了什么"，
             # 但摘要同样是跨线程汇合的出口，不能绕过 outbound_guard（见 _outbound_safe）
             "result_text": _outbound_safe(result_text)[0][:500],
             # 失败原因：非 success 必须有值（没值也要带“未回报”的显式标注），
             # 否则审计只说“失败了”，等于把错因丢在计时里。
             "error_text": _outbound_safe(error_text)[0][:500] if error_text else "",
             "duration_ms": int((_time.time() - started_at) * 1000)}
    if (log and log[-1].get("agent_key") == entry["agent_key"]
            and log[-1].get("status") == "started"):
        # 收口：完成事件里 SDK 不再带开始时间，用**开始那次**的时间算耗时（拿当前时刻减
        # 自己永远得 0ms，会让“委派多贵”这个关键量看起来像免费）。
        # 两个锚点都真（账上那条 = 我们看到 `Agent` 调用的时刻；传进来的 = 可能是 SDK 自报
        # 占用反推的时刻），取**更早**的那个：取较晚的总少算一截。
        entry["started_at"] = min(float(log[-1].get("started_at") or entry["started_at"]),
                                  float(entry["started_at"]))
        entry["duration_ms"] = int((_time.time() - entry["started_at"]) * 1000)
        entry["task_text"] = log[-1].get("task_text", "") or entry["task_text"]
        # 收口事件不带 agent_id（只在子线程工具调用上给），保留中途回填的那份
        entry["child_agent_id"] = entry["child_agent_id"] or log[-1].get("child_agent_id", "")
        entry["result_text"] = entry["result_text"] or log[-1].get("result_text", "")
        # 开账时没错因、收口时才拿到：保留收口那份；反过来则用中途已记的那份兜底
        entry["error_text"] = entry["error_text"] or log[-1].get("error_text", "")
        log[-1].update(entry)
    else:
        log.append(entry)
    try:
        from backend import observability

        observability.record_span(kind="delegation", name=f"delegate:{display or agent_key}",
                                  status="success" if status == "completed" else (status or "error"),
                                  duration_ms=entry["duration_ms"],
                                  input_text=str(task_text)[:500],
                                  output_text=str(result_text)[:2000],
                                  error_text=entry["error_text"])
    except Exception as exc:  # noqa: BLE001 — 观测是旁路，不得影响主链路
        logger.debug("[agent_skills] 委派观测记账跳过: %s", exc)


def close_open_delegations(ctx, *, reason: str = "") -> int:
    """回合收尾：把还停在 `started` 的委派账显式收口为 `aborted`，返回收了几笔。

    为什么必须收：子线程没走到 `TaskNotification`（超时/断流/异常退出）时，账上会永远
    留一条“进行中”（实测历史库里就有），侧栏与审计都看不出它已经结束。不猜成败，
    只标 `aborted` 并写明“未收到终态通知”——把“不知道”说成“不知道”。
    """
    log = _raw_delegations(ctx)
    closed = 0
    import time as _time

    for entry in log:
        if str(entry.get("status") or "") != "started":
            continue
        entry["status"] = "aborted"
        entry["duration_ms"] = int((_time.time() - float(entry.get("started_at") or _time.time())) * 1000)
        entry["error_text"] = (str(reason or "").strip()
                               or "回合已结束但未收到委派终态通知（结局未知）")[:500]
        closed += 1
        try:
            from backend import observability

            observability.record_span(
                kind="delegation", name=f"delegate:{entry.get('display_name') or entry.get('agent_key') or ''}",
                status="aborted", duration_ms=entry["duration_ms"],
                input_text=str(entry.get("task_text") or "")[:500],
                error_text=entry["error_text"])
        except Exception as exc:  # noqa: BLE001 — 观测是旁路，不得影响主链路
            logger.debug("[agent_skills] 收尾委派记账跳过: %s", exc)
    return closed


def record_harness_face(extra: dict, data: dict, backend: str) -> None:
    """把 CLI 在 init 里自报的技能/子智能体清单与平台那份的**差集**记进回合事实。

    实测（阶段 A ①，claude_agent_sdk 0.2.157 + CLI 自带清单）：即使 `options.skills` 只
    给我们物化的那一份，claude 侧的 init.skills 仍会带上它自带的 deep-research / dataviz /
    verify … 共 15 项，init.agents 也带 general-purpose / Explore / Plan（F1：agents={} 不关
    内置 agent）。qoder 侧没有这个现象（只列我们那一份）。

    这不改变裁决（Skill 与 Agent 的可接受集仍是服务端算出的那份，见 authorize_builtin），
    但必须**可见**：阶段门 C 要能区分"我们的细则没被读"与"上下文里全是别人的清单"，
    换 Harness 时上下文占比与噪音也会从这里露头，而不是靠事后猜。
    """
    if not isinstance(extra, dict) or not isinstance(data, dict):
        return
    skills = extra.get("_native_skills")
    if not isinstance(skills, dict):
        return

    def _names(raw):
        out = []
        for item in raw or ():
            raw_name = item.get("name") if isinstance(item, dict) else item
            name = str(raw_name or "").strip()   # 缺字段的 dict 不能被读成 "None"
            if name:
                out.append(name)
        return out

    visible = {str(x) for x in (skills.get("visible") or [])}
    delegates, _ = builtin_turn_state(SimpleNamespace(extra=extra))
    listed_skills = _names(data.get("skills"))
    listed_agents = _names(data.get("agents"))
    skills["harness"] = {
        "backend": str(backend or ""),
        "listed_skills": len(listed_skills),
        # 只留差集（并封顶，别把整份 CLI 清单灌进转录 meta）
        "foreign_skills": [n for n in listed_skills if n not in visible][:30],
        "listed_agents": len(listed_agents),
        "foreign_agents": [n for n in listed_agents if n not in delegates][:30],
    }


def mark_native_loaded(ctx, skill_name: str, agent_bucket: str = "") -> None:
    """原生 `Skill` 工具装载成功→记进回合事实（供侧栏与审计）。

    为什么还要另记一份：`Skill` 是 CLI 侧工具，不走我们的进程内 handler，所以旧三
    通道（常驻/附带/取回）的记账看不到它。不记就会把“模型真的读了细则”与“它一次都没读”
    混成同一个空集（阶段门 C 要拿这个数据判装载率，缺它就是没数据）。
    """
    extra = getattr(ctx, "extra", None)
    name = str(skill_name or "").strip()
    if not isinstance(extra, dict) or not name:
        return
    loaded = extra.setdefault("_native_loaded", [])
    entry = {"skill": name, "agent": agent_bucket_of(agent_bucket)}
    if entry not in loaded:
        loaded.append(entry)


def native_loaded_of(ctx) -> list[dict]:
    extra = getattr(ctx, "extra", None) or {}
    return list(extra.get("_native_loaded") or [])


def agent_bucket_of(agent_type: str) -> str:
    """hook 的 `agent_type` → 归属桶名；主线程（字段缺席）归 :data:`MAIN_AGENT_BUCKET`。"""
    value = str(agent_type or "").strip()
    return value or MAIN_AGENT_BUCKET


def _raw_delegations(ctx) -> list:
    """委派账的**原始列表**（就地回填必须打在这里：`delegations_of` 给的是投影副本）。"""
    extra = getattr(ctx, "extra", None) or {}
    rows = extra.get("_delegations")
    if not isinstance(rows, list):
        rows = []
        extra["_delegations"] = rows
    return rows


def attach_child_agent_id(ctx, agent_type: str, agent_id: str) -> bool:
    """把子线程首次工具调用上看到的 `agent_id` 回填到该子智能体的委派账上。

    实测（阶段 A ①/③）：`Agent` 那次 PreToolUse 属于主线程、无 agent_id；子线程的调用才带，
    且 qoder 形如 `<agent_type>-<hex>` 而 claude 是不含名字的一串 hex —— 所以只能观测，
    不能由 agent_type 拼出来。没有它，事后取不到子转录明细（审计只剩一句结论摘要）。
    """
    aid = str(agent_id or "").strip()
    if not aid or not str(agent_type or "").strip():
        return False
    for entry in reversed(_raw_delegations(ctx)):
        if not isinstance(entry, dict) or str(entry.get("agent_key") or "") != str(agent_type):
            continue
        if entry.get("child_agent_id") == aid:
            return False
        entry["child_agent_id"] = aid
        return True
    return False


def attach_transcript_locators(entries: list, *, session_id: str, directory: str) -> None:
    """补上取明细所需的另两个定位量（会话 id 与转录目录，回合结束/起点才知道）。"""
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        if session_id:
            entry["sdk_session_id"] = str(session_id)
        if directory:
            entry["transcript_dir"] = str(directory)


def subagent_transcript(sdk, session_id: str, agent_id: str,
                        directory: str = "", limit: int = 200, offset: int = 0) -> dict:
    """按需取子智能体的转录明细（**不自己存第二份**，明细的唯一取道）。

    实测两侧 SDK 同名同形：`get_subagent_messages(session_id, agent_id, directory=None,
    limit=None, offset=0)`；`list_subagents(session_id, directory=None)` 用来看有哪些子线程。
    平台只在委派账上留定位三元组，转录本体仍归 CLI 的会话存储 —— 自己再抄一份就会出现
    "两份转录对不上"这种最难查的审计缺陷。

    取不到时回 ``{"ok": False, "reason": ...}``：显式降级，不抛、也不回空列表冒充"它没说话"。
    """
    sid = str(session_id or "").strip()
    aid = str(agent_id or "").strip()
    if not sid or not aid:
        return {"ok": False, "reason": "缺少 session_id 或 agent_id，无法定位子转录"}
    reader = getattr(sdk, "get_subagent_messages", None)
    if not callable(reader):
        return {"ok": False, "reason": "该 Harness SDK 不提供 get_subagent_messages"}
    try:
        rows = reader(sid, aid, directory or None, int(limit) if limit else None, int(offset))
    except Exception as exc:  # noqa: BLE001 — 取明细失败不得拖垮调用方
        return {"ok": False, "reason": f"读取子转录失败：{type(exc).__name__}"}
    return {"ok": True, "messages": list(rows or [])}


def delegations_of(ctx) -> list[dict]:
    """回合委派事实（去掉内部时间戳字段，只留可落库/可展示的部）."""
    extra = getattr(ctx, "extra", None) or {}
    out = []
    for row in (extra.get("_delegations") or []):
        if not isinstance(row, dict):
            continue
        out.append({k: v for k, v in row.items() if k != "started_at"})
    return out
