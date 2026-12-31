"""多语言管理 API（/api/i18n-admin）。

HTTP 层权限由 `api_permission` 中间件按 `i18n:read` / `i18n:manage` 的「METHOD path」精确条目裁决；
本层只负责身份注入（JWT → get_current_user）、参数校验与把服务层可读错误映射为明确状态码：
- 400：入参不合法（空列表、超 100 条、domain 非法、术语字段为空等）；
- 404：术语条目不存在；
- 503：术语表读取失败（fail-loud，不静默回退硬编码术语）；
- 502：AI 起草模型调用失败 / 返回非预期内容（不自动落库、不伪造翻译）。
保存的逐条原域权限失败不抛 HTTP 错，而是放进 `results[].ok=False` 逐条回报（部分成功保留）。
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from backend.common.auth import get_current_user
from backend.modules.viz.services import i18n_management_service as svc

logger = logging.getLogger(__name__)
router = APIRouter()


def _handle_errors(exc: Exception):
    if isinstance(exc, svc.GlossaryUnavailableError):
        logger.warning("[i18n-admin] 术语表不可用: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, RuntimeError):
        logger.warning("[i18n-admin] AI 起草失败: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.exception("[i18n-admin] 未预期错误")
    raise HTTPException(status_code=500, detail="多语言管理服务处理失败，请稍后重试或查看服务端日志") from exc


@router.get("/overview")
def get_overview(user: dict = Depends(get_current_user)):
    try:
        return svc.get_overview(user)
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)


@router.get("/items")
def list_items(
    domain: str = Query("all"),
    search: str = Query(""),
    only_missing: bool = Query(False),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    user: dict = Depends(get_current_user),
):
    try:
        return svc.list_items(user, domain=domain, search=search,
                              only_missing=only_missing, page=page, size=size)
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)


@router.get("/export")
def export_csv(
    domain: str = Query("all"),
    search: str = Query(""),
    only_missing: bool = Query(False),
    user: dict = Depends(get_current_user),
):
    try:
        text = svc.export_csv(user, domain=domain, search=search, only_missing=only_missing)
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)
        raise  # unreachable, satisfy type checker
    return Response(
        content=text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="i18n_translations.csv"'},
    )


@router.put("/batch-save")
def batch_save(body: dict, user: dict = Depends(get_current_user)):
    try:
        entries = body.get("items") if isinstance(body, dict) else None
        if entries is None and isinstance(body, dict):
            entries = body.get("entries")
        return svc.batch_save_translations(user, entries)
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)


@router.post("/import")
def import_csv(body: dict, user: dict = Depends(get_current_user)):
    try:
        csv_text = body.get("csv_text") if isinstance(body, dict) else None
        return svc.import_csv(user, csv_text)
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)


@router.post("/ai-draft")
def ai_draft(body: dict, user: dict = Depends(get_current_user)):
    try:
        keys = body.get("keys") if isinstance(body, dict) else None
        model_id = body.get("model_id") if isinstance(body, dict) else None
        if model_id is not None:
            model_id = int(model_id)
        return svc.ai_draft(user, keys, model_id=model_id)
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)


@router.get("/glossary")
def list_glossary(
    active_only: bool = Query(False),
    search: str = Query(""),
    user: dict = Depends(get_current_user),
):
    try:
        items = svc.list_glossary(active_only=active_only, search=search)
        return {"total": len(items), "items": items}
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)


@router.post("/glossary")
def create_glossary(body: dict, user: dict = Depends(get_current_user)):
    try:
        item = svc.create_glossary(body)
        return {"success": True, "item": item}
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)


@router.put("/glossary/{glossary_id}")
def update_glossary(glossary_id: int, body: dict, user: dict = Depends(get_current_user)):
    try:
        ok = svc.update_glossary(glossary_id, body)
        if not ok:
            raise HTTPException(status_code=404, detail="术语条目不存在")
        return {"success": True}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)


@router.delete("/glossary/{glossary_id}")
def delete_glossary(glossary_id: int, user: dict = Depends(get_current_user)):
    try:
        ok = svc.delete_glossary(glossary_id)
        if not ok:
            raise HTTPException(status_code=404, detail="术语条目不存在")
        return {"success": True}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        _handle_errors(exc)
