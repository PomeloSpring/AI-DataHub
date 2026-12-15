"""平台硬约束层（`mind/config/rules/*.md`）必须**始终随对话下发**给 LLM。

用户 2026-12-15 口径：提示词工程虽不能杜绝全部操作，但能规避大量问题；像「统计区间」
这类**平台型限制**既不随思考模式（严谨/探索/SOLO）变，也不随 AS-BOT 或所用模型变，
因此必须统一约束并每轮在场。

本用例锁五件事（历史缺陷逐条对应）：

1. 声明清单 = 目录内容 = 注入内容：新增/漏文件都判红（漏注一条 = 本轮无约束运行，
   自动进提示词 = 没人评审就往常驻层堆料）。
2. **任意模式 × 任意角色 × 任意能力组合**都拿到同一段硬约束（此前散落在常驻段/技能正文，
   没命中触发词的回合直接丢掉）。
3. 探索档让路段必须**先声明边界**，且硬约束排在它之后（recency 位置才是裁决位置——
   实测缺陷：让路段一句"本段优先于取数前语义确认"把时间窗要求一起让掉了）。
4. 不双写：硬约束独有的判据短语不得同时出现在常驻常量里（两份必然漂移成互斥指令）。
5. `>` 开发者注记不进提示词（白付字数）；缺文件必须抛错而不是静默跳过。
"""
import pathlib
import re

import pytest

from backend.modules.mind.config import loader
from backend.modules.mind.execution import prompt_composer as pc

RULES_DIR = pathlib.Path(loader.__file__).parent / "rules"
MARK = "## 平台硬约束（不随思考模式 / AS-BOT / 模型切换放宽）"


def _caps(*names):
    return {"tools": [{"name": f"mcp__datahub_semantic__{n}"} for n in names],
            "unavailable_tools": []}


def _prompt(mode, *, role="operator", caps=None, skills=(), question="案例数怎么算"):
    return pc.compose_system_prompt(None, [], username="u", user_role=role,
                                    skills=list(skills), capabilities=caps,
                                    question=question, chat_mode=mode)


# ── 1. 清单 / 目录 / 注入 三者一致 ──────────────────────────────────

def test_declared_keys_match_rules_dir_exactly():
    """目录里不得有未登记文件（写了不生效），清单也不得指向不存在的文件（静默缺约束）。"""
    on_disk = {p.stem for p in RULES_DIR.glob("*.md")}
    assert on_disk == set(loader.PLATFORM_RULE_KEYS), (
        f"未登记={sorted(on_disk - set(loader.PLATFORM_RULE_KEYS))} "
        f"缺文件={sorted(set(loader.PLATFORM_RULE_KEYS) - on_disk)}")


def test_each_rule_file_is_injected_and_non_empty():
    text = loader.load_platform_rules(refresh=True)
    for key in loader.PLATFORM_RULE_KEYS:
        body = loader._strip_dev_notes((RULES_DIR / f"{key}.md").read_text(encoding="utf-8"))
        first_line = body.splitlines()[0]
        assert first_line.startswith("### "), f"{key} 标题未降级为三级（嵌不进硬约束段）"
        assert first_line in text, f"{key} 没进注入结果"
        assert len(body) > 120, f"{key} 正文过短（{len(body)} 字符），像是占位"


def test_missing_rule_file_fails_loud(monkeypatch, tmp_path):
    """缺文件必须抛错，不得"少注一条照样跑"——那是把护城河改成软 prompt。"""
    (tmp_path / "rules").mkdir()
    monkeypatch.setattr(loader, "PROMPTS_DIR", tmp_path)
    loader.clear_prompt_cache()
    with pytest.raises(loader.PlatformRulesError):
        loader.load_platform_rules(refresh=True)
    loader.clear_prompt_cache()          # 不污染同进程后续用例


def test_dev_notes_are_not_sent_to_llm():
    text = loader.load_platform_rules(refresh=True)
    assert "开发者注记" not in text and "prompt_composer" not in text, \
        "注记块漏进提示词（每回合白付字数，且把内部路径暴露给模型）"


# ── 2. 始终在场：模式 × 角色 × 能力 ────────────────────────────────

@pytest.mark.parametrize("mode", ["rigorous", "explore", "solo"])
@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
@pytest.mark.parametrize("caps", [
    None,
    _caps("get_metrics"),                                     # 只读目录，无取数工具
    _caps("run_semantic_query", "knowledge_search"),           # 语义层分析师
    _caps("run_semantic_query", "execute_sql", "check_sql"),   # 可写 SQL
])
def test_platform_rules_present_in_every_turn_shape(mode, role, caps):
    prompt = _prompt(mode, role=role, caps=caps)
    assert MARK in prompt, f"mode={mode} role={role} caps={bool(caps)} 缺平台硬约束段"
    for must in ("只接受 `SELECT` / `WITH`", "明确统计区间", "本次真实量级",
                 "取到空结果**不是结论**"):
        assert must in prompt, f"硬约束判据缺失: {must}"


def test_rules_come_after_capability_and_mode_sections():
    """位置即裁决：硬约束必须在探索档让路段与取数收尾复述之后（越靠末尾越赢）。"""
    prompt = _prompt("explore", caps=_caps("run_semantic_query"))
    disambig = prompt.find("## 探索档消歧让路")
    tail = prompt.find("## 取数执行最后检查")
    rules = prompt.find(MARK)
    assert disambig > 0 and tail > 0 and rules > 0, (disambig, tail, rules)
    assert rules > disambig and rules > tail, "硬约束被模式段/收尾复述压在后面 = 会被让路段覆盖"


def test_explore_section_declares_its_own_boundary():
    """让路段必须自陈边界：只让「选哪个口径」，不让「要不要有区间/确认量级」。"""
    from backend.modules.mind.execution import slash_commands
    section = slash_commands.disambiguation_section("explore")
    assert section and "平台硬约束" in section, "探索档让路段没声明让路边界"
    assert "不因本段放宽" in section or "不得放宽" in section
    # 严谨/SOLO 不花这份字数（让路段只在真需要让路时注入）
    assert slash_commands.disambiguation_section("rigorous") == ""
    assert slash_commands.disambiguation_section("solo") == ""


# ── 4. 单一真源：不得与常驻常量双写 ────────────────────────────────

@pytest.mark.parametrize("const", ["TOOL_ORCHESTRATION_RULES", "SEMANTIC_QUERY_RULES",
                                   "NL2SQL_QUERY_RULES", "DATA_SOURCE_BLACKBOX_RULES"])
def test_moat_phrases_live_only_in_rules_layer(const):
    """硬约束的独有判据只此一份（双写会各自演进成互斥指令，谁赢取决于读序）。"""
    body = getattr(pc, const)
    for phrase in ("无边界全表", "est_rows", "needs_probe"):
        assert phrase not in body, f"{const} 又抄了一份平台硬约束措辞: {phrase!r}"


def test_resident_sections_still_point_to_rules():
    """裁掉重复不等于删掉指引：常驻段必须留一句指路，否则模型不会知道有这层。"""
    for const in ("TOOL_ORCHESTRATION_RULES", "SEMANTIC_QUERY_RULES", "NL2SQL_QUERY_RULES"):
        assert "平台硬约束" in getattr(pc, const), f"{const} 缺指向硬约束段的引用"


def test_blackbox_no_longer_forces_retry_wording():
    """历史矛盾：黑盒段要求「执行失败一律说数据源不可用、稍后重试」，会压掉错因分类。"""
    body = pc.DATA_SOURCE_BLACKBOX_RULES
    assert re.search(r"说明“数据源当前不可用”，建议稍后重试", body) is None, \
        "黑盒段回潮成无差别「稍后重试」（与 contract.classify_exec_failure 口径冲突）"
    assert "错因" in body


def test_skill_bodies_align_with_rules():
    """技能正文不得再教「一律说数据源当前不可用」（与硬约束同批收口）。"""
    from backend.modules.mind.config import skill_loader
    for name in ("data-analysis", "pro-analysis"):
        body = (skill_loader.load_skill(name) or {}).get("system_prompt") or ""
        assert body, f"{name} 正文读不到"
        assert '执行失败按提示说明"数据源当前不可用"' not in body, f"{name} 仍是旧口径"
