-- 本体模型「同步目标知识库」模型级多选（P5）
--
-- 背景：此前本体→qmind 同步目标只认全局 source_config.sync_ontology=true 的库（唯一命中
-- 系统知识库），业务/系统本体全部挤进同一个库；用户要求把同步目标做成「模型级可配置多选」，
-- 发布后自动同步多个知识库。
--
-- 口径：
--   · kb_ids JSON 为**模型级绑定清单**（adh_knowledge_bases.id 数组）；NULL / 空数组 =
--     未配置 → 沿用全局默认路由（sync_ontology=true 的库），存量本体不断同步。
--   · 存量 kb_id 列继续冻结，仅作审计追溯（不再参与路由）；迁移时把非空旧值并入 kb_ids
--     初值，避免存量「已显式绑过库」的模型被静默改回默认路由。
--   · 只接受 qmind + active + 有真实 notebook 的库（服务层校验，不静默换库/丢库）。
--
-- 幂等：列/索引存在则跳过；回填只更新 kb_ids IS NULL 且 kb_id>0 的行，可重复执行。
-- 不写 USE，库名随连接配置。

-- ── 1) 加 kb_ids 列 ─────────────────────────────────────────────────────────
SET @col_exists = (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_ontology_models'
    AND COLUMN_NAME = 'kb_ids'
);
SET @ddl = IF(@col_exists = 0,
'ALTER TABLE adh_ontology_models ADD COLUMN kb_ids JSON NULL COMMENT ''模型级同步目标知识库 id 清单(adh_knowledge_bases.id, qmind)；NULL/空数组=沿用全局 sync_ontology 默认路由；kb_id 列冻结仅审计'' AFTER kb_id',
'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ── 2) 存量 kb_id 并入 kb_ids 初值（仅当 kb_ids 尚未设置） ─────────────────
UPDATE adh_ontology_models
SET kb_ids = JSON_ARRAY(kb_id)
WHERE kb_ids IS NULL AND kb_id IS NOT NULL AND kb_id > 0;

-- ============================================================================
-- 应用后核验（只读，按库现状判定，不看脚本退出码）：
--   SHOW COLUMNS FROM adh_ontology_models LIKE 'kb_ids';
--   SELECT id, name, kind, kb_id, kb_ids FROM adh_ontology_models
--     WHERE kb_id IS NOT NULL OR kb_ids IS NOT NULL;
-- ============================================================================
