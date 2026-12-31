"""Skill 正文与 ref 工具名静态一致性契约（只检查，不改运行时授权）。

锁定口径（方案 §7.5）：
- 扫描全部内置 `SKILL.md` 与 frontmatter `refs` 声明的 `.md`（含 `_shared/references`）的
  反引号标识；凡工具形态标识必须属于真实存在的工具集合（`TOOL_SERVER_TOOLS` ∪ 沙箱标准
  工具 ∪ 功能工具动作/机制壳工具）。拼错的工具名或臆造的新工具名（如 `run_data_plan`）
  会在 CI 直接变红，而不是写进 Skill 误导线上模型。
- 沙箱 Python SDK 符号（`adh_semantic`/`semantic_query`/`iter_semantic_pages` 等）**不是**
  MCP 工具名，单列白名单并注释说明，不进入 `TOOL_SERVER_TOOLS` / 授权面。
- `export_query_file` 的每一次出现都必须带条件式授权/可用性措辞（不能写成无条件必有）。
- frontmatter `refs` 声明的每个文件必须存在、路径合法（不越出技能目录或共享池）且可读。
- Skill 文本绝不改变运行时 `policy.allowed`（授权唯一真值 = AS-BOT `tools.mcp` ∩ ceiling）。
"""
from __future__ import annotations

import re

import pytest
import yaml

from backend.modules.mind.config import skill_loader
from backend.modules.mind.execution import function_tools, tool_policy
from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS, workspace_tools

# 沙箱 Python SDK 符号（预置在 /workspace/.adh_sdk/adh_semantic.py 的纯标准库/本地模块函数与异常），
# 不是 MCP 工具名，不注册进 TOOL_SERVER_TOOLS，也不参与 AS-BOT 工具勾选。
SANDBOX_SDK_SYMBOLS = frozenset({
    "adh_semantic", "semantic_query", "iter_semantic_pages", "fetch_all",
    "SemanticQueryError", "PaginationKeyError",
})

# 工具动词前缀但实为字段名 / 引擎内建函数 / 状态值的非 MCP 工具标识（显式列出防滥用）。
NON_TOOL_FIELD_OR_ENGINE_TOKENS = frozenset({
    "apply_errors",   # screen-builder 局部更新返回字段
    "query_timeout",  # failure_category 状态值
    "read_parquet",   # DuckDB / pyarrow 读取函数（非 MCP 工具）
})

ALLOWED_TOOL_NAMES = frozenset(
    {name for _srv, names in TOOL_SERVER_TOOLS.values() for name in names}
    | set(function_tools.action_tool_names())
    | set(function_tools.shell_tool_names())
    | set(workspace_tools.SPECS.keys())
)

# 常见 MCP/平台工具命名前缀：用于识别「看起来像工具名的反引号 token」。
TOOL_VERB_PREFIXES = (
    "get_", "list_", "run_", "search_", "query_", "save_", "create_", "update_", "delete_",
    "export_", "render_", "load_", "check_", "execute_", "traverse_", "convert_", "sync_",
    "publish_", "ask_", "upsert_", "trigger_", "apply_", "build_", "compute_", "preview_",
    "validate_", "start_", "stop_",
)

# 本方案明确不建设的 DAG/模板伪工具名，严禁出现在 Skill/ref 中诱导模型调用。
FORBIDDEN_PHANTOM_TOOLS = frozenset({
    "run_data_plan", "get_data_job", "wait_data_job", "sql_in_lookup",
    "cross_source_user_breakdown", "batched_in_aggregate", "run_script",
})

EXPORT_CONDITIONAL_MARKERS = ("授权", "工具清单", "仅当", "模式允许", "模式未禁用")


def _frontmatter_and_body(skill_md_path):
    text = skill_md_path.read_text(encoding="utf-8")
    m = re.match(r"\A---\s*\n(.*?)\n---\s*\n(.*)\Z", text, flags=re.S)
    assert m, f"{skill_md_path} 缺少合法 YAML frontmatter"
    meta = yaml.safe_load(m.group(1)) or {}
    return meta, m.group(2), text


def _iter_declared_docs():
    """产出 (label, meta_or_none, text) 覆盖全部 SKILL.md（含 frontmatter）与其声明的 ref 文件。"""
    root = skill_loader.SKILLS_DIR
    seen_shared = set()
    for meta in skill_loader.list_skills():
        name = meta["name"]
        skill_dir = (root / name).resolve()
        skill_md = skill_dir / "SKILL.md"
        assert skill_md.is_file(), f"{name} 缺 SKILL.md"
        fm, _body, raw = _frontmatter_and_body(skill_md)
        yield f"{name}/SKILL.md", fm, raw
        declared = fm.get("refs") or []
        seen_keys = set()
        for ref in declared:
            assert isinstance(ref, dict), f"{name} ref 声明必须是对象: {ref!r}"
            key, rel = str(ref.get("key") or "").strip(), str(ref.get("file") or "").strip()
            assert key and key not in seen_keys, f"{name} ref key 为空或重复: {key!r}"
            seen_keys.add(key)
            assert rel and not rel.startswith("/") and ".." not in rel.split("/"), \
                f"{name} ref 路径非法: {rel!r}"
            assert rel.endswith(".md"), f"{name} ref 必须是 .md: {rel}"
            candidate = ((root / rel) if rel.startswith(skill_loader.SHARED_REFS_DIR + "/")
                         else (skill_dir / rel)).resolve()
            shared_root = (root / skill_loader.SHARED_REFS_DIR).resolve()
            in_skill = str(candidate).startswith(str(skill_dir) + "/")
            in_shared = rel.startswith(skill_loader.SHARED_REFS_DIR + "/") and \
                str(candidate).startswith(str(shared_root) + "/")
            assert in_skill or in_shared, f"{name} ref 越界: {rel} -> {candidate}"
            assert candidate.is_file(), f"{name} ref 声明了不存在的文件: {rel}"
            content = skill_loader.read_skill_ref(name, rel)
            assert content, f"{name} ref 读取为空: {rel}"
            if candidate not in seen_shared:
                seen_shared.add(candidate)
                yield f"{name}::{rel}", None, candidate.read_text(encoding="utf-8")


def test_refs_declared_files_exist_and_resolve_safely():
    # 生成器内部逐项断言；确保确实遍历到全部内置技能与共享 ref。
    docs = list(_iter_declared_docs())
    skill_docs = [d for d in docs if d[0].endswith("/SKILL.md")]
    assert len(skill_docs) == len(skill_loader.list_skills()) >= 10
    assert any("_shared/references/sandbox-semantic-loop.md" in d[0] for d in docs)


def test_backtick_tool_shaped_identifiers_are_real_tools_or_sdk_symbols():
    offenders: list[str] = []
    phantom_hits: list[str] = []
    for label, _fm, text in _iter_declared_docs():
        for m in re.finditer(r"`([^`\n]+)`", text):
            tok = m.group(1).strip()
            if any(p in tok for p in FORBIDDEN_PHANTOM_TOOLS):
                phantom_hits.append(f"{label}: {tok}")
            if not re.fullmatch(r"[a-z][a-z0-9_]*", tok):
                continue
            if tok in ALLOWED_TOOL_NAMES:
                continue
            if tok in SANDBOX_SDK_SYMBOLS or tok in NON_TOOL_FIELD_OR_ENGINE_TOKENS:
                continue
            # 工具形态判定：带工具动词前缀，或名字恰好在工具表里（上方已放行）。
            if tok.startswith(TOOL_VERB_PREFIXES):
                offenders.append(f"{label}: `{tok}`")
    assert not phantom_hits, f"Skill/ref 出现了本方案明确不建的伪工具: {phantom_hits}"
    assert not offenders, (
        "Skill/ref 反引号里出现了未注册的工具形态标识（若是新工具请先登记工具表；"
        f"若是 SDK/字段符号请显式加白名单注释）: {sorted(set(offenders))}")


def test_sandbox_sdk_symbols_are_not_mcp_tools():
    for sym in SANDBOX_SDK_SYMBOLS:
        assert sym not in ALLOWED_TOOL_NAMES, f"{sym} 是沙箱 Python 符号，不应混入 MCP 工具面"


@pytest.mark.parametrize("label,fm,text", list(_iter_declared_docs()))
def test_export_query_file_mentions_carry_conditional_authorization(label, fm, text):
    bad = [f"L{i}: {line.strip()[:120]}"
           for i, line in enumerate(text.splitlines(), 1)
           if "export_query_file" in line and not any(k in line for k in EXPORT_CONDITIONAL_MARKERS)]
    assert not bad, f"{label} 中 export_query_file 缺条件式授权/可用性措辞: {bad}"


def test_skill_bodies_do_not_exceed_guide_ceiling():
    from backend.modules.mind.execution.sdk_tools.skill_tools import SKILL_GUIDE_MAX_CHARS
    for meta in skill_loader.list_skills():
        body = (skill_loader.load_skill(meta["name"]) or {}).get("system_prompt") or ""
        assert len(body) <= SKILL_GUIDE_MAX_CHARS, (
            f"{meta['name']} 正文 {len(body)} 字超 {SKILL_GUIDE_MAX_CHARS}，load_skill_guide 会截断下发")


def test_skill_text_never_expands_runtime_policy_allowed():
    """Skill 里提到 execute_sql / export_query_file，也不能让未勾选它们的 AS-BOT 获得授权。"""
    as_bot = {"tools": {"mcp": {"semantic": ["run_semantic_query"]}, "standard": []}}
    policy = tool_policy.compile_policy(as_bot)
    allowed = set(policy.allowed or ())
    assert not any(x == "export_query_file" or x.endswith("__export_query_file") for x in allowed)
    assert not any(x == "execute_sql" or x.endswith("__execute_sql") for x in allowed)
    # 沙箱标准工具 bash 也不能靠 Skill 文本自动塞进 policy.allowed（由 AS-BOT standard 配置决定）。
    assert "bash" not in allowed and not any(x.endswith("__bash") for x in allowed)
