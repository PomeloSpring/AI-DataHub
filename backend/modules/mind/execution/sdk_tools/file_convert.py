"""convert_workspace_file — Chat 专用的会话工作区本地文件格式转换工具（不连库取数）。

为什么存在（用户 2026-12-30 拍板）：
`export_query_file` 负责把治理后的查询结果按指定格式落到会话工作区；但 LLM 在分析过程中
还会拿到用户上传的文件、审批结果 CSV 或沙箱脚本产出的中间 JSON/JSONL/CSV。简单格式互转
（如 `json` → `parquet`）不应每次手写脚本，同时**必须保留 LLM 直接在沙箱用 Python/DuckDB
脚本转换文件的原生能力**（复杂嵌套 JSON 拍平、超大文件流式处理、自定义清洗仍走脚本）。
本工具提供确定性的快捷转换通道：
- 只读写会话工作区内文件，**绝不连库取数**（取数唯一走 `export_query_file` / 查询工具治理口）；
- 支持 `parquet` / `csv` / `xlsx` / `jsonl` / `json` 互转；复用 `_write_export_file` 原子写、
  行数回读核对与体积预算（失败不留半文件、不覆盖既有文件）；
- 有界读取：行数超 `max_rows` 立即整体拒绝（Parquet 先读 footer metadata 核对行数，超预算在
  加载数据前即拒），绝不截断前 N 行冒充全量；
- 路径安全：只接受工作区内相对路径（兼容 `/workspace/...` 前缀），拒绝 `..`、符号链接、
  服务器绝对路径与源目标同文件；
- 出站守卫友好：只回工作区相对路径与 `/workspace/...` 沙箱路径，不回服务器绝对路径；
- 先只 Chat 开放：外部 MCP 网关（`external_mcp`）显式拒绝，且不登记进 `GATEWAY_TOOLS`。
"""
from __future__ import annotations

import asyncio
import csv
import json
import logging
from pathlib import Path
from typing import Annotated, Optional

from backend.modules.mind.execution.sdk_tools.catalog_tools import (
    MAX_TOOL_PAYLOAD_CHARS, _text,
)
from backend.modules.mind.execution.sdk_tools.query_file_export import (
    _EXT_TO_FORMAT, _FORMATS, _XLSX_MAX_DATA_ROWS, _max_export_rows_cap,
    _sync_oss, _write_export_file,
)

logger = logging.getLogger(__name__)

TOOL_NAME = "convert_workspace_file"


class _ConvertError(Exception):
    def __init__(self, message: str, *, hint: str = "", code: str = "", extra: dict | None = None):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code
        self.extra = extra or {}


CONVERT_TOOL_SPEC = {
    "name": TOOL_NAME,
    "description": (
        "Convert a LOCAL file already in the Chat session workspace between 'parquet', 'csv', "
        "'xlsx', 'jsonl' and 'json' (JSON array of objects) WITHOUT querying any database. "
        "Typical uses: convert user-uploaded JSON/JSONL to Parquet for DuckDB analysis, or turn a "
        "script-produced Parquet/CSV into 'xlsx'/'csv' for user download. "
        "Paths must be inside the session workspace (e.g. 'data/a.json' -> 'data/a.parquet'); "
        "sandbox path is /workspace/<path>. Supported source shapes: tabular CSV with header, "
        "JSONL of flat objects, JSON array of objects (or {'data': [...]}), Parquet, first/specified "
        "sheet of xlsx. Deeply nested JSON flattening, custom cleaning or files larger than the "
        "row budget should instead be done with your own Python/DuckDB script via bash in the "
        "sandbox — this deterministic tool never truncates: exceeding 'max_rows' fails explicitly "
        "and writes NO output file. Default budget = server export row cap; 'overwrite' defaults "
        "to false. Format advice: prefer 'parquet' for analytical intermediate files (analysis "
        "skills), 'xlsx'/'csv' for user download deliverables, 'json'/'jsonl' for interchange. "
        "Mirrors the new file to OSS session storage like export_query_file. "
        "Available in Chat sessions only (not external MCP)."
    ),
    "schema": {
        "source_path": Annotated[str, "Existing file path relative to session workspace (e.g. 'data/result.json' or 'uploads/a.csv'); '/workspace/...' prefix also accepted. No '..', no symlinks, no server absolute paths."],
        "target_path": Annotated[str, "Output file path relative to session workspace (e.g. 'data/result.parquet'). Must differ from source_path and match target_format suffix."],
        "source_format": Annotated[Optional[str], "Optional source format override: 'parquet' | 'csv' | 'xlsx' | 'jsonl' | 'json'. Inferred from source_path suffix when omitted."],
        "target_format": Annotated[Optional[str], "Optional target format: 'parquet' | 'csv' | 'xlsx' | 'jsonl' | 'json'. Inferred from target_path suffix when omitted; if target_path has no suffix it is appended."],
        "sheet_name": Annotated[Optional[str], "For xlsx source only: worksheet name to read (defaults to first worksheet)."],
        "overwrite": Annotated[Optional[bool], "Whether to overwrite an existing target file (default false)."],
        "max_rows": Annotated[Optional[int], "Optional row budget override (default = server export row cap, cannot exceed it). Sources exceeding budget are rejected BEFORE writing any output file."],
    },
}


def _resolve_ws_path(ws_root: Path, raw, label: str) -> tuple[Path | None, str | None]:
    """把 LLM 给的路径归一为会话工作区内路径；拒绝越界、绝对路径与符号链接。"""
    s = str(raw or "").strip()
    if not s:
        return None, f"{label} 不能为空"
    if any(ord(ch) < 32 for ch in s):
        return None, f"{label} 含控制字符"
    s = s.replace("\\", "/")
    if s.startswith("/workspace/"):
        s = s[len("/workspace/"):]
    elif s.startswith("workspace/"):
        s = s[len("workspace/"):]
    if s.startswith("/") or (len(s) >= 2 and s[1] == ":") or s.startswith("~"):
        return None, f"{label} 只允许会话工作区内的相对路径（不得使用服务器绝对路径）"
    parts = [p for p in s.split("/") if p and p != "."]
    if not parts or ".." in parts:
        return None, f"{label} 非法：不得包含 '..' 或为空"
    cur = ws_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            return None, f"{label} 路径包含符号链接，已拒绝"
    p = cur.resolve()
    if p == ws_root or ws_root not in p.parents:
        return None, f"{label} 必须指向会话工作区内的文件，不能是工作区根目录或越出工作区"
    return p, None


def _infer_format(explicit, path: Path, label: str) -> tuple[str | None, str | None]:
    fmt_clean = str(explicit or "").strip().lower()
    if fmt_clean:
        if fmt_clean not in _FORMATS:
            return None, f"{label} 不支持 '{fmt_clean}'：可选 {', '.join(_FORMATS)}"
        return fmt_clean, None
    ext_fmt = _EXT_TO_FORMAT.get(path.suffix.lower())
    if not ext_fmt:
        return None, f"无法从 {label} 后缀 '{path.suffix}' 推断格式，请显式传对应的 format 参数（可选 {', '.join(_FORMATS)}）"
    return ext_fmt, None


def _budget_error(seen: int, max_rows: int, cap: int) -> _ConvertError:
    return _ConvertError(
        f"源文件行数超过本次转换行数预算 {max_rows}（已读到第 {seen} 行），为避免把截断子集冒充全量，未生成目标文件。",
        hint=f"如源数据确实在预算内可调大 max_rows（服务端上限 {cap} 行）；超大文件或需分块聚合时请直接用沙箱 Python/DuckDB 脚本处理本地文件。",
        code="ROW_BUDGET_EXCEEDED",
        extra={"row_budget_exceeded": True, "fetched_rows": seen, "max_rows": max_rows},
    )


def _dicts_to_positional(records: list[dict], max_rows: int, cap: int) -> tuple[list, list[list]]:
    if len(records) > max_rows:
        raise _budget_error(len(records), max_rows, cap)
    columns: list[str] = []
    for rec in records:
        for k in rec.keys():
            ks = str(k)
            if ks not in columns:
                columns.append(ks)
    rows_positional = [[rec.get(c) for c in columns] for rec in records]
    return columns, rows_positional


def _read_source(src: Path, src_fmt: str, max_rows: int, cap: int, sheet_name: str) -> tuple[list, list]:
    warnings: list[str] = []
    if src_fmt == "csv":
        with src.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            header_raw = next(reader, None)
            if not header_raw:
                raise _ConvertError("CSV 源文件为空或缺少表头行，未转换")
            columns = [str(h).strip() if str(h or "").strip() else f"col_{i + 1}"
                       for i, h in enumerate(header_raw)]
            rows: list[list] = []
            for idx, row in enumerate(reader, start=1):
                if idx > max_rows:
                    raise _budget_error(idx, max_rows, cap)
                if len(row) > len(columns):
                    raise _ConvertError(
                        f"CSV 第 {idx + 1} 行字段数（{len(row)}）多于表头列数（{len(columns)}），未转换以免静默丢列。",
                        hint="请先在沙箱脚本中清洗对齐该 CSV 列结构，或确认分隔符是否被误解析。")
                rows.append(list(row) + [None] * (len(columns) - len(row)))
        return columns, rows, warnings

    if src_fmt == "jsonl":
        records: list[dict] = []
        with src.open("r", encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    raise _ConvertError(f"JSONL 第 {line_no} 行不是合法 JSON，未转换") from None
                if not isinstance(obj, dict):
                    raise _ConvertError(
                        f"JSONL 第 {line_no} 行不是 JSON 对象（当前为 {type(obj).__name__}），本工具仅支持对象行。",
                        hint="若 JSONL 是数组/标量行或需拍平嵌套结构，请在沙箱脚本里用 Python/DuckDB 处理后写出。")
                records.append(obj)
                if len(records) > max_rows:
                    raise _budget_error(len(records), max_rows, cap)
        if not records:
            return [], [], warnings
        cols, rows_out = _dicts_to_positional(records, max_rows, cap)
        return cols, rows_out, warnings

    if src_fmt == "json":
        try:
            with src.open("r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except ValueError:
            raise _ConvertError("源文件不是合法 JSON（jsonl 文件请用 source_format='jsonl'）") from None
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            data = data["data"]
            warnings.append("源 JSON 为带 data 数组的对象包装，已提取其中 data 列表转换。")
        if not isinstance(data, list):
            raise _ConvertError("JSON 源文件顶层不是对象数组（仅支持 [{...}, ...] 或 {'data': [...]}）",
                                hint="需要拍平嵌套结构或按自定义规则提取时，请直接在沙箱写 Python 脚本转换。")
        if not data:
            return [], [], warnings
        if not all(isinstance(x, dict) for x in data):
            raise _ConvertError("JSON 数组中存在非对象元素，本工具仅支持对象数组转表格文件",
                                hint="元素为标量/嵌套数组时请在沙箱脚本中先转换为对象再写出。")
        cols, rows_out = _dicts_to_positional(data, max_rows, cap)
        return cols, rows_out, warnings

    if src_fmt == "parquet":
        import pyarrow.parquet as pq
        pf = pq.ParquetFile(src)
        n_rows = int(pf.metadata.num_rows)
        if n_rows > max_rows:
            raise _budget_error(n_rows, max_rows, cap)
        table = pf.read()
        cols = [str(c) for c in table.column_names]
        records = table.to_pylist()
        return cols, [[rec.get(c) for c in cols] for rec in records], warnings

    if src_fmt == "xlsx":
        from openpyxl import load_workbook
        wb = load_workbook(src, read_only=True, data_only=True)
        try:
            names = list(wb.sheetnames or [])
            if not names:
                raise _ConvertError("Excel 源文件不含任何工作表，未转换")
            if sheet_name:
                if sheet_name not in names:
                    raise _ConvertError(f"Excel 中不存在工作表 '{sheet_name}'",
                                        hint=f"可选工作表：{', '.join(names)}")
                ws = wb[sheet_name]
            else:
                ws = wb[names[0]]
            it = ws.iter_rows(values_only=True)
            header_raw = next(it, None)
            if not header_raw:
                raise _ConvertError("Excel 工作表为空，未转换")
            while header_raw and all(c is None for c in header_raw[-1:]):
                header_raw = header_raw[:-1]
            columns = [str(h).strip() if h is not None and str(h).strip() else f"col_{i + 1}"
                       for i, h in enumerate(header_raw)]
            if not columns:
                raise _ConvertError("Excel 工作表首行为空，无法确定表头列")
            rows: list[list] = []
            for idx, row in enumerate(it, start=1):
                if idx > max_rows:
                    raise _budget_error(idx, max_rows, cap)
                vals = list(row[:len(columns)]) + [None] * max(0, len(columns) - len(row))
                rows.append(vals)
            return columns, rows, warnings
        finally:
            wb.close()

    raise _ConvertError(f"不支持的源格式：{src_fmt}")


def _convert_sync(ws_root: Path, src: Path, dst: Path, src_fmt: str, tgt_fmt: str,
                  sheet_name: str, overwrite: bool, max_rows: int, cap: int) -> dict:
    columns, rows, read_warnings = _read_source(src, src_fmt, max_rows, cap, sheet_name)
    if not columns:
        raise _ConvertError("源文件没有可转换的数据列（空数组/空表），未生成目标文件")
    extra_warnings: list[str] = list(read_warnings)
    if tgt_fmt == "xlsx" and len(rows) > _XLSX_MAX_DATA_ROWS:
        raise _ConvertError(f"源行数 {len(rows)} 超过 Excel 单表上限 {_XLSX_MAX_DATA_ROWS}，未生成 xlsx",
                            hint="请改用 target_format='parquet' 或 'csv'，或拆分文件。")
    # 源为 parquet 时列类型在转 csv/json 时由 _write_export_file 的单元格序列化器统一处理；
    # 对嵌套 dict/list 列落 csv/xlsx 为 JSON 文本属正常有损展示，显式告知调用方。
    if src_fmt == "parquet" and tgt_fmt in ("csv", "xlsx"):
        extra_warnings.append("源 Parquet 中的嵌套对象/数组列在 CSV/Excel 中会序列化为 JSON 文本字符串；需要保留结构时请转 Parquet/JSONL/JSON。")
    fragment, err = _write_export_file(
        rows, columns, ws_root, dst.name, tgt_fmt, overwrite,
        extra_warnings, target_dir=dst.parent)
    if err:
        raise _ConvertError(err)
    assert fragment is not None
    fragment["source_format"] = src_fmt
    fragment["source_path"] = src.relative_to(ws_root).as_posix()
    fragment["note"] = "本地工作区文件格式转换完成（未访问数据源）。"
    return fragment


async def convert_workspace_file(args):
    """工具入口：Chat 会话工作区内多格式互转（本地文件，不取数）。"""
    args = dict(args or {})
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    extra = getattr(ctx, "extra", None) or {}
    if extra.get("external_mcp"):
        return _text({"error": "convert_workspace_file 仅在 Chat 会话内开放，外部 MCP 通道不可调用。",
                      "file_written": False}, is_error=True)
    runtime = extra.get("secure_runtime")
    if runtime is None or not hasattr(runtime, "workspace") or not hasattr(runtime, "root"):
        return _text({"error": "当前执行环境不是会话工作区（Chat），无法转换工作区文件。",
                      "file_written": False}, is_error=True)
    ws_root = Path(runtime.workspace).resolve()
    if ws_root != Path(runtime.root).resolve() / "workspace" or not ws_root.is_dir():
        return _text({"error": "会话工作区目录不可用，未执行转换。", "file_written": False}, is_error=True)

    user_id = int(getattr(ctx, "user_id", 0) or 0)
    if user_id <= 0:
        return _text({"error": "转换工具要求可信的真实用户身份（Chat 登录身份），匿名/无身份调用已拒绝。",
                      "file_written": False}, is_error=True)

    cap = _max_export_rows_cap()
    max_rows = cap
    raw_max = args.get("max_rows")
    if raw_max is not None and raw_max != "":
        if isinstance(raw_max, bool):
            return _text({"error": "max_rows 必须是正整数", "file_written": False}, is_error=True)
        try:
            max_rows = int(raw_max)
        except (TypeError, ValueError):
            return _text({"error": "max_rows 必须是正整数", "file_written": False}, is_error=True)
        if max_rows <= 0 or max_rows > cap:
            return _text({"error": f"max_rows 须在 1 ~ 服务端预算上限 {cap} 之间（更大文件请用沙箱脚本处理）。",
                          "max_rows_cap": cap, "file_written": False}, is_error=True)

    src, err = _resolve_ws_path(ws_root, args.get("source_path"), "source_path")
    if err:
        return _text({"error": err, "file_written": False}, is_error=True)
    dst, err = _resolve_ws_path(ws_root, args.get("target_path"), "target_path")
    if err:
        return _text({"error": err, "file_written": False}, is_error=True)
    assert src is not None and dst is not None
    if not src.is_file():
        return _text({"error": f"源文件不存在或不是普通文件：{src.relative_to(ws_root).as_posix()}",
                      "file_written": False}, is_error=True)

    src_fmt, err = _infer_format(args.get("source_format"), src, "source_format")
    if err:
        return _text({"error": err, "file_written": False}, is_error=True)
    tgt_fmt, err = _infer_format(args.get("target_format"), dst, "target_format")
    if err:
        return _text({"error": err, "file_written": False}, is_error=True)
    assert src_fmt is not None and tgt_fmt is not None

    if not dst.suffix:
        dst = dst.with_name(f"{dst.name}.{tgt_fmt}")
    elif _EXT_TO_FORMAT.get(dst.suffix.lower()) != tgt_fmt:
        return _text({"error": f"target_path 后缀 {dst.suffix} 与目标格式 '{tgt_fmt}' 不一致：请修改后缀或显式传 target_format='{_EXT_TO_FORMAT.get(dst.suffix.lower()) or ''}'",
                      "file_written": False}, is_error=True)

    if src == dst or (src.exists() and dst.exists() and src.samefile(dst)):
        return _text({"error": "源文件与目标文件相同：为避免覆盖破坏源数据，请指定不同的 target_path。",
                      "file_written": False}, is_error=True)

    session_key = str(getattr(runtime, "key", "") or "")
    try:
        fragment = await asyncio.to_thread(
            _convert_sync, ws_root, src, dst, src_fmt, tgt_fmt,
            str(args.get("sheet_name") or "").strip(), bool(args.get("overwrite", False)),
            max_rows, cap)
    except _ConvertError as exc:
        payload = {"error": exc.message, "file_written": False, **(exc.extra or {})}
        if exc.hint:
            payload["hint"] = exc.hint
        if exc.code:
            payload["code"] = exc.code
        return _text(payload, is_error=True)
    except Exception as exc:  # noqa: BLE001 — 解析/编码异常不外泄服务器绝对路径或原始栈
        logger.error("[convert_workspace_file] 转换失败 (%s -> %s): %s", src_fmt, tgt_fmt, exc)
        return _text({"error": f"文件解析或转换失败（{type(exc).__name__}），未生成目标文件；请检查源文件编码/结构，或改用沙箱 Python/DuckDB 脚本处理。",
                      "file_written": False}, is_error=True)

    oss_info = await asyncio.to_thread(
        _sync_oss, ws_root, user_id, session_key, str(fragment.get("path") or ""))
    fragment["oss_sync"] = oss_info
    if oss_info.get("synced_to_oss") is False and oss_info.get("note"):
        fragment["warnings"] = [*(fragment.get("warnings") or []), oss_info["note"]]
    return _text(fragment, compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS,
                 tool_name=TOOL_NAME)
