"""沙箱 UDS 语义桥（私有宿主模块，非工具，不进 TOOL_SERVER_TOOLS / GATEWAY_TOOLS）。

每次已授权 `bash` 调用期间在宿主 web 进程启动一个 AF_UNIX server，把 socket 目录 bind 进
沙箱 `/run/adh-gw`（UDS 走文件系统，沙箱 IP 网络 `--network=none`/`--unshare-net` 原样不动）。
桥只分发 `run_semantic_query`：每次请求复查模式禁用、`check_tool`（policy.allowed 实时授权）、
`validate_tool_resources`，再调与 `run_semantic_query` 同源的 `execute_semantic_core`
（七闸门 / permission_enforcer / RLS / 编译期 mask / 审计全过，单批 limit ≤ 2,000）。
循环数据只回给沙箱脚本，绝不进入 LLM 上下文；LLM 只看到 bash 的 stdout/stderr 与桥汇总计数。
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from backend.semantics.batch_limits import (
    SEMANTIC_BATCH_CONCURRENCY,
    SEMANTIC_BATCH_DEFAULT_ROWS,
    SEMANTIC_BATCH_MAX_ROWS,
)
from backend.semantics.contract import tool_error_meta as _tool_error_meta

logger = logging.getLogger(__name__)

BRIDGE_HOST_ROOT = "/tmp/adh-sbx-gw"
BRIDGE_CONTAINER_DIR = "/run/adh-gw"
BRIDGE_CONTAINER_SOCK = f"{BRIDGE_CONTAINER_DIR}/gw.sock"
SDK_REL_PATH = ".adh_sdk/adh_semantic.py"

RUN_SEMANTIC_QUALIFIED = "mcp__datahub_semantic__run_semantic_query"

MAX_REQUEST_BYTES = 2 * 1024 * 1024          # 请求 NDJSON 单行上限 2MB
MAX_BRIDGE_RESPONSE_BYTES = 16 * 1024 * 1024  # 单页响应上限 16MB（超出报错不截断）
ORPHAN_DIR_TTL_SEC = 2 * 3600                 # 孤儿目录清理阈值 2 小时

_BRIDGE_CONCURRENCY = SEMANTIC_BATCH_CONCURRENCY  # 4（另受底层 query_gate 按源限流）
_BRIDGE_MAX_CALLS = 400
_BRIDGE_MAX_ROWS = 2_000_000

_ALLOWED_ARG_KEYS = frozenset({"intent", "intent_json", "site", "datasource"})
_FORBIDDEN_INTENT_KEYS = frozenset({"datasource_id", "user_id", "workspace_id"})
_STRIP_RESPONSE_KEYS = frozenset({
    "datasource_id", "base_sql", "secured_sql", "provenance", "catalog_ref",
    "physical_table", "sql", "raw_sql", "db_name",
})

#: 写入沙箱 `/workspace/.adh_sdk/adh_semantic.py` 的纯标准库客户端（不依赖第三方包即可查询与迭代，
#: `fetch_all` 内惰性导入 pyarrow 写 Parquet）。
SDK_SOURCE = r'''"""AI-DataHub 沙箱语义查询客户端（由平台自动写入，勿手工修改）。

沙箱 IP 网络保持全断；本模块只通过平台挂载进本沙箱的 Unix Domain Socket
`/run/adh-gw/gw.sock` 调用 `run_semantic_query`，返回的每页数据完整、不过 LLM 预览截断。

用法（在 Python 脚本开头）：
    import sys
    sys.path.insert(0, "/workspace/.adh_sdk")
    from adh_semantic import semantic_query, iter_semantic_pages, fetch_all, SemanticQueryError

默认 `strict=True`：任何查询报错、字段未解析、超时或传输异常都会抛出 `SemanticQueryError`
（携带 `error_code` / `unresolved` / `failure_category` 属性），不会把失败当成空列表算出 0 人。
多页拉取一律用 `iter_semantic_pages` / `fetch_all`（游标、升序 order 与 limit 由 SDK 自动生成），
不要自己手拼 gt 游标 / offset / 时间切片分页参数。
"""
import copy
import json
import os
import socket
import uuid
from pathlib import Path

_SOCKET_PATH = os.environ.get("ADH_SEMANTIC_SOCK") or "/run/adh-gw/gw.sock"
_WORKSPACE_ROOT = "/workspace"
_MAX_PAGE_ROWS = 2000
_DEFAULT_PAGE_ROWS = 1000
_SOCKET_TIMEOUT_SEC = 110.0


class SemanticQueryError(Exception):
    """语义查询失败或未解析异常；`strict=True`（默认）下抛出，防止把报错当空结果。"""

    def __init__(self, message="", *, error_code="", unresolved=None,
                 failure_category="", retryable=False):
        super().__init__(str(message or "语义查询失败"))
        msg = str(message or "")
        self.error_code = str(error_code or (msg if msg and msg.upper() == msg and " " not in msg else ""))
        self.unresolved = unresolved
        self.failure_category = failure_category or ""
        self.retryable = bool(retryable)


class PaginationKeyError(SemanticQueryError):
    """自动翻页缺少唯一游标键或游标未严格递增（error_code=BATCH_PAGE_BY_REQUIRED）。"""

    def __init__(self, message="", *, error_code="BATCH_PAGE_BY_REQUIRED", **kw):
        super().__init__(message, error_code=error_code, **kw)


def _sock_path() -> str:
    return _SOCKET_PATH or os.environ.get("ADH_SEMANTIC_SOCK") or "/run/adh-gw/gw.sock"


def _call_bridge(req: dict, timeout: float = _SOCKET_TIMEOUT_SEC) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(_sock_path())
        body = (json.dumps(req, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        s.sendall(body)
        f = s.makefile("rb")
        try:
            line = f.readline()
        finally:
            f.close()
        if not line:
            raise RuntimeError("语义桥连接被关闭且未返回响应")
        res = json.loads(line.decode("utf-8"))
        if not isinstance(res, dict):
            raise ValueError("语义桥返回非 JSON 对象")
        return res
    finally:
        s.close()


def semantic_query(intent: dict, site: str = "", datasource: str = "", *,
                   strict: bool = True) -> dict:
    """执行一次语义查询并返回完整本页结果（不受 LLM 200 行预览限制）。

    单批 `limit` 硬上限 2,000（未传默认 1,000）；多页拉取请用 `iter_semantic_pages` / `fetch_all`。
    `strict=True`（默认）遇 `ok=False`、传输异常、超时或 `unresolved` 非空抛 `SemanticQueryError`。
    """
    if not isinstance(intent, dict):
        raise SemanticQueryError("intent 必须是 dict 对象", error_code="INVALID_INTENT_SHAPE")
    args = {"intent": intent}
    if site:
        args["site"] = str(site)
    if datasource:
        args["datasource"] = str(datasource)
    try:
        res = _call_bridge({"tool": "run_semantic_query", "args": args})
    except Exception as exc:
        if strict:
            raise SemanticQueryError(
                "语义桥调用失败（%s）：%s" % (type(exc).__name__, str(exc)[:200]),
                error_code="BRIDGE_TRANSPORT_ERROR", retryable=True) from None
        return {"ok": False, "error": "语义桥调用失败（%s）" % type(exc).__name__,
                "error_code": "BRIDGE_TRANSPORT_ERROR", "retryable": True,
                "row_count": None, "rows": None, "columns": None}

    if strict:
        unresolved = res.get("unresolved")
        if (res.get("ok") is False or unresolved or res.get("needs_probe")
                or (res.get("error") and res.get("row_count") is None)):
            raise SemanticQueryError(
                res.get("error") or res.get("error_code") or "语义查询未成功",
                error_code=str(res.get("error_code") or "SEMANTIC_QUERY_FAILED"),
                unresolved=unresolved,
                failure_category=str(res.get("failure_category") or ""),
                retryable=bool(res.get("retryable", False)),
            )
    return res


def _clamp_page_size(page_size) -> int:
    try:
        n = int(page_size)
    except (TypeError, ValueError):
        n = _DEFAULT_PAGE_ROWS
    if isinstance(page_size, bool):
        n = _DEFAULT_PAGE_ROWS
    return max(1, min(n, _MAX_PAGE_ROWS))


def _resolve_page_by(intent: dict, page_by) -> str | None:
    explicit = str(page_by or "").strip()
    if explicit:
        return explicit
    dims = []
    for d in intent.get("dimensions") or []:
        s = str(d or "").strip()
        if s and s not in dims:
            dims.append(s)
    return dims[0] if len(dims) == 1 else None


def _cursor_value(rows: list, page_by: str):
    last = rows[-1]
    if not isinstance(last, dict):
        return None
    if page_by in last:
        return last[page_by]
    short = page_by.split(".")[-1]
    for k, v in last.items():
        if str(k).split(".")[-1] == short:
            return v
    return None


def _gt(prev, cur) -> bool:
    try:
        return bool(cur > prev)
    except TypeError:
        try:
            return str(cur) > str(prev)
        except Exception:
            return False


def _build_page_intent(base: dict, pb: str | None, last_key, eff_limit: int) -> dict:
    page = copy.deepcopy(base)
    filters = [copy.deepcopy(f) for f in (base.get("filters") or []) if isinstance(f, dict)]
    if pb:
        dims = [str(d) for d in (page.get("dimensions") or [])]
        if pb not in dims:
            dims.append(pb)
        page["dimensions"] = dims
        page["order"] = [{"by": pb, "desc": False}]
        if last_key is not None:
            filters.append({"dim": pb, "op": "gt", "value": last_key})
    if filters or "filters" in page:
        page["filters"] = filters
    page["limit"] = eff_limit
    return page


def iter_semantic_pages(intent: dict, page_by: str | None = None,
                        page_size: int = _DEFAULT_PAGE_ROWS, site: str = "",
                        datasource: str = "", max_pages: int = 10000):
    """自动游标分页迭代器：逐页 yield 本页完整 `list[dict]` 行数据（每行是业务维度/指标 dict）。

    模型只给业务 `intent` 与可选唯一业务键维度名 `page_by`；游标、`order` 与单批 `limit`
    由本迭代器生成（默认每批 1,000，夹在 1..2,000），不手写分页参数。
    第 2 页仍需翻页但没有唯一 `page_by`、或游标未严格递增时抛 `PaginationKeyError`。
    """
    if not isinstance(intent, dict):
        raise SemanticQueryError("intent 必须是 dict 对象", error_code="INVALID_INTENT_SHAPE")
    size = _clamp_page_size(page_size)
    try:
        pages_cap = max(1, int(max_pages))
    except (TypeError, ValueError):
        pages_cap = 10000
    pb = _resolve_page_by(intent, page_by)
    last_key = None
    prev_key = None

    for _page_idx in range(pages_cap):
        page_intent = _build_page_intent(intent, pb, last_key, size)
        eff_limit = int(page_intent["limit"])
        res = semantic_query(page_intent, site=site, datasource=datasource, strict=True)
        rows = list(res.get("rows") or [])
        if res.get("gate_truncated") or (
                res.get("row_count") is not None and len(rows) < int(res["row_count"])):
            raise SemanticQueryError(
                "分页返回数据不完整（gate_truncated 或行数少于本批命中），已停止",
                error_code="PAGE_INCOMPLETE", retryable=True)
        yield rows

        row_count = res.get("row_count")
        page_full = bool(res.get("may_be_limited")) or (
            row_count is not None and int(row_count) >= eff_limit)
        if not page_full and len(rows) < eff_limit:
            return
        if not pb:
            raise PaginationKeyError(
                "结果超过单批 %d 行且 dimensions 不唯一：请给 iter_semantic_pages 传 page_by "
                "指定一个唯一业务键维度名（如 账号编码），不要自己改 limit/offset。" % eff_limit)
        if not rows:
            raise PaginationKeyError("分页返回空页但游标未收敛，无法安全续页")
        cur_val = _cursor_value(rows, pb)
        if cur_val is None or (prev_key is not None and not _gt(prev_key, cur_val)):
            raise PaginationKeyError(
                "游标维度「%s」末行值为空或未严格递增：请确认 page_by 是唯一业务键维度名。" % pb)
        prev_key = cur_val
        last_key = cur_val

    raise SemanticQueryError(
        "分页页数超过 max_pages=%d 仍未拉完，已停止（未按全量交付）" % pages_cap,
        error_code="BATCH_MAX_PAGES_EXCEEDED", retryable=True)


def fetch_all(intent: dict, page_by: str | None = None, *, out_path: str,
              page_size: int = _DEFAULT_PAGE_ROWS, site: str = "",
              datasource: str = "", max_rows: int = 200000) -> dict:
    """循环自动分页并把结果**流式**原子写成 Parquet 文件（返回紧凑元信息，不返回明细行）。

    目标路径必须在 `/workspace` 内且以 `.parquet` 结尾；先写同目录 `.tmp-*.parquet`，
    全部页拉完且核对总行数后才 `os.replace` 原子改名。超过 `max_rows` 或中途任一页失败时，
    清理临时文件并抛 `SemanticQueryError`，绝不留下半文件冒充全量。
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    root = Path(_WORKSPACE_ROOT).resolve()
    target = Path(out_path)
    if not target.is_absolute():
        target = (root / target).resolve()
    else:
        target = target.resolve()
    if not str(target).startswith(str(root) + os.sep):
        raise SemanticQueryError("out_path 必须位于 /workspace 工作区内", error_code="INVALID_PATH")
    if target.suffix.lower() != ".parquet":
        raise SemanticQueryError("out_path 必须以 .parquet 结尾", error_code="INVALID_PATH")
    target.parent.mkdir(parents=True, exist_ok=True)

    try:
        budget = int(max_rows)
    except (TypeError, ValueError):
        raise SemanticQueryError("max_rows 必须是正整数", error_code="ROW_BUDGET_EXCEEDED") from None
    if budget < 1:
        raise SemanticQueryError("max_rows 必须 ≥ 1", error_code="ROW_BUDGET_EXCEEDED")

    tmp_path = target.with_name(".tmp-%s.parquet" % uuid.uuid4().hex)
    writer = None
    total = 0
    page_count = 0
    columns: list = []
    try:
        for rows in iter_semantic_pages(
                intent, page_by=page_by, page_size=page_size, site=site,
                datasource=datasource, max_pages=max(1, (budget // _MAX_PAGE_ROWS) + 2)):
            if total + len(rows) > budget:
                raise SemanticQueryError(
                    "ROW_BUDGET_EXCEEDED: 累计拉取将超过 max_rows=%d（当前已拉 %d 行），未产出完整文件" % (budget, total),
                    error_code="ROW_BUDGET_EXCEEDED", retryable=False)
            page_count += 1
            if rows:
                if not columns and isinstance(rows[0], dict):
                    columns = list(rows[0].keys())
                table = pa.Table.from_pylist(rows, schema=writer.schema if writer is not None else None)
                if writer is None:
                    writer = pq.ParquetWriter(str(tmp_path), table.schema)
                writer.write_table(table)
                total += len(rows)
        if writer is not None:
            writer.close()
            writer = None
        if not tmp_path.exists():
            pq.write_table(pa.table({}), str(tmp_path))
        os.replace(tmp_path, target)
        return {
            "path": str(target),
            "row_count": total,
            "page_count": page_count,
            "may_be_limited": False,
            "columns": columns,
        }
    except Exception:
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
'''


def write_sdk_file(workspace_dir: str | Path) -> Path:
    """把 SDK 幂等写入 `<workspace>/.adh_sdk/adh_semantic.py`（内容 sha256/文本不变不重写）。"""
    sdk_dir = Path(workspace_dir).resolve() / ".adh_sdk"
    sdk_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(sdk_dir, 0o755)
    target = sdk_dir / "adh_semantic.py"
    need_write = True
    if target.is_file():
        try:
            if target.read_text(encoding="utf-8") == SDK_SOURCE:
                need_write = False
        except OSError:
            need_write = True
    if need_write:
        tmp = target.with_name(f".adh_semantic.{uuid.uuid4().hex}.tmp")
        tmp.write_text(SDK_SOURCE, encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    else:
        os.chmod(target, 0o644)
    return target


def cleanup_orphan_bridge_dirs(parent_root: str = BRIDGE_HOST_ROOT, *,
                              exclude: Optional[str] = None,
                              ttl_sec: float = ORPHAN_DIR_TTL_SEC) -> None:
    """清理 `/tmp/adh-sbx-gw` 下 mtime 超过 TTL 的孤儿目录（best-effort，不跟随符号链接）。"""
    root = Path(parent_root)
    if not root.is_dir():
        return
    now = time.time()
    for child in root.iterdir():
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            if exclude and str(child.resolve()) == str(Path(exclude).resolve()):
                continue
            st = child.stat()
            if now - float(st.st_mtime) < ttl_sec:
                continue
            try:
                os.chmod(child, 0o700)
            except OSError:
                pass
            shutil.rmtree(child, ignore_errors=True)
        except OSError:
            continue


class SandboxSemanticBridge:
    """单次 `bash` 调用专属的宿主 UDS 语义桥生命周期与请求处理。"""

    def __init__(self, base_ctx, *, parent_root: str | None = None,
                 concurrency: int = _BRIDGE_CONCURRENCY,
                 max_calls: int = _BRIDGE_MAX_CALLS,
                 max_rows: int = _BRIDGE_MAX_ROWS,
                 core_fn=None):
        self.base_ctx = base_ctx
        self.parent_root = parent_root or BRIDGE_HOST_ROOT
        self._concurrency = max(1, int(concurrency))
        self._max_calls = int(max_calls)
        self._max_rows = int(max_rows)
        self._core_fn = core_fn
        self._server: Optional[asyncio.AbstractServer] = None
        self._sem: Optional[asyncio.Semaphore] = None
        self.gw_dir: Optional[str] = None
        self._sock_path: Optional[str] = None
        self._closed = False
        self._client_tasks: set[asyncio.Task] = set()
        self._calls = 0
        self._rows_fetched = 0
        self._budget_exceeded = False
        self._inflight = 0
        self._peak_inflight = 0
        self._started_at = time.perf_counter()

    async def start(self) -> "SandboxSemanticBridge":
        Path(self.parent_root).mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.parent_root, 0o755)
        except OSError:
            pass
        cleanup_orphan_bridge_dirs(self.parent_root)
        gw_dir = tempfile.mkdtemp(prefix="g", dir=self.parent_root)
        sock_path = os.path.join(gw_dir, "gw.sock")
        if len(sock_path.encode("utf-8")) >= 100:
            shutil.rmtree(gw_dir, ignore_errors=True)
            raise RuntimeError(f"桥 socket 路径过长（{len(sock_path)}B），无法安全 bind")
        self.gw_dir = gw_dir
        self._sock_path = sock_path
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_client, path=sock_path, limit=MAX_REQUEST_BYTES + 4096)
            os.chmod(sock_path, 0o666)
            # socket 先建好再锁目录 0o555：非 root 宿主进程也可 unlink socket（目录无写权限则不行），
            # 故在 close() 中先恢复 0o700 再清理。
            os.chmod(gw_dir, 0o555)
        except BaseException:
            await self.close()
            raise
        self._sem = asyncio.Semaphore(self._concurrency)
        return self

    @property
    def sock_path(self) -> Optional[str]:
        return self._sock_path

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "calls": self._calls,
            "rows_fetched": self._rows_fetched,
            "budget_exceeded": bool(self._budget_exceeded),
            "elapsed_ms": max(0, int((time.perf_counter() - self._started_at) * 1000)),
        }

    async def close(self) -> None:
        """幂等关闭：关监听、回收连接任务、恢复目录权限并清理临时目录。"""
        if self._closed:
            return
        self._closed = True
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._server = None
        pending = [t for t in list(self._client_tasks) if not t.done() and t is not asyncio.current_task()]
        for t in pending:
            t.cancel()
        if pending:
            try:
                await asyncio.gather(*pending, return_exceptions=True)
            except Exception:  # noqa: BLE001
                pass
        self._client_tasks.clear()
        if self.gw_dir:
            try:
                os.chmod(self.gw_dir, 0o700)
            except OSError:
                pass
            if self._sock_path and os.path.exists(self._sock_path):
                try:
                    os.unlink(self._sock_path)
                except OSError:
                    pass
            shutil.rmtree(self.gw_dir, ignore_errors=True)
            self.gw_dir = None

    async def _handle_client(self, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        try:
            try:
                line = await reader.readline()
            except ValueError:
                # StreamReader 超过构造 limit（MAX_REQUEST_BYTES+4096）时 readline 抛 ValueError
                line = b"x" * (MAX_REQUEST_BYTES + 1)
            if not line:
                return
            if len(line) > MAX_REQUEST_BYTES:
                out = self._response_bytes({
                    "ok": False, "error_code": "BRIDGE_REQUEST_TOO_LARGE", "retryable": False,
                    "row_count": None, "rows": None,
                    "error": f"桥请求超过 {MAX_REQUEST_BYTES} 字节上限，请分批缩小 intent 过滤键数",
                })
            else:
                try:
                    req = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    out = self._response_bytes({
                        "ok": False, "error_code": "INVALID_BRIDGE_REQUEST", "retryable": False,
                        "row_count": None, "rows": None, "error": "请求不是合法 JSON",
                    })
                else:
                    res = await self.handle_request(req)
                    out = self._response_bytes(res)
            writer.write(out)
            await writer.drain()
        except (asyncio.CancelledError, ConnectionError, BrokenPipeError, RuntimeError):
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[sandbox_semantic_bridge] client handler error: %s", type(exc).__name__)
            try:
                writer.write(self._response_bytes({
                    "ok": False, "error_code": "INTERNAL_EXECUTION_ERROR", "retryable": True,
                    "row_count": None, "rows": None, "error": "桥请求处理异常，未返回结果",
                }))
                await writer.drain()
            except Exception:  # noqa: BLE001
                pass
        finally:
            if task is not None:
                self._client_tasks.discard(task)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _response_bytes(res: dict) -> bytes:
        raw = (json.dumps(res, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        if len(raw) <= MAX_BRIDGE_RESPONSE_BYTES + 65536:
            return raw
        fallback = {
            "ok": False, "error_code": "PAGE_BYTES_TOO_LARGE", "retryable": True,
            "row_count": None, "rows": None,
            "error": "本页响应字节超过桥上限，未截断交付；请减小 limit 或减少非必要维度",
        }
        return (json.dumps(fallback, ensure_ascii=False) + "\n").encode("utf-8")

    def _budget_error(self) -> dict[str, Any]:
        self._budget_exceeded = True
        return {
            "ok": False, "error_code": "SCRIPT_QUERY_BUDGET_EXCEEDED", "retryable": False,
            "row_count": None, "rows": None, "columns": None,
            "calls": self._calls, "rows_fetched": self._rows_fetched,
            "max_calls": self._max_calls, "max_rows": self._max_rows,
            "error": (f"本次 bash 的语义桥查询预算已用尽（已用 {self._calls}/{self._max_calls} 次、"
                      f"累计返回 {self._rows_fetched}/{self._max_rows} 行）"),
            "hint": ("把已完成进度/中间结果落盘到 /workspace/work/ 并结束本次脚本（打印进度摘要、exit 0），"
                     "下一次 bash 读取 checkpoint 续跑；不要重复已完成的键批。"),
        }

    async def handle_request(self, req: Any) -> dict[str, Any]:
        """处理一条桥请求（与 socket 传输解耦，便于契约测试直接调用）。"""
        if not isinstance(req, dict):
            return {"ok": False, "error_code": "INVALID_BRIDGE_REQUEST", "retryable": False,
                    "row_count": None, "rows": None, "error": "请求必须是 JSON 对象"}
        if req.get("tool") != "run_semantic_query":
            return {"ok": False, "error_code": "TOOL_NOT_ALLOWED_IN_SANDBOX_BRIDGE",
                    "retryable": False, "row_count": None, "rows": None,
                    "error": "沙箱语义桥只分发 run_semantic_query；SQL/写工具/ask_user 等工具在桥内不可调用"}
        args = req.get("args") if req.get("args") is not None else {}
        if not isinstance(args, dict):
            return {"ok": False, "error_code": "INVALID_INTENT_SHAPE", "retryable": True,
                    "row_count": None, "rows": None, "error": "args 必须是对象"}
        extra_keys = set(args.keys()) - _ALLOWED_ARG_KEYS
        if extra_keys:
            return {"ok": False, "error_code": "INVALID_INTENT_FIELD", "retryable": True,
                    "row_count": None, "rows": None,
                    "error": f"桥参数不接受字段 {sorted(extra_keys)}：只允许 intent/intent_json 与业务名 site/datasource"}
        for k in ("site", "datasource"):
            if k in args and args[k] is not None and not isinstance(args[k], str):
                return {"ok": False, "error_code": "INVALID_INTENT_FIELD", "retryable": True,
                        "row_count": None, "rows": None, "error": f"{k} 必须是字符串业务名"}

        raw_intent = args.get("intent") if args.get("intent") is not None else args.get("intent_json")
        if isinstance(raw_intent, str):
            try:
                raw_intent = json.loads(raw_intent)
            except ValueError:
                return {"ok": False, "error_code": "INVALID_INTENT_SHAPE", "retryable": True,
                        "row_count": None, "rows": None, "error": "intent/intent_json 不是合法 JSON 对象字符串"}
        if not isinstance(raw_intent, dict):
            return {"ok": False, "error_code": "INVALID_INTENT_SHAPE", "retryable": True,
                    "row_count": None, "rows": None, "error": "intent 必须是 JSON 对象（不能是数组/标量）"}

        if self._sem is None:
            self._sem = asyncio.Semaphore(self._concurrency)
        if self._budget_exceeded or self._calls >= self._max_calls or self._rows_fetched >= self._max_rows:
            return self._budget_error()

        async with self._sem:
            if self._budget_exceeded or self._calls >= self._max_calls or self._rows_fetched >= self._max_rows:
                return self._budget_error()
            self._inflight += 1
            self._peak_inflight = max(self._peak_inflight, self._inflight)
            try:
                return await self._execute_guarded(raw_intent, args)
            finally:
                self._inflight -= 1

    async def _execute_guarded(self, raw_intent: dict, args: dict) -> dict[str, Any]:
        from backend.modules.mind.execution import slash_commands
        from backend.modules.mind.execution.resource_guard import (
            ResourceScopeError,
            validate_tool_resources,
        )
        from backend.modules.mind.execution.session_workspace import run_owned_sync
        from backend.modules.mind.execution.sdk_tools import context as ctxmod
        from backend.modules.mind.execution.sdk_tools import semantic_query as sq
        from backend.modules.mind.execution.tool_policy import check_tool

        payload = copy.deepcopy(raw_intent)
        bad_keys = [k for k in payload if k in _FORBIDDEN_INTENT_KEYS and payload[k] is not None]
        if bad_keys:
            return {"ok": False, "error_code": "INVALID_INTENT_FIELD", "retryable": True,
                    "row_count": None, "rows": None,
                    "error": f"语义桥只接受业务名 site/datasource，不接受 {bad_keys} 身份标识"}
        site = str(args.get("site") or "").strip()
        ds_name = str(args.get("datasource") or "").strip()
        if site:
            payload["site"] = site
        if ds_name:
            payload["datasource"] = ds_name

        lim = payload.get("limit")
        if lim is None:
            payload["limit"] = SEMANTIC_BATCH_DEFAULT_ROWS
        elif isinstance(lim, bool) or not isinstance(lim, int) or lim < 1:
            return {"ok": False, "error_code": "INVALID_INTENT_FIELD", "retryable": True,
                    "row_count": None, "rows": None,
                    "error": f"intent.limit 必须是 ≥1 的整数（当前 {lim!r}），单批上限 {SEMANTIC_BATCH_MAX_ROWS}"}
        elif int(lim) > SEMANTIC_BATCH_MAX_ROWS:
            return {"ok": False, "error_code": "BATCH_LIMIT_EXCEEDED", "retryable": True,
                    "max_limit": SEMANTIC_BATCH_MAX_ROWS, "row_count": None, "rows": None,
                    "error": f"单批 limit={lim} 超过桥上限 {SEMANTIC_BATCH_MAX_ROWS}（SQL 未下发数据源）",
                    "hint": "请改用 iter_semantic_pages / fetch_all 自动分页拉取多页，不要加大单批 limit。"}

        req_ctx = copy.copy(self.base_ctx)
        req_ctx.extra = dict(getattr(self.base_ctx, "extra", None) or {})
        guard_args: dict[str, Any] = {
            "intent_json": json.dumps(payload, ensure_ascii=False, default=str),
        }
        if site:
            guard_args["site"] = site
        if ds_name:
            guard_args["datasource"] = ds_name

        def _sync_guards():
            mode = str((req_ctx.extra or {}).get("chat_mode") or "").strip().lower()
            deny = slash_commands.deny_reason_for_tool(mode, "run_semantic_query")
            if deny:
                raise PermissionError(deny)
            check_tool(req_ctx, RUN_SEMANTIC_QUALIFIED)
            validate_tool_resources(req_ctx, RUN_SEMANTIC_QUALIFIED, guard_args)

        token = ctxmod.set_execution_context(req_ctx)
        try:
            try:
                await run_owned_sync(_sync_guards)
            except PermissionError as exc:
                meta = _tool_error_meta("GOVERNANCE_BLOCKED")
                return {"ok": False, "error_code": meta["error_code"], "stage": meta["stage"],
                        "retryable": False, "retry_hint": meta["retry_hint"],
                        "row_count": None, "rows": None, "error": str(exc)[:500]}
            except ResourceScopeError as exc:
                meta = _tool_error_meta("GOVERNANCE_BLOCKED")
                return {"ok": False, "error_code": meta["error_code"], "stage": meta["stage"],
                        "retryable": False, "retry_hint": meta["retry_hint"],
                        "row_count": None, "rows": None, "error": str(exc)[:500]}
            except ValueError as exc:
                return {"ok": False, "error_code": "INVALID_INTENT_FIELD", "retryable": True,
                        "row_count": None, "rows": None, "error": str(exc)[:500]}
            except Exception as exc:  # noqa: BLE001
                logger.warning("[sandbox_semantic_bridge] guard failed: %s: %s", type(exc).__name__, str(exc)[:200])
                return {"ok": False, "error_code": "GOVERNANCE_BLOCKED", "retryable": False,
                        "row_count": None, "rows": None, "error": "语义桥权限或资源校验未通过，本次未取数"}

            self._calls += 1
            try:
                if self._core_fn is not None:
                    res, is_err = await self._core_fn(payload, req_ctx)
                else:
                    res, is_err = await sq.execute_semantic_core(
                        payload, req_ctx, row_limit=None, llm_preview=False, allow_partial=False)
            except Exception as exc:  # noqa: BLE001
                logger.error("[sandbox_semantic_bridge] core error: %s", type(exc).__name__)
                return {"ok": False, "error_code": "INTERNAL_EXECUTION_ERROR", "retryable": True,
                        "row_count": None, "rows": None, "columns": None,
                        "error": "语义查询内部执行异常，未返回本页数据"}

            # 与 compat.guarded 同口径：查询返回后复查实时撤权
            try:
                await run_owned_sync(check_tool, req_ctx, RUN_SEMANTIC_QUALIFIED)
            except Exception:  # noqa: BLE001
                meta = _tool_error_meta("GOVERNANCE_BLOCKED")
                return {"ok": False, "error_code": meta["error_code"], "stage": meta["stage"],
                        "retryable": False, "retry_hint": meta["retry_hint"],
                        "row_count": None, "rows": None,
                        "error": "查询完成前授权已被撤销或权限发生变化，结果已丢弃"}

            if not isinstance(res, dict):
                return {"ok": False, "error_code": "INTERNAL_EXECUTION_ERROR", "retryable": True,
                        "row_count": None, "rows": None, "columns": None,
                        "error": "语义核心返回非对象结果"}
            clean = {k: v for k, v in res.items() if k not in _STRIP_RESPONSE_KEYS}
            ok_flag = bool(clean.get("ok", not is_err and not clean.get("error")))
            if is_err and "ok" not in clean:
                ok_flag = False
            clean["ok"] = ok_flag

            if ok_flag:
                rows_list = clean.get("rows") if isinstance(clean.get("rows"), list) else []
                page_rows = len(rows_list)
                if self._rows_fetched + page_rows > self._max_rows:
                    return self._budget_error()
                self._rows_fetched += page_rows
            else:
                clean["row_count"] = None
                clean["rows"] = None

            # 单行 JSON 字节预算：超 16MB 绝不截断冒充完整页
            size_bytes = len(json.dumps(clean, ensure_ascii=False, default=str).encode("utf-8"))
            if size_bytes > MAX_BRIDGE_RESPONSE_BYTES:
                return {"ok": False, "error_code": "PAGE_BYTES_TOO_LARGE", "retryable": True,
                        "row_count": None, "rows": None, "max_bytes": MAX_BRIDGE_RESPONSE_BYTES,
                        "error": (f"本页 JSON 字节 {size_bytes} 超过桥单页上限 {MAX_BRIDGE_RESPONSE_BYTES}，"
                                  "未截断交付（未计入返回行）"),
                        "hint": "请减小单页 page_size/limit（如降到 500）或减少非必要高基数字段维度。"}
            return clean
        finally:
            ctxmod._context_var.reset(token)
