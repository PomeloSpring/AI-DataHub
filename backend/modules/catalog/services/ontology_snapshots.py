"""本体「发布前快照」：留底 + 列表 + 回滚（回滚只落草案，不直写生效内容）。

为什么单独一个模块：`ontology_service.py` 已 6000+ 行，快照是**独立职责**（发布留底 /
保留策略 / 回滚），与 canonical 编解码、级联派生没有耦合。

口径（对应 `docker/mysql/ontology_model_snapshots_migration.sql`）：

* 快照内容 = **发布前生效版正文**（不是草案）：回滚要回到「上一次还是好的」那一份。
* `base_fingerprint` = 发布前生效版的 `_doc_fingerprint`，与最近一份快照相同时**不插重复行**
  （二次发布幂等，不吃满保留额度）。
* 每模型保留最近 ``KEEP`` 份，写入后按 id 倒序清理。
* **留底失败 = 发布失败**（`SnapshotError` 向上抛，publish_draft 不吞）：没有留底的发布等于
  把安全网拆了还报成功（no-silent-degradation）。
* **回滚 = 以快照内容落新草案**（`save_draft_only`），走同一条「审阅 → 发布」链；
  回滚必然相对当前生效版「丢东西」，所以**不能用 strict**（strict 会把每次回滚都拒死），
  改为把风险随回执带出（``warnings`` / ``destructive``），让人在审阅面板看见会丢什么再决定发布。
* `kind='system'` 模型可留快照（refresh 脚本发布也会留底），但**不允许回滚**：系统能力本体由
  `system_ontology_catalog.py` 声明目录 + `refresh_system_ontology.py` 维护，回滚草案会被下次
  刷新覆盖 —— 给了入口就是骗人（与 patch_object / merge_object_scalars 同口径）。
"""
from __future__ import annotations

import json
import logging

from backend.common.db.metadata_db import get_metadata_conn

logger = logging.getLogger(__name__)

#: 每模型保留的快照份数（超出按 id 倒序清理最旧的）
KEEP = 20

_TABLE = "adh_ontology_model_snapshots"


class SnapshotError(RuntimeError):
    """快照留底失败 —— 必须让发布失败，不允许静默跳过。"""


def _doc_fingerprint(json_content: str) -> str:
    """与 ``ontology_service._doc_fingerprint`` 同算法（md5 hex）。

    故意不 import ontology_service：它在模块顶层就拉起整套依赖，而本模块被
    ``publish_draft`` 延迟导入（避免与 ontology_service 循环），同算法在此处显式复制一份
    并由用例锁定两者一致。
    """
    import hashlib

    return hashlib.md5(str(json_content or "").encode("utf-8")).hexdigest()


def _object_count(json_content: str) -> int:
    try:
        doc = json.loads(json_content or "{}")
    except ValueError:
        return 0
    if not isinstance(doc, dict):
        return 0
    return len([o for o in (doc.get("objects") or []) if isinstance(o, dict)])


def create_snapshot(model_id: int, json_content: str, *, created_by: str = "") -> dict:
    """发布前留底：写入发布前生效版正文 + 指纹，并裁剪到最近 ``KEEP`` 份。

    返回 ``{"snapshot_id", "deduped", "base_fingerprint", "object_count", "kept"}``。
    ``deduped=True`` 表示最近一份快照的指纹与本次相同，未新增行（幂等）。

    失败抛 ``SnapshotError``：调用方（publish_draft）不得吞掉。
    """
    model_id = int(model_id)
    content = str(json_content or "")
    fp = _doc_fingerprint(content)
    try:
        with get_metadata_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT id, base_fingerprint FROM {_TABLE} WHERE model_id=%s "
                    "ORDER BY id DESC LIMIT 1", (model_id,))
                last = cur.fetchone() or {}
                if str(last.get("base_fingerprint") or "") == fp:
                    # 生效版与上一次留底完全一致（例：发布失败后重试、或回滚后原样再发）
                    # → 不插重复行，否则 20 份额度会被同一份内容吃光。
                    return {"snapshot_id": int(last.get("id") or 0), "deduped": True,
                            "base_fingerprint": fp, "object_count": _object_count(content),
                            "kept": _count(cur, model_id)}
                cur.execute(
                    f"INSERT INTO {_TABLE} (model_id, base_fingerprint, object_count, "
                    "json_content, created_by) VALUES (%s,%s,%s,%s,%s)",
                    (model_id, fp, _object_count(content), content, str(created_by or "")))
                snapshot_id = int(cur.lastrowid or 0)
                # 保留最近 KEEP 份：先取第 KEEP+1 份的 id 作水位，一次 DELETE 清掉更旧的
                cur.execute(
                    f"SELECT id FROM {_TABLE} WHERE model_id=%s ORDER BY id DESC "
                    "LIMIT 1 OFFSET %s", (model_id, int(KEEP)))
                edge = cur.fetchone()
                if edge:
                    cur.execute(f"DELETE FROM {_TABLE} WHERE model_id=%s AND id<=%s",
                                (model_id, int(edge["id"])))
                kept = _count(cur, model_id)
            conn.commit()
    except SnapshotError:
        raise
    except Exception as e:  # noqa: BLE001 — 留底失败必须显式暴露
        raise SnapshotError(
            f"发布前快照写入失败（model_id={model_id}），发布已阻断：{e}。"
            "请先确认 docker/mysql/ontology_model_snapshots_migration.sql "
            "已在目标库应用") from e
    logger.info("[ontology-snapshot] model=%s snapshot=%s fp=%s kept=%s by=%s",
                model_id, snapshot_id, fp, kept, created_by)
    return {"snapshot_id": snapshot_id, "deduped": False, "base_fingerprint": fp,
            "object_count": _object_count(content), "kept": kept}


def _count(cur, model_id: int) -> int:
    cur.execute(f"SELECT COUNT(*) AS c FROM {_TABLE} WHERE model_id=%s", (model_id,))
    row = cur.fetchone() or {}
    return int(row.get("c") or 0)


def list_snapshots(model_id: int) -> list[dict]:
    """快照清单（**不回正文**：正文可达百 KB，列表只给人判「该回哪一份」）。

    每项：``id / base_fingerprint / object_count / size_bytes / created_by / created_at``。
    """
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, base_fingerprint, object_count, created_by, created_at, "
                f"OCTET_LENGTH(json_content) AS size_bytes FROM {_TABLE} "
                "WHERE model_id=%s ORDER BY id DESC LIMIT %s", (int(model_id), int(KEEP)))
            rows = cur.fetchall() or []
    return [{
        "id": int(r.get("id") or 0),
        "base_fingerprint": str(r.get("base_fingerprint") or ""),
        "object_count": int(r.get("object_count") or 0),
        "size_bytes": int(r.get("size_bytes") or 0),
        "created_by": str(r.get("created_by") or ""),
        "created_at": str(r.get("created_at") or ""),
    } for r in rows]


def get_snapshot(model_id: int, snapshot_id: int) -> dict:
    """取单份快照（含正文）。快照不属于该模型 = ``ValueError``（不泄露别模型的存在性）。"""
    with get_metadata_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, model_id, base_fingerprint, object_count, json_content, "
                f"created_by, created_at FROM {_TABLE} WHERE id=%s AND model_id=%s",
                (int(snapshot_id), int(model_id)))
            row = cur.fetchone()
    if not row:
        raise ValueError(f"快照不存在或不属于本模型: {snapshot_id}")
    return {
        "id": int(row.get("id") or 0),
        "model_id": int(row.get("model_id") or 0),
        "base_fingerprint": str(row.get("base_fingerprint") or ""),
        "object_count": int(row.get("object_count") or 0),
        "json_content": str(row.get("json_content") or ""),
        "created_by": str(row.get("created_by") or ""),
        "created_at": str(row.get("created_at") or ""),
    }


def rollback_to_draft(model_id: int, snapshot_id: int, *, created_by: str = "") -> dict:
    """回滚 = 以快照内容**落新草案**（不直写生效内容、不级联），需再独立 publish 才生效。

    为什么不用 ``strict=True``：回滚相对当前生效版必然是「丢东西」（把快照之后新增的对象/
    属性/关系去掉），strict 会把每一次回滚都拒死。改为 ``strict=False`` + 把风险随回执带出
    （``warnings`` / ``destructive``），由审阅面板让人看见会丢什么再决定发布。

    ``kind='system'`` 直接拒（见模块 docstring）；已归档模型由 ``save_draft_only`` 拒。
    """
    from backend.modules.catalog.services import ontology_service

    snap = get_snapshot(model_id, snapshot_id)
    model = ontology_service.get_model(int(model_id))
    if not model:
        raise ValueError("模型不存在")
    if str(model.get("kind") or "") == "system":
        raise ValueError(
            "系统能力本体由声明目录维护（system_ontology_catalog.py + "
            "refresh_system_ontology.py），快照回滚会被下次刷新覆盖；"
            "请改声明目录后重跑刷新脚本")
    saved = ontology_service.save_draft_only(
        int(model_id), snap["json_content"], created_by=str(created_by or ""), strict=False)
    logger.info("[ontology-snapshot] rollback model=%s snapshot=%s by=%s",
                model_id, snapshot_id, created_by)
    return {
        "mode": "rollback_to_draft",
        "model_id": int(model_id),
        "snapshot_id": snap["id"],
        "snapshot_base_fingerprint": snap["base_fingerprint"],
        "snapshot_created_at": snap["created_at"],
        "draft_pending": True,
        "warnings": list(saved.get("validation_warnings") or []),
        "destructive": bool(saved.get("destructive")),
        "note": ("已把快照内容写入草案（**未生效**）：回滚会相对当前生效版移除快照之后新增的"
                 "对象/属性/关系，请先在「变更对比」审阅，确认后再发布（publish）"),
    }
