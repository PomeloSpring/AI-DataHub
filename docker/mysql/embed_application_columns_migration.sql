-- adh_applications 嵌入绑定用户与每分钟限流列迁移（幂等，可重复执行；不写库名）
-- bound_user_id：嵌入数据页取数绑定的真实只读用户（按该用户角色/RLS/列脱敏/审计执行，fail-closed，不用 user_id=0）。
-- rate_limit_per_min：按 app_id 的每分钟请求上限；为空时回退存量 rate_limit（默认 60）。
-- 两列均 DEFAULT NULL，避免加列隐式回填；存量 rate_limit_per_min 仅在为空时从 rate_limit 同步一次。

SET @has_bound_user_id := (
    SELECT COUNT(*)
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND COLUMN_NAME = 'bound_user_id'
);
SET @ddl_bound_user_id := IF(
    @has_bound_user_id = 0,
    'ALTER TABLE adh_applications ADD COLUMN bound_user_id BIGINT DEFAULT NULL COMMENT ''嵌入取数绑定的只读用户ID''',
    'DO 0'
);
PREPARE stmt_bound_user_id FROM @ddl_bound_user_id;
EXECUTE stmt_bound_user_id;
DEALLOCATE PREPARE stmt_bound_user_id;

SET @has_rate_limit_per_min := (
    SELECT COUNT(*)
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND COLUMN_NAME = 'rate_limit_per_min'
);
SET @ddl_rate_limit_per_min := IF(
    @has_rate_limit_per_min = 0,
    'ALTER TABLE adh_applications ADD COLUMN rate_limit_per_min INT DEFAULT NULL COMMENT ''每分钟请求上限，空则回退rate_limit''',
    'DO 0'
);
PREPARE stmt_rate_limit_per_min FROM @ddl_rate_limit_per_min;
EXECUTE stmt_rate_limit_per_min;
DEALLOCATE PREPARE stmt_rate_limit_per_min;

UPDATE adh_applications
SET rate_limit_per_min = rate_limit
WHERE rate_limit_per_min IS NULL AND rate_limit IS NOT NULL;
