"""远程 MySQL 数据源的 HTTP 端点、凭据和错误契约。"""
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
