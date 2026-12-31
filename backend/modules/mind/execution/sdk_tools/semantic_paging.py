"""语义查询统一游标分页算法（服务端私有模块，非工具、不进 `TOOL_SERVER_TOOLS`）。

调用方只给业务 `intent` 与可选唯一业务键维度名 `page_by`，**模型不手写游标/limit/order**：
- 单页 `limit` 夹在 `1..SEMANTIC_BATCH_MAX_ROWS(2000)`（默认 `SEMANTIC_BATCH_DEFAULT_ROWS=1000`）；
- `page_by` 确定时（显式传入或 `dimensions` 唯一一列自动推断）固定 `order=[{"by": page_by, "desc": False}]`
  并在第 2 页起追加 `{"dim": page_by, "op": "gt", "value": last_key}`；
- 第 1 页即可判一页未满时无需 `page_by`；确认需要第 2 页仍无 `page_by` 时抛
  `BATCH_PAGE_BY_REQUIRED`，绝不拿非唯一列猜游标；
- 任一页 `gate_truncated` / 行数不完整 / 游标未严格递增立即显式抛错，绝不把残页当全量。

沙箱 SDK `adh_semantic.iter_semantic_pages` 用纯 stdlib 实现同构薄生成器，两处行为由同一份
测试用例向量锁一致。
"""
from __future__ import annotations

import copy
from typing import Any, Awaitable, Callable, Optional

from backend.semantics.batch_limits import (
    SEMANTIC_BATCH_DEFAULT_ROWS,
    SEMANTIC_BATCH_MAX_ROWS,
)

DEFAULT_EXPORT_MAX_PAGES = 200


class SemanticPagingError(Exception):
    def __init__(self, message: str, *, error_code: str = "PAGE_INCOMPLETE",
                 payload: Optional[dict] = None):
        super().__init__(message)
        self.error_code = error_code
        self.payload = payload or {}


class PageByRequiredError(SemanticPagingError):
    def __init__(self, message: str, *, payload: Optional[dict] = None):
        super().__init__(message, error_code="BATCH_PAGE_BY_REQUIRED", payload=payload)


def clamp_page_size(page_size: Any) -> int:
    try:
        n = int(page_size if page_size is not None else SEMANTIC_BATCH_DEFAULT_ROWS)
    except (TypeError, ValueError):
        n = SEMANTIC_BATCH_DEFAULT_ROWS
    if isinstance(page_size, bool):
        n = SEMANTIC_BATCH_DEFAULT_ROWS
    return max(1, min(n, SEMANTIC_BATCH_MAX_ROWS))


def resolve_page_by(intent: dict, page_by: Optional[str] = None) -> Optional[str]:
    explicit = str(page_by or "").strip()
    if explicit:
        return explicit
    dims: list[str] = []
    for d in (intent.get("dimensions") or []):
        s = str(d or "").strip()
        if s and s not in dims:
            dims.append(s)
    if len(dims) == 1:
        return dims[0]
    return None


def build_page_intent(
    intent: dict,
    page_by: Optional[str],
    last_key: Any,
    page_size: int,
    *,
    remaining: Optional[int] = None,
) -> dict:
    """生成单页 intent（纯函数）：写 limit/order/游标 gt，模型无需关心分页参数。"""
    eff_limit = clamp_page_size(page_size)
    if remaining is not None:
        eff_limit = max(1, min(eff_limit, int(remaining)))
    page = copy.deepcopy(dict(intent or {}))
    base_filters = [copy.deepcopy(f) for f in (intent.get("filters") or []) if isinstance(f, dict)]
    if page_by:
        dims = [str(d) for d in (page.get("dimensions") or [])]
        if page_by not in dims:
            dims.append(page_by)
        page["dimensions"] = dims
        page["order"] = [{"by": page_by, "desc": False}]
        if last_key is not None:
            base_filters.append({"dim": page_by, "op": "gt", "value": last_key})
    if base_filters or "filters" in page:
        page["filters"] = base_filters
    page["limit"] = eff_limit
    return page


def _cursor_value(records: list[dict], columns: list[str], page_intent: dict, page_by: str) -> Any:
    last = records[-1]
    if isinstance(last, dict):
        if page_by in last:
            return last[page_by]
        short = page_by.split(".")[-1]
        for k in last:
            if str(k).split(".")[-1] == short:
                return last[k]
    # 兜底按 dimensions 位置找列名（跨对象/别名投影时）
    dims = page_intent.get("dimensions") or []
    try:
        idx = list(dims).index(page_by)
        if columns and 0 <= idx < len(columns) and isinstance(last, dict):
            return last.get(columns[idx])
    except ValueError:
        pass
    return None


async def aiter_semantic_page_batches(
    fetch_page: Callable[[dict], Awaitable[dict]],
    intent: dict,
    page_by: Optional[str] = None,
    page_size: int = SEMANTIC_BATCH_DEFAULT_ROWS,
    max_pages: int = DEFAULT_EXPORT_MAX_PAGES,
    *,
    max_rows: Optional[int] = None,
):
    """异步分页生成器：逐页 yield `{rows, page_index, page_limit, may_be_limited, raw}`。

    `fetch_page` 为 async 回调 `await fetch_page(page_intent) -> core_result_dict`。
    `max_rows` 为可选目标最大行数（达目标即停，由调用方判断 `max_rows` 是否截断了全量）。
    页数/行数预算不足以拉全时抛 `SemanticPagingError`，绝不把半量冒充全量。
    """
    size = clamp_page_size(page_size)
    page_limit_count = max(1, int(max_pages or DEFAULT_EXPORT_MAX_PAGES))
    pb = resolve_page_by(intent, page_by)
    last_key: Any = None
    prev_key: Any = None
    total_rows = 0
    fetched_pages = 0

    for page_idx in range(page_limit_count):
        remaining = None if max_rows is None else (int(max_rows) - total_rows)
        if remaining is not None and remaining <= 0:
            return
        page_intent = build_page_intent(intent, pb, last_key, size, remaining=remaining)
        eff_limit = int(page_intent["limit"])
        res = await fetch_page(page_intent)
        fetched_pages += 1

        if (not isinstance(res, dict)) or res.get("ok") is False or (
                res.get("error") and res.get("row_count") is None) or res.get("needs_probe"):
            msg = str((res or {}).get("error") if isinstance(res, dict) else "") or "分页查询失败"
            code = str((res or {}).get("error_code") or "") if isinstance(res, dict) else ""
            raise SemanticPagingError(msg, error_code=code or "INTERNAL_EXECUTION_ERROR",
                                      payload=res if isinstance(res, dict) else {})
        if isinstance(res, dict) and res.get("unresolved"):
            raise SemanticPagingError("本次语义查询存在未解析字段，已拒绝导出/拉取",
                                      error_code="UNRESOLVED_FIELD_NAME", payload=res)

        records = list(res.get("rows") or [])
        columns = list(res.get("columns") or [])
        row_count = res.get("row_count")
        if res.get("gate_truncated") or (
                row_count is not None and len(records) < int(row_count)):
            raise SemanticPagingError(
                f"分页第 {page_idx + 1} 页数据不完整（返回 {len(records)} 行，本批命中 "
                f"{row_count} 行，gate_truncated={bool(res.get('gate_truncated'))}），已拒绝继续",
                error_code="PAGE_INCOMPLETE", payload=res)

        total_rows += len(records)
        out_may_be_limited = bool(res.get("may_be_limited")) or (
            row_count is not None and int(row_count) >= eff_limit)
        yield {
            "rows": records,
            "page_index": page_idx,
            "page_limit": eff_limit,
            "may_be_limited": out_may_be_limited,
            "raw": res,
        }

        if max_rows is not None and total_rows >= int(max_rows):
            return
        # 本页未满且未被 limit 卡住 → 游标已耗尽
        page_full = bool(res.get("may_be_limited")) or (
            row_count is not None and int(row_count) >= eff_limit)
        if not page_full and len(records) < eff_limit:
            return
        if not records:
            # 空页但未给全量信号：fail-loud，避免静默死循环或漏数
            raise SemanticPagingError("分页返回空页但行数未收敛，已停止",
                                      error_code="PAGE_INCOMPLETE", payload=res)
        if not pb:
            raise PageByRequiredError(
                f"结果超过单批 {eff_limit} 行且 dimensions 不唯一，请给 page_by 指定一个"
                "唯一业务键维度名（如账号编码），不要自己改 limit/offset 或切时间窗。")

        cur_val = _cursor_value(records, columns, page_intent, pb)
        if cur_val is None or (prev_key is not None and not _strictly_greater(cur_val, prev_key)):
            raise PageByRequiredError(
                f"游标列「{pb}」末行值为空或未严格递增，无法安全翻页：请确认 page_by 是"
                "唯一业务键维度名（不要用手拼 offset/时间切片分页）。")
        prev_key = cur_val
        last_key = cur_val

    raise SemanticPagingError(
        f"分页页数超过上限 {page_limit_count} 仍未拉完，未按全量交付",
        error_code="BATCH_MAX_PAGES_EXCEEDED",
        payload={"pages_fetched": fetched_pages, "rows_fetched": total_rows},
    )


def _strictly_greater(cur: Any, prev: Any) -> bool:
    try:
        return bool(cur > prev)
    except TypeError:
        try:
            return str(cur) > str(prev)
        except Exception:  # noqa: BLE001
            return False
