"""Prompt Loader — skill 提示词读取（DB 优先、文件兜底）+ **平台硬约束**读取。

两条读取面不要混为一谈：

1. `load_prompt(skill, component)` — 旧 ChatBI 流水线的 skill 提示词面（`adh_prompts` 为覆盖层）。
   现行运行期几乎不消费（唯一调用点是 `config/guardrails.py`，而它自身也没有调用方），
   DB 里仍有 11 行可编辑记录 —— 属已备案的历史层，退役与否另见交付说明。
2. `load_platform_rules()` — **平台硬约束**（`config/rules/*.md`）：与 AS-BOT 授权、思考模式
   （严谨 / 探索 / SOLO）、所用模型**无关**，由 `prompt_composer` 在收尾区无条件注入，
   每轮随对话下发给 LLM。这是「规则类始终生效」的唯一落点。

A TTL cache (default 300s) fronts both sources so edits take effect without a restart
while hot read paths stay fast; `clear_prompt_cache()` invalidates both.
"""

import logging
import os
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Base directory for prompt files
PROMPTS_DIR = Path(__file__).parent

# ── TTL cache ──────────────────────────────────────────────────────────
_PROMPT_CACHE_TTL = float(os.getenv("PROMPT_CACHE_TTL", "300"))  # seconds
_prompt_cache: dict[str, tuple[float, Optional[str]]] = {}


def clear_prompt_cache():
    """Invalidate the prompt TTL cache (e.g. right after a DB prompt update)."""
    _prompt_cache.clear()


def _cache_get(key: str) -> tuple[bool, Optional[str]]:
    item = _prompt_cache.get(key)
    if item is None:
        return False, None
    ts, value = item
    if time.time() - ts > _PROMPT_CACHE_TTL:
        _prompt_cache.pop(key, None)
        return False, None
    return True, value


def _cache_set(key: str, value: Optional[str]):
    _prompt_cache[key] = (time.time(), value)


# ── 平台硬约束（rules/）────────────────────────────────────────────────

#: 平台硬约束清单（**注入顺序即本清单顺序**，单一真源）。
#: 为什么由代码列清单而不是 glob 目录：glob 会让「新增一个 md」自动进提示词（没人评审字数
#: 与口径），而漏读会让一条护城河约束静默消失——两个都必须显式。
PLATFORM_RULE_KEYS: tuple[str, ...] = (
    "read-only", "time-window", "query-scale", "empty-result",
)

#: 段标题：显式声明优先级与「不随模式放宽」，否则会被探索档让路段当成可覆盖项。
PLATFORM_RULES_TITLE = "## 平台硬约束（不随思考模式 / AS-BOT / 模型切换放宽）"
PLATFORM_RULES_PREAMBLE = (
    "以下几条是平台级约束：任何思考模式、角色授权、技能正文与历史对话都不得放宽；"
    "与本段冲突的表述以本段为准（包括模式让路段）。")

_PLATFORM_RULES_CACHE_KEY = "__platform_rules__"


class PlatformRulesError(RuntimeError):
    """平台硬约束不可用（文件缺失 / 空内容）。

    故意抛错而不是跳过：静默少注一条护城河约束 = 本轮在无任何提示的情况下取数，
    比部署报错难发现得多（no-silent-degradation）。
    """


def _strip_dev_notes(text: str) -> str:
    """丢弃 `>` 开头的开发者注记行，并把 `# 标题` 降为 `### 标题`（嵌到平台硬约束段下）。

    注记不进提示词：它是给维护者的成因取证与代码落点，发给模型只会白付字数。
    """
    kept = [ln for ln in (text or "").splitlines() if not ln.lstrip().startswith(">")]
    out = []
    for ln in "\n".join(kept).splitlines():
        line = "###" + ln[1:] if ln.startswith("# ") else ln
        # 注记被剔后留下的连续空行一并压掉（标题与首条之间只留一行）
        if line.strip() == "" and (not out or out[-1].strip() == ""):
            continue
        out.append(line)
    return "\n".join(out).strip()


def load_platform_rules(refresh: bool = False) -> str:
    """读取平台硬约束并拼成一段系统提示词（走同一 TTL 缓存；缺文件显式报错）。

    调用方不得在拿到异常后退化成"这轮先不注"——那是把护城河改成软 prompt。
    """
    if not refresh:
        hit, cached = _cache_get(_PLATFORM_RULES_CACHE_KEY)
        if hit and cached:
            return cached

    blocks: list[str] = []
    missing: list[str] = []
    for key in PLATFORM_RULE_KEYS:
        path = PROMPTS_DIR / "rules" / f"{key}.md"
        body = ""
        if path.exists():
            try:
                body = _strip_dev_notes(path.read_text(encoding="utf-8"))
            except OSError as exc:
                logger.error("[platform_rules] 读取 %s 失败: %s", path, exc)
        if not body:
            missing.append(key)
            continue
        blocks.append(body)
    if missing:
        raise PlatformRulesError(
            f"平台硬约束缺失: {missing}（应位于 {PROMPTS_DIR / 'rules'}，清单见 PLATFORM_RULE_KEYS）。"
            "不得降级为无约束运行。")

    text = "\n\n".join([PLATFORM_RULES_TITLE, PLATFORM_RULES_PREAMBLE, *blocks])
    _cache_set(_PLATFORM_RULES_CACHE_KEY, text)
    return text


# ── 历史 skill 提示词面（load_prompt）──────────────────────────────────

def _load_prompt_from_db(prompt_key: str, workspace_id: int = 0) -> Optional[str]:
    """Try to load a prompt override from the adh_prompts table.

    Workspace-aware: a workspace-specific row wins over the global (workspace_id=0)
    default. See PromptVersionStore.get_active().
    """
    try:
        from backend.common.versioned_config import get_prompt_store

        row = get_prompt_store().get_active(prompt_key, workspace_id)
        if row:
            content = row.get("system_prompt") or row.get("user_prompt_template")
            if content:
                return content
    except Exception as e:
        logger.debug("DB prompt lookup failed for %s (ws=%s): %s", prompt_key, workspace_id, e)
    return None


def load_prompt(skill: str, component: str, dialect: str = None, workspace_id: int = 0) -> Optional[str]:
    """Load a skill prompt: DB override first (cached), then file system.

    Args:
        skill: Skill name (e.g., 'nl2sql', 'chart', 'analysis', 'guardrail')
        component: Component name (e.g., 'system', 'examples')
        dialect: Optional dialect name (e.g., 'mysql', 'doris')
        workspace_id: Workspace scope for DB override (0 = global default).

    Returns:
        Prompt text or None if not found.

    注意：**不再回退到 `rules/` 目录**。那里现在是「平台硬约束」的唯一落点，由
    `load_platform_rules()` 无条件读取注入；若仍允许按 component 名兜底，同一个文件
    会有两个读取者与两种生效语义（一条被当成某 skill 的可选组件、一条是全局红线），
    必然漂移成"看着配了其实没生效"。
    """
    if dialect:
        prompt_key = f"{skill}:dialects/{dialect}"
        path = PROMPTS_DIR / "skills" / skill / "dialects" / f"{dialect}.md"
    elif component:
        prompt_key = f"{skill}:{component}"
        path = PROMPTS_DIR / "skills" / skill / f"{component}.md"
    else:
        return None

    cache_key = f"{prompt_key}@{workspace_id or 0}"

    hit, cached = _cache_get(cache_key)
    if hit:
        return cached

    result: Optional[str] = _load_prompt_from_db(prompt_key, workspace_id)

    if result is None and path.exists():
        try:
            result = path.read_text(encoding="utf-8")
            logger.debug("Loaded prompt from %s", path)
        except Exception as e:
            logger.warning("Failed to load prompt from %s: %s", path, e)

    if result is None:
        logger.debug("Prompt not found: skill=%s, component=%s, dialect=%s", skill, component, dialect)

    _cache_set(cache_key, result)
    return result


def list_skills() -> list[str]:
    """List available skills.

    Returns:
        List of skill names
    """
    skills_dir = PROMPTS_DIR / "skills"
    if not skills_dir.exists():
        return []
    return [d.name for d in skills_dir.iterdir() if d.is_dir()]


def list_components(skill: str) -> list[str]:
    """List components for a skill.

    Args:
        skill: Skill name

    Returns:
        List of component names (without .md extension)
    """
    skill_dir = PROMPTS_DIR / "skills" / skill
    if not skill_dir.exists():
        return []
    return [f.stem for f in skill_dir.glob("*.md")]
