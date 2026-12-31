"""export_query_file — Chat 专用的「治理取数 → 会话工作区文件落盘」工具（多格式）。

为什么存在（用户 2026-12-30 拍板）：
平台是多数据源架构，跨源联邦查询无法覆盖所有形状（`execute_federated` 只盲拉前 N 行，
`RemoteHttpConnector` 直接拒跨源 SQL）。跨源/大数据量分析的正解是**两段分离**：
1. 取数只走平台自身治理入口（SQL 经 `semantics.execute.execute_sql` →
   `execute_query_with_permission` 敏感基线/RLS/RBAC/审计/并发闸门；语义经
   `run_semantic_query` 同一链路的定源/binding 校验/planner 护栏/七闸门），结果按 `format`
   落成文件（`parquet` / `csv` / `xlsx` / `jsonl` / `json`）写到会话工作区 `data/`，并同步 OSS 会话目录；
2. 沙箱（断网、无凭据）里的 Python/DuckDB/pandas **只加工已落盘的本地文件**，
   不承担任何取数职责。

**格式选择权交给 skills（用户口径 2026-12-30）**：
工具与 schema 只提供多格式能力，不替业务场景拍死格式。`data-analysis` / `pro-analysis`
技能指定「分析加工优先 `parquet`（列存性能）」，交付类技能指定「用户下载明细用 `xlsx`/`csv`」。
`format` 未传时：若 `file_name` 带受支持后缀则按后缀推断，否则默认 `parquet`；`file_name`
后缀与显式 `format` 冲突时在**执行查询之前**显式报错（绝不写出「名叫 .csv 实为 parquet」的文件）。

硬约束（对应 no-silent-degradation 与 security-guardrails）：
- **绝不把截断子集当全量**：本工具不走工具层 200 行预览截断。导出前显式预算 `max_rows`
  （默认 20 万行，env `ADH_EXPORT_MAX_ROWS`；xlsx 另受 Excel 单表 1,048,575 数据行上限约束）
  与文件体积预算（默认 256MB，env `ADH_EXPORT_MAX_FILE_MB`）；超预算直接**拒绝且不产文件**，
  提示按时间窗/业务键区间分批导出。SQL 未写外层 LIMIT 时补 `LIMIT max_rows+1` 用于探测溢出
  （命中即判超预算、不写文件）；语义链遇到平台闸门行数截断（返回行数 < 源侧 row_count）同样显式报错不写文件。
- **授权不自开旁路**：`sql` 分支要求当前 AS-BOT `policy.allowed` 含 `execute_sql` 且本轮
  模式未 `deny_tools` 禁掉 SQL（严谨/探索档拒绝 sql 入参、提示改用 intent_json）；
  `intent_json` 分支要求 `run_semantic_query` 已授权。
- **审批不重跑**：SOLO 审批闸门返回 approved 时 SQL 已被审批链路执行过一次（结果截断到
  `sql_approval.MAX_RESULT_ROWS` 落 CSV），本工具只把该 CSV 转成目标格式文件并如实标注截断与
  字符串类型事实，绝不二次下发 SQL；pending/expired/rejected 一律显式返回未生成文件。
- **先只 Chat 开放**：外部 MCP 网关（`ctx.extra["external_mcp"]`）与非会话工作区 runtime
  一律显式拒绝；同时本工具名**不进** `external_mcp/server.py` 的 `GATEWAY_TOOLS`（双保险）。
- **出站守卫友好**：预览行用与 `columns` 平行的二维数组 `preview_rows`（不拼 dict 键名，
  避免业务列名 `ip`/`host`/`port` 撞 `_KEY_RE` 完整键名正则）；绝不回传生成 SQL /
  datasource_id / 物理表名 / 原始报错栈。
"""
from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Optional

from backend.modules.mind.execution.sdk_tools.catalog_tools import _text
from backend.semantics.batch_limits import (
    SEMANTIC_BATCH_DEFAULT_ROWS,
    SEMANTIC_BATCH_MAX_ROWS,
)
from backend.semantics.contract import SemanticError, classify_exec_failure

logger = logging.getLogger(__name__)

EXECUTE_SQL_TOOL = "mcp__datahub_query__execute_sql"
RUN_SEMANTIC_TOOL = "mcp__datahub_semantic__run_semantic_query"
TOOL_NAME = "export_query_file"

DEFAULT_MAX_EXPORT_ROWS = 200_000
DEFAULT_MAX_FILE_MB = 256
DEFAULT_EXPORT_TIMEOUT_SEC = 120
PREVIEW_ROWS = 10

# Excel 单工作表最大行数 1,048,576（含表头 1 行）；模块级常量便于窄测 monkeypatch
_XLSX_MAX_DATA_ROWS = 1_048_575
XLSX_SHEET_NAME = "data"

_FORMATS = ("parquet", "csv", "xlsx", "jsonl", "json")
_EXT_TO_FORMAT = {f".{fmt}": fmt for fmt in _FORMATS}

# 语义单批 SQL limit 上限与默认页大小（唯一真源 backend/semantics/batch_limits.py）
_SEMANTIC_MAX_LIMIT = SEMANTIC_BATCH_MAX_ROWS
_EXPORT_PAGE_SIZE = SEMANTIC_BATCH_DEFAULT_ROWS

ANNOTATED_SITE_EXPORT = Annotated[
    Optional[str],
    "Target site by its business name or code (e.g. '中国' / 'cn') from the session "
    "'数据源拓扑' context. Resolved server-side within your authorized sources. "
    "Never pass a numeric datasource id.",
]

EXPORT_TOOL_SPEC = {
    "name": TOOL_NAME,
    "description": (
        "Fetch data through the platform's governed query path and write the FULL fetched "
        "result (NOT truncated to the 200-row chat preview) as a file into the session "
        "workspace under 'data/' (mounted as /workspace/data/... in the sandbox) and mirror "
        "it to OSS session storage. Supported 'format' values: 'parquet' (columnar, best for "
        "analytical scripts/DuckDB), 'csv' (UTF-8 with BOM), 'xlsx' (Excel, single sheet 'data', "
        "max 1,048,575 data rows), 'jsonl' (one JSON object per line, UTF-8), 'json' (JSON array "
        "of objects, UTF-8). To convert an already-written workspace file between these formats "
        "without re-querying the source, use convert_workspace_file. "
        "Choose 'format' according to your active skill's rule (analysis skills prefer "
        "'parquet' for performance; deliverable/download tasks use 'xlsx' or 'csv'). "
        "If 'format' is omitted it is inferred from 'file_name' extension (else 'parquet'); "
        "a mismatch between 'file_name' extension and explicit 'format' is rejected BEFORE querying. "
        "Use it for cross-source / cross-site joins or large datasets: export ONE source/site "
        "per call, then process local files in the offline sandbox with Python + DuckDB/pandas "
        "via bash (the sandbox has NO network and must NEVER fetch data itself). For files "
        "delivered to the user as downloads, also emit the ```artifact block with type 'excel' "
        "(for xlsx) or 'csv' and path 'data/<file>' per the report-delivery skill contract. "
        "Exactly ONE of 'sql' (read-only SELECT/WITH) or 'intent_json' (declarative semantic "
        "intent JSON object/string, SQL fields inside intent are rejected) is required. "
        "You must also hold the matching underlying tool permission (execute_sql for 'sql', "
        "run_semantic_query for 'intent_json'). "
        "For 'intent_json', the tool AUTOMATICALLY keyset-paginates to fetch the complete result "
        f"(per-page SQL limit <= {SEMANTIC_BATCH_MAX_ROWS}, default {SEMANTIC_BATCH_DEFAULT_ROWS}; "
        "you NEVER write cursor/gt/offset/time-slice paging parameters yourself). If the result "
        "may exceed one page and 'dimensions' has more than one column, pass 'page_by' with a UNIQUE "
        "business key dimension name (single-dimension queries auto-infer it). "
        "An explicit intent.limit in 'intent_json' means your TARGET maximum total rows for this "
        "export (1..max_rows), NOT a per-page SQL LIMIT. "
        "Limits are NEVER silently truncated: if the source exceeds 'max_rows' budget, needs a "
        "'page_by' key, has unresolved fields, or semantic gate output is incomplete, NO file is "
        "written ('file_written': false). Always check file_written, format, row_count, warnings "
        "and may_be_limited. "
        "Available in Chat sessions only (not external MCP)."
    ),
    "schema": {
        "sql": Annotated[Optional[str], "Read-only SELECT/WITH SQL to export (mutually exclusive with intent_json). Omit outer LIMIT or keep it <= max_rows; outer LIMIT is respected and reported via source_limit/may_be_limited."],
        "intent_json": Annotated[Optional[str | dict], f"Declarative semantic intent JSON object or string {{object, metrics[], dimensions[], filters[], order[], limit?, time_window?, time_start?, time_end?, ...}}; never contains SQL or datasource_id (use site/datasource). Auto-paginated in pages of <= {SEMANTIC_BATCH_MAX_ROWS} rows; explicit intent.limit (1..max_rows) is treated as total target rows. Mutually exclusive with sql."],
        "page_by": Annotated[Optional[str], "Unique business key dimension name for automatic cursor pagination when intent_json result exceeds one page and dimensions has >1 column (single-dimension auto-infers). Business name only, never a cursor value you compute."],
        "strict_complete": Annotated[Optional[bool], "Require complete result (default true): any incomplete page, gate truncation or unresolved field aborts without writing a partial file."],
        "format": Annotated[Optional[str], "File format: 'parquet' | 'csv' | 'xlsx' | 'jsonl' | 'json'. Follow your active skill's format rule (analysis: 'parquet' preferred; user download deliverable: 'xlsx' or 'csv'). Omitted = inferred from file_name suffix, else 'parquet'."],
        "site": ANNOTATED_SITE_EXPORT,
        "datasource": Annotated[Optional[str], "Target datasource by business name (from list_datasources / 数据源拓扑); resolved within your authorized sources. Never a numeric id."],
        "file_name": Annotated[Optional[str], "Optional target file name under data/ (e.g. 'cn_orders' or 'cn_orders.parquet' / 'report.xlsx'); suffix must match format if both given. Rejects path separators and '..'. Default: generated unique name."],
        "overwrite": Annotated[Optional[bool], "Whether to overwrite an existing same-name file (default false; prefer a new name or bump version)."],
        "max_rows": Annotated[Optional[int], f"Optional per-call row budget override (default {DEFAULT_MAX_EXPORT_ROWS}, server ceiling). Exceeding budget fails explicitly WITHOUT writing a partial file."],
    },
}


def _max_export_rows_cap() -> int:
    try:
        return max(1000, int(os.getenv("ADH_EXPORT_MAX_ROWS", str(DEFAULT_MAX_EXPORT_ROWS))))
    except (TypeError, ValueError):
        return DEFAULT_MAX_EXPORT_ROWS


def _max_file_bytes() -> int:
    try:
        mb = int(os.getenv("ADH_EXPORT_MAX_FILE_MB", str(DEFAULT_MAX_FILE_MB)))
    except (TypeError, ValueError):
        mb = DEFAULT_MAX_FILE_MB
    return max(1, mb) * 1024 * 1024


def _export_timeout_sec() -> int:
    try:
        sec = int(os.getenv("ADH_EXPORT_TIMEOUT_SEC", str(DEFAULT_EXPORT_TIMEOUT_SEC)))
    except (TypeError, ValueError):
        sec = DEFAULT_EXPORT_TIMEOUT_SEC
    return min(max(sec, 10), 300)


def _safe_file_name(raw, fmt_arg, data_dir: Path) -> tuple[str, str, str | None]:
    """归一目标文件名与格式；返回 (filename, format, error_msg)。只落目标目录直接子文件。"""
    fmt_clean = str(fmt_arg or "").strip().lower()
    if fmt_clean and fmt_clean not in _FORMATS:
        return "", "", f"format 不支持 '{fmt_clean}'：可选 {', '.join(_FORMATS)}"

    name = str(raw or "").strip()
    if not name:
        fmt = fmt_clean or "parquet"
        name = f"export_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.{fmt}"
    else:
        if "/" in name or "\\" in name or ".." in name or "\x00" in name or name.startswith("."):
            return "", "", "file_name 非法：只允许纯文件名（不得含路径分隔符、'..' 或以点开头）"
        if any(ord(ch) < 32 for ch in name):
            return "", "", "file_name 含控制字符"
        suffix = Path(name).suffix.lower()
        ext_fmt = _EXT_TO_FORMAT.get(suffix)
        if ext_fmt:
            if fmt_clean and fmt_clean != ext_fmt:
                return "", "", (f"file_name 后缀 {suffix} 与 format='{fmt_clean}' 不一致：请传 format='{ext_fmt}' "
                                "或修改 file_name 后缀，避免扩展名与文件内容不符")
            fmt = fmt_clean or ext_fmt
        elif "." in name:
            return "", "", f"file_name 后缀 {suffix} 不受支持：支持 .parquet / .csv / .xlsx / .jsonl / .json，或不写后缀由 format 决定"
        else:
            fmt = fmt_clean or "parquet"
            name = f"{name}.{fmt}"

    if len(name.encode("utf-8")) > 180:
        return "", "", "file_name 过长（字节上限 180）"
    target = (data_dir / name).resolve()
    if target.parent != data_dir.resolve() or target.name != name:
        return "", "", "file_name 解析越出目标目录"
    return name, fmt, None


def _chown_like_workspace(path: Path, ws_dir: Path) -> None:
    """平台（常为 root）写盘而沙箱降权到 65534 读：属主对齐 workspace 目录，权限给足只读/穿越。"""
    try:
        st = os.stat(ws_dir)
        if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
            try:
                os.chown(path, st.st_uid, st.st_gid)
            except OSError as exc:
                logger.warning("[query_file_export] chown 失败（保留 0755/0644 权限供沙箱读取）: %s", exc)
        os.chmod(path, 0o755 if path.is_dir() else 0o644)
    except OSError as exc:
        logger.warning("[query_file_export] 设置文件权限失败: %s", exc)


def _dedup_names(names: list) -> tuple[list[str], bool]:
    seen: dict[str, int] = {}
    out: list[str] = []
    changed = False
    for raw in names:
        base = str(raw or "col")
        if base not in seen:
            seen[base] = 0
            out.append(base)
            continue
        changed = True
        idx = seen[base] + 1
        cand = f"{base}__{idx}"
        while cand in seen:
            idx += 1
            cand = f"{base}__{idx}"
        seen[base] = idx
        seen[cand] = 0
        out.append(cand)
    return out, changed


def _csv_cell(v):
    if v is None:
        return ""
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(v, ensure_ascii=False, default=str)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def _json_cell(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (list, tuple)):
        return [_json_cell(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _json_cell(val) for k, val in v.items()}
    return str(v)


def _xlsx_cell(v):
    if v is None or isinstance(v, (bool, int, float, str, datetime, date)):
        return v
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(_json_cell(v), ensure_ascii=False)
    return str(v)


def _write_export_file(rows_positional: list, columns: list, ws_dir: Path, file_name: str | None,
                       fmt_arg: str | None, overwrite: bool,
                       extra_warnings: list[str], target_dir: Optional[Path] = None
                       ) -> tuple[dict | None, str | None]:
    """按目标格式原子写文件并回读核对行数；超文件预算/校验不符则清理临时文件并显式报错。

    `target_dir` 默认 None 落会话工作区 `data/`；转换工具可指定工作区内其它子目录（如 `uploads/`）。
    返回 (payload_fragment, error_msg)：失败时不留半文件、不覆盖既有文件。
    """
    ws_root = Path(ws_dir).resolve()
    data_dir = Path(target_dir).resolve() if target_dir is not None else (ws_root / "data")
    if data_dir == ws_root or ws_root not in data_dir.parents:
        return None, "目标目录必须是会话工作区内的子目录"
    data_dir.mkdir(parents=True, exist_ok=True)
    name, fmt, name_err = _safe_file_name(file_name, fmt_arg, data_dir)
    if name_err:
        return None, name_err
    rel_dir = data_dir.relative_to(ws_root).as_posix()
    rel_path = f"{rel_dir}/{name}"
    if not columns:
        return None, "未提供任何列，无法构造输出文件"
    if fmt == "xlsx" and len(rows_positional) > _XLSX_MAX_DATA_ROWS:
        return None, (f"导出 {len(rows_positional)} 行超过 Excel 单表数据行上限 {_XLSX_MAX_DATA_ROWS} 行，未生成 xlsx；"
                      "请分批导出，或改用 format='parquet' / 'csv'。")

    target = data_dir / name
    if target.is_symlink():
        return None, "目标文件是符号链接，拒绝写入"
    if target.exists() and not overwrite:
        return None, f"文件 {rel_path} 已存在：请换一个目标文件名，或显式传 overwrite=true 覆盖"
    resolved_target = target.resolve()
    if resolved_target.parent != data_dir.resolve():
        return None, f"目标路径越出目标目录（{rel_dir}）"

    cols, deduped = _dedup_names(columns)
    warnings = list(extra_warnings or [])
    if deduped:
        warnings.append("源结果存在重复列名，已按 col__1 规则无损消歧（护栏 §8）。")
    # tmp 以目标扩展名结尾（openpyxl/pandas 等按扩展名或文件对象写入），os.replace 原子切换不产半文件
    tmp = data_dir / f".tmp-{uuid.uuid4().hex[:10]}-{name}"
    n_expected = len(rows_positional)
    try:
        if fmt == "parquet":
            import pyarrow as pa
            import pyarrow.parquet as pq
            if rows_positional:
                table = pa.Table.from_pydict(
                    {c: [r[i] if i < len(r) else None for r in rows_positional] for i, c in enumerate(cols)})
            else:
                # 空结果列类型若标为 null，DuckDB 无法推断业务类型：统一用 string 空数组便于后续 CAST
                table = pa.table({c: pa.array([], type=pa.string()) for c in cols})
            # version="2.4" 限定逻辑类型集（不用 pyarrow 25 默认 2.6 的纳秒时间戳等扩展类型），
            # data_page_version 默认 '1.0'：已实测沙箱 pyarrow 15 / DuckDB 1.1 可直接读。
            pq.write_table(table, tmp, version="2.4", compression="snappy")
            n_actual = int(pq.read_metadata(tmp).num_rows)
        elif fmt == "csv":
            with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(cols)
                for r in rows_positional:
                    writer.writerow([_csv_cell(v) for v in r])
            with tmp.open("r", encoding="utf-8-sig", newline="") as fh:
                n_actual = sum(1 for _ in csv.reader(fh)) - 1
        elif fmt == "jsonl":
            with tmp.open("w", encoding="utf-8") as fh:
                for r in rows_positional:
                    obj = {c: _json_cell(r[i] if i < len(r) else None) for i, c in enumerate(cols)}
                    fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
            with tmp.open("r", encoding="utf-8") as fh:
                n_actual = sum(1 for line in fh if line.strip())
        elif fmt == "json":
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(
                    [{c: _json_cell(r[i] if i < len(r) else None) for i, c in enumerate(cols)}
                     for r in rows_positional],
                    fh, ensure_ascii=False)
            with tmp.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            n_actual = len(loaded) if isinstance(loaded, list) else -1
        elif fmt == "xlsx":
            from openpyxl import Workbook, load_workbook
            wb = Workbook(write_only=True)
            ws = wb.create_sheet(title=XLSX_SHEET_NAME)
            ws.append(cols)
            for r in rows_positional:
                ws.append([_xlsx_cell(r[i] if i < len(r) else None) for i, c in enumerate(cols)])
            wb.save(tmp)
            wb.close()
            wb_check = load_workbook(tmp, read_only=True)
            try:
                ws_check = wb_check[XLSX_SHEET_NAME]
                n_actual = sum(1 for _ in ws_check.iter_rows(min_row=2, values_only=True))
            finally:
                wb_check.close()
        else:  # pragma: no cover — _safe_file_name 已拦截
            return None, f"不支持的导出格式：{fmt}"

        if n_actual != n_expected:
            raise RuntimeError(f"{fmt} 回读行数核对不一致（写 {n_expected} / 读 {n_actual}）")

        size_bytes = int(tmp.stat().st_size)
        cap_bytes = _max_file_bytes()
        if size_bytes > cap_bytes:
            tmp.unlink(missing_ok=True)
            return None, (f"导出文件体积 {size_bytes / 1024 / 1024:.1f}MB 超过单文件预算 "
                          f"{cap_bytes // 1024 // 1024}MB（env ADH_EXPORT_MAX_FILE_MB 可调），未保留文件；"
                          "请减少投影列、换 parquet 列存格式或按时间窗/业务键分批导出。")
        os.replace(tmp, target)
        _chown_like_workspace(data_dir, ws_root)
        _chown_like_workspace(target, ws_root)
        preview = [[_json_cell(v) for v in list(r)] for r in rows_positional[:PREVIEW_ROWS]]
        fragment = {
            "file_written": True,
            "format": fmt,
            "path": rel_path,
            "sandbox_path": f"/workspace/{rel_path}",
            "row_count": n_expected,
            "written_rows": n_expected,
            "size_bytes": size_bytes,
            "columns": cols,
            "preview_rows": preview,
            "preview_note": f"preview_rows 为前 {len(preview)} 行二维数组（列序同 columns），仅供核对形状，完整数据在导出文件 {rel_path}（{fmt}）中。",
            "warnings": warnings,
        }
        if fmt == "csv":
            fragment["encoding"] = "utf-8-sig"
        elif fmt in ("json", "jsonl"):
            fragment["encoding"] = "utf-8"
        elif fmt == "xlsx":
            fragment["sheet_name"] = XLSX_SHEET_NAME
        return fragment, None
    except Exception as exc:  # noqa: BLE001 — 写盘异常不外泄内部路径/栈，清理临时文件后显式报错
        tmp.unlink(missing_ok=True)
        logger.error("[query_file_export] 写 %s 文件失败: %s", fmt, exc)
        return None, f"{fmt} 文件写入失败（{type(exc).__name__}），未保留不完整文件；请检查列类型或联系管理员查看服务端日志"


def _sync_oss(ws_dir: Path, user_id: int, session_key: str, rel_path: str) -> dict:
    """把新导出的文件同步到 OSS 会话目录并按同步清单逐文件核验（不假报已上云）。"""
    from backend.modules.mind.execution import session_cloud

    root = ws_dir.parent
    try:
        if not session_cloud.sync_available():
            return {"synced_to_oss": False,
                    "note": "对象存储（OSS）未配置，文件当前保存在会话工作区（沙箱 /workspace/data/ 可直接读取）；跨会话持久化需管理员配置 OSS。"}
        if not session_cloud.cloud_sync_enabled(user_id):
            return {"synced_to_oss": False,
                    "note": "当前用户关闭了会话产物自动上云，文件保留在本地会话工作区（沙箱可直接读取）。"}
        res = session_cloud.sync_session(root, user_id, session_key, reason="export_file")
        manifest = session_cloud.read_manifest(root)
        entry = manifest.get(rel_path) or {}
        local_size = (ws_dir / rel_path).stat().st_size
        confirmed = entry.get("size") == local_size
        skipped = int(res.get("skipped") or 0)
        note = str(res.get("note") or "")
        if confirmed and not note:
            note = "已同步到 OSS 会话产物目录（清单已核验该文件）"
        elif not confirmed and not note:
            note = "OSS 同步清单中未确认到该导出文件，本地文件可用但请勿声称已上 OSS。"
        return {
            "synced_to_oss": confirmed,
            "uploaded_files": int(res.get("uploaded") or 0),
            "skipped_files": skipped,
            "note": note,
        }
    except Exception as exc:  # noqa: BLE001 — 同步异常如实上报类型名（不回含 endpoint 的原始异常串），本地文件仍可用
        logger.error("[query_file_export] OSS 会话产物同步异常: %s", exc)
        return {"synced_to_oss": False,
                "note": f"OSS 同步未完成（{type(exc).__name__}，详见服务端日志）；本地会话工作区文件已生成且沙箱可读，请勿向用户声称已上 OSS。"}


def _check_runtime_and_policy(args: dict) -> tuple[dict | None, dict | None, object | None, str | None]:
    """校验 Chat 会话 runtime 与参数二选一；返回 (err_payload_or_None, clean_args, ctx, branch)。"""
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    extra = getattr(ctx, "extra", None) or {}
    if extra.get("external_mcp"):
        return {"error": "export_query_file 仅在 Chat 会话内开放，外部 MCP 通道不可调用。",
                "file_written": False}, None, ctx, None
    runtime = extra.get("secure_runtime")
    if runtime is None or not hasattr(runtime, "workspace") or not hasattr(runtime, "root"):
        return {"error": "当前执行环境不是会话工作区（Chat），无法落盘导出文件。",
                "file_written": False}, None, ctx, None
    ws_dir = Path(runtime.workspace).resolve()
    if ws_dir != Path(runtime.root).resolve() / "workspace" or not ws_dir.is_dir():
        return {"error": "会话工作区目录不可用，未执行导出。",
                "file_written": False}, None, ctx, None

    sql = str(args.get("sql") or "").strip()
    raw_intent = args.get("intent_json")
    has_intent = not (raw_intent is None or raw_intent == "" or raw_intent == {})
    if bool(sql) == has_intent:
        return {"error": "sql 与 intent_json 必须二选一：传 sql 走受治理只读 SQL 取数，或传 intent_json 走语义层取数（两个都给或都不给均不执行）。",
                "file_written": False}, None, ctx, None

    policy = getattr(runtime, "policy", None)
    allowed = set(getattr(policy, "allowed", None) or ())
    # 兼容测试替身只给裸名的情况：真实 policy.allowed 为全限定 mcp__... 名
    has_exec_sql = EXECUTE_SQL_TOOL in allowed or "execute_sql" in allowed
    has_semantic = RUN_SEMANTIC_TOOL in allowed or "run_semantic_query" in allowed

    if sql:
        from backend.modules.mind.execution import slash_commands
        mode = str(extra.get("chat_mode") or "").strip().lower()
        deny = slash_commands.deny_reason_for_tool(mode, "execute_sql")
        if deny:
            return {"error": deny,
                    "hint": "严谨/探索档下请改用 intent_json 语义导出，不要用本工具的 sql 参数绕开模式 SQL 禁令。",
                    "file_written": False}, None, ctx, None
        if not has_exec_sql:
            return {"error": "当前 AS-BOT 未授权 execute_sql 工具，不能通过导出工具代执行 SQL；可改用已授权的 intent_json 语义导出，或由管理员在 AS-BOT 工具授权中勾选 execute_sql。",
                    "file_written": False}, None, ctx, None
        if args.get("sites") or args.get("datasources"):
            return {"error": "export_query_file 不支持 sites/datasources 批量扇出：一次调用只导出一个源/站点到一个文件，跨源请分别调用后用沙箱脚本关联。",
                    "file_written": False}, None, ctx, None
        return None, args, ctx, "sql"

    if not has_semantic:
        return {"error": "当前 AS-BOT 未授权 run_semantic_query 工具，不能通过导出工具代跑语义查询。",
                "file_written": False}, None, ctx, None
    return None, args, ctx, "intent"


async def _export_via_sql(args: dict, ctx, ws_dir: Path, user_id: int, session_key: str,
                          max_rows: int) -> dict:
    from backend.core.query_executor import validate_sql
    from backend.core.sql_validator import add_limit
    from backend.modules.mind.execution.sdk_tools import query_tools as qt
    from backend.semantics.sql_guard import parse_query
    from sqlglot import exp

    sql = str(args.get("sql") or "").strip()
    ok, msg = validate_sql(sql, require_limit=False)
    if not ok:
        return _text({"error": f"SQL 校验失败: {msg}", "file_written": False}, is_error=True)

    declared_limit: int | None = None
    auto_limit = False
    try:
        tree = parse_query(sql)
        lim = tree.args.get("limit")
        if lim is not None:
            expr = lim.expression
            if not isinstance(expr, exp.Literal) or not expr.is_int:
                return _text({"error": "SQL 外层 LIMIT 必须为整数常量，不支持表达式 LIMIT 导出。",
                              "file_written": False}, is_error=True)
            declared_limit = int(expr.this)
            if declared_limit <= 0:
                return _text({"error": "SQL 外层 LIMIT 必须为正整数（导出空集请直接查 LIMIT 0 以外的条件，或去掉 LIMIT）。",
                              "file_written": False}, is_error=True)
    except Exception:
        # sqlglot 解析失败（方言特性）：交给 add_limit 的同口径回退；已显式写 LIMIT 则由下游治理校验兜底
        declared_limit = None

    if declared_limit is not None:
        if declared_limit > max_rows:
            return _text({
                "error": f"SQL 外层 LIMIT {declared_limit} 超过本次导出行数预算 {max_rows}。为避免把超限子集或超预算结果写盘，本次未执行、未生成文件。",
                "hint": "提高 max_rows（不超过服务端上限）或收窄时间窗/过滤条件、去掉不必要 LIMIT 后重试；超大结果建议按主键区间或时间窗分批导出为多个 Parquet 再用 DuckDB UNION ALL。",
                "source_limit": declared_limit, "max_rows": max_rows, "file_written": False,
            }, is_error=True)
        sql_final = sql
        effective_limit = declared_limit
    else:
        sql_final = add_limit(sql, default_limit=max_rows + 1)
        effective_limit = max_rows + 1
        auto_limit = True

    ok_lim, msg_lim = validate_sql(sql_final, require_limit=True)
    if not ok_lim:
        return _text({"error": f"护栏: {msg_lim}", "file_written": False}, is_error=True)

    # SOLO SQL 审批闸门（与 query_tools.execute_sql 同一函数、同一口径）。
    # approved 分支审批链路**已经执行过一次**并落 CSV：本工具只把 CSV 转成目标格式文件，绝不重跑 SQL。
    gate = await qt._sql_approval_gate(args, ctx, sql_final)
    if gate is not None:
        try:
            gate_payload = json.loads(gate["content"][0]["text"])
        except Exception:  # noqa: BLE001
            gate_payload = {"error": "SQL 审批闸门返回了不可解析的结果"}
        if gate.get("isError"):
            gate_payload["file_written"] = False
            return _text(gate_payload, is_error=True)
        if gate_payload.get("approved"):
            return await _export_from_approval_csv(gate_payload, ws_dir, user_id, session_key, args, max_rows)
        return _text({
            **gate_payload,
            "file_written": False,
            "export_note": "SQL 本次尚未执行完成（待审批/已过期/暂缓），未生成导出文件；不得向用户声称文件已生成。后续批次请改用 intent_json 或请用户切换自动审批档后再导出。",
        }, is_error=True)

    try:
        ds_id = qt._resolve_datasource_arg(args, ctx, qt._sql_table_hint(sql_final))
    except Exception as e:  # noqa: BLE001 — 业务名解析失败的可操作文案含候选名，与 execute_sql 同口径
        return _text({"error": str(e), "file_written": False}, is_error=True)
    from backend.modules.mind.execution.tool_policy import is_system_scope
    runtime = (getattr(ctx, "extra", None) or {}).get("secure_runtime")
    sys_scope = is_system_scope(getattr(runtime, "policy", None)) if runtime is not None else False
    if (ds_id is None or int(ds_id) == 0) and not sys_scope:
        return _text({"error": "未确定生效数据源：请用 site（站点业务名）或 datasource（数据源业务名）指定目标源，或先在会话中选定数据源（不接受 datasource_id 数值参数）。",
                      "file_written": False}, is_error=True)
    ds_id = int(ds_id or 0)

    guardrail_err = qt._huge_scan_guard(sql_final, ds_id)
    if guardrail_err:
        return _text({"error": guardrail_err, "file_written": False,
                      "hint": "为 large/huge 表加过滤谓词（时间范围/业务键），或改用 intent_json 语义导出。"}, is_error=True)

    from backend.semantics.execute import PolicyContext
    from backend.semantics.execute import execute_sql as governed_execute_sql

    try:
        result = await asyncio.to_thread(
            governed_execute_sql,
            sql_final,
            PolicyContext(
                user_id=int(ctx.user_id or 0),
                username=ctx.username or "",
                role=ctx.user_role or "",
                workspace_id=int(ctx.workspace_id or 0),
                datasource_id=ds_id,
                question=str((ctx.extra or {}).get("question") or ""),
                timeout_sec=_export_timeout_sec(),
            ),
        )
    except SemanticError as e:
        logger.error("export_query_file denied/failed: %s", e.message)
        out = {"error": e.message, "blocked_at": e.blocked_at, "file_written": False}
        category = str((e.detail or {}).get("failure_category") or "")
        if category:
            out["failure_category"] = category
        target = qt._target_echo(ds_id)
        if target:
            out["target"] = target
        return _text(out, is_error=True)
    except Exception as e:  # noqa: BLE001
        logger.error("export_query_file error: %s", e)
        category, hint = classify_exec_failure(str(e), qt._datasource_db_type(ds_id))
        return _text({"error": hint, "failure_category": category, "file_written": False}, is_error=True)

    rows = list(result.rows or [])
    cols = [c.name for c in result.columns]
    if len(rows) > max_rows or (auto_limit and len(rows) >= max_rows + 1):
        return _text({
            "error": f"本次源侧返回 {len(rows)} 行，超过单次导出行数预算 {max_rows}，为避免静默截断，未写出文件（也不保留部分数据）。",
            "row_budget_exceeded": True,
            "fetched_rows": len(rows),
            "max_rows": max_rows,
            "file_written": False,
            "hint": "收窄时间窗/业务过滤条件，或按有序主键区间/时间分片多次导出多个文件，再在沙箱脚本里合并计算（Parquet 可用 DuckDB read_parquet('data/前缀_*.parquet') 合并）。",
        }, is_error=True)

    warnings = list(getattr(result, "warnings", None) or [])
    notice = qt._sls_time_window_notice(sql_final, ds_id)
    if notice:
        warnings.append(notice)

    limit_reached = bool(effective_limit and len(rows) >= effective_limit)
    source_capped = any(("收紧" in w and "LIMIT" in w) or "不完整" in w for w in warnings)
    may_be_limited = bool(limit_reached or source_capped or declared_limit is not None)
    if limit_reached:
        warnings.append(
            f"导出结果行数达到 SQL 外层 LIMIT（{effective_limit} 行）：满足条件的源侧总行数可能更多。"
            "做跨源全量关联、差集或总计前，请确认该 LIMIT 已覆盖全部目标数据，否则按时间窗/主键区间分批导出。")
    if declared_limit is not None and not limit_reached and len(rows) < declared_limit:
        may_be_limited = False

    return await _finalize_export(rows, cols, ws_dir, user_id, session_key, args, warnings,
                                  extra_meta={
                                      "truncated": False,
                                      "may_be_limited": may_be_limited,
                                      "source_limit": effective_limit if (limit_reached or declared_limit is not None) else None,
                                      "target": qt._target_echo(ds_id),
                                      "execution_ms": result.elapsed_ms,
                                      "from_sql_approval": False,
                                  })


async def _export_from_approval_csv(gate_payload: dict, ws_dir: Path, user_id: int, session_key: str,
                                    args: dict, max_rows: int) -> dict:
    rel_csv = str(gate_payload.get("result_file") or "").strip()
    base_warnings = list(gate_payload.get("warnings") or [])
    src_row_count = gate_payload.get("row_count")
    if not rel_csv:
        return _text({
            "error": gate_payload.get("result_file_error") or "审批已执行但结果文件未落盘，无法转换导出（本工具不会绕过审批重新执行 SQL）。",
            "row_count": src_row_count, "file_written": False, "warnings": base_warnings,
        }, is_error=True)
    csv_path = (ws_dir / rel_csv).resolve()
    if ws_dir not in csv_path.parents or csv_path.is_symlink() or not csv_path.is_file():
        return _text({"error": "审批结果文件不在本会话工作区内或不存在，未导出。",
                      "file_written": False}, is_error=True)
    try:
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            rows_iter = iter(reader)
            header = next(rows_iter, [])
            csv_rows = list(rows_iter)
    except Exception as exc:  # noqa: BLE001
        logger.error("[query_file_export] 读取审批结果 CSV 失败: %s", exc)
        return _text({"error": f"读取审批结果 CSV 失败（{type(exc).__name__}），未生成导出文件。",
                      "file_written": False}, is_error=True)

    if len(csv_rows) > max_rows:
        return _text({"error": f"审批结果行数超过导出行数预算 {max_rows}，未写出文件。",
                      "file_written": False}, is_error=True)
    truncated = bool(gate_payload.get("truncated")) or (
        src_row_count is not None and int(src_row_count) > len(csv_rows))
    warnings = base_warnings + [
        "本文件由 SQL 人工审批通过后的结果 CSV 转换而来：审批通道单次最多落 200 行到 CSV，且单元格为字符串文本。"
        "它不是源侧全量原生类型导出；在 DuckDB/pandas 中计算前请对数值列显式 CAST，"
        "若需全量原生类型导出，请在自动审批(auto)档重试或改用 intent_json 语义导出。"
    ]
    return await _finalize_export(csv_rows, header, ws_dir, user_id, session_key, args, warnings,
                                  extra_meta={
                                      "truncated": truncated,
                                      "may_be_limited": True,
                                      "source_limit": None,
                                      "source_row_count": src_row_count,
                                      "from_sql_approval": True,
                                      "value_format": "strings_from_approval_csv",
                                  })


async def _export_via_intent(args: dict, ctx, ws_dir: Path, user_id: int, session_key: str,
                             max_rows: int) -> dict:
    from backend.modules.mind.execution.sdk_tools import semantic_query as sq
    from backend.modules.mind.execution.sdk_tools.semantic_paging import (
        SemanticPagingError,
        aiter_semantic_page_batches,
        resolve_page_by,
    )

    raw = args.get("intent_json")
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except ValueError:
            return _text({"error": "intent_json 不是合法 JSON 字符串，未执行导出。",
                          "file_written": False}, is_error=True)
    elif isinstance(raw, dict):
        payload = dict(raw)
    else:
        return _text({"error": "intent_json 必须是 JSON 对象或 JSON 字符串。",
                      "file_written": False}, is_error=True)
    if not isinstance(payload, dict):
        return _text({"error": "intent_json 解析后必须是 JSON 对象。",
                      "file_written": False}, is_error=True)

    # 顶层 site/datasource 业务名优先合入（execute_semantic_core 内同口径解析）
    if str(args.get("site") or "").strip():
        payload["site"] = str(args.get("site")).strip()
    elif str(args.get("datasource") or "").strip():
        payload["datasource"] = str(args.get("datasource")).strip()
    for k in ("datasource_id", "workspace_id", "user_id"):
        payload.pop(k, None)
    payload["dry_run"] = False

    # intent.limit 在此语义下是「本次导出目标最大行数」（1..max_rows），**不**当单页 SQL LIMIT。
    user_specified_limit = payload.get("limit") is not None
    user_target = 0
    if user_specified_limit:
        lim = payload.get("limit")
        if isinstance(lim, bool) or not isinstance(lim, int) or lim < 1:
            return _text({"error": f"intent_json.limit 作为导出目标最大行数必须是 ≥1 的整数（当前 {lim!r}）。",
                          "file_written": False}, is_error=True)
        if lim > max_rows:
            return _text({"error": f"intent_json.limit（{lim}）超过本次导出行数预算 max_rows（{max_rows}）。",
                          "max_rows": max_rows, "file_written": False}, is_error=True)
        user_target = int(lim)
    # 模型不应手拼游标/分页 limit：剥掉后由分页器统一生成每页 limit（默认 1,000、≤2,000）。
    payload.pop("limit", None)

    page_size = min(_EXPORT_PAGE_SIZE, _SEMANTIC_MAX_LIMIT)
    page_by = str(args.get("page_by") or "").strip() or None
    # 目标上限：用户指定目标时拉到目标即停；未指定时多拉 1 行探溢出（预算 max_rows）。
    fetch_ceiling = user_target if user_target else (max_rows + 1)
    max_pages = max(1, (fetch_ceiling + page_size - 1) // page_size) + 1

    async def _fetch_page(page_intent: dict) -> dict:
        res, is_err = await sq.execute_semantic_core(
            page_intent, ctx, row_limit=None, llm_preview=False, allow_partial=False)
        if not isinstance(res, dict):
            return {"ok": False, "error": "语义核心返回了非对象结果", "error_code": "INTERNAL_EXECUTION_ERROR"}
        if is_err:
            res = {**res, "ok": False}
        return res

    rows_positional: list = []
    cols: list[str] = []
    last_page_out: dict = {}
    page_count = 0
    try:
        async for batch in aiter_semantic_page_batches(
                _fetch_page, payload, page_by=page_by, page_size=page_size,
                max_pages=max_pages, max_rows=fetch_ceiling):
            page_count += 1
            raw_page = batch.get("raw") or {}
            page_cols = list(raw_page.get("columns") or [])
            if not cols and page_cols:
                cols = page_cols
            records = batch.get("rows") or []
            if records or not cols:
                if not cols and records and isinstance(records[0], dict):
                    cols = list(records[0].keys())
                if records:
                    rows_positional.extend(
                        [r.get(n) for n in cols] if isinstance(r, dict) else list(r)
                        for r in records)
            last_page_out = raw_page
    except SemanticPagingError as e:
        if e.error_code == "BATCH_MAX_PAGES_EXCEEDED":
            return _text({
                "error": str(e), "row_budget_exceeded": True, "file_written": False,
                "max_rows": max_rows,
                "hint": "结果页数超出预算上限，未写出文件；请加过滤条件缩小范围，或减小 page_by 单页大小后重试。",
            }, is_error=True)
        p_out = e.payload or {}
        safe_out = {k: v for k, v in p_out.items()
                    if k not in ("rows", "base_sql", "secured_sql", "provenance", "datasource_id")}
        safe_out.update({"ok": False, "file_written": False, "error": str(e),
                         "error_code": e.error_code})
        if p_out.get("row_count") is not None:
            safe_out["row_count"] = p_out.get("row_count")
            safe_out["returned_rows"] = len(p_out.get("rows") or [])
        return _text(safe_out, is_error=True)

    effective_page_by = resolve_page_by(payload, page_by)
    if not user_target and len(rows_positional) > max_rows:
        return _text({
            "error": f"语义查询完整结果超过本次导出行数预算 {max_rows}，为避免静默截断未写出文件（也未覆盖同名旧文件）。",
            "row_budget_exceeded": True, "max_rows": max_rows, "file_written": False,
            "hint": "请加业务过滤条件缩小范围，或在沙箱脚本里用 adh_semantic.fetch_all 分块流式写 Parquet 后本地 DuckDB 处理。",
        }, is_error=True)
    if user_target and len(rows_positional) > user_target:
        rows_positional = rows_positional[:user_target]

    warnings = [str(w) for w in (last_page_out.get("warnings") or [])]
    limit_reached = bool(user_target and len(rows_positional) >= user_target)
    may_be_limited = bool(user_target)
    if limit_reached:
        warnings.append(
            f"本次按你指定的 intent.limit={user_target} 作为目标最大行数拉取（工具已自动分页完成），"
            "源侧满足条件的总行数可能更多（may_be_limited=true / user_limit_reached=true）。")
    extra_meta = {
        "ok": True,
        "truncated": False,
        "may_be_limited": may_be_limited,
        "source_limit": page_size,
        "page_count": page_count,
        "page_by": effective_page_by or page_by or "",
        "user_limit_reached": bool(limit_reached) if user_target else False,
        "object": last_page_out.get("object"),
        "query_mode": last_page_out.get("query_mode"),
        "from_sql_approval": False,
    }
    if last_page_out.get("unresolved"):
        # 完整性硬门兜底（核心 allow_partial=False 已先拒；此处双保险绝不把缺口文件写盘）
        return _text({
            "ok": False, "error": "语义查询存在未解析字段，已拒绝写出导出文件。",
            "error_code": "UNRESOLVED_FIELD_NAME", "unresolved": last_page_out["unresolved"],
            "file_written": False,
        }, is_error=True)
    gov_notes = [str(s) for s in (last_page_out.get("applied_rls") or []) if s]
    gov_notes += [f"脱敏生效：{s}" for s in (last_page_out.get("masked_columns") or []) if s]
    if gov_notes:
        extra_meta["governance_notes"] = gov_notes
    return await _finalize_export(rows_positional, cols, ws_dir, user_id, session_key, args, warnings, extra_meta)


async def _finalize_export(rows, cols, ws_dir: Path, user_id: int, session_key: str,
                           args: dict, warnings: list, extra_meta: dict) -> dict:
    fragment, err = _write_export_file(
        rows, cols, ws_dir, args.get("file_name"), args.get("format"),
        bool(args.get("overwrite", False)), warnings)
    if err:
        return _text({"error": err, "file_written": False, "warnings": warnings}, is_error=True)
    oss_info = await asyncio.to_thread(
        _sync_oss, ws_dir, user_id, session_key, str(fragment.get("path") or ""))
    payload = {**fragment, **extra_meta, "oss_sync": oss_info}
    if oss_info.get("synced_to_oss") is False and oss_info.get("note"):
        payload["warnings"] = [*(payload.get("warnings") or []), oss_info["note"]]
    return _text(payload)


async def export_query_file(args):
    """工具入口：参数/格式预校验（查询前拦截）→ 治理取数 → 原子写目标格式文件 → OSS 会话产物同步。"""
    args = dict(args or {})
    err, clean_args, ctx, branch = _check_runtime_and_policy(args)
    if err is not None:
        return _text(err, is_error=True)

    extra = getattr(ctx, "extra", None) or {}
    runtime = extra.get("secure_runtime")
    ws_dir = Path(runtime.workspace).resolve()
    # 格式/后缀冲突在取数前显式拦截，避免白跑一次源侧查询
    _, resolved_fmt, pre_err = _safe_file_name(args.get("file_name"), args.get("format"), ws_dir / "data")
    if pre_err:
        return _text({"error": pre_err, "file_written": False}, is_error=True)
    clean_args["format"] = resolved_fmt

    user_id = int(getattr(ctx, "user_id", 0) or 0)
    if user_id <= 0:
        return _text({"error": "导出工具要求可信的真实用户身份（Chat 登录身份），匿名/无身份调用已拒绝。",
                      "file_written": False}, is_error=True)
    session_key = str(getattr(runtime, "key", "") or "")
    cap = _max_export_rows_cap()
    max_rows_arg = args.get("max_rows")
    max_rows = cap
    if max_rows_arg is not None and max_rows_arg != "":
        try:
            max_rows = int(max_rows_arg)
        except (TypeError, ValueError):
            return _text({"error": "max_rows 必须是正整数", "file_written": False}, is_error=True)
        if max_rows <= 0 or max_rows > cap:
            return _text({"error": f"max_rows 须在 1 ~ 服务端预算上限 {cap} 之间（env ADH_EXPORT_MAX_ROWS 可调整服务端上限）。",
                          "max_rows_cap": cap, "file_written": False}, is_error=True)
    if resolved_fmt == "xlsx" and max_rows > _XLSX_MAX_DATA_ROWS:
        max_rows = _XLSX_MAX_DATA_ROWS

    if branch == "sql":
        return await _export_via_sql(clean_args, ctx, ws_dir, user_id, session_key, max_rows)
    return await _export_via_intent(clean_args, ctx, ws_dir, user_id, session_key, max_rows)
