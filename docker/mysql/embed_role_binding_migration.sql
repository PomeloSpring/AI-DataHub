-- 看板嵌入「按角色绑定」迁移（幂等、可重复执行；不写库名，库由连接决定）
-- 背景：
--   嵌入应用原按 bound_user_id 绑定单个平台用户作为取数身份，权限/脱敏随该用户走。
--   业务口径改为按平台角色绑定：应用绑定 adh_roles.id（bound_role_id），
--   看板可见性、数据集可见性、数据源 RBAC、表级白名单、RLS 行过滤、角色属性(:user_xxx)、
--   列隐藏/脱敏、数据集行级 scope 全部按该绑定角色实时裁决。
-- 口径：
--   1) 新列 bound_role_id BIGINT DEFAULT NULL：NULL = 未绑定角色（fail-closed，禁止签发/使用取数令牌）。
--      不使用 NOT NULL DEFAULT 0，避免“假非空”掩盖未绑定状态。
--   2) 存量回填判据（仅针对尚未回填 bound_role_id IS NULL 且旧 bound_user_id 有效的行）：
--      取该用户在 adh_user_roles ⋈ adh_roles(is_active=1) 中的角色，非 viewer 角色优先，再按 role_id 升序取第一个；
--      无 active 角色绑定的用户保持 bound_role_id = NULL，由管理员在界面显式选择绑定角色（宁缺勿猜）。
--   3) 旧列 bound_user_id 保留不删（仅作历史溯源），迁移后服务端代码不再读取或写入它。

SET @has_bound_role_id := (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND COLUMN_NAME = 'bound_role_id'
);
SET @ddl_bound_role_id := IF(
    @has_bound_role_id = 0,
    'ALTER TABLE adh_applications ADD COLUMN bound_role_id BIGINT DEFAULT NULL COMMENT ''绑定的平台角色ID(adh_roles.id)，权限/RLS/脱敏按该角色实时裁决''',
    'DO 0'
);
PREPARE stmt_bound_role_id FROM @ddl_bound_role_id;
EXECUTE stmt_bound_role_id;
DEALLOCATE PREPARE stmt_bound_role_id;

UPDATE adh_applications a
JOIN (
    SELECT ur.user_id,
           CAST(SUBSTRING_INDEX(GROUP_CONCAT(r.id ORDER BY (r.name = 'viewer') ASC, r.id ASC), ',', 1) AS UNSIGNED) AS role_id
    FROM adh_user_roles ur
    JOIN adh_roles r ON r.id = ur.role_id AND r.is_active = 1
    GROUP BY ur.user_id
) m ON m.user_id = a.bound_user_id
SET a.bound_role_id = m.role_id
WHERE a.bound_role_id IS NULL AND a.bound_user_id IS NOT NULL AND a.bound_user_id > 0;

SET @has_idx_bound_role := (
    SELECT COUNT(*) FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND INDEX_NAME = 'idx_applications_bound_role'
);
SET @ddl_idx_bound_role := IF(
    @has_idx_bound_role = 0,
    'ALTER TABLE adh_applications ADD INDEX idx_applications_bound_role (bound_role_id)',
    'DO 0'
);
PREPARE stmt_idx_bound_role FROM @ddl_idx_bound_role;
EXECUTE stmt_idx_bound_role;
DEALLOCATE PREPARE stmt_idx_bound_role;
