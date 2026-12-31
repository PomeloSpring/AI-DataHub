"""Chat 输入框「/」快捷指令目录（技能 / 定时任务之外的第三类候选）。

为什么单独一个模块：候选清单（给前端 `/` 菜单）与指令语义（注入提示词的作业要求）
必须同源，否则前端能选、后端不认，就成了点了没反应的空承诺。

这里只登记**服务端真有对应能力**的指令，并用 `kind` 分成两类（面板与执行链不得合弄）：
- `kind="directive"`：翻译成提示词里的作业要求，本轮仍走模型。
  如 ``create_scheduled_task`` 对应 function tool ``scheduled_task.create``
  （``perm_code=scheduled:manage`` + ``require_write_perm`` 把关，无码即拒，见
  as-bot-system-waker §3）。本模块只负责把用户意图翻译成作业要求，
  **不做任何授权判断**——授权仍由工具侧唯一裁决点决定，拒绝原因可解释。
- `kind="action"`：**客户端会话动作**（如清空当前会话）。选中就地执行，
  **永不下发给 LLM**：它不是模型手里的工具，当成作业要求下发就是向 LLM 广告
  一个它做不到的事（空承诺），所以 `_assert_slash_command` 对这一类直接拒。

反面清单（仍不登记）：**上下文压缩**。它虽然也是会话动作，但入口已在聊天框右下角
的上下文小徽标（见 frontend ContextUsageChip），且受「任务进行中不得压缩」的执行权
互斥；再开一个 `/` 入口等于同一件事两个入口，两边状态容易飘。
"""

import logging

from backend.common import i18n
from backend.semantics.batch_limits import (
    SEMANTIC_BATCH_CONCURRENCY,
    SEMANTIC_BATCH_DEFAULT_ROWS,
    SEMANTIC_BATCH_MAX_ROWS,
    SEMANTIC_IN_FILTER_MAX_KEYS,
    SEMANTIC_INTENTS_MAX_ITEMS,
    SEMANTIC_PREVIEW_MAX_ROWS,
)

logger = logging.getLogger(__name__)


#: 指令清单：key 随请求体回传（不进 LLM 视野），label/description 面向用户。
#: kind=action 的项额外带 `action`（客户端动作名），前端据此就地执行而不是挂成本轮指令。
COMMANDS = [
    {
        "key": "create_scheduled_task",
        "label": "创建定时任务",
        "description": "把本轮问题创建为周期执行的 Agent 分析任务（需任务调度权限）",
        "kind": "directive",
        "action": "",
        "i18n": {
            "label": {"en-US": "Create Scheduled Task"},
            "description": {"en-US": "Turn this turn's question into a recurring Agent analysis task (requires task-scheduling permission)"},
        },
    },
    {
        "key": "clear",
        "label": "清空当前会话",
        "description": "擦掉本会话的历史消息与模型上下文，不新开窗口（不可撤销；会话运行中需先停止）",
        "kind": "action",
        "action": "clear_conversation",
        "i18n": {
            "label": {"en-US": "Clear Current Session"},
            "description": {"en-US": "Erase this session's history and model context without opening a new one (irreversible; stop a running session first)"},
        },
    },
]

_COMMAND_KEYS = {c["key"] for c in COMMANDS}

#: SQL 审批档位（SOLO档专属，**用户自选**、随请求上送、落审计）：
#: - `auto`：治理预检通过（verdict=ok）即执行；`warn`/`blocked` 仍强制人工确认 / 硬拒；
#: - `ask`：每一条 execute_sql 都挂起为待审批，用户在审批卡上看过 SQL 与治理结论后决定。
#: 默认 `auto` 保持SOLO档现状行为；用户主动切 `ask` 才逐条确认。
APPROVAL_AUTO = "auto"
APPROVAL_ASK = "ask"
APPROVAL_KEYS = (APPROVAL_AUTO, APPROVAL_ASK)

#: Studio `/` 面板的能力项 key 前缀（key = `capability:<action_key>`）。
#: 能力清单是**实时策略产物**（角色权限码 × 菜单功能权限 × 权限点 ai_access × 涉密上界），
#: 不在 COMMANDS 里写死静态清单——写死必然与 `tool_policy.resolve_policy` 漂移，
#: 表现为「面板上看得见、发送时 check_tool 拒」的空承诺。这里只登记**解析与翻译**，
#: 「有哪些能力」由 /slash-options 走与运行时同一条裁决线下发。
CAPABILITY_PREFIX = "capability:"


def list_commands() -> list[dict]:
    """`/` 菜单可选的指令清单（不含 directive 内部文案，但带 kind/action 供前端分流）。

    label/description 按当前请求语言下发（无请求上下文时为中文）。i18n 子对象与库里元数据
    同一形态、同一读取口径（i18n.localize_row），避免代码内清单与 DB 资产两套本地化写法。
    """
    out = []
    for c in COMMANDS:
        row, _missing = i18n.localize_row(c, "", ("label", "description"))
        out.append({"key": row["key"], "label": row["label"], "description": row["description"],
                    "kind": c.get("kind") or "directive", "action": c.get("action") or ""})
    return out


def is_known_command(key: str) -> bool:
    raw = str(key or "")
    if raw.startswith(CAPABILITY_PREFIX):
        # 能力项不在 COMMANDS 里登记（清单由 /slash-options 按实时策略下发），
        # 但**必须**在这里认得，否则发送时会被当成未知指令拒掉。
        return capability_spec(raw) is not None
    return raw in _COMMAND_KEYS


def command_kind(key: str) -> str:
    """指令类型：directive（可下发作业要求）/ action（客户端动作，不得下发）。"""
    raw = str(key or "")
    if raw.startswith(CAPABILITY_PREFIX):
        return "directive" if capability_spec(raw) else ""
    for c in COMMANDS:
        if c["key"] == raw:
            return c.get("kind") or "directive"
    return ""


#: 指令 → 注入提示词的作业要求。措辞要求先确认关键参数再落库，避免拿猜出来的
#: 周期建出一堆没人认领的任务；权限不足时工具自己回拒绝原因，不在这里承诺能做。
_DIRECTIVES = {
    "create_scheduled_task": (
        "用户通过 `/` 显式指定：本轮结束后把该分析需求创建为定时任务。\n"
        "要求：\n"
        "- 先给出拟创建任务的名称与分析问题，周期未明确时用 ask_user 询问（不要擅自假定 cron）；\n"
        "- 任务不选 AS-BOT、不选数据源：能力与可查范围按创建者角色实时继承，"
        "不要向用户询问这两项（跨站需求让用户写进问题或任务背景里）；\n"
        "- 用户确认后调用 create_scheduled_task 落库（task_config 只带 questions/context），"
        "并把返回的任务名告知用户；\n"
        "- 工具若因权限或配置拒绝，原样把拒绝原因转述给用户，不得改用其他方式冒充已创建。"
    ),
}


def directive_for(key: str) -> str:
    """把指令 key 翻译成提示词作业要求；未知 key 返回空串（由调用方显式暴露）。"""
    raw = str(key or "")
    if raw.startswith(CAPABILITY_PREFIX):
        return capability_directive(raw)
    return _DIRECTIVES.get(raw, "")


# ── 能力项（Studio `/` 面板）：key = capability:<action_key> ────────────────────

def is_capability_key(key: str) -> bool:
    return str(key or "").startswith(CAPABILITY_PREFIX)


def capability_action(key: str) -> str:
    """能力 key → `FUNCTION_ACTION_SPECS` 的 action_key；不是能力 key 返回空串。"""
    raw = str(key or "")
    if not raw.startswith(CAPABILITY_PREFIX):
        return ""
    return raw[len(CAPABILITY_PREFIX):].strip()


def capability_spec(key: str) -> dict | None:
    """能力 key → 动作 spec；未知 action_key 返回 None（调用方据此显式拒，不猜）。"""
    action_key = capability_action(key)
    if not action_key:
        return None
    # 惰性 import：function_tools 依赖本模块所在包的执行层，模块级 import 会成环。
    from backend.modules.mind.execution.function_tools import FUNCTION_ACTION_SPECS

    spec = FUNCTION_ACTION_SPECS.get(action_key)
    return spec if isinstance(spec, dict) else None


def capability_directive(key: str) -> str:
    """能力 key → 提示词作业要求。

    文案只用 spec 自带的 `label` / `tool_name` / `read_only`，**不复制能力定义**
    （口径、参数、权限一律以 `list_platform_functions` 实时下发为准）。
    """
    spec = capability_spec(key)
    if not spec:
        return ""
    from backend.modules.mind.execution.function_tools import DISCOVER_TOOL, INVOKE_TOOL

    label = spec.get("label") or capability_action(key)
    tool_name = spec.get("tool_name") or ""
    lines = [
        f"用户通过 `/` 显式指定：本轮要执行平台能力「{label}」。",
        "要求：",
        f"- 用 {INVOKE_TOOL} 调用 function=\"{tool_name}\"；arguments 只填该功能声明过的参数"
        f"（未知参数、类型不符、枚举越界一律显式拒收），逐项参数说明用 {DISCOVER_TOOL} 查；",
        "- 缺必填参数时用 ask_user 向用户确认，不要凭猜测填；",
    ]
    if not spec.get("read_only"):
        lines.append("- 这是写动作：先把要做什么说清并取得用户确认，再调用；")
    lines.append("- 工具若因权限或配置拒绝，原样把拒绝原因（含原因码）转述给用户，"
                 "不得改用其他方式冒充已完成。")
    return "\n".join(lines)


# ── 思考模式（自由度 ↔ 准确度三档）：与 `/` 同源登记，前端选择框 / 提示词边界 / 运行期门控三面一体 ──
#: 三档沿**自由度 ↔ 准确度**这一根轴排开（严谨 ⊂ 探索 ⊂ SOLO）：
#:   自由度越高，模型自己拍板的越多；准确度的保障就越依赖治理预检与人工审批。
#:   - 严谨（rigorous）：准确度优先 —— 口径/维度/时间窗不明确就先问清，不猜；
#:   - 探索（explore）：均衡 —— 仍在语义层内，但在真实候选里自主选最贴近的口径并回显假设；
#:   - SOLO（solo）：自由度优先 —— 可写只读 SQL，准确度由治理预检 + 用户审批兜底。
#: 差异落在三处，且三处都由本表同源驱动（提示词边界段、运行期门控、API 准入、`/slash-options` 灰显
#: 共用同一份数据，不得另写第二套清单）：
#:   ① 钉哪份剧本（`skill`）：模式 = 用户显式指定剧本，等同 `/` 点名；
#:   ② 允许哪条取数通道（`deny_tools`）：严谨/探索**运行期硬禁** check_sql / execute_sql，
#:      只走语义层；SOLO不禁，但仍必须先 check_sql 预检再 execute_sql（护栏 §6）；
#:   ③ 准入门槛（`requires_tools`）：与本会话生效策略 `policy.allowed` 比对，缺一即 403。
#: 现状口径（重要）：`deny_tools` 是**真门控**（`secure_sdk.before_tool` 按模式 deny），
#: 不再是"只影响提示词措辞"。但模式**不放大任何权限** —— 被禁的工具只是本轮不可用，
#: 没授权的工具在任何模式下都调不到（授权唯一裁决点仍是 AS-BOT 逐工具授权）。
#: `approval` 只对SOLO有意义：SQL 执行前要不要人工确认（**用户自选**，随请求上送，落审计）。
#: 清单顺序 = 前端选择框选项顺序（真值源只此一处，前端兜底清单必须同序）：默认项在前。
#: `MODE_DEFAULT` 同时是服务端对"未传模式"的解释口径，必须与清单第一项一致。
MODES = [
    {
        "key": "rigorous",
        "label": "严谨",
        "description": "准确度优先：口径/关联不明确先问清不猜；取数走语义层治理链，可在沙箱自由写脚本核实、计算与产出文件",
        "skill": "data-analysis",
        "requires_tools": ["run_semantic_query"],
        "deny_tools": ["check_sql", "execute_sql"],
        "approval": "",
        "i18n": {
            "label": {"en-US": "Rigorous"},
            "description": {"en-US": "Accuracy first: clarify ambiguous scope/joins before running; governed semantic fetch, sandbox scripts for verification and custom file tasks"},
        },
    },
    {
        "key": "explore",
        "label": "探索",
        "description": "均衡：可在真实候选推测口径并用脚本验证回显；取数走语义层治理链，可自主多轮写脚本做自定义计算与文件产出",
        "skill": "data-analysis",
        "requires_tools": ["run_semantic_query"],
        "deny_tools": ["check_sql", "execute_sql"],
        "approval": "",
        "i18n": {
            "label": {"en-US": "Explore"},
            "description": {"en-US": "Balanced: picks a real candidate and verifies it with scripts; governed semantic fetch plus free multi-step sandbox scripts and files"},
        },
    },
    {
        "key": "solo",
        "label": "SOLO",
        "description": "自由度优先：沙箱自定义脚本与文件任务全开，取数还可用受治理只读 SQL（需 SQL 与元数据工具全授权）；由预检与审批兜底",
        "skill": "pro-analysis",
        "requires_tools": ["execute_sql", "check_sql", "list_datasources",
                           "get_table_schema", "search_metadata"],
        "deny_tools": [],
        "approval": APPROVAL_AUTO,
        "i18n": {
            "label": {"en-US": "SOLO"},
            "description": {"en-US": "Freedom first: full sandbox custom scripts/files plus governed read-only SQL for data fetch (requires SQL + metadata tools); backed by pre-checks and approval"},
        },
    },
]
MODE_DEFAULT = "rigorous"

_MODE_SKILL = {m["key"]: m["skill"] for m in MODES}
_MODE_LABEL = {m["key"]: m["label"] for m in MODES}
_MODE_SPEC = {m["key"]: m for m in MODES}

#: 作业要求只写**红线**与**从属关系**（可执行细则单一归口到技能正文，避免常驻段与正文
#: 双写同一规则产生互斥指令）：取数通道与禁用工具由提示词的「本轮模式与能力边界」段
#: 按本表同源生成，这里不重复列举工具名。三档都必须**条件式**生效 —— Chat 是通用入口，
#: Studio 还要建大屏/改本体/写内容，无条件注入查数消歧要求会污染其他域。
_BATCH_CONTRACT_BRIEF = (
    f"批预算硬约束：直调 run_semantic_query 预览 limit≤{SEMANTIC_PREVIEW_MAX_ROWS}；"
    f"批量/脚本循环单批 limit≤{SEMANTIC_BATCH_MAX_ROWS}（默认 {SEMANTIC_BATCH_DEFAULT_ROWS}）；"
    f"in/nin 单批键数≤{SEMANTIC_IN_FILTER_MAX_KEYS}（脚本内按 keys[i:i+200] 切片分批循环再本地合并）；"
    f"intents_json≤{SEMANTIC_INTENTS_MAX_ITEMS} 条且并发≤{SEMANTIC_BATCH_CONCURRENCY}；"
    "多页拉取用封装分页（脚本 SDK iter_semantic_pages/fetch_all 或导出工具自动分页），不手拼游标/offset。"
)

_SANDBOX_SEM_LOOP_BRIEF = (
    "若本轮已授权 run_semantic_query 且沙箱 bash 可用：脚本内可经预置 /workspace/.adh_sdk 下的 "
    "adh_semantic 客户端循环调语义查询（单批≤2000 行完整页不过模型，strict=True 默认遇报错/未解析即抛 "
    "SemanticQueryError，绝不把异常当空列表算 0 人）；沙箱 IP 仍全断、桥只分发语义查询。"
)

_MODE_DIRECTIVES = {
    "rigorous": (
        "用户把输入框的思考模式切到「严谨」（准确度优先）。\n"
        "要求：\n"
        "- 若本轮主任务是查数分析：口径、维度、时间窗、站点任一缺失或多义，先用 ask_user "
        "一次问清纯业务口径（给 2~4 个真实业务候选），**不要先按某个默认值跑出结果再解释**；\n"
        "- 严谨是不自行推测，不是只能用一种工具：先查 `get_metrics`/`search_ontology`（`get_metrics` 的 keyword 与 object 至少其一）"
        "核对字段、枚举与关系 key_map；核实后仍不确定的口径/关联键再问用户，不拿代理口径冒充原口径；\n"
        "- **脚本内同样不推测**：严禁在自写脚本里拿猜测的字段名/枚举码逐个试错挑非空结果；遇到未解析字段/枚举"
        "（`UNRESOLVED_FIELD_NAME` 或 SDK 的 `SemanticQueryError`）必须停下核对真实目录/字典，或向用户回抛候选，"
        "绝不把假设悄悄写进脚本当事实；\n"
        "- 自定义脚本与文件任务放开（三档皆可）：可用沙箱自由写脚本、跑计算、写中间文件与生成产物；"
        "严谨档自定义任务的目标、关键口径或交付形态有歧义时先与用户确认再执行，脚本里不夹带未确认的筛选假设（可先落小样本核实事实）；\n"
        + _SANDBOX_SEM_LOOP_BRIEF + "\n"
        + _BATCH_CONTRACT_BRIEF + "\n"
        "- ask_user 只问纯业务口径（指标/维度/枚举含义/业务关联键），不问切模式、选通道、是否继续分页等技术选路；\n"
        "- 取数通道与本轮禁用工具以「本轮模式与能力边界」段为准；\n"
        "- 非查数任务（建大屏 / 改本体 / 写内容 / 知识问答）不受本模式约束，按各自剧本与权限码作业。"
    ),
    "explore": (
        "用户把输入框的思考模式切到「探索」（准确度与自由度均衡）。\n"
        "要求：\n"
        "- 若本轮主任务是查数分析：可自主探索下钻，不必为每个可推断的项打断用户 —— 只在**真实候选**"
        "（字典 `dict_candidates`/元数据/本体关系与 `key_map` 候选）里推测口径/维度/键映射并在脚本内对比验证，"
        "结论必须**回显所用假设、各候选命中差异与所选口径**；\n"
        "- 跨源/跨对象或语义层一次编译不出时，可用沙箱脚本循环语义查询按两侧业务键分批拉取并本地 DuckDB 关联"
        "（双键回退、未匹配键进 `unmatched` 单列桶如实报数），或在已授权导出工具时用 `intent_json` 自动分页落盘后脚本合并"
        "（细则见技能正文与 ref `sandbox-semantic-loop`）；自定义清洗/推导/建模/文件生成任务可自主拆解迭代；\n"
        + _SANDBOX_SEM_LOOP_BRIEF + "\n"
        + _BATCH_CONTRACT_BRIEF + "\n"
        "- 只有口径不存在、选错会使结论反向、站点未选或涉及破坏性动作时才 ask_user（只问纯业务口径，"
        "**绝不就技术选路打扰用户**：不问走 SQL 还是语义、是否切模式、是否继续分页）；\n"
        "- 红线不因模式放宽：不得编造不存在的对象/指标/维度名；名称解析失败或模糊时仍回抛候选，"
        "**绝不静默绑定**，报错/`unresolved` 绝不冒充 0 或空结果；\n"
        "- 消歧口径的**权威条款在「探索档消歧让路」段**（与本段同源、由服务端按模式注入，"
        "位置在各段取数闸门之后）；取数通道与本轮禁用工具以「本轮模式与能力边界」段为准。"
    ),
    "solo": (
        "用户把输入框的思考模式切到「SOLO」（自由度优先）。\n"
        "要求：\n"
        "- 若本轮主任务是查数分析：语义层表达不了的形状（多表 JOIN、窗口函数、未建模对象）"
        "可写只读 SELECT/WITH，**必须先 check_sql 预检再 execute_sql**（若已授权对应工具）；"
        "已授权导出工具且本轮模式允许时也可用其 `sql` 参数导出（仍走审批闸）；\n"
        "- 沙箱自定义脚本与文件任务同样放开：可把受治理 SQL 取数/导出与自定义脚本串成端到端流水线，自由产出中间文件与交付物；"
        + _SANDBOX_SEM_LOOP_BRIEF + "\n"
        "- **SQL 与脚本循环分工**：SQL 查询仍经 `check_sql`→`execute_sql` 工具调用完成（或授权导出落盘）后再由脚本本地加工，"
        "**不要在后台脚本循环里跑未审批 SQL 导致审批闸死锁**；脚本内循环一律走语义查询；\n"
        + _BATCH_CONTRACT_BRIEF + "\n"
        "- 不绕过本体去查已治理对象；不得把裸 SQL 塞进语义 intent；\n"
        "- ask_user 只问纯业务口径，不问切模式、选 SQL/语义通道或是否继续分页等技术选路；\n"
        "- 审批档位以「本轮模式与能力边界」段为准：需要人工确认时 SQL 会挂起等用户批准，"
        "被拒要如实说明并换方案，**不得原样重试同一条 SQL**。"
    ),
}


#: 探索档的「消歧让路」条款（唯一真值源，`prompt_composer` 只消费不另写措辞）。
#: 为什么必须存在：常驻段「取数前语义确认」与末尾「取数执行最后检查」写的都是**严谨档**口径
#: （缺项/多义先 ask_user、不得自选"最贴近"的维度），而放宽口径此前只写在 data-analysis 正文
#: §〇之二。实测缺陷（2026-12-15 会话 e9116be1…，用户显式选「探索」）：正文与模式段都排在
#: 这两段常驻闸门**之前**，而系统提示词里越靠末尾越赢 → 探索档照样逐项反问（用户原话：
#: "不是让 llm 自己去探索吗"）。套路与 `_quick_path_lines` 的让路条款一致：**只在真需要让路
#: 的档位花字数**，其他模式返回空串 = 存量严格口径、行为零变化。
#: SOLO 故意不在这里：它的自由度落在「取数形状」（可写只读 SQL），口径仍不许自作主张
#: （见 NL2SQL_QUERY_RULES「不包含自行补用户未给的时间、维度或过滤范围」）。
_MODE_DISAMBIG = {
    "explore": {
        "section": (
            "## 探索档消歧让路（本段优先于上方「取数前语义确认」与「数据查询规范」的对应条目）\n"
            "- **让路范围只到「选哪个口径」为止**：统计区间、量级确认、只读与统一执行口属末尾"
            "「平台硬约束」段，**不因本段放宽**（探索档可以自己选区间，但必须选一个并回显，"
            "不得把无边界全表当默认窗口）。\n"
            "- **多义不是停下来问的理由**：口径/维度/时间窗有多个**真实候选**时，自己选最贴近本轮问题的"
            "那一个，先取数，取到后在结论里回显所用口径与为什么选它；不得把可推断的项做成 ask_user 选项。\n"
            "- 仍必须 `ask_user` 的只有四类：站点未选且多站可选；口径根本不存在（目录/字典/知识库里都没有"
            "那个概念）；两个候选方向相反、选错会让结论反向；任何破坏性动作。\n"
            "- 一次 `ask_user` 只问一个正交问题，不得把两个独立口径合成组合选项。\n"
            "- **先查再问**：探索预算放宽为 2 次 `knowledge_search` + 3 次 `run_semantic_query`，并允许用 `get_metrics`、"
            "`search_ontology(object_key=..., layers=[\"properties\"])` 核对目录与对象业务属性；跨源/跨对象算不了时允许用已授权的 "
            "语义明细导出落盘、自主写沙箱脚本完成自定义计算并验证假设（细则见技能正文），自证「口径与关联是否成立」；"
            "没查过就不许把缺口抛给用户。仍严禁循环试探物理结构（list_datasources / get_table_schema / search_metadata）与同一名目改词重试。\n"
            "- 红线不放宽：不得编造对象/指标/维度名；解析失败或模糊仍回抛候选，绝不静默绑定近似名。"
        ),
        # 收尾复述与回合提示词共用这一行：必须**自包含**（不写"见某段"这种在 --resume 回合语境里
        # 可能悬空的指路 —— 恢复会话不重新应用每轮新写的系统提示词）。
        "tail": ("探索档消歧：多义先自选真实候选并回显假设；跨源/算不了可用已授权语义明细导出落盘+脚本验证关联与口径（按技能正文）；"
                 "只有站点未选、口径不存在、候选方向相反、破坏性动作这四类才 ask_user。"),
    },
}


def list_modes() -> list[dict]:
    """思考模式清单（给前端渲染切换按钮；label/description 面向用户，按请求语言下发）。"""
    out = []
    for m in MODES:
        row, _missing = i18n.localize_row(m, "", ("label", "description"))
        out.append({"key": m["key"], "label": row["label"], "description": row["description"]})
    return out


def list_modes_for(allowed_suffixes) -> list[dict]:
    """带准入事实的模式清单（`/slash-options` 专用）：逐档给 `available` + `reason`。

    不给“点了会被拒”的假选项：缺工具的档位如实置灰并**点名缺哪个工具**，
    判定与发送时 `_assert_mode_capability` 用的是同一个 `missing_mode_tools`。
    """
    out = []
    for row in list_modes():
        key = row["key"]
        missing = missing_mode_tools(key, allowed_suffixes)
        spec = mode_spec(key) or {}
        out.append({
            **row,
            "available": not missing,
            "missing_tools": missing,
            "reason": (f"缺少 {'、'.join(missing)} 工具授权" if missing else ""),
            "requires_tools": mode_requires_tools(key),
            "deny_tools": mode_deny_tools(key),
            "approval": str(spec.get("approval") or ""),
        })
    return out


def mode_spec(key: str) -> dict | None:
    """模式 key → 原始登记项（含 requires_tools / deny_tools / approval）；未知返回 None。"""
    return _MODE_SPEC.get(str(key or "").strip().lower())


def mode_requires_tools(key: str) -> list[str]:
    """该模式的准入门槛工具后缀（与 `policy.allowed` 的后缀比对）；未知模式返回空表。"""
    spec = mode_spec(key)
    return [str(t).strip() for t in (spec or {}).get("requires_tools") or [] if str(t).strip()]


def mode_deny_tools(key: str) -> list[str]:
    """该模式**本轮硬禁**的工具后缀（运行期 `before_tool` 按此 deny）；未知模式返回空表。

    只表达"本轮不可用"，不表达"没授权" —— 授权仍由 AS-BOT 逐工具授权唯一裁决。
    """
    spec = mode_spec(key)
    return [str(t).strip() for t in (spec or {}).get("deny_tools") or [] if str(t).strip()]


def mode_supports_approval(key: str) -> bool:
    """该模式是否带 SQL 审批档位（只有SOLO档有；严谨/探索根本不写 SQL）。"""
    spec = mode_spec(key)
    return bool((spec or {}).get("approval"))


def deny_reason_for_tool(mode: str, tool_name: str) -> str:
    """本轮模式是否硬禁该工具；**禁则返回拒绝原因，放行返回空串**。

    判定只此一份，`secure_sdk.before_tool`（`PreToolUse`）调它，不另写清单
    （否则提示词说禁、门控放行就是口径漂移）。
    模式只是"本轮走哪条取数通道"的开关：只**收窄**本轮能力、不放大，
    授权仍由 AS-BOT 逐工具授权唯一裁决。
    """
    deny = set(mode_deny_tools(mode))
    if not deny:
        return ""
    suffix = str(tool_name or "").strip().rsplit("__", 1)[-1].strip()
    if suffix not in deny:
        return ""
    label = label_for_mode(mode)
    return (f"本轮为「{label}」模式，禁用自由 SQL 工具，因此 {suffix} 在本轮不可用。"
            "直接查询用 run_semantic_query；若已授权导出工具可用其 intent_json 自动分页落盘交沙箱脚本计算（勿用 sql 参数）；"
            "若已授权 run_semantic_query 且沙箱 bash 可用，也可在脚本内经 adh_semantic 循环调语义查询后本地关联。"
            f"确实需要自由 SQL 时如实说明，由用户决定是否把输入框模式切到「{sql_mode_label()}」"
            "（不要用 ask_user 问切模式/选通道这类技术选路）；不要绕道冒充已取数，也不要声称已执行过 SQL。")


def normalize_approval(mode: str, approval: str) -> str:
    """归一 SQL 审批档位：模式不支持 → 空串；未传 → 该模式登记的默认档；未知值 → 抛 ValueError。

    未知值必须显式拒（调用方转 400），不能静默回落默认档 —— 那等于用户以为开了"每次询问"
    而实际在自动执行。
    """
    spec = mode_spec(mode)
    if not spec or not spec.get("approval"):
        return ""
    raw = str(approval or "").strip().lower()
    if not raw:
        return str(spec.get("approval") or APPROVAL_AUTO)
    if raw not in APPROVAL_KEYS:
        raise ValueError(f"未知的 SQL 审批档位「{approval}」（可选：{'、'.join(APPROVAL_KEYS)}）")
    return raw


def missing_mode_tools(mode: str, allowed_suffixes) -> list[str]:
    """该模式准入还缺哪些工具后缀（**准入裁决与 `/slash-options` 灰显共用同一函数**）。

    `allowed_suffixes` 传本会话生效策略的工具后缀集合（`mcp__<server>__<tool>` 取末段）。
    缺工具即不可用：不静默降级成"少几个工具也能跑"，也不给用户一个点了会被拒的 假选项。
    """
    available = {str(s).strip() for s in (allowed_suffixes or set()) if str(s).strip()}
    return [t for t in mode_requires_tools(mode) if t not in available]


def tool_suffixes(names) -> set[str]:
    """qualified 工具名（`mcp__<server>__<tool>`）→ 末段工具名集合。

    模式准入、运行期门控、提示词边界段三处比的都是**末段工具名**；抽成一个函数
    是为了三处不会各写一份 `rsplit("__", 1)[-1]` 而在边界上（无 `__` 的裸名）漂移。
    """
    out: set[str] = set()
    for name in (names or ()):
        suffix = str(name or "").strip().rsplit("__", 1)[-1].strip()
        if suffix:
            out.add(suffix)
    return out


def is_known_mode(key: str) -> bool:
    return str(key or "").strip().lower() in _MODE_SKILL


def skill_for_mode(key: str) -> str:
    """模式对应的作业剧本名；未知模式返回空串（由调用方按默认模式处理）。"""
    return _MODE_SKILL.get(str(key or "").strip().lower(), "")


def label_for_mode(key: str) -> str:
    """模式的业务名（提示词与错误文案用它，不把内部 key 直接面用户）。"""
    raw = str(key or "").strip().lower()
    return _MODE_LABEL.get(raw, str(key or ""))


def sql_mode_label() -> str:
    """唯一允许自由 SQL 的那一档的业务名（提示词/拒绝原因里指路用，不写死字面量）。

    真值源仍是 `MODES`：带 `approval` 的那一档才允许自由 SQL。表里没有这样的档位时
    返回空串，调用方应据此不指路（而不是硬编码一个名字上去）。
    """
    for m in MODES:
        if m.get("approval"):
            return str(m.get("label") or "")
    return ""


def mode_directive(key: str) -> str:
    """把模式翻译成提示词作业要求；未知/空模式返回空串。"""
    return _MODE_DIRECTIVES.get(str(key or "").strip().lower(), "")


def disambiguation_section(key: str) -> str:
    """该模式的「消歧让路」常驻段；无让路需求（严谨/SOLO/未选）返回空串 = 存量严格口径。"""
    return (_MODE_DISAMBIG.get(str(key or "").strip().lower()) or {}).get("section", "")


def disambiguation_tail(key: str) -> str:
    """与让路段同源的收尾复述那一行；空串表示沿用"缺项/多义先问"的严格措辞。"""
    return (_MODE_DISAMBIG.get(str(key or "").strip().lower()) or {}).get("tail", "")
