"""技能 zip 导入回归：整目录（SKILL.md + references/）能搬进来，且"传上去不生效"的形态一律拒收。

背景（缺陷成因）：管理页表单只能写 SKILL.md 一份，而装载控制键（intent / requires_any /
triggers / refs）与参考剧本只存在于文件层 —— 没有导入入口时，跨环境复用技能只能提交进仓库
或手工拷目录（运维旁路）。本文件锁定导入接口的四条纪律：
  1. 落盘面 = loader 可读面（SKILL.md + references/ + refs 声明的路径），其余逐条写明忽略原因，
     不静默丢（no-silent-degradation）；
  2. 传上去也不会生效的包必须拒收：空正文（load_skills 直接跳过）、refs 声明缺文件
     （提示词 advertise 了取不回的剧本）、内置同名覆盖；
  3. 原子性：任一包不合格就整包拒绝，不留"三个技能里前两个已落盘"的半态；
  4. 解包安全：路径穿越 / 符号链接 / 条目数与体积上限一律硬拒。
"""
import io
import json
import stat
import zipfile

import pytest
from fastapi import HTTPException

from backend.modules.mind.api import skills_admin
from backend.modules.mind.config import skill_loader

SKILL_MD = """---
name: demo-skill
display_name: 演示技能
description: 用于回归的示例技能
category: analysis
intent: 演示域
requires_any:
- run_semantic_query
refs:
- key: playbook
  file: references/playbook.md
  when: 需要核对口径时
---

正文：按此提示词执行分析。
"""

#: 不带 refs 的变体: 用于只关心结构/冲突判定的用例（带 refs 的包缺参考剧本会被拒收）。
SKILL_MD_NO_REFS = """---
name: demo-skill
display_name: 演示技能
description: 用于回归的示例技能
category: analysis
---

正文：按此提示词执行分析。
"""


@pytest.fixture(autouse=True)
def _clean_cache():
    skill_loader.clear_skill_cache()
    yield
    skill_loader.clear_skill_cache()


@pytest.fixture
def skills_dir(tmp_path, monkeypatch):
    """SKILLS_DIR 指向临时目录；预置一个"内置"技能用于同名覆盖判定。"""
    root = tmp_path / "skills"
    (root / "builtin-skill").mkdir(parents=True)
    (root / "builtin-skill" / "SKILL.md").write_text(
        "---\nname: builtin-skill\ndisplay_name: 内置\ncategory: analysis\n---\n\n正文\n",
        encoding="utf-8")
    monkeypatch.setattr(skill_loader, "SKILLS_DIR", root)
    return root


def make_zip(entries: dict) -> bytes:
    """entries: {归档内路径: 文本} → zip 字节。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in entries.items():
            z.writestr(name, text)
    return buf.getvalue()


def make_zip_with_info(infos) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for info, payload in infos:
            z.writestr(info, payload)
    return buf.getvalue()


# ── 1. 三种包形态都能解析 ──────────────────────────────────────────

def test_single_top_level_dir_imports_skill_folder(skills_dir):
    """形态 B（最常见）：`<技能名>/SKILL.md` + `references/`，整目录原样落盘。"""
    data = make_zip({"demo-skill/SKILL.md": SKILL_MD,
                     "demo-skill/references/playbook.md": "# 剧本\n\n口径说明。"})
    out = skill_loader.import_skill_zip(data, default_name="whatever.zip")

    assert [i["name"] for i in out["imported"]] == ["demo-skill"]
    md = (skills_dir / "demo-skill" / "SKILL.md").read_text(encoding="utf-8")
    assert "requires_any" in md and "run_semantic_query" in md   # 装载控制键随包进来
    assert "source: custom" in md                                 # 导入一律标自定义
    assert (skills_dir / "demo-skill" / "references" / "playbook.md").is_file()

    # 导入结果必须能被 loader 与取回通道原样消费
    loaded = skill_loader.load_skill("demo-skill")
    assert [r["key"] for r in loaded["refs"]] == ["playbook"]
    assert "口径说明" in skill_loader.read_skill_ref("demo-skill", "references/playbook.md")
    assert "demo-skill" in [s["name"] for s in skill_loader.list_skills()]


def test_root_level_skill_md_uses_zip_name(skills_dir):
    """形态 A：根级 SKILL.md → 技能名取 zip 文件名。"""
    out = skill_loader.import_skill_zip(make_zip({"SKILL.md": SKILL_MD,
                                                 "references/playbook.md": "# 剧本\n"}),
                                        default_name="from-root.zip")
    assert [i["name"] for i in out["imported"]] == ["from-root"]
    assert (skills_dir / "from-root" / "SKILL.md").is_file()


def test_root_level_skill_md_without_name_is_rejected(skills_dir):
    with pytest.raises(skill_loader.SkillImportError) as exc:
        skill_loader.import_skill_zip(make_zip({"SKILL.md": SKILL_MD}), default_name="")
    assert "无法确定技能名" in str(exc.value)


def test_multiple_skill_dirs_import_in_batch(skills_dir):
    """形态 C：一次搬一套技能。"""
    data = make_zip({"skill-a/SKILL.md": SKILL_MD_NO_REFS.replace("demo-skill", "skill-a"),
                     "skill-b/SKILL.md": SKILL_MD_NO_REFS.replace("demo-skill", "skill-b")})
    out = skill_loader.import_skill_zip(data, default_name="bundle.zip")
    assert sorted(i["name"] for i in out["imported"]) == ["skill-a", "skill-b"]


# ── 2. 落盘面与忽略清单（不静默丢） ────────────────────────────────

def test_files_outside_loader_readable_face_are_ignored_with_reason(skills_dir):
    data = make_zip({"demo-skill/SKILL.md": SKILL_MD,
                     "demo-skill/references/playbook.md": "# 剧本\n",
                     "demo-skill/scripts/run.py": "print(1)",
                     "demo-skill/versions/SKILL.20260101-000000.md": "---\nname: x\n---\n\n旧版\n"})
    out = skill_loader.import_skill_zip(data, default_name="x.zip")

    ignored = {g["file"]: g["reason"] for g in out["ignored"]}
    assert any(f.endswith("scripts/run.py") for f in ignored), ignored
    assert any(f.startswith("demo-skill/versions/") for f in ignored), ignored
    assert not (skills_dir / "demo-skill" / "scripts").exists()
    assert not (skills_dir / "demo-skill" / "versions").exists()


def test_undeclared_reference_file_lands_with_visible_note(skills_dir):
    """references/ 里未被 refs 声明的文件：保留资产但必须提醒"模型取不回"。"""
    data = make_zip({"demo-skill/SKILL.md": SKILL_MD,
                     "demo-skill/references/playbook.md": "# 剧本\n",
                     "demo-skill/references/extra.md": "# 额外\n"})
    out = skill_loader.import_skill_zip(data, default_name="x.zip")
    assert (skills_dir / "demo-skill" / "references" / "extra.md").is_file()
    assert any("未写进 frontmatter refs" in n for n in out["imported"][0]["notes"])


# ── 3. 传上去也不生效的包必须拒收 ──────────────────────────────────

def test_empty_body_is_rejected(skills_dir):
    """空正文的技能会被 as_bots.load_skills 静默跳过 —— 拒收而不是落一个假技能。"""
    data = make_zip({"demo-skill/SKILL.md": "---\nname: demo-skill\ncategory: custom\n---\n\n"})
    with pytest.raises(skill_loader.SkillImportError) as exc:
        skill_loader.import_skill_zip(data, default_name="x.zip")
    assert "正文为空" in str(exc.value)
    assert not (skills_dir / "demo-skill").exists()


def test_declared_ref_missing_in_package_is_rejected(skills_dir):
    data = make_zip({"demo-skill/SKILL.md": SKILL_MD})   # refs 声明了 references/playbook.md
    with pytest.raises(skill_loader.SkillImportError) as exc:
        skill_loader.import_skill_zip(data, default_name="x.zip")
    assert "包里没这个文件" in str(exc.value)


def test_builtin_skill_cannot_be_overwritten(skills_dir):
    data = make_zip({"builtin-skill/SKILL.md": "---\nname: builtin-skill\ncategory: analysis\n---\n\n改\n"})
    for overwrite in (False, True):
        with pytest.raises(skill_loader.SkillImportError) as exc:
            skill_loader.import_skill_zip(data, overwrite=overwrite, default_name="x.zip")
        assert "系统内置技能" in str(exc.value)


def test_existing_custom_skill_requires_overwrite_and_snapshots(skills_dir):
    first = make_zip({"demo-skill/SKILL.md": SKILL_MD,
                      "demo-skill/references/playbook.md": "# 第一版\n"})
    skill_loader.import_skill_zip(first, default_name="x.zip")

    second = make_zip({"demo-skill/SKILL.md": SKILL_MD.replace("正文：按此提示词执行分析。", "正文：第二版。"),
                       "demo-skill/references/playbook.md": "# 第二版\n"})
    with pytest.raises(skill_loader.SkillImportError) as exc:
        skill_loader.import_skill_zip(second, default_name="x.zip")
    assert "已存在" in str(exc.value)

    out = skill_loader.import_skill_zip(second, overwrite=True, default_name="x.zip")
    assert out["imported"][0]["overwritten"] is True
    assert "正文：第二版。" in (skills_dir / "demo-skill" / "SKILL.md").read_text(encoding="utf-8")
    # 覆盖前自动快照 → 版本历史仍回得去
    assert skill_loader.list_skill_versions("demo-skill")


def test_duplicate_skill_names_in_one_package_rejected(skills_dir):
    data = make_zip({"demo-skill/SKILL.md": SKILL_MD_NO_REFS,
                     "demo skill/SKILL.md": SKILL_MD_NO_REFS})   # 归一后同名
    with pytest.raises(skill_loader.SkillImportError) as exc:
        skill_loader.import_skill_zip(data, default_name="x.zip")
    assert "重名技能" in str(exc.value)


def test_partial_failure_writes_nothing(skills_dir):
    """原子性：坏包让整包拒绝，好包也不许先落盘。"""
    data = make_zip({"good-skill/SKILL.md": SKILL_MD.replace("demo-skill", "good-skill"),
                     "bad-skill/SKILL.md": "---\nname: bad-skill\n---\n\n"})
    with pytest.raises(skill_loader.SkillImportError):
        skill_loader.import_skill_zip(data, default_name="x.zip")
    assert not (skills_dir / "good-skill").exists()


# ── 4. 解包安全 ───────────────────────────────────────────────────

def test_path_traversal_entry_rejects_whole_package(skills_dir, tmp_path):
    data = make_zip({"demo-skill/SKILL.md": SKILL_MD, "../escaped.md": "x"})
    with pytest.raises(skill_loader.SkillImportError) as exc:
        skill_loader.import_skill_zip(data, default_name="x.zip")
    assert "非法路径" in str(exc.value)
    assert not (skills_dir.parent / "escaped.md").exists()
    assert not (skills_dir / "demo-skill").exists()


def test_symlink_entry_rejected(skills_dir):
    info = zipfile.ZipInfo("demo-skill/SKILL.md")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.raises(skill_loader.SkillImportError) as exc:
        skill_loader.import_skill_zip(make_zip_with_info([(info, "../../etc/passwd")]),
                                      default_name="x.zip")
    assert "符号链接" in str(exc.value)


def test_entry_count_limit_rejected(skills_dir, monkeypatch):
    monkeypatch.setattr(skill_loader, "_MAX_ZIP_ENTRIES", 1)
    data = make_zip({"demo-skill/SKILL.md": SKILL_MD, "demo-skill/references/a.md": "x"})
    with pytest.raises(skill_loader.SkillImportError) as exc:
        skill_loader.import_skill_zip(data, default_name="x.zip")
    assert "文件过多" in str(exc.value)


def test_not_a_zip_rejected(skills_dir):
    with pytest.raises(skill_loader.SkillImportError) as exc:
        skill_loader.import_skill_zip(b"plain text, not a zip", default_name="x.zip")
    assert "不是合法的 zip 包" in str(exc.value)


def test_macos_noise_files_are_skipped(skills_dir):
    data = make_zip({"__MACOSX/._demo-skill": "x",
                     "demo-skill/.DS_Store": "x",
                     "demo-skill/SKILL.md": SKILL_MD_NO_REFS})
    out = skill_loader.import_skill_zip(data, default_name="x.zip")
    assert [i["name"] for i in out["imported"]] == ["demo-skill"]
    assert not any(".DS_Store" in g["file"] or "__MACOSX" in g["file"] for g in out["ignored"])


# ── 5. API 层接线（端点与 handler 同一条链） ──────────────────────

def _upload(data: bytes, filename: str = "demo-skill.zip"):
    """造一个最小 UploadFile（端点只读 file.file / file.filename）。"""
    from starlette.datastructures import Headers, UploadFile
    headers = Headers({"content-disposition": f'form-data; name="file"; filename="{filename}"'})
    return UploadFile(file=io.BytesIO(data), filename=filename, headers=headers)


def test_api_endpoint_imports_and_returns_result(skills_dir):
    data = make_zip({"demo-skill/SKILL.md": SKILL_MD,
                     "demo-skill/references/playbook.md": "# 剧本\n"})
    out = skills_admin.import_admin_skill_zip(file=_upload(data), overwrite=False)
    assert out["success"] is True
    assert out["imported"][0]["name"] == "demo-skill"
    assert json.dumps(out, ensure_ascii=False)   # 响应体可序列化（前端直接渲染）


def test_api_endpoint_surfaces_reject_reason_as_400(skills_dir):
    data = make_zip({"builtin-skill/SKILL.md": "---\nname: builtin-skill\n---\n\n改\n"})
    with pytest.raises(HTTPException) as exc:
        skills_admin.import_admin_skill_zip(file=_upload(data), overwrite=False)
    assert exc.value.status_code == 400
    assert "系统内置技能" in str(exc.value.detail)


def test_api_endpoint_rejects_oversized_body(skills_dir, monkeypatch):
    monkeypatch.setattr(skill_loader, "MAX_SKILL_ZIP_BYTES", 16)
    with pytest.raises(HTTPException) as exc:
        skills_admin._read_zip_upload(_upload(b"x" * 4096))
    assert exc.value.status_code == 413
