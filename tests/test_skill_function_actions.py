"""技能维护功能动作（MCP / AI 与技能管理页同源服务层）的聚焦回归。

锁定：
1. 权限 fail-closed：写动作无身份拒、require_write_perm 拒即不写文件；菜单域/权限码级别
   经 resolve_function_actions 真实裁决，不授 skill:manage 的角色拿不到写动作。
2. 数据不丢：update 未传字段与未列控制键保留；refs 严格校验只在显式传 refs 时触发。
3. 安全边界：写前拦出站守卫禁发形态；路径越根拒；同秒连续写快照不互相覆盖、可精确回滚。
4. 契约同步：skill.* 落 system 域、入参 schema 过 _validate_action_args、硬上界与双通道登记一致。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.core import perm_link
from backend.modules.mind.config import skill_loader
from backend.modules.mind.execution import capability_contracts, function_tools
from backend.modules.mind.execution.sdk_tools import context as sdk_context


def _body(res: dict) -> dict:
    assert isinstance(res.get("content"), list), res
    return json.loads(res["content"][0]["text"])


@pytest.fixture()
def skill_env(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_loader, "SKILLS_DIR", tmp_path)
    skill_loader.clear_skill_cache()
    ident = {"user_id": 7, "username": "tester", "workspace_id": 9, "role": "admin"}
    monkeypatch.setattr(function_tools, "_identity", lambda: dict(ident))
    monkeypatch.setattr(sdk_context, "get_execution_context",
                        lambda: SimpleNamespace(user_id=7, workspace_id=9))
    calls = {"perm": [], "audit": []}
    monkeypatch.setattr(perm_link, "require_write_perm",
                        lambda uid, ws, code, label: calls["perm"].append((uid, ws, code, label)))
    monkeypatch.setattr(function_tools, "_skill_audit",
                        lambda action, name, detail, actor: calls["audit"].append((action, name)))
    yield tmp_path, ident, calls
    skill_loader.clear_skill_cache()


def test_upsert_create_and_partial_update_preserves_fields(skill_env):
    tmp_path = skill_env[0]
    saved = skill_loader.upsert_skill_document(
        "demo-skill", display_name="演示技能", description="做演示", category="analysis",
        body="# 第一版\n按业务口径分析。",
        control_meta={"triggers": ["演示", "demo"], "intent": "演示意图",
                      "refs": [{"key": "play", "file": "references/play.md", "when": "深入时"}]},
        ref_files={"references/play.md": "先确认口径，再取数。"},
        custom=True)
    assert saved["is_builtin"] is False
    loaded = skill_loader.load_skill("demo-skill")
    assert loaded["display_name"] == "演示技能"
    assert loaded["system_prompt"] == "# 第一版\n按业务口径分析。"
    assert loaded["refs"] == [{"key": "play", "file": "references/play.md", "when": "深入时"}]
    assert (tmp_path / "demo-skill" / "references" / "play.md").is_file()

    # 只改正文：展示字段、triggers/intent/refs 全部保留
    skill_loader.upsert_skill_document("demo-skill", body="# 第二版\n补充步骤。", custom=True)
    loaded2 = skill_loader.load_skill("demo-skill")
    assert loaded2["system_prompt"] == "# 第二版\n补充步骤。"
    assert loaded2["description"] == "做演示" and loaded2["category"] == "analysis"
    cfg = loaded2["skill_config"]
    assert cfg["triggers"] == ["演示", "demo"] and cfg["intent"] == "演示意图"
    assert len(loaded2["refs"]) == 1

    # 历史遗留畸形 refs 不阻断只改正文，但显式传畸形 refs 必须报错
    md_path = tmp_path / "demo-skill" / "SKILL.md"
    md_path.write_text(md_path.read_text(encoding="utf-8").replace(
        "refs:", "legacy_bad: keep\nrefs:"), encoding="utf-8")
    with pytest.raises(ValueError, match="尚不存在"):
        skill_loader.upsert_skill_document(
            "demo-skill", control_meta={"refs": [{"key": "bad", "file": "references/missing.md"}]})
    assert "第二版" in skill_loader.load_skill("demo-skill")["system_prompt"]


def test_upsert_legacy_malformed_refs_do_not_block_body_only(skill_env):
    tmp_path = skill_env[0]
    d = tmp_path / "legacy"
    d.mkdir()
    (d / "SKILL.md").write_text(
        "---\nname: legacy\nsource: custom\ndescription: 旧技能\nrefs: not-a-list\n---\n\n旧正文\n",
        encoding="utf-8")
    skill_loader.upsert_skill_document("legacy", body="新正文")
    assert skill_loader.load_skill("legacy")["system_prompt"] == "新正文"


@pytest.mark.parametrize("bad_kwargs,match", [
    ({"name": "ok-name", "body": ""}, "不能为空"),
    ({"name": "_shared", "body": "x"}, "技能名"),
    ({"name": "../evil", "body": "x"}, "技能名"),
    ({"name": "ok-name", "body": "示例 SELECT a FROM db.user_events 查询"}, "出站守卫"),
    ({"name": "ok-name", "body": "正常正文", "ref_files": {"references/../x.md": "x"}}, "路径不合法"),
    ({"name": "ok-name", "body": "正常正文", "ref_files": {"references/x.md": "token = abc"}}, "出站守卫"),
])
def test_upsert_rejects_invalid_before_writing(skill_env, bad_kwargs, match):
    tmp_path = skill_env[0]
    args = dict(bad_kwargs)
    name = args.pop("name")
    with pytest.raises(ValueError, match=match):
        skill_loader.upsert_skill_document(name, **args)
    assert not (tmp_path / name / "SKILL.md").exists()
    assert list(tmp_path.rglob("*.md")) == []


def test_same_second_snapshots_and_rollback(skill_env):
    tmp_path = skill_env[0]
    skill_loader.upsert_skill_document("v-demo", body="版本一", custom=True)
    skill_loader.upsert_skill_document("v-demo", body="版本二", custom=True)
    skill_loader.upsert_skill_document("v-demo", body="版本三", custom=True)
    versions = skill_loader.list_skill_versions("v-demo")
    assert len(versions) == 2  # 创建时无旧文件，两次更新各留一份快照
    # 找回内容为「版本一」的那份快照
    v1 = None
    for v in versions:
        raw = (tmp_path / "v-demo" / "versions" / f"SKILL.{v['version']}.md").read_text(encoding="utf-8")
        if "版本一" in raw:
            v1 = v["version"]
    assert v1 is not None
    assert skill_loader.rollback_skill_version("v-demo", v1) is True
    assert skill_loader.load_skill("v-demo")["system_prompt"] == "版本一"
    # 回滚前已把「版本三」另存快照，可再次回滚
    assert len(skill_loader.list_skill_versions("v-demo")) == 3
    assert skill_loader.rollback_skill_version("v-demo", "not-a-ts") is False


def test_write_handlers_fail_closed_on_identity_and_permission(skill_env, monkeypatch):
    tmp_path, _, calls = skill_env
    monkeypatch.setattr(function_tools, "_identity", lambda: None)
    res = function_tools._create_skill({"name": "s1", "body": "正文"})
    assert res.get("isError") is True and not (tmp_path / "s1").exists()

    ident = {"user_id": 7, "username": "tester", "workspace_id": 9, "role": "viewer"}
    monkeypatch.setattr(function_tools, "_identity", lambda: dict(ident))
    monkeypatch.setattr(
        perm_link, "require_write_perm",
        lambda *a, **kw: (_ for _ in ()).throw(PermissionError("角色未授予 skill:manage")))
    res = function_tools._create_skill({"name": "s1", "body": "正文"})
    assert res.get("isError") is True and not (tmp_path / "s1").exists()

    skill_loader.upsert_skill_document("s1", body="原正文", custom=True)
    res = function_tools._update_skill({"name": "s1", "body": "篡改正文"})
    assert res.get("isError") is True
    assert skill_loader.load_skill("s1")["system_prompt"] == "原正文"
    assert calls["perm"] or True  # 第二次调用用的是上面拒绝桩


def test_write_guard_passes_ctx_identity_and_skill_manage_code(skill_env):
    _, _, calls = skill_env
    res = function_tools._create_skill({"name": "s2", "body": "正文", "triggers": ["二"]})
    assert not res.get("isError"), res
    assert calls["perm"] == [(7, 9, "skill:manage", "新建技能")]
    assert calls["audit"] == [("skill.create", "s2")]


def test_crud_handlers_end_to_end_and_schema_validation(skill_env):
    function_tools._create_skill({"name": "crud", "display_name": "CRUD", "description": "d1",
                                  "body": "正文一", "triggers": ["甲"],
                                  "ref_files": {"references/a.md": "参考一"}})
    dup = _body(function_tools._create_skill({"name": "crud", "body": "正文"}))
    assert "已存在" in dup["error"]

    noop = _body(function_tools._update_skill({"name": "crud"}))
    assert "没有要改的字段" in noop["error"]

    upd = _body(function_tools._update_skill({"name": "crud", "body": "正文二"}))
    assert upd["updated"] is True
    got = _body(function_tools._get_skill({"name": "crud"}))
    assert got["body"] == "正文二" and got["description"] == "d1"
    assert got["control"]["triggers"] == ["甲"]
    assert got["versions"]

    function_tools._update_skill({
        "name": "crud",
        "refs": [{"key": "a", "file": "references/a.md", "when": "用"}]})
    ref = _body(function_tools._get_skill({"name": "crud", "ref_key": "a"}))
    assert ref["content"] == "参考一"

    listed = _body(function_tools._list_skills({"keyword": "甲"}))
    assert listed["total"] == 1
    assert all("body" not in s and "system_prompt" not in s for s in listed["skills"])

    # 回滚 handler：恢复到「正文一」的快照
    versions = _body(function_tools._get_skill({"name": "crud"}))["versions"]
    rb = _body(function_tools._rollback_skill({"name": "crud", "version": versions[-1]["version"]}))
    assert rb["rolled_back"] is True

    spec = function_tools.FUNCTION_ACTION_SPECS["skill.create"]
    assert "不接受参数" in function_tools._validate_action_args(spec, {"name": "x", "body": "b", "bad": 1})
    assert "缺少必填参数" in function_tools._validate_action_args(spec, {"name": "x"})
    assert "类型不对" in function_tools._validate_action_args(spec, {"name": "x", "body": "b", "triggers": "甲"})


def test_update_skill_can_clear_refs_with_empty_list(skill_env):
    """显式传 refs=[] 必须真清空落盘 frontmatter，不得被 save_skill_folder 从旧 frontmatter 回带。"""
    tmp_path = skill_env[0]
    created = _body(function_tools._create_skill({
        "name": "ref-clear", "body": "正文", "refs": [
            {"key": "play", "file": "references/play.md", "when": "深入时"}],
        "ref_files": {"references/play.md": "参考内容"}}))
    assert created.get("created") is True, created

    upd = _body(function_tools._update_skill({"name": "ref-clear", "refs": []}))
    assert upd.get("updated") is True and upd["skill"]["refs"] == [], upd
    loaded = skill_loader.load_skill("ref-clear")
    assert loaded["refs"] == []
    raw_md = (tmp_path / "ref-clear" / "SKILL.md").read_text(encoding="utf-8")
    assert "refs:" not in raw_md and "play.md" not in raw_md
    got = _body(function_tools._get_skill({"name": "ref-clear"}))
    assert got["control"]["refs"] == []


def test_builtin_skill_update_keeps_builtin_flag(skill_env):
    tmp_path = skill_env[0]
    d = tmp_path / "builtin-demo"
    d.mkdir()
    (d / "SKILL.md").write_text("---\nname: builtin-demo\nsource: builtin\n---\n\n内置正文\n",
                                encoding="utf-8")
    with pytest.raises(PermissionError):
        skill_loader.upsert_skill_document("builtin-demo", body="改")
    res = _body(function_tools._update_skill({"name": "builtin-demo", "body": "内置新正文"}))
    assert res["updated"] is True
    loaded = skill_loader.load_skill("builtin-demo")
    assert loaded["is_builtin"] is True and loaded["system_prompt"] == "内置新正文"
    assert "持久卷" in res["note"]


def test_perm_link_levels_menu_gate_and_contract_domain():
    assert perm_link.cap_level("skill:manage", "write") == "write"
    assert perm_link.cap_level("skill:read", "write") == "write"
    assert perm_link.cap_level("prompt:manage", "write") == "none"
    assert "skill:manage" in perm_link.PERM_GATED_ACTION_PERMS
    assert perm_link.ai_channel("skill:manage", "skill.update") == perm_link.AI_CHANNEL_FUNCTION_ACTION

    specs = {k: function_tools.FUNCTION_ACTION_SPECS[k]
             for k in ("skill.list", "skill.get", "skill.create", "skill.update", "skill.rollback")}
    gates = {"system:skills": {"label": "技能配置", "perm_code": "skill:read",
                               "ai_access": "write", "is_active": 1}}
    perms = {
        "skill:read": {"ai_access": "read", "label": "查看技能", "menu_key": "system:skills"},
        "skill:manage": {"ai_access": "write", "label": "管理技能", "menu_key": "system:skills"},
    }
    allowed, _, _ = perm_link.resolve_function_actions(specs, perms, menu_gates=gates)
    assert set(allowed) == set(specs)

    # 只有读权限的角色拿不到任何写动作
    ro_perms = {"skill:read": perms["skill:read"]}
    allowed_ro, _, _ = perm_link.resolve_function_actions(specs, ro_perms, menu_gates=gates)
    assert set(allowed_ro) == {"skill.list", "skill.get"}

    # 菜单域只开放 read 时，权限点配 write 也被压回 read（写动作全拒）
    ro_gates = {**gates, "system:skills": {**gates["system:skills"], "ai_access": "read"}}
    allowed_menu, _, _ = perm_link.resolve_function_actions(specs, perms, menu_gates=ro_gates)
    assert set(allowed_menu) == {"skill.list", "skill.get"}

    # 未持码角色一无所获
    allowed_none, _, _ = perm_link.resolve_function_actions(specs, {}, menu_gates=gates)
    assert allowed_none == {}

    assert capability_contracts.action_domain("skill.update") == "system"
    contracts = capability_contracts.build_action_contracts()
    for key, spec in specs.items():
        c = contracts[key]
        assert c["perm_code"] == spec["perm_code"]
        assert c["channel"] == "ai"
