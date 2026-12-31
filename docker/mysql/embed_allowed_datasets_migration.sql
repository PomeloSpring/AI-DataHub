-- adh_applications 允许 API 查询的数据集白名单列迁移（幂等，可重复执行；不写库名）
-- allowed_datasets：JSON 正整数数组（如 [101,205]），仅允许调用方通过 API 查询这些数据集。
-- DEFAULT NULL：存量应用不回填、不自动放开任何数据集（fail-closed）；NULL/空数组 = 未授权数据集。
-- 查询时仍需同时满足：数据集 active + 绑定嵌入用户对该数据集可见（dataset_visible_to）+ 行级 scope/RLS/敏感脱敏。

SET @has_allowed_datasets := (
    SELECT COUNT(*)
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND COLUMN_NAME = 'allowed_datasets'
);
SET @ddl_allowed_datasets := IF(
    @has_allowed_datasets = 0,
    'ALTER TABLE adh_applications ADD COLUMN allowed_datasets TEXT DEFAULT NULL COMMENT ''允许API查询的数据集ID白名单(JSON数组)，空/NULL=未授权任何数据集'' AFTER allowed_dashboards',
    'DO 0'
);
PREPARE stmt_allowed_datasets FROM @ddl_allowed_datasets;
EXECUTE stmt_allowed_datasets;
DEALLOCATE PREPARE stmt_allowed_datasets;
