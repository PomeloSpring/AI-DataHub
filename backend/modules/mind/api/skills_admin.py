"""Skills Admin API — 以 Qoder 规范「文件夹 + SKILL.md」管理技能.

数据来源(全部本地文件夹, 唯一事实源):
- 系统内置:backend/modules/mind/config/skills/{name}/(随仓库发布,只读展示)
- 自定义:  通过本 API 创建,落盘为 config/skills/{name}/SKILL.md(frontmatter source: custom)

旧版“adh_skills 表覆盖文件”已退役(无建表迁移/无写入/会静默遮蔽文件修改),
本 API 不再读写该表;残留数据由启动对账 `warn_legacy_db_skills()` 显式告警。

供前端 Skills 独立菜单与 AS-BOT「按名勾选绑定技能」使用:
- GET    /admin/skills           列表(含 is_builtin,不含正文)
- GET    /admin/skills/{name}    详情(含正文与 SKILL.md 原文)
- POST   /admin/skills           新建自定义技能(写 SKILL.md 文件夹)
- PUT    /admin/skills/{name}    更新自定义技能
- DELETE /admin/skills/{name}    删除自定义技能(内置拒绝)
- POST   /admin/skills/import-zip 上传 zip 包导入整个技能目录(SKILL.md + references/)
"""

import logging

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from backend.modules.mind.config import skill_loader

logger = logging.getLogger(__name__)
router = APIRouter()


class SkillUpsert(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    display_name: str = ""
    description: str = ""
    category: str = "custom"
    system_prompt: str = ""  # 即 SKILL.md 正文


def _brief(skill: dict) -> dict:
    return {
        "name": skill.get("name"),
        "display_name": skill.get("display_name") or skill.get("name"),
        "description": skill.get("description") or "",
        "category": skill.get("category") or "",
        "source_type": skill.get("source_type") or "system",
        "is_builtin": bool(skill.get("is_builtin", skill.get("source_type") == "system")),
        "format": skill.get("format") or "",
    }


@router.get("/admin/skills")
def list_admin_skills(category: str = Query("")):
    """列出全部技能(系统内置 + 自定义),供 Skills 菜单与 AS-BOT 绑定下拉."""
    try:
        skills = skill_loader.list_skills(category=category or None)
        items = [_brief(s) for s in skills]
        # 内置优先、再按名称排序
        items.sort(key=lambda s: (not s["is_builtin"], s["name"] or ""))
        return items
    except Exception as e:  # noqa: BLE001
        logger.error("List admin skills failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/admin/skills/{name}")
def get_admin_skill(name: str):
    skill = skill_loader.load_skill(name)
    if not skill:
        raise HTTPException(status_code=404, detail=f"技能 '{name}' 不存在")
    out = _brief(skill)
    out["system_prompt"] = skill.get("system_prompt") or ""
    out["markdown"] = skill_loader.read_skill_markdown(name) or ""
    return out


@router.post("/admin/skills")
def create_admin_skill(req: SkillUpsert):
    if not skill_loader.is_valid_skill_name(req.name):
        raise HTTPException(status_code=400, detail="技能名仅允许字母/数字/下划线/连字符")
    if skill_loader.skill_exists(req.name):
        raise HTTPException(status_code=400, detail=f"技能 '{req.name}' 已存在")
    try:
        skill_loader.save_skill_folder(
            req.name, display_name=req.display_name, description=req.description,
            category=req.category, body=req.system_prompt, custom=True,
        )
        return {"name": req.name, "success": True}
    except Exception as e:  # noqa: BLE001
        logger.error("Create skill failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


def _read_zip_upload(file: UploadFile) -> tuple[bytes, str]:
    """分块读 zip 上传体, 超上限立即拒（不把大文件整份吸进内存再判）。"""
    limit = skill_loader.MAX_SKILL_ZIP_BYTES
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = file.file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413,
                                detail=f"技能包不能超过 {limit // 1048576}MB，请剔除无关文件后再传")
        chunks.append(chunk)
    return b"".join(chunks), (file.filename or "")


@router.post("/admin/skills/import-zip")
def import_admin_skill_zip(file: UploadFile = File(...), overwrite: bool = Query(False)):
    """上传 zip 导入整个技能目录（`<技能名>/SKILL.md` + `references/`，支持一次多个）。

    与表单新建走同一条落盘链（`skill_loader` 是唯一写入口），只是入口形态换成目录：
    装载控制键（intent / requires_any / triggers / refs）与参考剧本只在文件层存在，
    表单写不了 —— 没这个入口就只能提交进仓库或手工拷目录（运维旁路，不是产品能力）。
    校验不通过 → 400 逐条原因（不部分成功、不静默丢文件）；导入的技能一律标 `source: custom`。
    """
    data, filename = _read_zip_upload(file)
    default_name = filename[:-4] if filename.lower().endswith(".zip") else filename
    try:
        result = skill_loader.import_skill_zip(data, overwrite=overwrite, default_name=default_name)
    except skill_loader.SkillImportError as e:
        logger.warning("Import skill zip rejected (%s): %s", filename, e)
        raise HTTPException(status_code=400, detail=str(e)) from None
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error("Import skill zip failed (%s): %s", filename, e)
        raise HTTPException(status_code=500, detail=f"导入失败：{e}") from None
    if not result.get("imported"):
        raise HTTPException(status_code=400, detail="包里没有找到可导入的技能（需 <技能名>/SKILL.md 形态）")
    return result


@router.put("/admin/skills/{name}")
def update_admin_skill(name: str, req: SkillUpsert):
    skill = skill_loader.load_skill(name)
    if not skill:
        raise HTTPException(status_code=404, detail=f"技能 '{name}' 不存在")
    if skill.get("is_builtin"):
        raise HTTPException(status_code=400, detail="系统内置技能不可直接编辑,请复制为自定义后修改")
    try:
        skill_loader.save_skill_folder(
            name, display_name=req.display_name, description=req.description,
            category=req.category, body=req.system_prompt, custom=True,
        )
        return {"name": name, "success": True}
    except Exception as e:  # noqa: BLE001
        logger.error("Update skill failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/admin/skills/{name}")
def delete_admin_skill(name: str):
    try:
        deleted = skill_loader.delete_skill_folder(name)
    except PermissionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not deleted:
        raise HTTPException(status_code=404, detail=f"技能 '{name}' 不存在")
    return {"name": name, "success": True}


@router.get("/admin/skills/{name}/versions")
def list_skill_versions_api(name: str):
    """技能版本历史(SKILL.md 快照, 新→旧)。版本管理唯一入口在 Skills 管理。"""
    return {"versions": skill_loader.list_skill_versions(name)}


@router.post("/admin/skills/{name}/rollback")
def rollback_skill_api(name: str, req: dict):
    """回滚到指定快照(当前版会先自动快照)。仅自定义技能文件夹有版本。"""
    version = str(req.get("version") or "")
    if not skill_loader.rollback_skill_version(name, version):
        raise HTTPException(status_code=404, detail="版本不存在或技能不可回滚")
    return {"name": name, "rolled_back_to": version, "success": True}
