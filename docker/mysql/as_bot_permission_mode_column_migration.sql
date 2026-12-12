-- ============================================================================
-- adh_as_bots 补 permission_mode 列（幂等、可重复执行；不写 USE，库名随连接配置）
--
-- 背景（缺陷，不是风格问题）：AS-BOT 写入口 POST /api/admin/as-bots 的 INSERT 固定带
-- permission_mode 列，但存量库里 adh_as_bots 由早期 DDL 建出、缺该列 →
-- 「新建 AS-BOT」必然 500（Unknown column 'permission_mode' in 'field list'）。
-- 也就是说：**经产品入口新建 AS-BOT 在本环境完全不可用**（Studio 模式型 AS-BOT 也建不出来）。
--
-- 口径：与 waker_migration.sql 的 adh_wakers.permission_mode 同义
--   inherit  = 继承用户角色权限（现行唯一生效口径）
--   restrict = 预留（当前无第二套裁决，不得据此声称已收紧）
--
-- 幂等：MySQL 的 ADD COLUMN 不支持 IF NOT EXISTS，先查 information_schema 再执行。
-- ============================================================================

SET @col_exists = (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_as_bots' AND COLUMN_NAME = 'permission_mode'
);
SET @ddl = IF(@col_exists = 0,
    'ALTER TABLE adh_as_bots ADD COLUMN permission_mode VARCHAR(32) DEFAULT ''inherit'' COMMENT ''权限模式: inherit/restrict(继承用户角色权限)'' AFTER chart_enabled',
    'SELECT 1');
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
