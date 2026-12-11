"""Auth Service — business logic for authentication, user management, and audit.

Uses bcrypt for password hashing, JWT for tokens, and the shared DB pool.
Sensitive fields (email, phone) are encrypted with AES-256-GCM.
"""
from __future__ import annotations
from backend.common.role_names import ADMIN_ROLE_NAME, is_admin_role

import logging
import time as _time
import re
from datetime import datetime, timedelta

import bcrypt
import jwt

from backend.common.config import ADH_SECRET_KEY
from backend.common.db import DBConnection, execute_query, execute_write
from backend.common.crypto import (
    DECRYPT_FAILED_HINT as _DECRYPT_FAILED_HINT,
    decrypt_field as _decrypt_field,
    encrypt_field as _encrypt_field,
    fingerprint as _fingerprint,
    normalize_email as _normalize_email,
)

logger = logging.getLogger(__name__)

# ── Security constants ──────────────────────────────────────────────────
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 24
REFRESH_TOKEN_EXPIRE_DAYS = 7
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_MINUTES = 15
MIN_PASSWORD_LENGTH = 8


# ── Sensitive field encryption helpers ──────────────────────────────────
# 实现已收敛到 backend/common/crypto.py（全平台一份）：历史上本模块与
# backend/common/auth.py 各写一份且行为不一致，修好的那份没人调，真正挂在
# /api/users 上的这份却把加密失败当 warning 后回退明文 —— 双口径本身就是缺陷。
# _encrypt_field 失败上抛 ValueError，调用方（create_user/update_user）把原因回给用户。


def _decrypt_user_row(row: dict) -> dict:
    """Decrypt sensitive fields in a user row."""
    if row:
        row["email"] = _decrypt_field(row.get("email", ""))
        row["phone"] = _decrypt_field(row.get("phone", ""))
    return row


def _decrypt_user_rows(rows: list) -> list:
    """Decrypt sensitive fields in a list of user rows."""
    return [_decrypt_user_row(row) for row in rows]


# ── Password utilities ──────────────────────────────────────────────────

def hash_password(password: str) -> str:
    """Hash a password using bcrypt."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, pw_hash: str) -> bool:
    """Verify a password against its bcrypt hash."""
    return bcrypt.checkpw(password.encode("utf-8"), pw_hash.encode("utf-8"))


def validate_password_strength(password: str) -> tuple[bool, str]:
    """Check password meets minimum requirements. Returns (valid, message)."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return False, f"密码长度不能少于{MIN_PASSWORD_LENGTH}个字符"
    if not re.search(r"[a-zA-Z]", password):
        return False, "密码必须包含字母"
    if not re.search(r"\d", password):
        return False, "密码必须包含数字"
    return True, ""


# ── JWT token utilities ─────────────────────────────────────────────────

def create_access_token(data: dict) -> str:
    """Create a JWT access token (24h expiry)."""
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
    to_encode.update({"exp": expire, "type": "access"})
    return jwt.encode(to_encode, ADH_SECRET_KEY, algorithm=ALGORITHM)


def create_refresh_token(data: dict) -> str:
    """Create a JWT refresh token (7d expiry)."""
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    to_encode.update({"exp": expire, "type": "refresh"})
    return jwt.encode(to_encode, ADH_SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> dict:
    """Decode and validate a JWT token."""
    return jwt.decode(token, ADH_SECRET_KEY, algorithms=[ALGORITHM])


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ts_id() -> int:
    return int(_time.time() * 1000)


# ── Authentication ──────────────────────────────────────────────────────

def login(username: str, password: str, ip_address: str = "") -> dict | None:
    """Authenticate user and return token pair, or None on failure.

    Returns dict with access_token, refresh_token, user info — or None.
    """
    _ensure_admin_user()

    # ── Local authentication ──
    return _local_login(username, password, ip_address)


def _local_login(username: str, password: str, ip_address: str) -> dict | None:
    """Local (bcrypt) authentication against adh_users table.

    ``username`` 是账号标识：含 ``@`` 按邮箱登录（email_hash 指纹命中，见
    :func:`_find_user_for_login`），否则按用户名。
    """
    try:
        user = _find_user_for_login(username)

        if not user:
            return None

        # Check account status
        if user["status"] == "disabled":
            return {"error": "disabled", "message": "账号已被禁用，请联系管理员"}

        # Check lockout
        if user.get("locked_until"):
            locked_until = user["locked_until"]
            if isinstance(locked_until, str):
                locked_until = datetime.strptime(locked_until, "%Y-%m-%d %H:%M:%S")
            if datetime.now() < locked_until:
                remaining = int((locked_until - datetime.now()).total_seconds() / 60) + 1
                return {"error": "locked", "message": f"账号已锁定，请{remaining}分钟后重试"}
            else:
                _reset_login_attempts(user["id"])

        # Check password
        if not verify_password(password, user["password_hash"]):
            _increment_login_attempts(user["id"], user["username"])
            return None

        # Success — reset attempts and update last_login
        _reset_login_attempts(user["id"])
        _update_last_login(user["id"])

        # 审计记真实账号名（邮箱登录时输入的是邮箱，审计主体必须是账号本身）
        log_audit(user["id"], user["username"], "login", detail="登录成功", ip_address=ip_address)

        token_data = {
            "sub": str(user["id"]),
            "user_id": user["id"],
            "username": user["username"],
            "role": user["user_role"],
        }
        access_token = create_access_token(token_data)
        refresh_token = create_refresh_token(token_data)

        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "user": {
                "id": user["id"],
                "username": user["username"],
                "display_name": user.get("display_name") or "",
                "role": user["user_role"],
            },
        }
    except Exception as e:
        logger.error("Local authentication error: %s", e)
        return None


def _find_user_for_login(identifier: str) -> dict | None:
    """按账号标识查用户：邮箱（含 @，按 email_hash 指纹命中）或用户名。"""
    identifier = (identifier or "").strip()
    cols = ("id, username, password_hash, user_role, status, "
            "login_attempts, locked_until, display_name ")
    if "@" in identifier:
        _backfill_email_hashes()
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {cols}FROM adh_users WHERE email_hash = %s ORDER BY id LIMIT 1",
                    (_fingerprint(_normalize_email(identifier)),),
                )
                return cur.fetchone()
    with DBConnection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {cols}FROM adh_users WHERE username = %s",
                (identifier,),
            )
            return cur.fetchone()


def _backfill_email_hashes() -> None:
    """存量用户 email_hash 幂等回填（迁移只能加列，密文指纹要应用层解密后计算）。

    无待回填行时开销趋近零（索引命中空集）；解不开的存量密文跳过并留 WARNING
    （该行暂不可邮箱登录，需管理员按新旧密钥重加密后自愈）—— 不静默、不打断
    用户名登录主链路。
    """
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, email FROM adh_users "
                    "WHERE email IS NOT NULL AND email != '' "
                    "AND (email_hash IS NULL OR email_hash = '')"
                )
                rows = cur.fetchall()
        for row in rows or []:
            email = _decrypt_field(row.get("email", ""))
            if not email or email == _DECRYPT_FAILED_HINT:
                logger.warning(
                    "email_hash 回填跳过 user_id=%s（密文解不开，需按新旧密钥重加密后才能邮箱登录）",
                    row.get("id"),
                )
                continue
            with DBConnection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE adh_users SET email_hash = %s WHERE id = %s",
                        (_fingerprint(_normalize_email(email)), row["id"]),
                    )
    except Exception as e:
        # 回填是邮箱登录的准备步骤：失败不得打断登录链路，但必须留痕（含修复指引）
        logger.error(
            "email_hash 回填失败（邮箱登录暂不可用；请确认已应用迁移 "
            "docker/mysql/user_profile_email_login_migration.sql）: %s", e,
        )


def refresh_access_token(refresh_token: str) -> dict | None:
    """Exchange a refresh token for a new token pair.

    Returns dict with access_token and refresh_token, or None on failure.
    """
    try:
        payload = decode_token(refresh_token)
        if payload.get("type") != "refresh":
            return None
        uid = payload.get("sub")
        if uid is None:
            return None

        # Verify user still exists and is active
        user = get_user_by_id(int(uid))
        if not user or user.get("status") == "disabled":
            return None

        token_data = {
            "sub": uid,
            "user_id": int(uid),
            "username": payload.get("username"),
            "role": payload.get("role"),
        }
        new_access = create_access_token(token_data)
        new_refresh = create_refresh_token(token_data)
        return {"access_token": new_access, "refresh_token": new_refresh}
    except jwt.InvalidTokenError:
        return None


# ── Login attempt helpers ───────────────────────────────────────────────

def _increment_login_attempts(user_id: int, username: str):
    """Increment login attempts and lock account if threshold reached."""
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE adh_users SET login_attempts = login_attempts + 1, updated_at = %s WHERE id = %s",
                    (_now_str(), user_id),
                )
                cur.execute("SELECT login_attempts FROM adh_users WHERE id = %s", (user_id,))
                row = cur.fetchone()
                if row and row["login_attempts"] >= MAX_LOGIN_ATTEMPTS:
                    locked_until = (datetime.now() + timedelta(minutes=LOCKOUT_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
                    cur.execute(
                        "UPDATE adh_users SET locked_until = %s, updated_at = %s WHERE id = %s",
                        (locked_until, _now_str(), user_id),
                    )
                    log_audit(user_id, username, "account_locked",
                              detail=f"连续{MAX_LOGIN_ATTEMPTS}次登录失败，锁定{LOCKOUT_MINUTES}分钟")
    except Exception as e:
        logger.warning("Failed to increment login attempts: %s", e)


def _reset_login_attempts(user_id: int):
    """Reset login attempts and clear lockout."""
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE adh_users SET login_attempts = 0, locked_until = NULL, updated_at = %s WHERE id = %s",
                    (_now_str(), user_id),
                )
    except Exception as e:
        logger.warning("Failed to reset login attempts: %s", e)


def _update_last_login(user_id: int):
    """Update last login timestamp."""
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE adh_users SET last_login = %s, updated_at = %s WHERE id = %s",
                    (_now_str(), _now_str(), user_id),
                )
    except Exception as e:
        logger.warning("Failed to update last login: %s", e)


# ── Ensure admin user ───────────────────────────────────────────────────

def _ensure_admin_user():
    """Create default admin user if no users exist."""
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM adh_users")
                row = cur.fetchone()
                if row and row["cnt"] > 0:
                    return

                pw_hash = hash_password("admin123")
                now = _now_str()
                cur.execute(
                    "INSERT INTO adh_users "
                    "(id, username, password_hash, email, phone, avatar, user_role, status, "
                    "login_attempts, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (_ts_id(), "admin", pw_hash, "", "", "", "admin", "active", 0, now, now),
                )
                logger.info("Default admin user created.")
    except Exception as e:
        logger.warning("Failed to ensure admin user: %s", e)


# ── User CRUD ───────────────────────────────────────────────────────────

def get_user_by_id(user_id: int) -> dict | None:
    """Get user by ID (without password hash). Sensitive fields are decrypted."""
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, username, display_name, email, phone, avatar, user_role, status, "
                    "last_login, login_attempts, locked_until, created_at, updated_at "
                    "FROM adh_users WHERE id = %s",
                    (user_id,),
                )
                row = cur.fetchone()
                return _decrypt_user_row(row)
    except Exception as e:
        logger.error("Failed to get user: %s", e)
        return None


def _list_binding_roles(user_id: int) -> list[dict]:
    """按真值源取用户生效角色（``adh_user_roles ⋈ adh_roles``）。

    display_name 为空时回 name（不给空白显示）；角色查询失败**直接上抛** ——
    取数失败被吞成空清单会把「读不到」伪装成「没角色」。
    """
    with DBConnection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT r.name, r.display_name FROM adh_user_roles ur "
                "JOIN adh_roles r ON r.id = ur.role_id "
                "WHERE ur.user_id = %s AND r.is_active = 1 ORDER BY r.id",
                (user_id,),
            )
            rows = cur.fetchall() or []
    return [
        {"name": str(r.get("name") or ""),
         "display_name": str(r.get("display_name") or r.get("name") or "")}
        for r in rows if r.get("name")
    ]


def get_user_profile(user_id: int) -> dict | None:
    """个人设置/身份显示用：账号字段 + 角色可读名（真值源解析）。

    在 ``get_user_by_id`` 之上追加：
    - ``roles``：``[{name, display_name}]`` 生效角色清单；
    - ``role``：角色内部名（取首个，供 ``is_admin_role()`` 判定消费）；
    - ``role_name``：角色显示名（``adh_roles.display_name``，多角色以「、」连接）。

    口径（见 ``backend/core/role_service.write_user_role_binding``）：``adh_user_roles``
    是用户→角色的唯一真值源，``adh_users.user_role`` 只是登录/JWT 的显示缓存。
    显示一律按真值源取 display_name —— 自定义角色（如「运营管理」）才不会退化成
    内部英文名，也不会因为前端读错字段名而渲染成空白。
    无生效绑定时两字段为空串，由页面如实显示「未分配角色」，不回退缓存列把配置缺口
    伪装成正常状态（空绑定 = 零权限码，本身就是需要用户知道的事实）。
    """
    row = get_user_by_id(user_id)
    if not row:
        return None
    roles = _list_binding_roles(user_id)
    row["roles"] = roles
    row["role"] = roles[0]["name"] if roles else ""
    row["role_name"] = "、".join(r["display_name"] for r in roles)
    return row


def get_user_by_username(username: str) -> dict | None:
    """Get user by username. Sensitive fields are decrypted."""
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, username, display_name, email, phone, avatar, user_role, status, "
                    "last_login, login_attempts, locked_until, created_at, updated_at "
                    "FROM adh_users WHERE username = %s",
                    (username,),
                )
                row = cur.fetchone()
                return _decrypt_user_row(row)
    except Exception as e:
        logger.error("Failed to get user by username: %s", e)
        return None


def list_users(page: int = 1, size: int = 50, search: str = "", role: str = "") -> tuple[list[dict], int]:
    """List users with pagination and filtering. Returns (items, total).

    Note: Search on encrypted fields (email, phone) won't work with encrypted storage.
    Only username search is supported for encrypted fields.
    """
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                where_clauses = []
                params = []
                if search:
                    # 邮箱/手机密文不可等值检索；明文可搜列只有用户名与姓名
                    where_clauses.append("(username LIKE %s OR display_name LIKE %s)")
                    params.append(f"%{search}%")
                    params.append(f"%{search}%")
                if role:
                    where_clauses.append("user_role = %s")
                    params.append(role)

                where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

                cur.execute(f"SELECT COUNT(*) AS cnt FROM adh_users{where_sql}", params)
                total = cur.fetchone()["cnt"]

                offset = (page - 1) * size
                cur.execute(
                    f"SELECT id, username, display_name, email, phone, avatar, user_role, status, "
                    f"last_login, login_attempts, locked_until, created_at, updated_at "
                    f"FROM adh_users{where_sql} ORDER BY id DESC LIMIT %s OFFSET %s",
                    params + [size, offset],
                )
                items = cur.fetchall()
                return _decrypt_user_rows(items), total
    except Exception as e:
        logger.error("Failed to list users: %s", e)
        return [], 0


def create_user(username: str, password: str, role: str = "viewer",
                email: str = "", phone: str = "", display_name: str = "") -> tuple[bool, str, int]:
    """Create a new user. Returns (success, message, user_id).

    Email and phone are encrypted before storage.
    邮箱唯一性按 email_hash 指纹判：email 是随机 IV 密文，密文等值永不命中（历史缺陷）。
    """
    valid, msg = validate_password_strength(password)
    if not valid:
        return False, msg, 0

    # 敏感字段先加密：失败原因必须可解释，不得被下面 except 的通用"创建失败"吞掉
    # （也不得回退明文 —— no-silent-degradation §1）
    try:
        enc_email = _encrypt_field(email)
        enc_phone = _encrypt_field(phone)
    except ValueError as exc:
        return False, str(exc), 0
    # 指纹按归一化邮箱算（同邮箱不同大小写/首尾空白视为同一邮箱）
    email_hash = _fingerprint(_normalize_email(email)) if email else ""

    try:
        pw_hash = hash_password(password)
        user_id = _ts_id()
        now = _now_str()

        with DBConnection() as conn:
            # 元库连接是 autocommit=True（metadata_db）：不显式 BEGIN 的话
            # __exit__ 的 rollback 是空转，写一半失败会留半态（用户行在、绑定无）。
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM adh_users WHERE username = %s", (username,))
                if cur.fetchone():
                    return False, "用户名已存在", 0
                if email_hash:
                    cur.execute(
                        "SELECT id FROM adh_users WHERE email_hash = %s AND email_hash != ''",
                        (email_hash,),
                    )
                    if cur.fetchone():
                        return False, "邮箱已被使用", 0
                cur.execute(
                    "INSERT INTO adh_users "
                    "(id, username, display_name, password_hash, email, email_hash, phone, avatar, "
                    "user_role, status, login_attempts, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (user_id, username, (display_name or "").strip(), pw_hash, enc_email,
                     email_hash, enc_phone, "", role, "active", 0, now, now),
                )

                # 角色绑定同事务写入真值源 adh_user_roles（含 adh_users.role_id 同步）。
                # 历史缺陷：只写 user_role 显示列 → ①「用户分配」弹窗读真值源看不到
                # 该用户，还得再分配一次；②用户零权限码被 API 门控 403（建号即不可用）。
                # 角色不存在在此抛 ValueError 并整体回滚，原因原样回给调用方（见 except）。
                from backend.core.role_service import role_service as _role_svc
                _role_svc._apply_user_role(cur, user_id, role)

                # Auto-add to default workspace
                cur.execute("SELECT id FROM adh_workspaces WHERE is_default = 1 LIMIT 1")
                default_ws = cur.fetchone()
                if default_ws:
                    cur.execute(
                        """INSERT IGNORE INTO adh_workspace_users (workspace_id, user_id, role, is_default)
                           VALUES (%s, %s, 'member', 1)""",
                        (default_ws["id"], user_id),
                    )

        return True, "创建成功", user_id
    except ValueError as exc:
        # 角色绑定失败（如角色名不存在）：错因必须可诊断，不得被通用"创建失败"吞掉
        # （no-silent-degradation §1）；异常发生在 DBConnection 内已整体回滚，无半态。
        logger.error("Failed to create user (role binding): %s", exc)
        return False, str(exc), 0
    except Exception as e:
        logger.error("Failed to create user: %s", e)
        return False, "创建失败", 0


# ── 管理员底线护栏（内置种子账号 + 最后管理员）──────────────────────────
# delete_user / update_user_status / update_user(降级) 共用：防止把活跃管理员
# 清零导致系统锁死（无人能登录管理端救场），以及误删内置 admin 种子账号。
#
# 注意同名不同义：这里判的是**内置种子账号的用户名**（adh_users.username），
# 不是系统管理员角色名（adh_roles.name）。后者走 ``ADMIN_ROLE_NAME`` / ``is_admin_role()``，
# 两者恰好都叫 "admin" 但不可互相替代。
_BUILTIN_ADMIN = "admin"


def _is_admin_role_user(cur, user_id: int) -> bool:
    """目标用户当前是否持有 admin 角色（真值源 adh_user_roles，不读显示列）。"""
    cur.execute(
        "SELECT r.name FROM adh_user_roles ur "
        "JOIN adh_roles r ON r.id = ur.role_id WHERE ur.user_id = %s",
        (user_id,),
    )
    return any(is_admin_role((row or {}).get("name")) for row in (cur.fetchall() or []))


def _active_admin_count(cur) -> int:
    """活跃管理员数（真值源：adh_user_roles ⋈ adh_roles.name=ADMIN_ROLE_NAME ⋈ status='active'）。

    角色名以参数传入（不写死字面量），与 ``is_admin_role()`` 共用同一真值源，
    避免改口径时 SQL 侧漏改形成第二套判定。
    """
    cur.execute(
        "SELECT COUNT(DISTINCT u.id) AS n FROM adh_users u "
        "JOIN adh_user_roles ur ON ur.user_id = u.id "
        "JOIN adh_roles r ON r.id = ur.role_id "
        "WHERE r.name = %s AND u.status = 'active'",
        (ADMIN_ROLE_NAME,),
    )
    return int((cur.fetchone() or {}).get("n") or 0)


def update_user(user_id: int, username: str = None, email: str = None,
                phone: str = None, role: str = None,
                display_name: str = None) -> tuple[bool, str]:
    """Update user info. Returns (success, message).

    Email and phone are encrypted before storage.
    邮箱唯一性按 email_hash 指纹判（随机 IV 密文等值永不命中）；邮箱变更时指纹同步重算，
    清空邮箱时指纹一并清空（否则残留指纹会把已删除的邮箱当仍占用）。
    """
    # 与 create_user 同口径：先加密，失败就把原因原样回出去（不回退明文、不被通用文案吞掉）
    try:
        enc_email = _encrypt_field(email) if email is not None else None
        enc_phone = _encrypt_field(phone) if phone is not None else None
    except ValueError as exc:
        return False, str(exc)
    email_hash = _fingerprint(_normalize_email(email)) if (email is not None and email) else ""

    try:
        with DBConnection() as conn:
            # 同 create_user：显式 BEGIN 让 rollback 真回滚（否则改了显示列、
            # 绑定没改 = 回到「角色分配看不到」的原始缺陷形态）。
            conn.begin()
            with conn.cursor() as cur:
                # Check user exists
                cur.execute("SELECT id, username FROM adh_users WHERE id = %s", (user_id,))
                existing = cur.fetchone()
                if not existing:
                    return False, "用户不存在"

                updates = []
                params = []
                if username is not None and username != existing["username"]:
                    if existing["username"] == _BUILTIN_ADMIN:
                        return False, "内置 admin 账号不可改名"
                    cur.execute("SELECT id FROM adh_users WHERE username = %s AND id != %s", (username, user_id))
                    if cur.fetchone():
                        return False, "用户名已存在"
                    updates.append("username = %s")
                    params.append(username)
                if email is not None:
                    if email_hash:
                        cur.execute(
                            "SELECT id FROM adh_users WHERE email_hash = %s AND id != %s AND email_hash != ''",
                            (email_hash, user_id),
                        )
                        if cur.fetchone():
                            return False, "邮箱已被使用"
                    updates.append("email = %s")
                    params.append(enc_email)
                    updates.append("email_hash = %s")
                    params.append(email_hash)
                if phone is not None:
                    updates.append("phone = %s")
                    params.append(enc_phone)
                # role 不进通用 updates：改角色走绑定唯一写入口 _apply_user_role
                # （真值源 adh_user_roles + role_id + 名缓存同事务），只写显示列 =
                # 角色分配弹窗看不到变更、权限码仍是旧角色（与 create_user 同一缺陷）。
                if display_name is not None:
                    updates.append("display_name = %s")
                    params.append(display_name.strip())

                if not updates and role is None:
                    return True, "无需更新"

                # 降级保护必须在任何 UPDATE 之前：拒绝路径若已改了显示列，
                # with 正常退出会提交 = 半态（改了名却没改角色）。
                if role is not None and not is_admin_role(role) and _is_admin_role_user(cur, user_id):
                    if existing["username"] == _BUILTIN_ADMIN:
                        return False, "内置 admin 账号不可降级角色"
                    if _active_admin_count(cur) <= 1:
                        return False, "系统至少需要保留一个活跃管理员，请先提升其他账号为管理员"

                if updates:
                    updates.append("updated_at = %s")
                    params.append(_now_str())
                    params.append(user_id)

                    cur.execute(
                        f"UPDATE adh_users SET {', '.join(updates)} WHERE id = %s",
                        params,
                    )

                if role is not None:
                    from backend.core.role_service import role_service as _role_svc
                    _role_svc._apply_user_role(cur, user_id, role)
        return True, "更新成功"
    except ValueError as exc:
        # 同 create_user：角色不存在等原因原样回出，不洗成"更新失败"
        logger.error("Failed to update user (role binding): %s", exc)
        return False, str(exc)
    except Exception as e:
        logger.error("Failed to update user: %s", e)
        return False, "更新失败"


def update_user_status(user_id: int, status: str) -> tuple[bool, str]:
    """Enable or disable a user. Returns (success, message)."""
    if status not in ("active", "disabled"):
        return False, "无效的状态值"
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, username FROM adh_users WHERE id = %s", (user_id,))
                user = cur.fetchone()
                if not user:
                    return False, "用户不存在"
                # 禁用保护（UPDATE 前判定）：内置种子账号不可禁用；唯一活跃管理员
                # 禁用后活跃管理员清零，系统锁死。
                if status == "disabled":
                    if user["username"] == _BUILTIN_ADMIN:
                        return False, "内置 admin 账号不可禁用"
                    if _is_admin_role_user(cur, user_id) and _active_admin_count(cur) <= 1:
                        return False, "系统至少需要保留一个活跃管理员，请先提升其他账号为管理员"
                cur.execute(
                    "UPDATE adh_users SET status = %s, login_attempts = 0, locked_until = NULL, updated_at = %s WHERE id = %s",
                    (status, _now_str(), user_id),
                )
        return True, "状态已更新"
    except Exception as e:
        logger.error("Failed to update user status: %s", e)
        return False, "更新失败"


def change_password(user_id: int, old_password: str, new_password: str) -> tuple[bool, str]:
    """Change user's own password. Returns (success, message)."""
    valid, msg = validate_password_strength(new_password)
    if not valid:
        return False, msg

    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, password_hash FROM adh_users WHERE id = %s", (user_id,))
                user = cur.fetchone()
                if not user:
                    return False, "用户不存在"
                if not verify_password(old_password, user["password_hash"]):
                    return False, "旧密码不正确"
                new_hash = hash_password(new_password)
                cur.execute(
                    "UPDATE adh_users SET password_hash = %s, updated_at = %s WHERE id = %s",
                    (new_hash, _now_str(), user_id),
                )
        return True, "密码修改成功"
    except Exception as e:
        logger.error("Failed to change password: %s", e)
        return False, "密码修改失败"


def reset_password(user_id: int, new_password: str) -> tuple[bool, str]:
    """Admin reset user password. Returns (success, message)."""
    valid, msg = validate_password_strength(new_password)
    if not valid:
        return False, msg

    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM adh_users WHERE id = %s", (user_id,))
                if not cur.fetchone():
                    return False, "用户不存在"
                new_hash = hash_password(new_password)
                cur.execute(
                    "UPDATE adh_users SET password_hash = %s, login_attempts = 0, "
                    "locked_until = NULL, updated_at = %s WHERE id = %s",
                    (new_hash, _now_str(), user_id),
                )
        return True, "密码重置成功"
    except Exception as e:
        logger.error("Failed to reset password: %s", e)
        return False, "密码重置失败"


def delete_user(user_id: int) -> tuple[bool, str]:
    """Delete a user by ID. Returns (success, message)."""
    try:
        with DBConnection() as conn:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("SELECT id, username FROM adh_users WHERE id = %s", (user_id,))
                user = cur.fetchone()
                if not user:
                    return False, "用户不存在"
                # 删除保护（DELETE 前判定）：内置种子账号不可删；唯一活跃管理员
                # 删除后活跃管理员清零，系统锁死。
                if user["username"] == _BUILTIN_ADMIN:
                    return False, "内置 admin 账号不可删除（系统种子账号）"
                if _is_admin_role_user(cur, user_id) and _active_admin_count(cur) <= 1:
                    return False, "系统至少需要保留一个活跃管理员，请先提升其他账号为管理员"
                # 同事务清真值源绑定：只删 adh_users 会留悬空行（角色页 JOIN 不显示
                # 但死数据永存，且若 id 复用会串到别人的角色）。
                cur.execute("DELETE FROM adh_user_roles WHERE user_id = %s", (user_id,))
                cur.execute("DELETE FROM adh_users WHERE id = %s", (user_id,))
        # 绑定行变更 → 角色/权限码配置缓存同批失效（写入口纪律，AST 守卫把门）
        from backend.common.as_bot_config_cache import invalidate
        invalidate(f"delete_user user={user_id}")
        return True, "删除成功"
    except Exception as e:
        logger.error("Failed to delete user: %s", e)
        return False, "删除失败"


# ── Audit logging ───────────────────────────────────────────────────────

def log_audit(user_id: int, username: str, action: str,
              target_type: str = "", target_id: int = 0,
              detail: str = "", ip_address: str = "", module: str = ""):
    """Write an audit log entry.

    `id` 不自己生成（与 `backend/common/auth.py:log_audit` 同口径）：该表本来就是
    auto_increment，拿 `_ts_id()` 的毫秒值强占主键会让同毫秒的第二条写 duplicate-key，
    再被 `except` 吞成 warning —— 审计行静默丢（护栏 §9 不允许）。
    """
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO adh_audit_logs "
                    "(user_id, username, action, target_type, target_id, detail, ip_address, module, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (user_id, username, action, target_type, target_id,
                     detail, ip_address, module, _now_str()),
                )
    except Exception as e:
        logger.warning("Failed to write audit log: %s", e)


def list_audit_logs(page: int = 1, size: int = 50, user_id: int = 0,
                    action: str = "", module: str = "",
                    keyword: str = "") -> tuple[list[dict], int]:
    """List audit logs with pagination. Returns (items, total).

    筛选全部下推 SQL（module 精确匹配 + keyword 模糊匹配详情/用户/操作/对象），
    不得拉全量后由前端 filter；total 取服务端 COUNT（真分页）。
    `module` 同时要出现在 SELECT 里：列表列需要渲染模块徽标，缺列会让前端看到的
    模块永远是空（历史缺陷）。
    """
    try:
        with DBConnection() as conn:
            with conn.cursor() as cur:
                where_clauses = []
                params = []
                if user_id:
                    where_clauses.append("user_id = %s")
                    params.append(user_id)
                if action:
                    where_clauses.append("action = %s")
                    params.append(action)
                if module:
                    where_clauses.append("module = %s")
                    params.append(module)
                if keyword:
                    like = f"%{keyword}%"
                    where_clauses.append(
                        "(detail LIKE %s OR username LIKE %s OR action LIKE %s "
                        "OR target_type LIKE %s)"
                    )
                    params.extend([like, like, like, like])

                where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

                cur.execute(f"SELECT COUNT(*) AS cnt FROM adh_audit_logs{where_sql}", params)
                total = cur.fetchone()["cnt"]

                offset = (page - 1) * size
                cur.execute(
                    f"SELECT id, user_id, username, action, target_type, target_id, "
                    f"detail, ip_address, module, created_at "
                    f"FROM adh_audit_logs{where_sql} ORDER BY id DESC LIMIT %s OFFSET %s",
                    params + [size, offset],
                )
                return cur.fetchall(), total
    except Exception as e:
        # 查询失败不得被当成“没有日志”：向上抛，由 API 显式报错
        logger.error("Failed to list audit logs: %s", e)
        raise
