"""技能参考剧本（ref，渐进披露第三层）的机制回归。

锁定口径（会话 1783069459433「用户流失率最大的页面和操作动作」暴露的第三层缺口）：
- 正文一份都不常驻（规则 6）+ 模型实测一次都不主动调 `load_skill_guide` → 「能力地图 /
  口径族 / 探索约定」这类只在特定问题下才需要的长文**没有送达通道**。ref 就是那条通道：
  清单行 advertise（key + when），模型按 key 经 `load_skill_guide(name, ref=key)` 取回。
- **不新增工具名、不动授权面**：`skills` 属 `MECHANISM_GROUPS`，ref 只是同一工具的可选参数；
  多一个工具名就多一份"配了看不见/忘了登记"的授权面漂移风险。
- 四道硬门：绑定校验（未绑定技能一律拒）、key 必须在声明里（不猜、不模糊匹配）、
  路径穿越防护（resolve 后必须落在技能目录内）、超上限**显式标注截断**（不得静默砍尾）。
- 同回合同一份 ref 不重复下发（与正文同一口径：重复下发只是占位）。

离线运行：不连库（技能走文件加载器 / monkeypatch），观测 span 用替身捕获。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from backend.modules.mind.config import skill_loader
from backend.modules.mind.execution import as_bots
from backend.modules.mind.execution import prompt_composer as pc
from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import skill_tools as skt
from backend.modules.mind.execution.sdk_tools.context import (
    ExecutionContextVar, set_execution_context)

SEM = "mcp__datahub_semantic__run_semantic_query"


# ── 1. frontmatter 解析与结构校验 ─────────────────────────────────────────
def test_refs_are_normalized_from_frontmatter():
    meta = {"refs": [
        {"key": "churn-retention", "file": "references/churn-retention.md",
         "when": "算流失/留存/沉默时"},
        {"key": "funnel-path", "file": "references/funnel-path.md", "when": ""},
    ]}
    refs = skill_loader._skill_refs(meta, "data-analysis")
    assert [r["key"] for r in refs] == ["churn-retention", "funnel-path"]
    assert refs[0]["file"] == "references/churn-retention.md"
    assert refs[0]["when"] == "算流失/留存/沉默时"
    assert refs[1]["when"] == "", "未写 when 归一成空串，不编造一句"


def test_no_refs_key_means_no_refs():
    assert skill_loader._skill_refs({}, "x") == []
    assert skill_loader._skill_refs({"refs": None}, "x") == []
    assert skill_loader._skill_refs({"refs": []}, "x") == []


def test_malformed_refs_are_dropped_with_a_warning_not_silently(caplog):
    """畸形项丢弃必须告警：静默丢 = 提示词 advertise 不到、模型也无从知道少了什么。"""
    meta = {"refs": [
        {"key": "ok", "file": "references/ok.md", "when": "w"},
        {"key": "", "file": "references/no-key.md"},          # 缺 key
        {"key": "no-file", "file": ""},                        # 缺 file
        "not-a-mapping",                                       # 不是映射
        {"key": "ok", "file": "references/dup.md"},            # key 重复
    ]}
    with caplog.at_level("WARNING"):
        refs = skill_loader._skill_refs(meta, "x")
    assert [r["key"] for r in refs] == ["ok"], "只保留结构完好且不重名的项"
    assert any("refs" in rec.message or "ref" in rec.message for rec in caplog.records), \
        "被丢弃的项必须有告警（no-silent-degradation）"


def test_refs_must_be_a_list():
    assert skill_loader._skill_refs({"refs": "references/a.md"}, "x") == []


# ── 2. 路径穿越防护（声明层 + 读取层两道）──────────────────────────────────
@pytest.mark.parametrize("bad_file", [
    "../secret.md",
    "references/../../secret.md",
    "/etc/passwd",
    "references/./../../x.md",
    "..\\secret.md",
    ".hidden",
    "references/sub dir.md",
])
def test_traversal_shapes_are_rejected_at_declaration(bad_file):
    refs = skill_loader._skill_refs({"refs": [{"key": "k", "file": bad_file}]}, "x")
    assert refs == [], f"越根/畸形文件名必须在声明层就被拒：{bad_file!r}"


def test_read_skill_ref_refuses_to_escape_the_skill_dir(tmp_path, monkeypatch):
    """纵深防御：即便 frontmatter 被写坏，读取时仍按 resolve 后的真实路径校验。"""
    root = tmp_path / "skills"
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "references").mkdir()
    (root / "demo" / "references" / "ok.md").write_text("剧本正文", encoding="utf-8")
    outside = tmp_path / "secret.md"
    outside.write_text("不该被读到", encoding="utf-8")
    monkeypatch.setattr(skill_loader, "SKILLS_DIR", root)

    assert skill_loader.read_skill_ref("demo", "references/ok.md") == "剧本正文"
    assert skill_loader.read_skill_ref("demo", "../../secret.md") is None
    assert skill_loader.read_skill_ref("demo", str(outside)) is None
    assert skill_loader.read_skill_ref("demo", "references/missing.md") is None
    # 技能名本身也不得越根
    assert skill_loader.read_skill_ref("../..", "references/ok.md") is None


# ── 3. 透出：skill_loader → as_bots.load_skills ────────────────────────────
def test_load_skills_exposes_refs(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    d = root / "demo"
    (d / "references").mkdir(parents=True)
    (d / "references" / "a.md").write_text("A 剧本", encoding="utf-8")
    (d / "SKILL.md").write_text(
        "---\nname: demo\ndisplay_name: 演示\ndescription: d\n"
        "refs:\n"
        "  - key: a\n    file: references/a.md\n    when: 需要 A 时\n"
        "---\n\n正文\n", encoding="utf-8")
    monkeypatch.setattr(skill_loader, "SKILLS_DIR", root)
    skill_loader.clear_skill_cache()

    loaded = as_bots.load_skills(["demo"])
    assert len(loaded) == 1
    assert loaded[0]["refs"] == [{"key": "a", "file": "references/a.md", "when": "需要 A 时"}]


def test_load_skills_refs_default_to_empty_list(monkeypatch):
    monkeypatch.setattr("backend.modules.mind.config.skill_loader.load_skill",
                        lambda name: {"name": name, "display_name": name, "description": "",
                                      "system_prompt": "正文", "skill_config": {}})
    loaded = as_bots.load_skills(["x"])
    assert loaded[0]["refs"] == [], "没声明 refs 就是空清单，不编造剧本"


# ── 4. 提示词 advertise ───────────────────────────────────────────────────
def _skill_with_refs(refs):
    return {"name": "data-analysis", "display_name": "数据分析（语义层）",
            "description": "契约", "system_prompt": "正文", "refs": refs}


def test_skill_line_advertises_keys_and_when():
    lines = pc._skill_lines(
        [_skill_with_refs([
            {"key": "churn-retention", "file": "references/a.md", "when": "算流失/留存"},
            {"key": "funnel-path", "file": "references/b.md", "when": "算漏斗"},
        ])], [], {})
    assert len(lines) == 1
    assert "参考剧本 2 份" in lines[0]
    assert "churn-retention（算流失/留存）" in lines[0]
    assert "funnel-path（算漏斗）" in lines[0]
    assert "load_skill_guide(name=…, ref=key)" in lines[0]


def test_skill_line_advertises_nothing_when_no_refs():
    lines = pc._skill_lines([_skill_with_refs([])], [], {})
    assert "参考剧本" not in lines[0], "没声明 refs 不得编造一份剧本"


def test_ref_body_is_never_injected_into_the_prompt():
    """advertise 只给索引：把剧本正文塞进清单 = 第三层白做（每回合白付字数）。"""
    skill = _skill_with_refs([{"key": "a", "file": "references/a.md", "when": "w"}])
    skill["system_prompt"] = "正文里也不许出现剧本全文"
    lines = pc._skill_lines([skill], [], {})
    assert "剧本全文" not in lines[0]


# ── 5. handler：取回 ref 的四道硬门 ───────────────────────────────────────
@pytest.fixture
def guide_ctx():
    runtime = type("R", (), {"policy": type("P", (), {
        "as_bot": {"skills": ["data-analysis"]}, "allowed": {SEM}})()})()
    token = set_execution_context(ExecutionContext(
        user_id=7, workspace_id=3, user_role="analyst",
        extra={"conversation_id": 42, "secure_runtime": runtime}))
    yield ExecutionContextVar.get()
    ExecutionContextVar.reset(token)


def _call(args):
    return json.loads(asyncio.run(skt.load_skill_guide(args))["content"][0]["text"])


def _patch_skill(monkeypatch, refs, body="正文"):
    monkeypatch.setattr("backend.modules.mind.execution.as_bots.load_skills",
                        lambda names: [{"name": names[0], "display_name": "数据分析（语义层）",
                                        "description": "契约", "system_prompt": body,
                                        "requires_any": [], "refs": refs}])


def test_handler_returns_the_requested_ref(guide_ctx, monkeypatch):
    _patch_skill(monkeypatch, [{"key": "churn-retention", "file": "references/a.md",
                                "when": "算流失/留存"}])
    monkeypatch.setattr("backend.modules.mind.config.skill_loader.read_skill_ref",
                        lambda skill, f: "流失留存剧本正文")
    out = _call({"name": "data-analysis", "ref": "churn-retention"})
    assert out["ref"] == "churn-retention"
    assert out["guide"] == "流失留存剧本正文"
    assert out["already_in_prompt"] is False
    assert out["when"] == "算流失/留存"
    assert "不是查询结果" in out["note"], "必须声明这是方法文字，不是数据"


def test_ref_does_not_return_the_skill_body(guide_ctx, monkeypatch):
    _patch_skill(monkeypatch, [{"key": "a", "file": "references/a.md", "when": "w"}],
                 body="技能正文不该出现")
    monkeypatch.setattr("backend.modules.mind.config.skill_loader.read_skill_ref",
                        lambda skill, f: "剧本")
    out = _call({"name": "data-analysis", "ref": "a"})
    assert out["guide"] == "剧本" and "技能正文不该出现" not in json.dumps(out, ensure_ascii=False)


def test_handler_refuses_unknown_ref_and_lists_real_keys(guide_ctx, monkeypatch):
    _patch_skill(monkeypatch, [{"key": "churn-retention", "file": "references/a.md",
                                "when": "算流失/留存"}])
    out = _call({"name": "data-analysis", "ref": "churn"})
    assert "不猜" in out["error"]
    assert "churn-retention" in out["error"] and "算流失/留存" in out["error"], \
        "未命中必须回真实 key + when，模型照抄即可自纠"


def test_handler_says_so_when_skill_declares_no_refs(guide_ctx, monkeypatch):
    _patch_skill(monkeypatch, [])
    out = _call({"name": "data-analysis", "ref": "anything"})
    assert "没有声明任何参考剧本" in out["error"]


def test_handler_refuses_ref_of_unbound_skill(guide_ctx, monkeypatch):
    """绑定校验在 ref 之前：别的助手的剧本不外借。"""
    out = _call({"name": "screen-builder", "ref": "a"})
    assert "未绑定" in out["error"]


def test_handler_reports_unreadable_ref_instead_of_returning_empty(guide_ctx, monkeypatch):
    _patch_skill(monkeypatch, [{"key": "a", "file": "references/missing.md", "when": "w"}])
    monkeypatch.setattr("backend.modules.mind.config.skill_loader.read_skill_ref",
                        lambda skill, f: None)
    out = _call({"name": "data-analysis", "ref": "a"})
    assert "读不到文件" in out["error"]
    assert "guide" not in out, "读不到不得当空剧本下发（模型会以为那份剧本就是空的）"


def test_handler_marks_ref_truncation_explicitly(guide_ctx, monkeypatch):
    _patch_skill(monkeypatch, [{"key": "a", "file": "references/a.md", "when": "w"}])
    monkeypatch.setattr("backend.modules.mind.config.skill_loader.read_skill_ref",
                        lambda skill, f: "字" * 30000)
    monkeypatch.setattr(skt, "SKILL_GUIDE_MAX_CHARS", 1000)
    out = _call({"name": "data-analysis", "ref": "a"})
    assert len(out["guide"]) == 1000 and "截断" in out["truncated"]


def test_same_ref_is_not_delivered_twice_in_a_turn(guide_ctx, monkeypatch):
    _patch_skill(monkeypatch, [{"key": "a", "file": "references/a.md", "when": "w"}])
    monkeypatch.setattr("backend.modules.mind.config.skill_loader.read_skill_ref",
                        lambda skill, f: "剧本")
    first = _call({"name": "data-analysis", "ref": "a"})
    assert first["already_in_prompt"] is False and first["guide"] == "剧本"
    second = _call({"name": "data-analysis", "ref": "a"})
    assert second["already_in_prompt"] is True and "guide" not in second, \
        "同回合同一份 ref 重复下发只是占位"


def test_ref_is_still_fetchable_when_the_body_is_already_in_prompt(guide_ctx, monkeypatch):
    """正文与 ref 是两层资源：正文已送达不代表 ref 也送达。"""
    guide_ctx.extra[skt.RESIDENT_KEY] = {"loaded": ["data-analysis"], "progressive": True}
    _patch_skill(monkeypatch, [{"key": "a", "file": "references/a.md", "when": "w"}])
    monkeypatch.setattr("backend.modules.mind.config.skill_loader.read_skill_ref",
                        lambda skill, f: "剧本")
    out = _call({"name": "data-analysis", "ref": "a"})
    assert out["guide"] == "剧本", "正文已常驻时 ref 仍要能取回"


def test_ref_load_is_recorded_for_review(guide_ctx, monkeypatch):
    captured = []
    monkeypatch.setattr("backend.observability.context.record_span",
                        lambda **kw: captured.append(kw))
    _patch_skill(monkeypatch, [{"key": "a", "file": "references/a.md", "when": "w"}])
    monkeypatch.setattr("backend.modules.mind.config.skill_loader.read_skill_ref",
                        lambda skill, f: "剧本")
    _call({"name": "data-analysis", "ref": "a"})
    hit = [c for c in captured if c["kind"] == "skill_guide"]
    assert hit and hit[0]["status"] == "success"
    assert '"ref": "a"' in hit[0]["input_text"], "记账要写明取的是哪份剧本"


# ── 6. 工具契约：不新增工具名、不动授权面 ─────────────────────────────────
def test_ref_is_an_optional_parameter_of_the_same_tool():
    from backend.modules.mind.execution.sdk_tools import MECHANISM_GROUPS, TOOL_SERVER_TOOLS

    assert [s["name"] for s in skt.TOOL_SPECS] == ["load_skill_guide"], \
        "ref 不得新增工具名（授权面漂移）"
    assert "ref" in skt.TOOL_SPECS[0]["schema"]
    assert "load_skill_guide" in TOOL_SERVER_TOOLS["skills"][1]
    assert "skills" in MECHANISM_GROUPS, "机制组仍不进授权面"


def test_guide_tool_description_explains_ref():
    desc = skt.TOOL_SPECS[0]["description"]
    assert "ref" in desc and "参考剧本" in desc


# ── 7. 两个剧本共用一份共享池（2026-12-16 从“副本逐字相同”升级为单一事实源）──
# 两个剧本同属 `exclusive_group: playbook`（同一回合只展开一份）。只给 data-analysis 挂
# refs，走 execute_sql 通道的 pro-analysis 就永远拿不到口径族 —— 同一个问题在两个助手里
# 会给出两套口径。
#
# 旧做法是两个目录各存一份逐字相同的副本，并用例只断言“两边内容相等”——那是养着双写再
# 事后对账：改一处忘另一处时只有跑到这个用例才红，而线上已经漂了。现在直接住进
# `skills/_shared/references/`：**物理上只有一份**，两个技能指向同一文件。


def test_analysis_refs_come_from_the_shared_pool():
    base = skill_loader.load_skill("data-analysis")["refs"]
    copy = skill_loader.load_skill("pro-analysis")["refs"]
    assert len(base) == 5, "data-analysis 必须声明 5 份参考剧本"
    assert [(r["key"], r["file"]) for r in copy] == [(r["key"], r["file"]) for r in base]
    for ref in base:
        assert ref["file"].startswith(skill_loader.SHARED_REFS_DIR + "/"), \
            f"{ref['key']} 仍指技能目录（两份副本迟早各自漂移）: {ref['file']}"


def test_no_per_skill_copies_of_shared_refs_are_left():
    """防回潮：两个分析技能目录下不得再留着 references/ 副本。

    留着就等于有人改副本时看起来“已改”，而模型取的是 `_shared` 里那份（静默不生效）。
    """
    root = skill_loader.SKILLS_DIR
    for name in ("data-analysis", "pro-analysis"):
        assert not (root / name / "references").exists(), f"{name} 又开了一份 ref 副本"
    pool = root / skill_loader.SHARED_REFS_DIR / "references"
    assert pool.is_dir() and len(list(pool.glob("*.md"))) == 5, "共享池必须是那 5 份的唯一落点"


def test_shared_ref_resolves_outside_the_skill_dir(tmp_path, monkeypatch):
    """共享池不是技能子目录：要能从 `skills/_shared/…` 读到，但不能借它越到池外。"""
    root = tmp_path / "skills"
    (root / "demo").mkdir(parents=True)
    (root / "_shared" / "references").mkdir(parents=True)
    (root / "_shared" / "references" / "m.md").write_text("共享剧本", encoding="utf-8")
    (tmp_path / "secret.md").write_text("不该被读到", encoding="utf-8")
    monkeypatch.setattr(skill_loader, "SKILLS_DIR", root)

    assert skill_loader.read_skill_ref("demo", "_shared/references/m.md") == "共享剧本"
    assert skill_loader.read_skill_ref("demo", "_shared/../secret.md") is None
    assert skill_loader.read_skill_ref("demo", "../_shared/references/m.md") is None


def test_missing_shared_file_is_dropped_at_declaration(caplog):
    """指共享池不等于文件在：声明层就要丢 + 告警，不得 advertise 一个取不回的 key。"""
    refs = skill_loader._skill_refs(
        {"refs": [{"key": "k", "file": "_shared/references/nope.md", "when": "w"}]}, "demo")
    assert refs == []
    assert "共享池" in caplog.text


def test_underscore_names_are_reserved_and_not_skills():
    """`_shared` 不是技能：能被绑定/写入口认到就会把池子当技能目录读写。"""
    assert skill_loader.is_valid_skill_name("_shared") is False
    assert skill_loader.skill_exists("_shared") is False
    assert skill_loader.read_skill_ref("_shared", "references/funnel-path.md") is None
    assert "_shared" not in {s["name"] for s in skill_loader.list_skills()}


def test_pro_analysis_reads_the_same_bytes_as_data_analysis():
    for ref in skill_loader.load_skill("pro-analysis")["refs"]:
        base = skill_loader.read_skill_ref("data-analysis", ref["file"])
        copy = skill_loader.read_skill_ref("pro-analysis", ref["file"])
        assert base and copy, f"{ref['key']} 两边都必须读得到（缺一份 = 那个助手永远取不到）"
        assert base == copy, f"{ref['key']} 同一份文件不该读出两种内容"


def test_pro_analysis_advertises_the_same_ref_index():
    skills = as_bots.load_skills(["pro-analysis"])
    assert skills and len(skills[0]["refs"]) == 5
    line = pc._skill_lines(skills, [], {})[0]
    assert "参考剧本 5 份" in line
    for ref in skills[0]["refs"]:
        assert ref["key"] in line, "advertise 漏了 key，模型按 key 取回时无从下手"


def test_screen_builder_refs_are_declared_and_fetchable():
    """screen-builder 曾“有 references/ 目录但 frontmatter 不声明”：那 4 份文件对模型不存在。"""
    refs = skill_loader.load_skill("screen-builder")["refs"]
    assert [r["key"] for r in refs] == ["layout-guide", "widgets-and-params",
                                        "vis-library", "design-templates"]
    for ref in refs:
        assert skill_loader.read_skill_ref("screen-builder", ref["file"]), \
            f"{ref['key']} 声明了却读不到（死指针）"


def test_all_shipped_skills_and_refs_pass_outbound_guard():
    """load_skill_guide / MCP get_skill 返回值过出站守卫（compat.guarded）：

    技能正文或共享 ref 里若写了命中守卫正则的 SQL 示例（如 `FROM user_events` 把下划线当
    库表分隔符），模型主动取回这份技能时会被整条拒发。锁全部内置技能零命中。
    """
    from backend.modules.mind.execution import outbound_guard

    for meta in skill_loader.list_skills():
        name = meta["name"]
        skill = skill_loader.load_skill(name) or {}
        texts = [("body", skill.get("system_prompt") or ""),
                 ("desc", skill.get("description") or "")]
        for ref in skill.get("refs") or []:
            content = skill_loader.read_skill_ref(name, ref["file"])
            assert content, f"{name} ref {ref['key']} 读不到"
            texts.append((f"ref:{ref['key']}", content))
        for part, content in texts:
            hits = outbound_guard.find_sensitive_hits(content)
            assert not hits, f"{name} {part} 命中出站守卫 {hits}，主动取回会被拒发"
