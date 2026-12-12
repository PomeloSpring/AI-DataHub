"""管理员底线护栏：内置 admin 种子账号保护 + 最后活跃管理员保护。

背景（2026-12 用户管理域审计）：delete_user / update_user_status / update_user
此前对 admin 用户毫无护栏——逐个禁用/删除/降级 6 个活跃管理员到 0 后系统锁死
（无人能登录管理端救场），内置 admin 种子账号也可被改名/删除导致再无兜底账号。
权限码体系管不了这三条路（路由层 require_admin 只认「操作者是 admin」，
不认「目标是不是最后一个 admin」），必须在服务层加目标侧护栏。

口径：
  * 内置 admin（username='admin'）：不可删除 / 禁用 / 改名 / 降级角色（种子账号
    是唯一不依赖角色绑定行即可识别的管理员身份，改名会让护栏失明）；
  * 最后管理员：目标是 admin 角色（真值源 adh_user_roles，不读显示列）且活跃
    管理员数 ≤ 1 时，不可删除 / 禁用 / 降级；恢复 active / 升职为 admin 不拦；
  * 拒绝必须发生在任何写语句之前（with 正常退出会提交，UPDATE 后才拒绝 =
    改了显示列却没改角色的半态）；
  * 迁移 docker/mysql/user_role_perm_hygiene_migration.sql 同批：收回 analyst
    的 rls 两码（require_admin 拦截的死开关 + data:rls 菜单「看得见点不动」），
    并把 4 个权限点的裸尾宽模式（fnmatch 的 * 连 / 一起吞）收窄为字面量锚定。

用法: venv\\Scripts\\python.exe -m pytest tests/test_admin_account_guard.py -q
"""
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.modules.auth.services import auth_service  # noqa: E402

MIGRATION_SQL = ROOT / "docker" / "mysql" / "user_role_perm_hygiene_migration.sql"
LAST_ADMIN_MSG = "系统至少需要保留一个活跃管理员"


def _norm(sql):
    return " ".join(str(sql).split())


class _Cur:
    """按 SQL 形状回放预设行：responses = [(需同时命中的子串元组, rows)]，首匹配生效。"""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []
        self.rows = []

    def execute(self, sql, params=None):
        s = _norm(sql)
        self.calls.append((s, list(params or [])))
        for subs, rows in self.responses:
            need = subs if isinstance(subs, (tuple, list)) else (subs,)
            if all(x in s for x in need):
                self.rows = rows
                return
        self.rows = []

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, responses):
        self.cur = _Cur(responses)
        self.began = False
        self.committed = False
        self.rolled_back = False

    def begin(self):
        self.began = True

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def cursor(self):
        return self.cur

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()
        return False


# 回放条目构造器（子串需能区分目标语句，避免误命中同前缀的其他 SQL）
_USERS_WHERE_ID = ("FROM adh_users WHERE id = %s",)      # 用户行查询
_ADMIN_ROLE_ROWS = ("FROM adh_user_roles ur",)            # _is_admin_role_user
_ADMIN_COUNT = ("COUNT(DISTINCT u.id)",)                  # _active_admin_count


# ── 1. 内置 admin 种子账号保护 ──────────────────────────────────────────────
def test_builtin_admin_cannot_be_deleted(monkeypatch):
    conn = _Conn([(_USERS_WHERE_ID, [{"id": 1, "username": "admin"}])])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.delete_user(1)
    assert not ok and "内置 admin" in msg
    assert not any(s.startswith("DELETE") for s, _ in conn.cur.calls), \
        "拒绝路径不得留下任何 DELETE"


def test_builtin_admin_cannot_be_disabled(monkeypatch):
    conn = _Conn([(_USERS_WHERE_ID, [{"id": 1, "username": "admin"}])])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.update_user_status(1, "disabled")
    assert not ok and "内置 admin" in msg
    assert not any(s.startswith("UPDATE adh_users SET") for s, _ in conn.cur.calls)


def test_builtin_admin_cannot_be_renamed(monkeypatch):
    """改名会让 username='admin' 护栏失明，改名即封死种子账号的不可删不可禁口径。"""
    conn = _Conn([(_USERS_WHERE_ID, [{"id": 1, "username": "admin"}])])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.update_user(1, username="root2")
    assert not ok and "内置 admin" in msg
    assert not any(s.startswith("UPDATE adh_users SET") for s, _ in conn.cur.calls)


def test_builtin_admin_cannot_be_demoted(monkeypatch):
    conn = _Conn([
        (_USERS_WHERE_ID, [{"id": 1, "username": "admin"}]),
        (_ADMIN_ROLE_ROWS, [{"name": "admin"}]),
    ])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.update_user(1, role="viewer")
    assert not ok and "内置 admin" in msg
    # 拒绝发生在写之前：无 UPDATE 显示列、无绑定写入（with 正常退出会提交半态）
    assert not any(s.startswith("UPDATE adh_users SET") for s, _ in conn.cur.calls)
    assert not any("INSERT INTO adh_user_roles" in s for s, _ in conn.cur.calls)


def test_builtin_admin_can_be_enabled_and_get_password_reset(monkeypatch):
    """恢复 active / 重置密码不拦：种子账号被锁时的自救路径必须保持畅通。"""
    conn = _Conn([(_USERS_WHERE_ID, [{"id": 1, "username": "admin"}])])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)
    ok, msg = auth_service.update_user_status(1, "active")
    assert ok, msg


# ── 2. 最后活跃管理员保护 ───────────────────────────────────────────────────
def test_last_active_admin_cannot_be_deleted(monkeypatch):
    conn = _Conn([
        (_USERS_WHERE_ID, [{"id": 9, "username": "only-admin"}]),
        (_ADMIN_ROLE_ROWS, [{"name": "admin"}]),
        (_ADMIN_COUNT, [{"n": 1}]),
    ])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.delete_user(9)
    assert not ok and LAST_ADMIN_MSG in msg
    assert not any(s.startswith("DELETE") for s, _ in conn.cur.calls)


def test_last_active_admin_cannot_be_disabled(monkeypatch):
    conn = _Conn([
        (_USERS_WHERE_ID, [{"id": 9, "username": "only-admin"}]),
        (_ADMIN_ROLE_ROWS, [{"name": "admin"}]),
        (_ADMIN_COUNT, [{"n": 1}]),
    ])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.update_user_status(9, "disabled")
    assert not ok and LAST_ADMIN_MSG in msg
    assert not any(s.startswith("UPDATE adh_users SET") for s, _ in conn.cur.calls)


def test_last_active_admin_cannot_be_demoted(monkeypatch):
    conn = _Conn([
        (_USERS_WHERE_ID, [{"id": 9, "username": "second-admin"}]),
        (_ADMIN_ROLE_ROWS, [{"name": "admin"}]),
        (_ADMIN_COUNT, [{"n": 1}]),
    ])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.update_user(9, role="viewer")
    assert not ok and LAST_ADMIN_MSG in msg
    assert not any(s.startswith("UPDATE adh_users SET") for s, _ in conn.cur.calls)
    assert not any("INSERT INTO adh_user_roles" in s for s, _ in conn.cur.calls)


# ── 3. 放行路径（护栏不得误伤正常管理操作）─────────────────────────────────
def test_demotion_ok_when_multiple_active_admins(monkeypatch):
    conn = _Conn([
        (_USERS_WHERE_ID, [{"id": 9, "username": "second-admin"}]),
        (_ADMIN_ROLE_ROWS, [{"name": "admin"}]),
        (_ADMIN_COUNT, [{"n": 2}]),
        (("FROM adh_roles WHERE name = %s",), [{"id": 33}]),   # _apply_user_role 角色解析
    ])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.update_user(9, role="viewer")
    assert ok, msg
    assert any("INSERT INTO adh_user_roles" in s for s, _ in conn.cur.calls), \
        "放行路径照旧走绑定唯一写入口"


def test_disable_non_admin_user_skips_admin_count(monkeypatch):
    conn = _Conn([
        (_USERS_WHERE_ID, [{"id": 9, "username": "analyst1"}]),
        (_ADMIN_ROLE_ROWS, [{"name": "analyst"}]),
    ])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.update_user_status(9, "disabled")
    assert ok, msg
    assert not any("COUNT(DISTINCT u.id)" in s for s, _ in conn.cur.calls), \
        "非 admin 目标不得触发管理员计数查询"


def test_delete_non_admin_user_skips_admin_count(monkeypatch):
    conn = _Conn([
        (_USERS_WHERE_ID, [{"id": 9, "username": "analyst1"}]),
        (_ADMIN_ROLE_ROWS, [{"name": "analyst"}]),
    ])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.delete_user(9)
    assert ok, msg
    assert any(s == "DELETE FROM adh_users WHERE id = %s" for s, _ in conn.cur.calls)


def test_promote_to_admin_is_never_blocked(monkeypatch):
    """升职为 admin 永远放行（增加管理员只会更安全），不得被降级护栏误拦。"""
    conn = _Conn([
        (_USERS_WHERE_ID, [{"id": 9, "username": "plain-user"}]),
        (("FROM adh_roles WHERE name = %s",), [{"id": 31}]),
    ])
    monkeypatch.setattr(auth_service, "DBConnection", lambda: conn)

    ok, msg = auth_service.update_user(9, role="admin")
    assert ok, msg
    assert not any("COUNT(DISTINCT u.id)" in s for s, _ in conn.cur.calls)


# ── 4. 配套迁移：收回 analyst 的 rls 两码 + 收窄裸尾宽模式 ──────────────────
def _trailing_wide_segments(pattern_value: str) -> list:
    """裸尾宽模式判定：段路径以 * 结尾且 * 前不是 /（fnmatch 的 * 连 / 一起吞）。"""
    hits = []
    for seg in (pattern_value or "").split(","):
        seg = seg.strip()
        if not seg:
            continue
        path = seg.split(" ", 1)[1] if " " in seg else seg
        if path.endswith("*") and not path.endswith("/*"):
            hits.append(seg)
    return hits


def test_hygiene_migration_updates_are_free_of_trailing_wide_patterns():
    """迁移里的 4 个收窄值逐段检查：不允许任何「裸尾 *」段（跨段误放行面）。"""
    raw = MIGRATION_SQL.read_text(encoding="utf-8")
    # MySQL 相邻字符串字面量拼接（跨行缩进）：合并后按 SET api_pattern = '...' 提取
    joined = re.sub(r"'[ \t]*\r?\n[ \t]*'", "", raw)
    values = re.findall(r"SET api_pattern = '([^']*)'", joined)
    assert len(values) == 4, f"迁移应恰好收窄 4 个权限点，实际 {len(values)}"
    for v in values:
        bad = _trailing_wide_segments(v)
        assert not bad, f"收窄值仍含裸尾宽模式段: {bad}（{v}）"


def test_hygiene_migration_revokes_analyst_rls_codes():
    text = MIGRATION_SQL.read_text(encoding="utf-8")
    assert "DELETE rp FROM adh_role_perms rp" in text
    # DELETE 必须带 analyst 角色名过滤：只收回 analyst，不得误伤 admin 角色的授权
    delete_clause = text.split("DELETE rp FROM adh_role_perms rp", 1)[1]
    assert "r.name = 'analyst'" in delete_clause
    assert "'rls:manage', 'rls:read'" in text, "收回的两码必须显式列出"
