"""对外 MCP 网关访问令牌（PAT）：只负责「token → 身份」，不承载任何权限。

令牌上**不存**工具清单、数据源或权限码 —— 那些每次调用按身份实时解析
（`tool_policy.resolve_policy` + `resource_guard.bind_resources`），令牌上只有身份与一枚
历史遗留的 `tool_scope` 列（见下）。因此：
- 撤权（改角色 / 换绑 AS-BOT / 收回数据源）在下一个工具边界立即生效；
- 令牌只负责「这个调用是谁」，答错就是 401，不存在「凭令牌多拿到能力」的路径。

`tool_scope` 自 2026-12-15 起**不再参与裁决**：网关不设令牌范围档位，能不能写完全由
令牌绑定的用户身份决定（角色权限码 + AS-BOT 逐工具授权）。签发接口与 `create_token`
都对它**显式拒收**（不做“存了不生效”的静默丢弃）；库里该列保留历史值与默认值，仅供排查。

明文只在签发时返回一次；库里只留 sha256（令牌是随机高熵串，无字典攻击面，
且网关要按 token 直接定位行 —— bcrypt 只能逐行比对）。
"""
import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta

from backend.common.db import execute_query, execute_write

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "adh_mcp_"
# 展示用前缀长度：够认出是哪一枚，不足以被暴力补全。
PREFIX_CHARS = len(TOKEN_PREFIX) + 8

SCOPE_READONLY = "readonly"
# 历史值：网关不设范围档位，该列不再参与任何裁决（仅存量行仍带这个值，供排查）。
SCOPE_FULL = "full"

STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"
STATUS_EXPIRED = "expired"

# last_used_at 的写节流窗口：网关每个请求都要用令牌，分钟级写一次足够回答
# 「这枚令牌还在用吗」，避免把鉴权热路径变成写热点。
_LAST_USED_THROTTLE_MINUTES = 5


class TokenError(ValueError):
    """令牌签发/管理参数错误（可操作文案，不含内部标识）。"""


def generate_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def token_prefix(token: str) -> str:
    return str(token or "")[:PREFIX_CHARS]


def create_token(*, name: str, user_id: int, workspace_id: int = 0, as_bot_key: str = "",
                 tool_scope: str | None = None, expires_in_days: int | None = None,
                 created_by: int = 0) -> dict:
    """签发一枚令牌；返回含**明文**的 dict（明文只此一次，库里只留哈希）。

    网关**不设令牌范围档位**：`tool_scope` 不是入参 —— 传了就显式拒收（TokenError），
    不做“存了不生效”的静默丢弃；能不能写只看令牌绑定身份的角色权限码与 AS-BOT 授权。
    库里该列仍写入 `readonly`（与 DB 默认值一致），但不参与任何裁决。
    """
    name = str(name or "").strip()
    if not name:
        raise TokenError("请填写令牌用途备注")
    uid = int(user_id or 0)
    if uid <= 0:
        raise TokenError("令牌必须绑定一个用户（身份唯一来源）")
    if tool_scope is not None:
        raise TokenError(
            "网关不设令牌范围档位：能不能写由令牌绑定身份的角色权限码与 AS-BOT 授权决定，"
            "请勿传 tool_scope")
    expires_at = None
    if expires_in_days is not None:
        days = int(expires_in_days)
        if days <= 0 or days > 3650:
            raise TokenError("有效期必须是 1~3650 天")
        expires_at = datetime.now() + timedelta(days=days)
    token = generate_token()
    token_hash = hash_token(token)
    from backend.common.db import execute_insert
    token_id = execute_insert(
        "INSERT INTO adh_mcp_access_tokens "
        "(name, token_prefix, token_hash, user_id, workspace_id, as_bot_key, tool_scope, "
        " status, expires_at, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (name, token_prefix(token), token_hash, uid, int(workspace_id or 0),
         str(as_bot_key or "").strip(), SCOPE_READONLY, STATUS_ACTIVE, expires_at,
         int(created_by or 0)))
    return {"id": int(token_id), "name": name, "token": token,
            "token_prefix": token_prefix(token), "user_id": uid,
            "workspace_id": int(workspace_id or 0),
            "as_bot_key": str(as_bot_key or "").strip(), "tool_scope": SCOPE_READONLY,
            "expires_at": expires_at.strftime("%Y-%m-%d %H:%M:%S") if expires_at else ""}


def list_tokens(*, user_id: int = 0) -> list[dict]:
    """令牌清单（**永不含哈希与明文**），按签发时间倒序。

    额外给 `effective_status`：把「已过期」从 `status=active` 里分出来 ——
    库里 status 只记吊销，过期是时间事实，不派生出来管理员会以为它还能用。
    """
    sql = ("SELECT id, name, token_prefix, user_id, workspace_id, as_bot_key, tool_scope, "
           "status, expires_at, last_used_at, created_by, created_at "
           "FROM adh_mcp_access_tokens")
    params: tuple = ()
    if int(user_id or 0) > 0:
        sql += " WHERE user_id=%s"
        params = (int(user_id),)
    sql += " ORDER BY id DESC LIMIT 500"
    rows = execute_query(sql, params) or []
    return [{**dict(r),
             "effective_status": _effective_status(r.get("status"), r.get("expires_at")),
             "expires_at": _fmt(r.get("expires_at")),
             "last_used_at": _fmt(r.get("last_used_at")),
             "created_at": _fmt(r.get("created_at"))} for r in rows]


def _effective_status(status, expires_at) -> str:
    if str(status or "") != STATUS_ACTIVE:
        return STATUS_REVOKED
    if expires_at is not None and expires_at <= datetime.now():
        return STATUS_EXPIRED
    return STATUS_ACTIVE


def revoke_token(token_id: int) -> bool:
    """吊销：状态置 revoked，下一次调用即 401（网关每个请求实读）。"""
    affected = execute_write(
        "UPDATE adh_mcp_access_tokens SET status=%s WHERE id=%s AND status=%s",
        (STATUS_REVOKED, int(token_id or 0), STATUS_ACTIVE))
    return bool(affected)


def delete_token(token_id: int) -> bool:
    """硬删除一枚**已失效**（已吊销 / 已过期）的令牌行；仍可用的显式拒绝。

    为什么限定「已失效」：吊销是「立刻失效但留痕」，删除是「清理」。仍可用的令牌
    直接删掉，等于跳过吊销把撤权动作与审计线索一起抹掉——那不是清理，是替管理员
    做了他没做的决定（no-silent-degradation：拒绝必须带可操作原因，不静默删）。

    失效判定复用 `_effective_status`（与 `authenticate` / `is_active` 同一口径），
    DELETE 语句不再带时间条件，避免引入第二套时钟判断。令牌没有「重新激活」路径，
    状态只会 active → revoked 单向走，预检后再删不存在竞态放大。
    """
    tid = int(token_id or 0)
    if tid <= 0:
        raise TokenError("令牌 id 无效")
    row = execute_query(
        "SELECT id, status, expires_at FROM adh_mcp_access_tokens WHERE id=%s",
        (tid,), fetchone=True)
    if not row:
        return False
    if _effective_status(row.get("status"), row.get("expires_at")) == STATUS_ACTIVE:
        raise TokenError("令牌仍可用，请先吊销再删除")
    affected = execute_write("DELETE FROM adh_mcp_access_tokens WHERE id=%s", (tid,))
    return bool(affected)


def is_active(token_id: int) -> bool:
    """令牌是否仍可用（工具边界实时复核：吊销/过期必须在下一次调用就生效）。"""
    row = execute_query(
        "SELECT status, expires_at FROM adh_mcp_access_tokens WHERE id=%s",
        (int(token_id or 0),), fetchone=True)
    if not row or str(row.get("status") or "") != STATUS_ACTIVE:
        return False
    expires_at = row.get("expires_at")
    return expires_at is None or expires_at > datetime.now()


def authenticate(token: str) -> dict | None:
    """校验令牌并返回身份；无效/吊销/过期一律 None（调用方回 401，不区分原因）。

    身份只来自库里那一行，**绝不**从请求体或 header 的其它字段取（护栏 §2）。
    """
    raw = str(token or "").strip()
    if not raw.startswith(TOKEN_PREFIX) or len(raw) < PREFIX_CHARS:
        return None
    digest = hash_token(raw)
    row = execute_query(
        "SELECT id, name, token_hash, user_id, workspace_id, as_bot_key, tool_scope, status, "
        "expires_at, last_used_at FROM adh_mcp_access_tokens WHERE token_hash=%s",
        (digest,), fetchone=True)
    if not row:
        return None
    # 二次常量时间比对：唯一索引已定位到行，这里只防"哈希碰撞/脏数据"被当成通过。
    if not hmac.compare_digest(str(row.get("token_hash") or ""), digest):
        logger.error("[external_mcp] 令牌哈希比对不一致 id=%s", row.get("id"))
        return None
    if str(row.get("status") or "") != STATUS_ACTIVE:
        return None
    expires_at = row.get("expires_at")
    if expires_at is not None and expires_at <= datetime.now():
        return None
    _touch_last_used(int(row["id"]), row.get("last_used_at"))
    return {"token_id": int(row["id"]), "name": str(row.get("name") or ""),
            "user_id": int(row.get("user_id") or 0),
            "workspace_id": int(row.get("workspace_id") or 0),
            "as_bot_key": str(row.get("as_bot_key") or ""),
            "tool_scope": str(row.get("tool_scope") or SCOPE_READONLY)}


def _touch_last_used(token_id: int, last_used_at) -> None:
    try:
        execute_write(
            "UPDATE adh_mcp_access_tokens SET last_used_at=NOW() "
            "WHERE id=%s AND (last_used_at IS NULL "
            f"OR last_used_at < NOW() - INTERVAL {_LAST_USED_THROTTLE_MINUTES} MINUTE)",
            (token_id,))
    except Exception:  # noqa: BLE001 — 使用时间只是运维可见性，不能让鉴权因此失败
        logger.warning("[external_mcp] 更新令牌使用时间失败 id=%s", token_id, exc_info=True)


def _fmt(value) -> str:
    if value is None:
        return ""
    return value.strftime("%Y-%m-%d %H:%M:%S") if hasattr(value, "strftime") else str(value)
