"""原生技能装载：可见集判据、物化落盘与名字/路径口径（计划 §1/§2 + 阶段门 C）。

替代自建下发通道的前提是**资产口径仍在服务端唯一裁决**：可见集 =
`AS-BOT.skills ∩ requires_any(在册工具) ∩ exclusive_group 择一 ∩ attach_scope 命中
∩ pinned/force_all`（判据与 `_select_skill_bodies` 同源，共用 `_filter_capable`）。
物化只做一件事：把"该能读到的那几份"从唯一事实源 `config/skills/` 原样复制进
会话隔离目录；未入选的**不落盘** —— 这比"提示词里不列"更硬（F9 说 skills 不是
安全边界，文件不在盘上才是）。
"""

from pathlib import Path

import pytest

from backend.modules.mind.execution import agent_skills_compat as asc
from backend.modules.mind.execution.prompt_composer import select_native_skills


def _caps(*suffixes):
    return {"tools": [{"name": f"mcp__datahub_x__{s}"} for s in suffixes]}


def _skill(name, *, requires=(), group="", scope=(), **kw):
    row = {"name": name, "display_name": name.title(), "description": f"{name} 契约",
           "system_prompt": f"{name} 正文"}
    if requires:
        row["requires_any"] = list(requires)
    if group:
        row["exclusive_group"] = group
    if scope:
        row["attach_scope"] = list(scope)
    row.update(kw)
    return row


# ── 1. 可见集六判据 ──────────────────────────────────────────────────
def test_unbound_skill_is_not_in_the_visible_set():
    """可见集只从**已绑定**的技能里算（调用方传进来的就是 collect_skill_names 的结果）。"""
    visible, _reasons = select_native_skills([_skill("data-analysis")], _caps("run_semantic_query"))
    assert visible == ["data-analysis"]


def test_requires_any_gate_drops_skill_and_records_reason():
    skills = [_skill("data-analysis", requires=["run_semantic_query"]),
              _skill("screen-builder", requires=["create_data_screen"])]
    visible, reasons = select_native_skills(skills, _caps("run_semantic_query"))
    assert visible == ["data-analysis"]
    assert "未授权 create_data_screen" in reasons["screen-builder"]


def test_exclusive_group_keeps_only_one():
    """同组两份同时可装载 = 让答案取决于模型先读哪条（与规则 5 同一理由）。"""
    skills = [_skill("data-analysis", requires=["run_semantic_query"], group="analysis"),
              _skill("pro-analysis", requires=["run_semantic_query"], group="analysis")]
    visible, reasons = select_native_skills(skills, _caps("run_semantic_query"))
    assert visible == ["data-analysis"]
    assert "互斥组 analysis" in reasons["pro-analysis"]


def test_attach_scope_miss_excludes_but_empty_question_does_not():
    """作用域闸只管"问错域"；问题为空时不判（宁给也不静默丢口径）。"""
    skills = [_skill("arms-observability", requires=["run_semantic_query"], scope=["站点", "pv", "慢加载"])]
    visible, reasons = select_native_skills(skills, _caps("run_semantic_query"),
                                           question="本月订单量多少")
    assert visible == []
    assert "未命中该技能的作用域" in reasons["arms-observability"]
    assert select_native_skills(skills, _caps("run_semantic_query"))[0] == ["arms-observability"]
    assert select_native_skills(skills, _caps("run_semantic_query"), question="站点 pv 趋势")[0] == \
        ["arms-observability"]


def test_pinned_and_force_all_bypass_the_scope_gate():
    """用户 `/` 点名与固化任务点名 = 属主真跑通过的域，口径必须到得了（与 PINNED_KEY 同判据）。"""
    skills = [_skill("arms-observability", requires=["run_semantic_query"], scope=["站点", "pv"])]
    caps = _caps("run_semantic_query")
    assert select_native_skills(skills, caps, question="本月订单量",
                                pinned=["arms-observability"])[0] == ["arms-observability"]
    assert select_native_skills(skills, caps, question="本月订单量", force_all=True)[0] == \
        ["arms-observability"]


def test_gate_is_shared_with_resident_bodies():
    """两条通道必须共用同一份能力门控实现，否则"能选到但读不到"（同一个 _filter_capable）。"""
    import inspect

    from backend.modules.mind.execution import prompt_composer as pc
    assert "select_native_skills" in inspect.getsource(pc.select_native_skills)
    src = inspect.getsource(pc.select_native_skills)
    assert "_filter_capable" in src and "_group_key" in src


# ── 2. 路径解析：唯一解析点、两后端分别对齐 env ────────────────────────
def test_skill_dir_is_under_the_config_dir_of_each_backend(tmp_path):
    assert asc.sdk_config_dir("qoder", tmp_path) == tmp_path / "qoder-cn"
    assert asc.sdk_skill_dir("qoder", tmp_path) == tmp_path / "qoder-cn" / "skills"
    # claude 侧 CLAUDE_CONFIG_DIR 就是会话隔离目录本身（见 anthropic_direct.apply_direct_channel）
    assert asc.sdk_config_dir("claude", tmp_path) == tmp_path
    assert asc.sdk_skill_dir("claude", tmp_path) == tmp_path / "skills"


def test_unknown_backend_raises_instead_of_guessing():
    with pytest.raises(ValueError, match="未知 Harness 后端"):
        asc.sdk_config_dir("openai", tmp_path := Path("."))


# ── 3. 名字校验：宽松侧服从严格侧 ────────────────────────────────────
@pytest.mark.parametrize("bad", ["", "  spaced", "a(b)", "a,b", "a b)", "*", "plugin:*",
                                "/abs/path", "带\n换行", " BOM 开头"])
def test_illegal_skill_names_are_rejected(bad):
    with pytest.raises(ValueError):
        asc.validate_skill_name(bad)


@pytest.mark.parametrize("ok", ["data-analysis", "screen-builder", "arms-observability",
                               "plugin:knowledge-qa"])
def test_canonical_skill_names_pass(ok):
    assert asc.validate_skill_name(ok) == ok


def test_agent_key_validation():
    assert asc.validate_agent_key("chatbi") == "chatbi"
    for bad in ("", "  ", "带中文", "-lead", "x" * 80):
        with pytest.raises(ValueError):
            asc.validate_agent_key(bad)


# ── 4. 物化：只落该落的，旧文件不残留 ────────────────────────────────
def test_materialize_copies_from_the_single_source_of_truth(tmp_path):
    written = asc.materialize_skills("qoder", tmp_path, [{"name": "data-analysis"},
                                                         {"name": "knowledge-qa"}])
    root = asc.sdk_skill_dir("qoder", tmp_path)
    assert sorted(written["materialized"]) == ["data-analysis", "knowledge-qa"]
    for name in written["materialized"]:
        assert (root / name / "SKILL.md").is_file()
    from backend.modules.mind.config import skill_loader
    src = (skill_loader.SKILLS_DIR / "data-analysis" / "SKILL.md").read_text(encoding="utf-8")
    assert (root / "data-analysis" / "SKILL.md").read_text(encoding="utf-8") == src


def test_materialize_removes_skills_that_left_the_visible_set(tmp_path):
    """每轮重建：上一轮物化过、本轮不在可见集的文件必须**不在盘上**（F9 的封堵点）。"""
    asc.materialize_skills("qoder", tmp_path, [{"name": "data-analysis"}])
    root = asc.sdk_skill_dir("qoder", tmp_path)
    assert (root / "data-analysis").is_dir()
    asc.materialize_skills("qoder", tmp_path, [{"name": "knowledge-qa"}])
    assert not (root / "data-analysis").exists()
    assert (root / "knowledge-qa").is_dir()


def test_materialize_empty_set_leaves_nothing_behind(tmp_path):
    asc.materialize_skills("qoder", tmp_path, [{"name": "data-analysis"}])
    out = asc.materialize_skills("qoder", tmp_path, [])
    assert out["materialized"] == []
    root = asc.sdk_skill_dir("qoder", tmp_path)
    # 空可见集时连目录都不留（不建空壳）；留了就必须是空的。
    assert not root.exists() or not any(root.iterdir())


def test_missing_source_dir_is_reported_not_swallowed(tmp_path):
    """事实源里没有这份技能 → 显式记原因，不能伪装成"已装载"（no-silent-degradation）。"""
    out = asc.materialize_skills("qoder", tmp_path, [{"name": "no-such-skill-xyz"}])
    assert out["materialized"] == []
    assert out["skipped"][0]["name"] == "no-such-skill-xyz"
    assert "找不到该技能目录" in out["skipped"][0]["reason"]


def test_illegal_name_is_skipped_before_touching_the_filesystem(tmp_path):
    """claude 侧带分隔符的名字会在 connect() 抛错 → 必须在写盘之前就拒，否则整会话起不来。"""
    out = asc.materialize_skills("qoder", tmp_path, [{"name": "bad,name"}])
    assert out["materialized"] == []
    assert "非法字符" in out["skipped"][0]["reason"]


# ── 5. pinned 优先占互斥组（模式钉选不被绑定顺序靠前者挤掉）──────────────
def test_pinned_skill_wins_exclusive_group_in_native_and_resident_paths():
    """SOLO 钉 pro-analysis 而列表里 data-analysis 排前时，开放/常驻的必须是 pro-analysis。"""
    from backend.modules.mind.execution.prompt_composer import _select_skill_bodies

    skills = [_skill("data-analysis", requires=["run_semantic_query"], group="playbook"),
              _skill("pro-analysis", requires=["execute_sql"], group="playbook")]
    caps = _caps("run_semantic_query", "execute_sql")

    visible, reasons = select_native_skills(skills, caps, pinned=["pro-analysis"])
    assert visible == ["pro-analysis"]
    assert "互斥组 playbook" in reasons["data-analysis"]

    # 多个 pinned 同属互斥组时按 pinned 传入顺序（模式钉选排在 index 0）
    bodies, _r, _m = _select_skill_bodies(skills, caps, "看下趋势",
                                         pinned=["pro-analysis", "data-analysis"])
    assert [b["name"] for b in bodies] == ["pro-analysis"]
    # 未点名时保持绑定顺序（行为不变）
    assert select_native_skills(skills, caps)[0] == ["data-analysis"]
