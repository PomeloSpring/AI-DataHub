-- 退役 adh_role_table_access / adh_role_column_access（冻结表：代码零读写路径）
--
-- 为什么退役（三条独立证据，缺一条都不足以动它）：
--   1. 无 HTTP 写入口：`backend/modules/auth/api/roles.py` 从未暴露 /{role_id}/tables 与
--      /{role_id}/columns；`role_service.set_role_tables` / `set_role_columns` 零调用方。
--      活库实测两表均 0 行 —— 事实上从未启用过。
--   2. 语义与数据权限其余部分**相反**：旧表级口径是「空 = 不限制」（fail-open，见已移除的
--      get_user_allowed_tables docstring 与 enforcer 的 `if allowed_tables and ...`），
--      而数据源级（adh_role_datasource_access）与 RLS 表策略白名单
--      （adh_rls_policies.policy_type='table'）都是 fail-closed。
--      同一维度两套默认方向 = 配错不报错、静默放行，是本次收敛的核心动机。
--   3. 能力已被 RLS 完全覆盖，且 RLS 侧有写入口、有回归锁定：
--        表级 → adh_rls_policies(policy_type='table') 白名单
--               （POST/PUT /api/roles/rls/policies）
--        列级 → policy_type='column'|'both' + adh_rls_column_policies
--               （PUT /api/roles/rls/policies/{id}/columns）
--        另有 adh_sensitive_fields 敏感基线对所有人（含 admin）生效，
--        RLS 列策略只能追加 hidden、只能对非敏感列追加 mask（只增不减）。
--
-- 冻结口径（对齐 adh_workspace_datasources 的退役先例）：
--   保留表结构、**不 DROP**（删表不可逆，其它环境可能存在历史行）；
--   代码侧已移除全部读写路径：
--     · core/enforcer.py        —— 表级/列级两处旧读取分支
--     · core/role_service.py    —— get/set_role_tables、get/set_role_columns、
--                                  get_user_allowed_tables、get_user_column_restrictions
--                                  及 _ROLE_COPY_TABLES 中的两项（复制与删除清单）
--     · viz/.../dashboard_refresh_service.py —— 缓存作用域指纹里的 table 段
--   任何新的表级/列级需求一律走 RLS 策略，**不得回潮这两张表**。
--
-- 幂等：表存在才改表注释，重复执行零变更；不写库名（库由连接配置决定）。

SET @has_role_table_access := (
  SELECT COUNT(*) FROM information_schema.TABLES
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_role_table_access'
);
SET @sql := IF(@has_role_table_access > 0,
  "ALTER TABLE adh_role_table_access COMMENT = '已退役冻结：表级可见性统一走 adh_rls_policies(policy_type=table) 白名单（fail-closed）；本表无 HTTP 写入口、fail-open 语义与数据权限相反，代码零读写路径'",
  'DO 0');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @has_role_column_access := (
  SELECT COUNT(*) FROM information_schema.TABLES
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_role_column_access'
);
SET @sql := IF(@has_role_column_access > 0,
  "ALTER TABLE adh_role_column_access COMMENT = '已退役冻结：列级限制统一走 adh_rls_column_policies + adh_sensitive_fields 敏感基线（只增不减）；本表无 HTTP 写入口，代码零读写路径'",
  'DO 0');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ── 核验（只读，重复执行无副作用）────────────────────────────────────────
-- 期望：两张表 COMMENT 已含「已退役冻结」；行数应为 0。
-- 若行数非 0，说明该环境曾直写库造过表级/列级授权 —— 不要在本迁移里静默删数据，
-- 由人工核对后决定：逐条迁到 adh_rls_policies / adh_rls_column_policies，或确认作废。
SELECT TABLE_NAME, TABLE_ROWS, TABLE_COMMENT
FROM information_schema.TABLES
WHERE TABLE_SCHEMA = DATABASE()
  AND TABLE_NAME IN ('adh_role_table_access', 'adh_role_column_access');
