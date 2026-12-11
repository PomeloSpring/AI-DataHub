"""角色名判定的唯一真值源 —— 系统管理员角色只在这里判定一次。

为什么需要它：此前 `== "admin"` / `!= "admin"` 散落在 60+ 处（common / core / modules /
semantics 全层），且**已经存在两套口径**：绝大多数是精确匹配，少数几处写成了
`(role or "").strip().lower()` 或 `.lower()` 归一化。同一角色在 A 处算管理员、在 B 处
不算，就是「同一用户在不同门禁处判定不一致」的越权 / 误拒温床。

口径选择（fail-closed 方向）：**精确匹配角色内部名**，不做大小写 / 空格归一化。

理由：`adh_roles.name` 是内部标识，但创建时只校验非空与长度（实测库里存在
`Operations Manager` 这类带空格的角色名），因此 `Admin`、` admin `、`ADMIN` 都是
**可以被创建出来的合法角色名**。归一化口径会把它们误判为系统管理员 → 越权；
精确匹配一律不认，安全方向。
收敛前已核活库：`SELECT COUNT(*) FROM adh_users
  WHERE user_role <> 'admin' AND LOWER(TRIM(user_role)) = 'admin'` = 0，
即当前没有任何用户依赖归一化口径，收敛后行为零变化。

不适用范围（同名不同义，**不得**用本函数）：
  · 工作空间成员角色 `adh_workspace_users.role ∈ {owner, admin, member}`；
  · URL 路径段 `/api/admin/...`。
"""


ADMIN_ROLE_NAME = "admin"


def is_admin_role(role) -> bool:
    """是否系统管理员角色（唯一判定口径：精确匹配角色内部名）。"""
    return role == ADMIN_ROLE_NAME
