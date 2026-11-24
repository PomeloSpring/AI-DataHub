"""DataHub 与部署方登记的 MySQL 查询网关之间的配置及错误契约。"""
import json
import os
from urllib.parse import urlsplit

from backend.common import config


def partner_gateway(ref: str) -> tuple[str, str, int]:
    """从部署配置解析 HTTP 或 HTTPS 端点、Bearer 和结果字节数上限。"""
    try:
        gateways = json.loads(config.MYSQL_PARTNER_GATEWAYS)
        entry = gateways[ref]
        base = entry["base_url"].rstrip("/")
        url = urlsplit(base)
        if (url.scheme not in ("http", "https") or not url.hostname or url.port == 0 or url.username is not None
                or url.password is not None or url.query or url.fragment
                or "\\" in base or any(ch.isspace() for ch in base)):
            raise ValueError()
        token = os.environ[entry["token_env"]]
        if not token or not token.isascii() or not all(33 <= ord(c) <= 126 for c in token):
            raise ValueError()
        cap = entry.get("max_response_bytes", 64 * 1024 * 1024)
        if type(cap) is not int or cap <= 0:
            raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("MySQL 查询网关未配置或配置无效，请检查部署配置和服务令牌") from None
    return base + "/v1/open/partner", token, cap


class PartnerQueryError(RuntimeError):
    """受信任的 partner 错误响应，供 SQL、语义查询及 HTTP API 共用。"""
    safe_business_message = True
    exec_category = "mysql_partner"

    def __init__(self, status: int, code: str, message: str, request_id: str):
        self.status = status
        self.payload = {"code": code, "message": message, "request_id": request_id}
        super().__init__(f"{code}: {message} [{request_id}]")
