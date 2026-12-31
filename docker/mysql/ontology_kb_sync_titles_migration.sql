-- 本体知识库同步水位线记录已上传 source 标题集合（按对象分源 + 模型改名/legacy 标题幂等清理）
--
-- 背景：本体 KB 同步从「整模型单 md（标题 本体模型-{name}.md）」改为「overview + 每个对象一篇」，
-- 稳定标题含 model_id 与 section_key（本体模型[m{model_id}]-{name}-s{section_key}.md）。
-- 模型改名或 section 结构调整后，旧标题仅靠当前模型名推导会残留孤儿 source；记录上次成功
-- 同步的完整标题列表 synced_titles，下次同步或模型下线（removed）时可精确先删旧源再传新源。
--
-- 幂等：MySQL 的 ADD COLUMN 不支持 IF NOT EXISTS，先查 information_schema 再执行；可重复执行。
-- 不写 USE，库名随连接配置（遵循 docker/mysql 迁移纪律）。

SET @col_exists = (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_ontology_kb_sync_state'
    AND COLUMN_NAME = 'synced_titles'
);
SET @ddl = IF(@col_exists = 0,
  'ALTER TABLE adh_ontology_kb_sync_state ADD COLUMN synced_titles TEXT NULL COMMENT ''上次成功同步上传到 QMind 的全部文档标题 JSON 数组（用于改名/分对象重传先删后传）''',
  'DO 0'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ============================================================================
-- 应用后核验（只读）：
--   SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.COLUMNS
--   WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_ontology_kb_sync_state'
--     AND COLUMN_NAME = 'synced_titles';
-- ============================================================================
