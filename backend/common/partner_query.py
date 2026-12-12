"""远程 MySQL 数据源的 HTTP 端点、凭据和错误契约。"""
import json
import re
from uuid import uuid4

import httpx


def gateway_url(value: str) -> httpx.URL:
    """按客户端相同的 URL 规则验证完整端点，保留 path 和 query。"""
    if not isinstance(value, str) or not value:
        raise ValueError("请在数据源页面填写完整请求地址和 Bearer Token")
    if "\\" in value or "#" in value or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("查询网关请求地址包含无效字符")
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError):
        raise ValueError("查询网关请求地址无效") from None
    if (url.scheme not in ("http", "https") or not url.host or url.userinfo
            or (url.port is not None and not 1 <= url.port <= 65535)):
        raise ValueError("请填写完整的 HTTP 或 HTTPS 请求地址，凭据请填在 Token 字段")
    return url


def validate_gateway_token(token: str) -> str:
    if not isinstance(token, str) or not token or not all(33 <= ord(c) <= 126 for c in token):
        raise ValueError("请填写有效的 Bearer Token（只填令牌值）")
    # MySQL TEXT 最多 65535 字节。AES-GCM 加 28 字节，随后 Base64 按四字节分组。
    if len(token) > (65535 // 4) * 3 - 28:
        raise ValueError("Bearer Token 过长")
    return token


def gateway_response_limit(extra: dict) -> int:
    limit = extra.get("max_response_bytes", 64 * 1024 * 1024)
    if type(limit) is not int or limit <= 0:
        raise ValueError("网关响应字节上限必须为正整数")
    return limit


class PartnerQueryError(RuntimeError):
    """受信任的 partner 错误响应，供 SQL、语义查询及 HTTP API 共用。"""
    safe_business_message = True
    exec_category = "mysql_partner"

    def __init__(self, status: int, code: str, message: str, request_id: str):
        self.status = status
        self.payload = {"code": code, "message": message, "request_id": request_id}
        super().__init__(f"{code}: {message} [{request_id}]")


# 元数据响应（表/列清单 JSON）的字节上限：远端全库列结构全集，8 MiB 足够且防失控。
_METADATA_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def partner_metadata_request(row: dict, action: str, table: str = None) -> dict:
    """调用网关 metadata 操作（operation="metadata"），返回解析后的 JSON payload。

    row 必须是原始数据源行：extra_config 为 JSON 字符串或 dict，remote_http 源的
    password 存放**加密后的** Bearer Token，由本函数解密（与 RemoteHttpConnector
    同一口径；已解密的配置不可传入，二次解密会失败）。
    action: "list_tables" | "list_columns"（后者必须给 table）。

    契约与网关侧（mysql-mcp `docs/partner-metadata-api-plan.md` §2）逐字对齐，
    单侧改动即协议漂移——失败一律抛 PartnerQueryError（带 code/request_id），
    不返回空结果掩盖网关错误。
    """
    from backend.common.crypto import decrypt_password
    from backend.common.db.datasource_db import resolve_timeouts, source_extra

    request_id = uuid4().hex
    extra = source_extra(row)
    try:
        url = gateway_url(extra.get("gateway_url"))
        source = extra.get("remote_datasource")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("缺少远端源名")
        if action not in ("list_tables", "list_columns"):
            raise ValueError("元数据操作仅支持 list_tables/list_columns")
        if action == "list_columns" and not (isinstance(table, str) and table.strip()):
            raise ValueError("list_columns 需要表名")
    except ValueError as exc:
        raise PartnerQueryError(503, "GATEWAY_CONFIG", str(exc), request_id) from None
    try:
        token = validate_gateway_token(decrypt_password(row.get("password") or ""))
    except ValueError:
        raise PartnerQueryError(503, "GATEWAY_CONFIG", "请在数据源页面重新保存 Bearer Token", request_id) from None
    connect_sec, read_sec = resolve_timeouts(row)
    body = {"request_id": request_id, "datasource": source,
            "operation": "metadata", "action": action}
    if action == "list_columns":
        body["table"] = table
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json",
               "Accept-Encoding": "identity"}
    try:
        with httpx.Client(timeout=httpx.Timeout(read_sec, connect=connect_sec),
                          follow_redirects=False) as client:
            with client.stream("POST", url, headers=headers, json=body) as response:
                if response.headers.get("X-Request-ID", request_id) != request_id:
                    raise ValueError("响应追踪号不匹配")
                media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                status = response.status_code
                if media != "application/json" or not (status == 200 or 400 <= status < 600):
                    raise ValueError("无效的网关状态码或响应类型")
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(data) + len(chunk) > _METADATA_MAX_RESPONSE_BYTES:
                        raise PartnerQueryError(502, "RESULT_TOO_LARGE", "元数据响应超过字节上限", request_id)
                    data.extend(chunk)
        payload = json.loads(data)
    except httpx.TimeoutException:
        raise PartnerQueryError(504, "QUERY_TIMEOUT", "元数据网关响应超时", request_id) from None
    except httpx.InvalidURL:
        raise PartnerQueryError(503, "GATEWAY_CONFIG", "查询网关地址无效", request_id) from None
    except httpx.RequestError:
        raise PartnerQueryError(502, "GATEWAY_UNAVAILABLE", "查询网关连接失败或响应中断", request_id) from None
    except (ValueError, TypeError, RecursionError):
        raise PartnerQueryError(502, "INVALID_RESPONSE", "元数据网关响应格式无效", request_id) from None
    if not isinstance(payload, dict) or payload.get("request_id") != request_id:
        raise PartnerQueryError(502, "INVALID_RESPONSE", "元数据网关响应格式无效", request_id)
    if status == 200:
        return payload
    code, message = payload.get("code"), payload.get("message")
    if (not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code)
            or not isinstance(message, str) or not message.strip()):
        raise PartnerQueryError(502, "INVALID_RESPONSE", "元数据网关错误响应无效", request_id)
    message = " ".join(message.replace(token, "[已隐藏]").split())[:1000]
    raise PartnerQueryError(status, code, message, request_id)
