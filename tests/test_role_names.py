"""系统管理员角色判定口径锁定（`backend/common/role_names.py`）。

锁四件事：
  1. 口径是**精确匹配** —— `Admin` / ` admin ` / `ADMIN` 一律不算管理员。
     依据：`adh_roles.name` 创建时只校验非空与长度（实测存在 `Operations Manager`
     这类带空格的角色名），这些变体都是**可被创建的合法角色名**；归一化口径会把它们
     误判为系统管理员 → 越权。
  2. 非字符串 / None / 空串一律 False（fail-closed）。
  3. **Python 侧防回潮**：除真值源模块外，全仓不得再出现系统角色的字面量判定
     （含归一化写法）。
  4. **SQL 侧防回潮**：按角色名查管理员时，`adh_roles.name` 不得写死字面量，
     必须参数化传 `ADMIN_ROLE_NAME`（否则改口径时 SQL 侧漏改 = 第二套判定）。
     历史缺陷：`_active_admin_count` / `dashboard_service` 都曾把 `r.name = 'admin'`
     写死在 SQL 里，与 `is_admin_role()` 形成两个真值源。

不在禁止之列（同名不同义）：
  · 工作空间成员角色 `adh_workspace_users.role ∈ {owner, admin, member}`；
  · URL 路径段 `segs[0] == "admin"`；
  · 内置种子账号的用户名 `_BUILTIN_ADMIN = "admin"`（判的是 username，不是 role）；
  · seed 插入语句里的 `user_role='admin'` / `created_by` 默认值（写数据，不是判定）。
"""
import re
from pathlib import Path

from backend.common.role_names import ADMIN_ROLE_NAME, is_admin_role

BACKEND = Path(__file__).resolve().parent.parent / "backend"
TRUTH_SOURCE = BACKEND / "common" / "role_names.py"

# 系统角色字面量判定的反模式（归一化写法 + Python 字面量写法 + SQL 硬编码）
FORBIDDEN = [
    re.compile(r'\.strip\(\)\.lower\(\)\s*[!=]=\s*["\']admin["\']'),
    re.compile(r'\.lower\(\)\s*[!=]=\s*["\']admin["\']'),
    re.compile(r'\brole_name\s*[!=]=\s*["\']admin["\']'),
    re.compile(r'\buser_role\s*[!=]=\s*["\']admin["\']'),
    re.compile(r'(?<![\w."\'])role\s*[!=]=\s*["\']admin["\']'),
    re.compile(r'user\.get\(["\']role["\']\)\s*[!=]=\s*["\']admin["\']'),
    re.compile(r'user\[["\']role["\']\]\s*[!=]=\s*["\']admin["\']'),
    re.compile(r'str\((?:user|identity|ident)\.get\(["\']role["\']\)\s*or\s*["\']["\']\)\s*[!=]=\s*["\']admin["\']'),
    # SQL 侧：角色名判定必须参数化，不得写死字面量
    re.compile(r'\br\.name\s*=\s*["\']admin["\']'),
    re.compile(r'\bname\s*=\s*["\']admin["\']'),
]


def test_exact_admin_name_is_admin():
    assert ADMIN_ROLE_NAME == "admin"
    assert is_admin_role("admin") is True


def test_case_and_space_variants_are_not_admin():
    for variant in ("Admin", "ADMIN", " admin ", "admin ", "ad min", "admin\n"):
        assert is_admin_role(variant) is False, variant


def test_non_admin_and_non_string_values():
    for value in (None, "", "analyst", "viewer", "Operations Manager", 0, [], {}):
        assert is_admin_role(value) is False, value


def test_no_literal_admin_checks_outside_truth_source():
    offenders = []
    for path in BACKEND.rglob("*.py"):
        if path == TRUTH_SOURCE or "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in FORBIDDEN:
            for match in pattern.finditer(text):
                line_no = text[: match.start()].count("\n") + 1
                offenders.append(f"{path.relative_to(BACKEND)}:{line_no}: {match.group(0)}")
    assert not offenders, "系统角色判定必须走 is_admin_role()：\n" + "\n".join(offenders)
