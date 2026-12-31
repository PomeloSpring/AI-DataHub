"""catalog 工具组 — 元数据检索(search_metadata / get_table_schema / list_datasources).

handler 为 SDK 无关的纯函数(读 ContextVar 上下文、调 service 层),
由 build_catalog_server(backend) 用指定 SDK(qoder/claude)的 @tool 包装。
"""

import asyncio
import json
import logging
from typing import Annotated, Optional

logger = logging.getLogger(__name__)

#: 检索/目录类工具的单次下发预算。按模型实际收到的紧凑 JSON 正文度量，
#: 不是内存对象大小，也不是落库/前端展示截断长度。另留 1K 给工具边界技能细则，
#: 保证「业务结果 + 自动附带细则」的整次工具输出仍不超过 16K。
MAX_TOOL_RESULT_CHARS = 16000
MAX_TOOL_PAYLOAD_CHARS = MAX_TOOL_RESULT_CHARS - 1000


def compact_json(payload) -> str:
    """工具下发的统一序列化口径；预算与真实正文必须同一把尺。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def payload_chars(payload) -> int:
    return len(compact_json(payload))


def enforce_payload_budget(payload, max_chars: int, tool_name: str):
    """硬预算：超限时显式拒绝不完整结果，绝不交给运行时静默落盘成文件指针。"""
    if payload_chars(payload) <= max_chars:
        return payload
    original = payload_chars(payload)
    logger.error("[%s] 工具输出 %s 字符，超过下发预算 %s", tool_name, original, max_chars)
    return {
        "error": f"{tool_name} 输出超过单次下发预算，已停止发送不完整结果；请缩小检索范围后重试。",
        "code": "TOOL_OUTPUT_BUDGET_EXCEEDED",
        "truncated": True,
        "original_chars": original,
        "max_chars": max_chars,
    }


def _text(data, is_error: bool = False, *, compact: bool = False,
          max_chars: int | None = None, tool_name: str = "tool") -> dict:
    """统一 CallToolResult 构造(content 块 + MCP 标准 isError 键).

    ``compact=True`` 用于检索/目录工具，避免 indent 空白把已通过预算的结果再次撑大；
    ``max_chars`` 是最后一道硬闸门，超限返回可诊断错误而不是半份 JSON；
    ``tool_name`` 只进超限文案（让模型知道是哪个工具超了，不是笼统的 tool）。
    """
    if max_chars is not None and not isinstance(data, str):
        data = enforce_payload_budget(data, max_chars, tool_name)
        is_error = is_error or bool(isinstance(data, dict)
                                   and data.get("code") == "TOOL_OUTPUT_BUDGET_EXCEEDED")
    if isinstance(data, str):
        text = data
    elif compact:
        text = compact_json(data)
    else:
        text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    return {"content": [{"type": "text", "text": text}], **({"isError": True} if is_error else {})}


def record_execute_error(tool_name: str, exc: Exception) -> None:
    """把执行阶段原始引擎错因写入管理端观测 trace（供运维区分编译缺陷/连接故障/权限拦截）。

    护栏 §7：原始报错栈只进服务端日志 + admin trace，**绝不**回给 LLM/前端（对外仍由调用方
    回脱敏文案）；护栏 §9 / FDE §4：观测未开启即 no-op、本函数永不抛出、不影响取数主链路。
    """
    import traceback
    detail = f"{type(exc).__name__}: {exc}"
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    logger.error("[%s] 执行失败（原始错因，仅服务端/管理端 trace）: %s\n%s", tool_name, detail, tb)
    try:
        from backend.observability import record_span
        record_span(kind="tool_call", name=tool_name, status="error",
                    error_text=f"{detail}\n{tb}")
    except Exception as e:  # noqa: BLE001 — 观测写入不得影响主链路
        logger.debug("[%s] record_execute_error trace write skipped: %s", tool_name, e)


# §7 数据源黑盒：物理元数据回给 LLM 前剥除内部 id（datasource_id/行 id），
# 仅保留写 SQL 所需的建模信息（表名/列名/类型/注释/business_desc 等）。
_PHYSICAL_ID_KEYS = {"datasource_id", "id"}


def _ds_name_map() -> dict:
    """数据源 id→业务名映射(元数据查询): 剥物理 id 时以业务名补位, 供 LLM 按名选源
    (waker-datasource-domain §2: 只出业务名, 不出内部 id)。"""
    from backend.common.db import execute_query
    try:
        rows = execute_query("SELECT id, name FROM adh_datasources") or []
        return {int(r["id"]): (r.get("name") or "") for r in rows if r.get("id")}
    except Exception as e:  # noqa: BLE001 — 映射失败不阻断检索, 缺名处标未知
        logger.debug("ds name map unavailable: %s", e)
        return {}


def _strip_physical_ids(obj, ds_names: dict | None = None):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _PHYSICAL_ID_KEYS:
                if k == "datasource_id":
                    # 剥内部 id, 但以业务名补位(否则 LLM 无从知道表在哪个源, 会猜错源)
                    name = ""
                    try:
                        name = (ds_names or {}).get(int(v), "") if v else ""
                    except (TypeError, ValueError):
                        name = ""
                    out["datasource"] = name or "未知数据源"
                continue
            out[k] = _strip_physical_ids(v, ds_names)
        return out
    if isinstance(obj, list):
        return [_strip_physical_ids(x, ds_names) for x in obj]
    return obj


def _global_search_with_global(keyword: str, search_type, workspace_id: int, limit: int) -> dict:
    """目录搜索:本工作空间 + 全局(workspace_id=0)元数据合并去重."""
    from backend.modules.catalog.services import catalog_service

    result = catalog_service.global_search(keyword, search_type, workspace_id, limit)
    if workspace_id:
        global_result = catalog_service.global_search(keyword, search_type, 0, limit)
        for key in ("tables", "columns", "metrics", "terms"):
            seen = {item.get("id") for item in result.get(key, [])}
            merged = list(result.get(key, []))
            for item in global_result.get(key, []):
                if item.get("id") not in seen:
                    merged.append(item)
            result[key] = merged[:limit]
    return result


def _get_table_detail_with_global(table_name: str, workspace_id: int):
    """表详情:先查本工作空间,未命中回退全局元数据."""
    from backend.modules.catalog.services import catalog_service

    result = catalog_service.get_table_detail(table_name, workspace_id)
    if not result and workspace_id:
        result = catalog_service.get_table_detail(table_name, 0)
    return result


# ── 工具 handler(SDK 无关) ─────────────────────────────────────

def _aggregate_tables_by_name(rows: list[dict], allowed_ids, ds_names: dict) -> list[dict]:
    """同名表跨源聚合：附角色授权集内包含该表的源业务名列表（available_datasources）。

    显式给定 allowed_ids（含空列表）时只聚合授权集内源的行，防未授权源名/描述泄露。
    """
    allowed_set = None if allowed_ids is None else {
        int(i) for i in allowed_ids if str(i or "").strip() != ""}
    grouped: dict[str, list[dict]] = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        try:
            ds_id = int(r.get("datasource_id") or 0)
        except (TypeError, ValueError):
            ds_id = 0
        if allowed_set is not None and ds_id not in allowed_set:
            continue
        grouped.setdefault(str(r.get("table_name") or ""), []).append(r)
    out = []
    for tname, grp in grouped.items():
        base = dict(grp[0])
        names = []
        for r in grp:
            ds_id = int(r.get("datasource_id") or 0)
            nm = ds_names.get(ds_id) or ""
            if nm and nm not in names:
                names.append(nm)
        base["available_datasources"] = sorted(names)
        base.pop("datasource_id", None)
        out.append(base)
    return out


async def search_metadata(args):
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    try:
        result = await asyncio.to_thread(
            _global_search_with_global,
            args.get("query", ""),
            args.get("type"),
            ctx.workspace_id,
            10,
        )
        ds_names = _ds_name_map()
        extra = (getattr(ctx, "extra", None) or {})
        allowed_ids = extra.get("available_datasource_ids")
        result["tables"] = _aggregate_tables_by_name(result.get("tables") or [], allowed_ids, ds_names)
        result["search_note"] = (
            "tables 已按 table_name 聚合（支持驼峰/下划线等价匹配）；available_datasources 给出当前角色授权集内"
            "包含该表的数据源业务名，执行 SQL 前仍需用 site/datasource 明确目标源，服务端不替模型猜源。")
        return _text(_strip_physical_ids(result, ds_names),
                     compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS,
                     tool_name="search_metadata")
    except Exception as e:
        logger.error("search_metadata error: %s", e)
        return _text({"error": str(e)}, is_error=True)


async def get_table_schema(args):
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    try:
        result = await asyncio.to_thread(
            _get_table_detail_with_global,
            args["table_name"],
            ctx.workspace_id,
        )
        if not result:
            return _text({"error": f"Table '{args['table_name']}' not found"}, is_error=True)
        # 宽表（几百列）不接预算就会被 SDK 静默落盘成文件指针：模型读不到结构，
        # 转去 bash 找文件又因沙箱路径不同失败。超限显式拒绝（不截断成半份 schema）。
        return _text(_strip_physical_ids(result, _ds_name_map()),
                     compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS,
                     tool_name="get_table_schema")
    except Exception as e:
        logger.error("get_table_schema error: %s", e)
        return _text({"error": str(e)}, is_error=True)


async def list_datasources(args):
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context

    ctx = get_execution_context()
    try:
        from backend.modules.catalog.services.datasource_service import datasource_service
        rows = await datasource_service.list_datasources(
            workspace_id=ctx.workspace_id, user_id=ctx.user_id)
        return _text({"datasources": rows, "total": len(rows)},
                     compact=True, max_chars=MAX_TOOL_PAYLOAD_CHARS,
                     tool_name="list_datasources")
    except Exception as e:
        logger.error("list_datasources error: %s", e)
        return _text({"error": str(e)}, is_error=True)


# 工具元信息(name / description / schema / annotations)
TOOL_SPECS = [
    {
        "name": "search_metadata",
        "description": (
            "Search the data catalog for tables, columns, metrics and business terms by keyword. "
            "Supports camelCase / snake_case equivalence (e.g. userCode matches user_code) and searches "
            "table_name/table_comment/table_business_desc/keywords/domain_tag/column_name. "
            "Returned tables are aggregated by table_name with available_datasources (business names within "
            "your role authorization) — pick site/datasource explicitly before executing SQL. "
            "Prefer specific keywords (e.g. 'orders', '用户')."
        ),
        "schema": {
            "query": Annotated[str, "Search keyword, e.g. '用户' or 'sales'; empty means list all"],
            "type": Annotated[Optional[str], "Optional filter: table | column | metric | term"],
        },
        "handler": search_metadata,
    },
    {
        "name": "get_table_schema",
        "description": (
            "Get the full schema of one table: columns, types, comments and sensitivity flags. "
            "Call this for each table you plan to use in SQL."
        ),
        "schema": {"table_name": Annotated[str, "Exact table name, e.g. 'adh_users'"]},
        "handler": get_table_schema,
    },
    {
        "name": "list_datasources",
        "description": (
            "List the datasources you are authorized to use in the current workspace, each with its business name and db_type. "
            "Use the returned name as the 'datasource' argument of check_sql/execute_sql to target a specific source in multi-source "
            "scenarios; omit it to use the session-selected source. Internal ids are never exposed."
        ),
        "schema": {},
        "handler": list_datasources,
    },
]

READONLY_ANNOTATIONS = {"readOnlyHint": True}


def build_catalog_server(backend: str = "qoder", tool_names=None):
    """构建 catalog 进程内 MCP server(qoder / claude).

    tool_names 给定时只注册被选中的工具(AS-BOT 粒度的逐个工具权限控制);
    为空则注册本组全部工具。
    """
    from backend.modules.mind.execution.sdk_tools.compat import make_server, make_tool

    specs = TOOL_SPECS
    if tool_names is not None:
        selected = set(tool_names)
        specs = [s for s in TOOL_SPECS if s["name"] in selected]
    tools = [
        make_tool(backend, s["name"], s["description"], s["schema"],
                  s["handler"], annotations=READONLY_ANNOTATIONS)
        for s in specs
    ]
    return make_server(backend, "datahub_catalog", tools)


# 湖仓实时目录工具放在文件末尾挂载：lake_tools 复用本模块的 _text / MAX_TOOL_PAYLOAD_CHARS，
# 避免顶层互相 import 时 _text 尚未定义。
from backend.modules.mind.execution.sdk_tools.lake_tools import (  # noqa: E402
    EXPLORE_TOOL_SPEC, explore_lakehouse,
)

TOOL_SPECS.append({**EXPLORE_TOOL_SPEC, "handler": explore_lakehouse})
