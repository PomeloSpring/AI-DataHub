"""将最终 MySQL SQL 发送到数据源保存的完整 HTTP 端点。"""
import json
import logging
import re
from uuid import uuid4

import httpx
import pyarrow as pa

from backend.common.crypto import decrypt_password
from backend.common.db.datasource_db import resolve_timeouts, source_extra
from backend.common.partner_query import PartnerQueryError, gateway_response_limit, gateway_url, validate_gateway_token
from backend.semantics.execution.cache import from_ipc

logger = logging.getLogger(__name__)
ARROW_STREAM = "application/vnd.apache.arrow.stream"


def _read_response(response: httpx.Response, request_id: str, token: str, byte_limit: int) -> pa.Table:
    """读取一个有界的完整响应，将网关业务错误与协议损坏分开。"""
    if response.headers.get("X-Request-ID", request_id) != request_id:
        raise ValueError("响应追踪号不匹配")
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    status = response.status_code
    if status == 200 and media == ARROW_STREAM:
        limit = byte_limit
    elif 400 <= status < 600 and media == "application/json":
        limit = 16384
    else:
        raise ValueError("无效的网关状态码或响应类型")

    length = response.headers.get("content-length")
    data = bytearray()
    for chunk in response.iter_bytes(chunk_size=65536):
        if len(data) + len(chunk) > limit:
            raise PartnerQueryError(502, "RESULT_TOO_LARGE", "网关响应超过字节上限", request_id)
        data.extend(chunk)
    if length is not None and response.headers.get("content-encoding", "identity").lower() == "identity":
        if int(length) != len(data):
            raise ValueError("响应长度不符")
    if status == 200:
        # Arrow 允许 EOF 终止。无长度承诺时需要 EOS，以区分批次边界上的断流。
        if length is None and not data.endswith(b"\xff\xff\xff\xff\x00\x00\x00\x00"):
            raise ValueError("Arrow 流缺少结束标记")
        return from_ipc(data)

    error = json.loads(data)
    if not isinstance(error, dict) or error.get("request_id") != request_id:
        raise ValueError("无效错误响应")
    code, message = error.get("code"), error.get("message")
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code):
        raise ValueError("无效错误码")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("缺少错误消息")
    message = " ".join(message.replace(token, "[已隐藏]").split())[:1000]
    raise PartnerQueryError(status, code, message, request_id)


class RemoteHttpConnector:
    db_type = "mysql"

    def __init__(self, config: dict):
        self.config = config

    def execute_pushdown(self, sql: str, *, timeout_sec: int | None = None,
                         max_rows: int | None = None) -> pa.Table:
        request_id = uuid4().hex
        extra = source_extra(self.config)
        try:
            url = gateway_url(extra.get("gateway_url"))
            byte_limit = gateway_response_limit(extra)
            source = extra.get("remote_datasource")
            if not isinstance(source, str) or not source.strip():
                raise ValueError("缺少远端源名")
        except ValueError as exc:
            raise PartnerQueryError(503, "GATEWAY_CONFIG", str(exc), request_id) from None
        try:
            token = validate_gateway_token(decrypt_password(self.config.get("password") or ""))
        except ValueError:
            raise PartnerQueryError(503, "GATEWAY_CONFIG", "请在数据源页面重新保存 Bearer Token", request_id) from None
        connect_sec, read_sec = resolve_timeouts(self.config, timeout_sec=timeout_sec)
        body = {"request_id": request_id, "datasource": source,
                "sql": sql, "timeout_ms": read_sec * 1000}
        if max_rows is not None:
            body["max_rows"] = max_rows
        headers = {"Authorization": f"Bearer {token}", "Accept": ARROW_STREAM, "Accept-Encoding": "identity"}
        logger.info("MySQL partner datasource=%s request_id=%s", source, request_id)
        try:
            with httpx.Client(timeout=httpx.Timeout(read_sec, connect=connect_sec),
                              follow_redirects=False) as client:
                with client.stream("POST", url, headers=headers, json=body) as response:
                    table = _read_response(response, request_id, token, byte_limit)
            if max_rows is not None and table.num_rows > max_rows:
                raise PartnerQueryError(422, "ROW_LIMIT_EXCEEDED", "网关结果超过行数上限", request_id)
            return table
        except httpx.TimeoutException:
            raise PartnerQueryError(504, "QUERY_TIMEOUT", "查询网关响应超时", request_id) from None
        except httpx.InvalidURL:
            raise PartnerQueryError(503, "GATEWAY_CONFIG", "查询网关地址无效", request_id) from None
        except httpx.RequestError:
            raise PartnerQueryError(502, "GATEWAY_UNAVAILABLE", "查询网关连接失败或响应中断", request_id) from None
        except (ValueError, pa.ArrowException, OSError):
            raise PartnerQueryError(502, "INVALID_RESPONSE", "查询网关响应格式无效", request_id) from None
