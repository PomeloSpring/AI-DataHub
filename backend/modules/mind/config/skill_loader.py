"""Skill Loader — 技能唯一事实源是本地文件夹 config/skills/{name}/SKILL.md。

Skills are prompt templates that agents can dynamically load.
系统技能与自定义技能均落盘为 Qoder 规范 SKILL.md（YAML frontmatter + Markdown 正文）。
目录里还可带 `references/*.md`（frontmatter `refs` 声明后由 `load_skill_guide(ref=…)` 取回）；
整个目录可经 `import_skill_zip()` 从 zip 包导入（管理页「上传 ZIP」），与手写目录同形。

历史上还存在一层“DB 覆盖”（adh_skills 表，DB > File）已**退役删除**：
  * 全仓无任何建表迁移、无任何生产写入（保存走 save_skill_folder 落盘），
    旧读路径只会每次技能加载刷一条 `Table 'adh2.adh_skills' doesn't exist` WARNING；
  * 更危害的是“DB 遮蔽文件”：若某环境手建过该表并残留旧行，改 SKILL.md 会静默不生效。
单一事实源不得有隐形的第二份：残留数据由 `warn_legacy_db_skills()` 在服务启动时**显式告警**，
而不是悄悄拿它去覆盖文件（见 no-silent-degradation 规范）。

A TTL cache (default 60s) enables dynamic hot-reload: SKILL.md 修改
在 60 秒内生效，无需重启服务。

三个**可选** frontmatter 键供执行层控制“技能怎么被选中/怎么下发”（由 `as_bots.load_skills`
透出）：
  * `intent: 查数分析（语义层）` —— 本技能负责的**意图域**（人话标签）：由
    `prompt_composer._routing_lines` 渲染成提示词里的「意图识别与技能分诊」表，模型据此
    自己认意图后先取回该技能细则；不会写这个键的技能不进表（不编造意图）。
  * `requires_any: [tool_name, ...]` —— 本技能的作业细则依赖哪些工具（取 `mcp__<server>__<tool>`
    的 `tool` 段）；本会话工具清单一个都没注册时不展开正文（不向模型承诺它没有的能力）。
  * `triggers: [词, ...]` —— 用户问题命中词；多技能且意图识别判不准时作兜底证据。
  * `attach_scope: [词, ...]` —— 本技能的**作用域**（可选）：两个域共用同一工具时（如 `arms-observability`
    与 `data-analysis` 都靠 `run_semantic_query`）靠它隔离——问题一个词都没命中就不随工具结果附带正文
    （业务取数问题不会被观测剧本带偏）；未写该键 = 不设作用域（用到该域工具即附带）。
  * `starter: 帮我把…` —— 本技能的**预制对话模板**（可选）：Studio 空态的技能卡片点一下就把它填进
    输入框，用户改完再发。事实源只此一处（技能文件），不在前端或代码里另写一份模板清单；
    未写该键 = 该技能没有预制模板（卡片如实标不可点，不编造一句）。
未命中/未展开不静默消失：技能仍以 `description` 出现在提示词的「已绑定技能」清单里并标原因。

第四个**可选** frontmatter 键 `refs` 声明本技能附带的**参考剧本**（渐进披露第三层 resources）：
  * `refs: [{key, file, when}]` —— `key` 是模型取回时用的标识，`file` 是技能目录下的相对
    路径（约定 `references/<name>.md`），`when` 是一句话「什么时候该读它」（由
    `prompt_composer._skill_lines` advertise 给模型）。
  * 取回走 `load_skill_guide(name=..., ref=key)`（**不新增工具名**、不动 `tool_policy`；
    `skills` 属机制组，本就不进授权面）。
  * 为什么需要它：正文一份 5~7K 字符、且多技能角色正文一份都不常驻（规则 6），把
    「能力地图 / 口径族 / 探索约定」这类**只在特定问题下才需要**的长文塞进正文，等于让
    所有回合都为可能不发生的问题付费；拆成按 key 取回的 ref，用到才付。
"""

import io
import logging
import os
import re
import shutil
import stat
import time
import zipfile
from pathlib import Path
from typing import Optional

import yaml

logger = logging.getLogger(__name__)

SKILLS_DIR = Path(__file__).parent / "skills"
# 共享 ref 池目录名（`_` 前缀 = 保留名，不是技能）：多个技能引用**同一份**方法学时住这里，
# 否则一份内容要在 N 个技能目录下各存一份副本（现网实测 data-analysis 与 pro-analysis 的
# 5 份 ref 逐字节相同，改一处忘另一处只是时间问题）。
SHARED_REFS_DIR = "_shared"

# ref 文件名的白名单形态：纯文件名或若干层相对路径（约定 references/<name>.md）。
# 拒绝绝对路径、反斜杠、`..`、首字符为点 —— 技能目录是唯一可读根。
_REF_FILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*$")

# ── Hot-reload TTL cache ───────────────────────────────────────────────
_SKILL_CACHE_TTL = float(os.getenv("SKILL_CACHE_TTL", "60"))  # seconds
_skill_cache: dict[str, tuple[float, Optional[dict]]] = {}
_list_cache: dict[str, tuple[float, list]] = {}


def clear_skill_cache():
    """Invalidate all skill caches (single skills + listing)."""
    _skill_cache.clear()
    _list_cache.clear()


def _cache_get(cache: dict, key: str):
    item = cache.get(key)
    if item is None:
        return False, None
    ts, value = item
    if time.time() - ts > _SKILL_CACHE_TTL:
        cache.pop(key, None)
        return False, None
    return True, value


def _parse_skill_md(text: str) -> tuple[dict, str]:
    """解析 Qoder 规范 SKILL.md:YAML frontmatter + Markdown 正文.

    Returns (meta, body);无 frontmatter 时 meta={} 且 body=原文。
    """
    if not text.startswith("---"):
        return {}, text.strip()
    # 关闭分隔线:第二个独占一行的 ---
    lines = text.splitlines()
    end = -1
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            end = i
            break
    if end < 0:
        return {}, text.strip()
    front = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1:]).strip()
    try:
        meta = yaml.safe_load(front) or {}
    except Exception:  # noqa: BLE001
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, body


def _skill_refs(meta, skill_name: str) -> list[dict]:
    """frontmatter `refs` → 归一后的 `[{key, file, when}]`（结构 + 路径安全校验）。

    为什么在 loader 就校验而不是拖到取回时：ref 是模型按 key 取回的资源，key 重名或
    `file` 越根若留到取回才拒，中间态就是「提示词 advertise 了一个永远取不回的剧本」——
    模型照着 key 调、每次被拒且无线索。loader 侧丢弃 + **显式告警**，advertise 侧就看不到它。

    越根/畸形项丢弃时一律 `logger.warning`（不静默）：告警写明技能名与被丢的项。
    """
    raw = meta.get("refs") if isinstance(meta, dict) else None
    if raw in (None, "", []):
        return []
    if not isinstance(raw, (list, tuple)):
        logger.warning("[skills] 技能 %s 的 frontmatter refs 不是列表（%r），本轮忽略", skill_name, raw)
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            logger.warning("[skills] 技能 %s 的 refs 项不是映射（%r），已跳过", skill_name, item)
            continue
        key = str(item.get("key") or "").strip()
        file = str(item.get("file") or "").strip()
        when = str(item.get("when") or "").strip()
        if not key or not file:
            logger.warning("[skills] 技能 %s 的 refs 项缺 key/file（%r），已跳过", skill_name, item)
            continue
        if key in seen:
            logger.warning("[skills] 技能 %s 的 ref key %r 重复，已跳过后者", skill_name, key)
            continue
        if not _REF_FILE_RE.match(file) or ".." in file.split("/"):
            logger.warning("[skills] 技能 %s 的 ref %r 文件名越根或畸形（%r），已跳过",
                           skill_name, key, file)
            continue
        if file.startswith(SHARED_REFS_DIR + "/"):
            # 指向共享池：路径能过正则不等于文件在。这里不校存在性就会变成
            # “advertise 了一个永远取不回的剧本”（本函数开头的理由同一口径）。
            if not (SKILLS_DIR / file).is_file():
                logger.warning("[skills] 技能 %s 的 ref %r 指向共享池不存在的文件（%r），已跳过",
                               skill_name, key, file)
                continue
        seen.add(key)
        out.append({"key": key, "file": file, "when": when})
    return out


def read_skill_ref(skill_name: str, ref_file: str) -> Optional[str]:
    """读 ref 正文；越根/不存在/读失败一律回 None（调用方显式报错，不静默当空）。

    两个合法落点：
      1. 技能自己目录内（原有口径）；
      2. **共享池** `skills/_shared/…`：`file` 以 `_shared/` 开头时从 SKILLS_DIR 解析。
         共享池不是技能目录的子路径，所以这里单独算一条允许域，仍按 resolve 后的真实
         路径校根目录（不得拼完再判，软链能绕过字面量判断）。

    纵深防御：即便 frontmatter 被写坏（loader 已拦一道），取回路径是**模型可控的字符串**，
    不能只靠声明层把关。
    """
    if not is_valid_skill_name(str(skill_name or "")):
        return None
    rel = str(ref_file or "")
    shared_dir = (SKILLS_DIR / SHARED_REFS_DIR).resolve()
    if rel.startswith(SHARED_REFS_DIR + "/"):
        target = (SKILLS_DIR / rel).resolve()
        allowed_root = shared_dir
    else:
        target = (SKILLS_DIR / str(skill_name) / rel).resolve()
        allowed_root = (SKILLS_DIR / str(skill_name)).resolve()
    try:
        target.relative_to(allowed_root)
    except ValueError:
        logger.warning("[skills] ref 路径越根被拒: %s/%s", skill_name, ref_file)
        return None
    if not target.is_file():
        return None
    try:
        return target.read_text(encoding="utf-8").strip()
    except Exception as e:  # noqa: BLE001
        logger.warning("[skills] ref 读取失败 %s/%s: %s", skill_name, ref_file, e)
        return None


def _skill_i18n(meta: dict) -> dict:
    """frontmatter 的 `*_en` 键 → 与库内元数据同一形态的双语 blob `{field: {locale: text}}`。

    为什么写在同一份 SKILL.md 而不是另建语言文件：SKILL.md 文件即事实源（本模块唯一入口），
    语言拆到第二个文件必然出现"改了中文忘改英文"。`i18n:` 子映射同时支持（第三语言往这里加）。
    只双语**展示字段**；技能正文是作业细则，多语言两份必然飘。
    """
    blob = {}
    for field, key in (("display_name", "display_name_en"), ("description", "description_en")):
        text = str(meta.get(key) or "").strip()
        if text:
            blob[field] = {"en-US": text}
    extra = meta.get("i18n")
    if isinstance(extra, dict):
        for field, per in extra.items():
            if isinstance(per, dict):
                blob[field] = {**(blob.get(field) or {}), **per}
    return blob


def _load_skill_from_file(skill_name: str) -> Optional[dict]:
    """Load skill from config/skills/{name}/ directory.

    优先 Qoder 规范 SKILL.md(frontmatter + 正文);兼容旧版 skill.yaml + system.md。
    """
    skill_dir = SKILLS_DIR / skill_name
    if not skill_dir.exists():
        return None

    result = {"name": skill_name, "source_type": "system", "is_builtin": True}

    # 1. Qoder 规范:SKILL.md
    skill_md = skill_dir / "SKILL.md"
    if skill_md.exists():
        try:
            meta, body = _parse_skill_md(skill_md.read_text(encoding="utf-8"))
            result["display_name"] = meta.get("display_name") or meta.get("name") or skill_name
            result["description"] = meta.get("description", "")
            result["i18n"] = _skill_i18n(meta)
            result["category"] = meta.get("category", "")
            result["skill_config"] = meta
            result["refs"] = _skill_refs(meta, skill_name)
            result["system_prompt"] = body
            result["format"] = "skill_md"
            # frontmatter source: custom 标记为自定义技能(非内置)
            result["is_builtin"] = (meta.get("source") or "builtin") != "custom"
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to load SKILL.md %s: %s", skill_name, e)
        return result

    # 2. 兼容旧版:skill.yaml + system.md
    yaml_path = skill_dir / "skill.yaml"
    if yaml_path.exists():
        try:
            with open(yaml_path, "r", encoding="utf-8") as f:
                meta = yaml.safe_load(f) or {}
            result["display_name"] = meta.get("display_name", skill_name)
            result["description"] = meta.get("description", "")
            result["i18n"] = _skill_i18n(meta)
            result["category"] = meta.get("category", "")
            result["skill_config"] = meta
            result["refs"] = _skill_refs(meta, skill_name)
            result["is_builtin"] = (meta.get("source") or "builtin") != "custom"
        except Exception as e:
            logger.warning("Failed to load skill yaml %s: %s", skill_name, e)

    # Load system.md
    md_path = skill_dir / "system.md"
    if md_path.exists():
        try:
            result["system_prompt"] = md_path.read_text(encoding="utf-8")
        except Exception as e:
            logger.warning("Failed to load skill prompt %s: %s", skill_name, e)

    return result


def legacy_db_skill_names() -> Optional[list[str]]:
    """读已退役的 adh_skills 表中仍标为生效的行名。

    Returns:
        None  —— 表不存在（标准退役态，不是故障）；
        list  —— 表存在时的生效技能名（可能为空）。
    只用于启动对账告警，**不得**被任何加载路径消费。
    """
    from backend.common.db.metadata_db import get_metadata_conn

    try:
        conn = get_metadata_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT name FROM adh_skills WHERE is_active = 1 ORDER BY name")
                return [r["name"] for r in cur.fetchall()]
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        if _is_missing_table_error(e):
            return None
        logger.warning("[skills] 遗留 adh_skills 对账查询失败（不影响技能加载）: %s", e)
        return None


def _is_missing_table_error(exc: Exception) -> bool:
    """MySQL 1146 (table doesn't exist) 判定：表缺失是退役后的常态，不当故障报。"""
    args = getattr(exc, "args", ())
    return (len(args) >= 1 and args[0] == 1146) or "doesn't exist" in str(exc)


def warn_legacy_db_skills() -> Optional[list[str]]:
    """服务启动对账：已退役的 DB 技能覆盖层若还残留生效数据，必须显式告警。

    这些行**不再被读取**（文件是唯一事实源），静默丢弃会让用户发现“改了 SKILL.md 不生效”
    而查不到原因，因此这里把名字列出来提醒迁移或清理。表不存在返回 None。
    """
    names = legacy_db_skill_names()
    if names:
        logger.warning(
            "[skills] 发现遗留表 adh_skills 中 %d 条生效技能 %s：DB 覆盖层已退役，"
            "它们**不再生效**；如需保留请迁移到 backend/modules/mind/config/skills/{name}/SKILL.md，"
            "否则请归档后删除该行。", len(names), names)
    return names


def load_skill(skill_name: str) -> Optional[dict]:
    """Load a skill by name (cached, TTL 60s). 唯一来源: config/skills/{name}/SKILL.md。

    Returns:
        Dict with keys: name, display_name, description, category, system_prompt,
                        skill_config, source_type
        None if not found
    """
    hit, cached = _cache_get(_skill_cache, skill_name)
    if hit:
        return cached
    result = _load_skill_uncached(skill_name)
    _skill_cache[skill_name] = (time.time(), result)
    return result


def _load_skill_uncached(skill_name: str) -> Optional[dict]:
    """Load a skill by name from the file system (single source of truth)."""
    file_skill = _load_skill_from_file(skill_name)
    if file_skill:
        logger.debug("Loaded skill %s from file", skill_name)
        return file_skill
    return None


def list_skills(category: str = None) -> list[dict]:
    """List all skills (config/skills/ 文件夹), cached with TTL 60s.

    Args:
        category: Optional filter by category (e.g., 'analysis')

    Returns:
        List of skill dicts with metadata (no system_prompt content)
    """
    cache_key = category or "__all__"
    hit, cached = _cache_get(_list_cache, cache_key)
    if hit:
        return cached
    result = _list_skills_uncached(category)
    _list_cache[cache_key] = (time.time(), result)
    return result


def _list_skills_uncached(category: str = None) -> list[dict]:
    """List all skills from the file system (single source of truth).

    Args:
        category: Optional filter by category (e.g., 'analysis')

    Returns:
        List of skill dicts with metadata (no system_prompt content)
    """
    skills = {}

    # 1. Load from file system
    if SKILLS_DIR.exists():
        for d in SKILLS_DIR.iterdir():
            # `_` 前缀 = 保留目录（共享 ref 池 `_shared/`），不是可绑定技能；
            # 不跳会把池子当成一个“没有 SKILL.md 的技能”去加载，或被写入口误当技能目录。
            if d.is_dir() and not d.name.startswith("_"):
                skill = _load_skill_from_file(d.name)
                if not skill:
                    continue
                # 管道内部 prompt 资产(config/skills/{nl2sql,chart,analysis,prediction}/
                # {system,rules,examples,dialects}.md 由 config.loader 按提示词组件加载)
                # 不是可绑定技能: 旧格式 skill.yaml 且无 category 的文件夹不在 Skills 列表暴露。
                if skill.get("format") != "skill_md" and not skill.get("category"):
                    continue
                skills[d.name] = skill

    # 2. Filter by category if specified
    result = list(skills.values())
    if category:
        result = [s for s in result if s.get("category") == category]

    # 3. Sort: system first, then by name
    result.sort(key=lambda s: (s.get("source_type", "") != "system", s.get("name", "")))

    # 4. Remove system_prompt from listing
    for s in result:
        s.pop("system_prompt", None)

    return result


def list_analysis_skills() -> list[dict]:
    """List skills with category='analysis'."""
    return list_skills(category="analysis")


def get_analysis_skill_names() -> list[str]:
    """Get names of all analysis skills (for LLM tool enum)."""
    return [s["name"] for s in list_analysis_skills()]


def get_skill_summary_for_prompt() -> str:
    """Generate a summary of analysis skills for injection into data_analysis agent prompt.

    Returns a markdown string listing available skills with their descriptions.
    """
    skills = list_analysis_skills()
    if not skills:
        return ""

    lines = ["### 可用分析技能", ""]
    lines.append("当用户问题涉及以下分析领域时，先调用 `load_analysis_skill` 加载对应的专业提示词，再按提示词指引执行分析：")
    lines.append("")

    for s in skills:
        name = s.get("name", "")
        display = s.get("display_name", name)
        desc = s.get("description", "")
        lines.append(f"- **{name}**（{display}）：{desc}")

    lines.append("")
    lines.append("如果用户问题不属于以上任何分析领域，直接按通用数据分析流程处理。")

    return "\n".join(lines)


# ── 文件夹技能写操作(自定义 skills 以 Qoder 规范 SKILL.md 落盘) ──────────

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_valid_skill_name(name: str) -> bool:
    """技能名合法性。`_` 前缀是**保留名**（共享 ref 池 `_shared/` 等）：不挡住的话
    就会出现一个叫 `_shared` 的技能，或把 ref 写进共享池里（`skill_exists` /
    `save_skill_folder` 都只按名字拼路径，那时它们会静默读写池子目录）。
    """
    return bool(name) and not str(name).startswith("_") and bool(_NAME_RE.match(name))


def skill_exists(name: str) -> bool:
    return (SKILLS_DIR / name / "SKILL.md").exists() or (SKILLS_DIR / name / "skill.yaml").exists()


def save_skill_folder(
    name: str,
    *,
    display_name: str = "",
    description: str = "",
    category: str = "custom",
    body: str = "",
    custom: bool = True,
    extra_meta: Optional[dict] = None,
) -> Path:
    """创建/更新一个文件夹技能,写为 Qoder 规范 SKILL.md(frontmatter + 正文).

    custom=True 时 frontmatter 标记 source: custom(区别于系统内置)；custom=False 时保留
    原 source（内置技能经授权修改正文后仍保持内置标识，不被误当自定义技能删除/覆盖）。
    extra_meta 用于覆盖装载控制键（值为 None/空串/空列表表示移除该键）。
    覆盖前自动将旧版快照到 versions/SKILL.<ts>.md(保留最近 20 份) —— 技能版本管理唯一入口。
    """
    if not is_valid_skill_name(name):
        raise ValueError("技能名仅允许字母/数字/下划线/连字符")
    skill_dir = SKILLS_DIR / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    _snapshot_skill_version(skill_dir)
    meta = {"name": name}
    # 保留旧 frontmatter 里本函数不纳管的键(如 `triggers` / `requires_any` 这类装载控制
    # 元数据): 管理页只编辑展示字段, 擅自剥掉会让技能正文静默停止展开(改了不生效且
    # 无线索), 与本模块“单一事实源不得有隐形第二份”的口径一致。
    prev_meta: dict = {}
    existing_md = skill_dir / "SKILL.md"
    if existing_md.exists():
        try:
            prev_meta, _ = _parse_skill_md(existing_md.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            logger.warning("save_skill_folder: %s 旧 frontmatter 解析失败，本次不回带未纳管键: %s", name, e)
            prev_meta = {}
        managed = {"name", "display_name", "description", "category", "source"}
        meta.update({k: v for k, v in (prev_meta or {}).items() if k not in managed})
    if display_name:
        meta["display_name"] = display_name
    if description:
        meta["description"] = description
    if category:
        meta["category"] = category
    for k, v in (extra_meta or {}).items():
        if k in {"name", "display_name", "description", "category", "source"}:
            continue
        if v is None or v == "" or v == []:
            meta.pop(k, None)
        else:
            meta[k] = v
    if custom:
        meta["source"] = "custom"
    else:
        meta["source"] = prev_meta.get("source") if prev_meta.get("source") in ("builtin", "custom") else "builtin"
    front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    content = f"---\n{front}\n---\n\n{body.strip()}\n"
    (skill_dir / "SKILL.md").write_text(content, encoding="utf-8")
    clear_skill_cache()
    return skill_dir


#: 允许经 `upsert_skill_document` 改写的 frontmatter 装载控制键白名单。
SKILL_CONTROL_KEYS = (
    "triggers", "intent", "requires_any", "attach_scope", "exclusive_group", "starter", "refs",
)
_MAX_REF_FILE_CHARS = 200_000
_MAX_REF_FILES_PER_CALL = 20


def _validate_refs_strict(raw_refs, skill_dir: Path, pending_files: set[str]) -> list:
    """refs 严格预检：与 `_skill_refs` 同规则，但畸形/重复/文件不存在直接抛错，不静默丢弃。"""
    if raw_refs in (None, "", []):
        return []
    if not isinstance(raw_refs, list):
        raise ValueError("refs 必须是列表，每项形如 {key, file, when}")
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw_refs:
        if not isinstance(item, dict):
            raise ValueError(f"refs 项必须是对象（收到 {type(item).__name__}）")
        key = str(item.get("key") or "").strip()
        file = str(item.get("file") or "").strip()
        when = str(item.get("when") or "").strip()
        if not key or not file:
            raise ValueError(f"refs 项必须同时给出 key 与 file（key={key!r}, file={file!r}）")
        if key in seen:
            raise ValueError(f"refs 的 key 重复：{key!r}（模型按 key 取回，重名会歧义）")
        if not _REF_FILE_RE.match(file) or ".." in file.split("/"):
            raise ValueError(f"ref {key!r} 的 file 不合法：{file!r}（只允许相对路径，禁越根）")
        if file.startswith(SHARED_REFS_DIR + "/"):
            exists = (SKILLS_DIR / file).is_file()
        else:
            exists = (skill_dir / file).is_file() or (file in pending_files)
        if not exists:
            raise ValueError(f"ref {key!r} 指向的文件尚不存在：{file!r}；"
                             "请在同一次调用用 ref_files 传入该文件内容，或确认已有该参考文件")
        seen.add(key)
        out.append({"key": key, "file": file, "when": when})
    return out


def upsert_skill_document(
    name: str,
    *,
    display_name: Optional[str] = None,
    description: Optional[str] = None,
    category: Optional[str] = None,
    body: Optional[str] = None,
    control_meta: Optional[dict] = None,
    ref_files: Optional[dict] = None,
    custom: bool = True,
    allow_builtin: bool = False,
) -> dict:
    """技能服务层完整写入口（供 MCP/功能动作与后续管理面共用）。

    与只改展示字段的表单写入口差别：支持装载控制键（`intent`/`triggers`/`refs` 等）与
    `references/*.md` 参考文件同步写入。纪律：
    - **先全量校验后落盘**：正文非空、控制键白名单、refs 路径与文件存在性、ref_files 路径与
      体积、出站守卫禁发形态（写了也会在 `load_skill_guide` 下发时被同一守卫拒发，写前拦下更诚实）；
    - 未传字段一律沿用旧值（`body=None` 保留原正文，显式传空串报错）；
    - 内置技能须 `allow_builtin=True` 才允许改内容，且保留 `source: builtin`；
    - 落盘前由 `save_skill_folder` 自动快照旧版，可经 `rollback_skill_version` 回滚。
    """
    from backend.modules.mind.execution import outbound_guard

    if not is_valid_skill_name(name):
        raise ValueError("技能名仅允许字母/数字/下划线/连字符（1~64 位，不能以下划线开头）")
    existing = _load_skill_from_file(name)
    if existing and existing.get("is_builtin") and not allow_builtin:
        raise PermissionError(f"技能「{name}」是系统内置技能，本入口未允许覆盖内置技能")
    skill_dir = SKILLS_DIR / name

    control_meta = dict(control_meta or {})
    unknown_ctrl = sorted(set(control_meta) - set(SKILL_CONTROL_KEYS))
    if unknown_ctrl:
        raise ValueError(f"不支持的装载控制键：{', '.join(unknown_ctrl)}；"
                         f"仅支持 {list(SKILL_CONTROL_KEYS)}")

    ref_files = dict(ref_files or {})
    if len(ref_files) > _MAX_REF_FILES_PER_CALL:
        raise ValueError(f"单次最多写入 {_MAX_REF_FILES_PER_CALL} 个参考文件（收到 {len(ref_files)} 个）")
    for rel, content in ref_files.items():
        rel_s = str(rel)
        if (not rel_s.startswith("references/") or not rel_s.endswith(".md")
                or not _REF_FILE_RE.match(rel_s) or ".." in rel_s.split("/")):
            raise ValueError(f"参考文件路径不合法：{rel_s!r}（只允许 references/ 下的 .md 相对路径）")
        if not isinstance(content, str) or len(content) > _MAX_REF_FILE_CHARS:
            raise ValueError(f"参考文件 {rel_s} 内容必须是字符串且不超过 {_MAX_REF_FILE_CHARS} 字符")

    raw_prev = read_skill_markdown(name) or ""
    prev_meta, _ = _parse_skill_md(raw_prev)
    if "refs" in control_meta:
        # 仅显式传 refs 时严格校验（含本次 ref_files 待写文件的存在性豁免）；
        # 没传 refs 时沿用旧 frontmatter，不因历史遗留项阻断改正文。
        validated_refs = _validate_refs_strict(
            control_meta.get("refs"), skill_dir, {str(k) for k in ref_files})
        if validated_refs:
            control_meta["refs"] = validated_refs
        else:
            # 置 None 让下方 merged_meta 与 save_skill_folder(extra_meta=...) 都把旧 refs 一并移除；
            # 若直接 pop control_meta，save_skill_folder 会从 prev_meta 把旧 refs 回带写回（清空静默失效）。
            control_meta["refs"] = None
    merged_meta = dict(prev_meta or {})
    for k, v in control_meta.items():
        if v is None or v == "" or v == []:
            merged_meta.pop(k, None)
        else:
            merged_meta[k] = v
    effective_refs = _skill_refs(merged_meta, name)

    final_body = str((existing or {}).get("system_prompt") or "") if body is None else str(body).strip()
    if not final_body.strip():
        raise ValueError("技能正文 body 不能为空：空正文的技能会被 load_skills 直接跳过，写了也不生效")
    final_display = str(display_name if display_name is not None
                        else prev_meta.get("display_name") or name).strip() or name
    final_desc = str(description if description is not None
                     else prev_meta.get("description") or "").strip()
    final_cat = str(category if category is not None
                    else prev_meta.get("category") or "custom").strip() or "custom"

    for label, text in ([("正文", final_body), ("描述", final_desc)]
                        + [(f"参考文件 {k}", v) for k, v in ref_files.items()]):
        hits = outbound_guard.find_sensitive_hits(text)
        if hits:
            raise ValueError(
                f"技能{label}含出站守卫禁发形态（命中: {', '.join(hits)}）：技能正文/参考剧本会经 "
                "load_skill_guide 下发给模型，带库表名的 SQL 示例（如 db.table 或 xxx_yyy）、连接串或 "
                "password/token 赋值会被运行时守卫拒发；请改成业务名表述后再保存")

    # 先解析并落盘参考文件，再快照+写 SKILL.md：避免 SKILL.md 已声明 refs 而文件尚未落盘的中间态。
    root = skill_dir.resolve()
    targets: list[tuple[Path, str]] = []
    for rel, content in ref_files.items():
        target = (skill_dir / str(rel)).resolve()
        if root not in target.parents:
            raise ValueError(f"参考文件路径越根：{rel}")
        targets.append((target, content))
    for target, content in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    save_skill_folder(name, display_name=final_display, description=final_desc,
                      category=final_cat, body=final_body, custom=custom,
                      extra_meta=control_meta)
    clear_skill_cache()
    loaded = load_skill(name) or {}
    return {
        "name": name,
        "display_name": final_display,
        "is_builtin": bool(loaded.get("is_builtin")),
        "refs": [r["key"] for r in effective_refs],
        "body_chars": len(final_body),
        "versions": list_skill_versions(name),
    }


# ── 技能版本快照(versions/SKILL.<UTC ts>.md, 保留最近 20 份) ─────────

_VERSION_KEEP = 20
_VERSION_RE = re.compile(r"^\d{8}-\d{6}$")  # 路径穿越防护: 版本号仅允许时间戳格式


def _versions_dir(skill_dir: Path) -> Path:
    return skill_dir / "versions"


def _snapshot_skill_version(skill_dir: Path) -> Optional[str]:
    """覆盖保存前把现存 SKILL.md 快照进 versions/; 无现存文件返回 None。超量自动淘汰最旧。"""
    md = skill_dir / "SKILL.md"
    if not md.exists():
        return None
    from datetime import datetime, timedelta, timezone

    dt = datetime.now(timezone.utc)
    vdir = _versions_dir(skill_dir)
    vdir.mkdir(exist_ok=True)
    # 同一秒内连续两次写入不能覆盖同名快照（MCP 连续改技能常在一秒内完成，
    # 覆盖会让「回滚到上一版」实际回到更早或更晚的另一份内容）。
    while (vdir / f"SKILL.{dt.strftime('%Y%m%d-%H%M%S')}.md").exists():
        dt += timedelta(seconds=1)
    ts = dt.strftime("%Y%m%d-%H%M%S")
    shutil.copy2(md, vdir / f"SKILL.{ts}.md")
    files = sorted(vdir.glob("SKILL.*.md"))
    if len(files) > _VERSION_KEEP:
        for old in files[: len(files) - _VERSION_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass
    return ts


def list_skill_versions(name: str) -> list[dict]:
    """版本列表(新→旧): version=UTC 时间戳, preview 供前端展示差异线索。"""
    if not is_valid_skill_name(name):
        return []
    vdir = _versions_dir(SKILLS_DIR / name)
    if not vdir.is_dir():
        return []
    out: list[dict] = []
    for f in sorted(vdir.glob("SKILL.*.md"), reverse=True):
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            text = ""
        out.append({
            "version": f.stem[len("SKILL."):],
            "size": f.stat().st_size,
            "preview": text[:200],
        })
    return out


def rollback_skill_version(name: str, version: str) -> bool:
    """回滚到指定快照: 先把当前版快照,再用历史内容覆写 SKILL.md。"""
    if not is_valid_skill_name(name) or not _VERSION_RE.match(str(version or "")):
        return False
    skill_dir = SKILLS_DIR / name
    src = _versions_dir(skill_dir) / f"SKILL.{version}.md"
    if not src.exists():
        return False
    _snapshot_skill_version(skill_dir)
    shutil.copy2(src, skill_dir / "SKILL.md")
    clear_skill_cache()
    return True


def delete_skill_folder(name: str) -> bool:
    """删除一个自定义(非内置)文件夹技能。内置技能拒绝删除。"""
    if not is_valid_skill_name(name):
        return False
    skill = _load_skill_from_file(name)
    if skill and skill.get("is_builtin"):
        raise PermissionError("系统内置技能不可删除")
    skill_dir = SKILLS_DIR / name
    if skill_dir.exists() and skill_dir.is_dir():
        shutil.rmtree(skill_dir)
        clear_skill_cache()
        return True
    return False


def read_skill_markdown(name: str) -> Optional[str]:
    """读取技能的 SKILL.md 原文(供编辑表单回填);若仅旧版则合成 frontmatter + system.md。"""
    skill_dir = SKILLS_DIR / name
    md = skill_dir / "SKILL.md"
    if md.exists():
        return md.read_text(encoding="utf-8")
    yaml_path, sys_path = skill_dir / "skill.yaml", skill_dir / "system.md"
    if yaml_path.exists() or sys_path.exists():
        meta = {}
        if yaml_path.exists():
            try:
                meta = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
            except Exception:  # noqa: BLE001
                meta = {}
        body = sys_path.read_text(encoding="utf-8") if sys_path.exists() else ""
        front = yaml.safe_dump({"name": name, **meta}, allow_unicode=True, sort_keys=False).strip()
        return f"---\n{front}\n---\n\n{body}\n"
    return None


# ── ZIP 包导入(把「文件夹 + SKILL.md + references/」整包搬进本环境) ──────────
#
# 为什么需要它: 管理页表单只能写 SKILL.md 一份, 而装载控制键(intent / requires_any /
# triggers / refs)与参考剧本都在文件层。想在别的机器/别的实例复用一套技能, 过去只能
# 提交进仓库或手工 scp 目录 —— 那是运维旁路, 不是产品能力。
# 口径: 导入产物与手写技能目录**完全同形**(loader 只认 SKILL.md + frontmatter refs 声明的
# references/ 文件), 所以这里不引入任何新格式, 只做"安全解包 + 结构识别 + 落盘前校验"。

#: 上传体上限。技能目录实测最大者(screen-builder)含 references 也不过几百 KB, 10MB 足够宽松。
MAX_SKILL_ZIP_BYTES = 10 * 1024 * 1024
#: 包内文件数与解压后总字节上限(zip bomb: 压缩比极高的包能把磁盘与内存打满)。
_MAX_ZIP_ENTRIES = 300
_MAX_UNCOMPRESSED_BYTES = 40 * 1024 * 1024
#: 单个参考剧本上限(与 SKILL_GUIDE_MAX_CHARS 同量级再放宽; 超了模型也拿不全, 不如拒收)。
_MAX_REF_BYTES = 2 * 1024 * 1024

#: 落盘白名单在 `_validate_package` 里判(SKILL.md + `references/**` + refs 声明的路径)。
#: 其余条目一律进忽略清单并写明原因(静默丢文件会让用户以为"传上去就生效了", 与
#: no-silent-degradation 冲突)。
#: 打包工具/系统产生的噪音: 直接丢弃, 不计入 ignored(否则清单被垃圾项刷屏)。
_NOISE_RE = re.compile(r"(^|/)(__MACOSX/|\._|\.DS_Store$|Thumbs\.db$|desktop\.ini$)", re.I)


class SkillImportError(ValueError):
    """整包导入被拒。`errors` 是逐条可操作原因, API 层原样回给用户(不做部分成功)。"""

    def __init__(self, message: str, errors: Optional[list] = None):
        super().__init__(message)
        self.errors = [str(x) for x in (errors or [])]


def _safe_zip_name(raw: str) -> Optional[str]:
    """zip 条目名 → 归一相对路径; 绝对路径/盘符/`..`/符号链接路径一律回 None(拒收)。

    Windows 打包工具会用反斜杠, 先统一成 `/`; 归一后仍必须落在包内(不越过根)。
    """
    text = str(raw or "").replace("\\", "/").strip()
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:/", text):
        return None
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def _sanitize_skill_name(raw: str) -> str:
    """把 zip 文件名一类的外部名收敛成合法技能名(仅字母数字下划线连字符)。"""
    stem = re.sub(r"\.zip$", "", str(raw or "").strip(), flags=re.I)
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")
    return stem[:64]


def _detect_symlink(info: "zipfile.ZipInfo") -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def _read_zip(data: bytes) -> dict:
    """zip 字节 → `{归一相对路径: bytes}`, 顺带完成条目数/总量/符号链接/越根四道闸。

    全部**硬拒**(不是跳过): 一个越根条目就意味着能写到 skills/ 之外, 拿"忽略这一条"继续
    等于给用户一个能写任意路径的接口。
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as e:  # noqa: BLE001
        raise SkillImportError(f"不是合法的 zip 包（{e}）；请打包目录后重试") from None
    with zf:
        entries = [i for i in zf.infolist() if not i.is_dir()]
        if len(entries) > _MAX_ZIP_ENTRIES:
            raise SkillImportError(f"包内文件过多（{len(entries)} > {_MAX_ZIP_ENTRIES}）；"
                                   "技能包只应包含 SKILL.md 与 references/，请清理后再传")
        if sum(i.file_size for i in entries) > _MAX_UNCOMPRESSED_BYTES:
            raise SkillImportError(f"解压后体积过大（>{_MAX_UNCOMPRESSED_BYTES // 1048576}MB），已拒收")
        files: dict = {}
        for info in entries:
            rel = _safe_zip_name(info.filename)
            if rel is None:
                raise SkillImportError(f"包内存在非法路径条目（{info.filename!r}），已整包拒收")
            if _detect_symlink(info):
                raise SkillImportError(f"包内不允许符号链接（{rel}），已整包拒收")
            if _NOISE_RE.search(rel):
                continue
            if info.file_size > _MAX_REF_BYTES:
                raise SkillImportError(f"{rel} 超过单文件上限 {_MAX_REF_BYTES // 1048576}MB，已整包拒收")
            files[rel] = zf.read(info)
        if not files:
            raise SkillImportError("包内没有可导入的文件（只剩系统垃圾文件？）")
        return files


def _group_packages(files: dict, default_name: str) -> tuple[list, list]:
    """把扁平条目切成技能包 → `([(技能名, {包内相对路径: bytes}), ...], 忽略清单)`。

    认三种形态(覆盖 Qoder 习惯与常见打包手滑):
      A. 根下直接是 SKILL.md          → 单技能, 名取 zip 文件名;
      B. 唯一顶层目录含 SKILL.md      → 单技能, 名取该目录名(与仓库目录同形, 最常见);
      C. 多个顶层目录各自含 SKILL.md  → 批量导入(一次搬一套技能)。
    形态 B 与 C 只差在顶层目录数量, 走同一段逻辑。未被任何包吸收的条目进忽略清单
    并写明原因, **不静默丢**。
    """
    ignored: list = []

    def _strip(prefix: str) -> dict:
        return {k[len(prefix) + 1:]: v for k, v in files.items() if k.startswith(prefix + "/")}

    def _collect(label: str, entries: dict) -> dict:
        """摘掉 versions/(平台侧快照), 其余原样交给 `_validate_package` 判落不落盘。"""
        out: dict = {}
        for k, v in entries.items():
            if k.startswith("versions/"):
                ignored.append({"file": f"{label}{k}",
                                "reason": "versions/ 是平台侧快照，导入后由系统重新生成，已忽略"})
                continue
            out[k] = v
        return out

    def _as_skill_name(raw: str) -> str:
        name = _sanitize_skill_name(raw or "")
        if not name or not is_valid_skill_name(name):
            raise SkillImportError(f"目录/文件名 {raw!r} 不是合法技能名（仅允许字母/数字/下划线/连字符）")
        return name

    # A. 根即技能目录
    if "SKILL.md" in files:
        if not str(default_name or "").strip():
            raise SkillImportError("根级 SKILL.md 无法确定技能名：请用 <技能名>.zip 命名，"
                                   "或把技能放进一层同名目录后再打包")
        return [(_as_skill_name(default_name), _collect("", files))], ignored

    # B/C. 顶层目录各为一个技能
    dirs = sorted({p.split("/", 1)[0] for p in files if "/" in p})
    skill_dirs = [d for d in dirs if f"{d}/SKILL.md" in files]
    if not skill_dirs:
        raise SkillImportError("包内找不到 SKILL.md：技能包必须是 <技能名>/SKILL.md 的目录形态")
    packages = [(_as_skill_name(d), _collect(f"{d}/", _strip(d))) for d in skill_dirs]
    for d in dirs:
        if d not in skill_dirs:
            ignored.append({"file": f"{d}/", "reason": "该目录下没有 SKILL.md，不是技能包，已忽略"})
    for top in [k for k in files if "/" not in k]:
        ignored.append({"file": top, "reason": "顶层散文件不属于任何技能目录，已忽略"})
    return packages, ignored


def _validate_package(name: str, payload: dict, *, overwrite: bool) -> dict:
    """校验单个技能包 → 落盘计划 `{name, markdown, files, display_name, refs, notes, overwrite}`。

    四道硬门(全是"传上去也不生效"的成因, 宁可拒收也不要落一个半态技能):
      ① SKILL.md 必须存在且能按 utf-8 文本读;
      ② 正文非空 —— `as_bots.load_skills()` 对空正文直接跳过, 技能会静默消失;
      ③ frontmatter `refs` 声明的文件必须真在包里 —— 否则提示词 advertise 了一个永远
         取不回的剧本(历史缺陷: screen-builder 正文写"见 references/xxx.md"却无加载方);
      ④ 同名冲突: 内置技能一律拒绝(与 PUT/DELETE 同口径), 自定义技能默认拒绝、
         `overwrite=true` 才替换(替换前自动快照版本, 可回滚)。

    落盘面与 loader 可读面严格一致: SKILL.md + `references/**` + refs 显式声明的路径;
    其余条目回到 `ignored`(写明"无加载方")而不是默默丢。`references/` 里未被 refs 声明的文件
    仍落盘(不丢用户资产), 但给一条 note 说明模型取不回、需补声明。
    """
    errors: list = []
    notes: list = []
    dropped: list = []
    raw_md = payload.get("SKILL.md")
    if raw_md is None:
        raise SkillImportError(f"技能 {name} 缺少 SKILL.md")
    try:
        text = raw_md.decode("utf-8")
    except UnicodeDecodeError:
        raise SkillImportError(f"{name}/SKILL.md 不是 utf-8 文本") from None

    meta, body = _parse_skill_md(text)
    if not body.strip():
        errors.append(f"技能「{name}」正文为空：空正文的技能不会进入 AS-BOT 装载"
                      "（load_skills 直接跳过），请把作业细则写进 SKILL.md 正文后再传")
    fm_name = str(meta.get("name") or "").strip()
    if fm_name and _sanitize_skill_name(fm_name) != name:
        notes.append(f"frontmatter name={fm_name!r} 与目录名不一致，已按目录名 {name!r} 落盘")

    refs = _skill_refs(meta, name)
    declared = {str(r.get("file") or "") for r in refs}
    for r in refs:
        if str(r.get("file") or "") not in payload:
            errors.append(f"技能「{name}」声明了参考剧本 {r['key']!r} → {r.get('file')!r}，"
                          "但包里没这个文件（refs 一旦声明就必须能取回）")

    existing = _load_skill_from_file(name)
    if existing:
        if existing.get("is_builtin"):
            errors.append(f"技能「{name}」是系统内置技能，不可用 zip 覆盖；"
                          "如需定制请改目录名另存为自定义技能")
        elif not overwrite:
            errors.append(f"技能「{name}」已存在：确认要替换请勾选覆盖（覆盖前会自动快照当前版）")

    if errors:
        raise SkillImportError("；".join(errors), errors)

    # 导入的技能一律标 custom: 管理页要能改能删, 且不得混进内置清单被仓库口径覆盖
    meta_out = {k: v for k, v in meta.items() if k not in ("name", "source")}
    front = yaml.safe_dump({"name": name, **meta_out, "source": "custom"},
                           allow_unicode=True, sort_keys=False).strip()
    files: dict = {"SKILL.md": f"---\n{front}\n---\n\n{body.strip()}\n"}
    for rel, blob in payload.items():
        if rel == "SKILL.md":
            continue
        if rel.startswith("references/") or rel in declared:
            files[rel] = blob.decode("utf-8", errors="replace") if not isinstance(blob, str) else blob
            if rel.startswith("references/") and rel not in declared:
                notes.append(f"{rel} 未写进 frontmatter refs，模型取不回；"
                             "需要请按 refs: [{key, file, when}] 补声明")
        else:
            dropped.append({"file": f"{name}/{rel}",
                            "reason": "不在 references/ 下、也未被 frontmatter refs 声明，"
                                      "loader 无加载方，已忽略"})
    return {"name": name, "markdown": files.pop("SKILL.md"), "files": files,
            "display_name": str(meta.get("display_name") or name),
            "refs": [r["key"] for r in refs], "notes": notes,
            "ignored": dropped, "overwrite": bool(existing)}


def import_skill_zip(data: bytes, *, overwrite: bool = False, default_name: str = "") -> dict:
    """把 zip 包解析成技能目录并落盘 → `{imported, ignored}`; 不合格抛 SkillImportError。

    原子口径: **先全量校验再写盘**。任一包不合格就整包拒绝, 不留"三个技能里前两个已落盘"
    的半态(那会让 AS-BOT 绑定与提示词口径取决于写到第几个)。
    落盘内容只有 SKILL.md 与 loader 读得到的参考剧本; 包里其他文件在 `ignored` 里逐条
    说明原因, 不静默丢弃。写完清缓存(与 save_skill_folder 同一生效口径)。
    """
    if not data:
        raise SkillImportError("上传内容为空")
    packages, ignored = _group_packages(_read_zip(data), default_name)
    validated = [_validate_package(name, payload, overwrite=overwrite) for name, payload in packages]

    names = [v["name"] for v in validated]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise SkillImportError(f"包内有重名技能 {dup}：一个技能名只能对应一个目录")

    imported: list = []
    root = SKILLS_DIR.resolve()
    for v in validated:
        skill_dir = SKILLS_DIR / v["name"]
        skill_dir.mkdir(parents=True, exist_ok=True)
        _snapshot_skill_version(skill_dir)          # 覆盖前留底(新建时回 None, 无副作用)
        (skill_dir / "SKILL.md").write_text(v["markdown"], encoding="utf-8")
        for rel, content in v["files"].items():
            target = (skill_dir / rel).resolve()
            if root not in target.parents and target.parent != skill_dir.resolve():
                # 纵深防御: 条目名与 refs 声明都拦过一次, 真越根就是 bug, 必须抛而不是跳过
                raise SkillImportError(f"技能「{v['name']}」的参考剧本路径越根（{rel}），已中止导入")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        ignored.extend(v["ignored"])
        imported.append({"name": v["name"], "display_name": v["display_name"],
                         "refs": v["refs"], "files": 1 + len(v["files"]),
                         "overwritten": v["overwrite"], "notes": v["notes"]})
    clear_skill_cache()
    return {"imported": imported, "ignored": ignored, "success": True}
