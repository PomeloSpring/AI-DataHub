-- 在 DataHub 元数据库执行，保留已有凭据并为加密后的长 Bearer Token 扩容。
SET @ddl = IF(EXISTS (
    SELECT 1 FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_datasources'
      AND COLUMN_NAME = 'password' AND DATA_TYPE IN ('char', 'varchar', 'tinytext')
), 'ALTER TABLE adh_datasources MODIFY COLUMN password TEXT NOT NULL', 'SELECT 1');
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
