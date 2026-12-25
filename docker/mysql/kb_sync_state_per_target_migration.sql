-- 本体知识库同步水位线按目标库重键（P0-3）
--
-- 为什么必须重键：`sync_model_to_qmind` 已按单模型扇出多目标库，但旧水位线表主键只有
-- model_id（每个模型一行），写入侧又只取 targets[0].notebook_id —— 3 个库成功 2 个、失败 1 个
-- 时整行被写成 status='success'；reconcile() 再按「任一 success 行版本对上即收敛」判定，
-- 失败的那个库永远不会被重推。多库同步必须逐 (model_id, kb_id) 各落一行，成败才不被塌缩。
--
-- 参照 `adh_content_kb_sync`（内容中心后建，已用 article_id + kb_id 复合键）。
-- 幂等：MySQL 的 ADD COLUMN 不支持 IF NOT EXISTS，先查 information_schema 再执行；
-- 主键仅在当前仍是单列 model_id 时重建；回填只更新 kb_id=0 的行，可重复执行。
-- 不写 USE，库名随连接配置。

-- ── 1) 加 kb_id 列（adh_knowledge_bases.id；0 = 迁移前旧行/无法反查） ──────────
SET @col_exists = (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_ontology_kb_sync_state'
    AND COLUMN_NAME = 'kb_id'
);
SET @ddl = IF(@col_exists = 0,
'ALTER TABLE adh_ontology_kb_sync_state ADD COLUMN kb_id BIGINT NOT NULL DEFAULT 0 COMMENT ''目标知识库(adh_knowledge_bases.id)；0=旧行未反查到'' AFTER model_id',
'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ── 2) 主键改 (model_id, kb_id) ─────────────────────────────────────────────
SET @pk_cols = (
  SELECT GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX)
  FROM information_schema.STATISTICS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_ontology_kb_sync_state'
    AND INDEX_NAME = 'PRIMARY'
);
SET @ddl = IF(@pk_cols = 'model_id',
'ALTER TABLE adh_ontology_kb_sync_state DROP PRIMARY KEY, ADD PRIMARY KEY (model_id, kb_id)',
'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ── 3) 旧行回填 kb_id：按 notebook_id 反查 adh_knowledge_bases（notebook 唯一） ──
-- 判据：kb_type='qmind' 的 source_config.notebook_id 与旧行 notebook_id 相等，取最小 id 去重；
-- 反查不到（notebook 已删/为空）的行保留 kb_id=0，不再被当作某个目标库的成功水位线
-- （fail-closed：下次同步会按真实目标重写，不会被旧行冒充「已同步」）。
UPDATE adh_ontology_kb_sync_state s
JOIN (
  SELECT JSON_UNQUOTE(JSON_EXTRACT(source_config, '$.notebook_id')) AS nb,
         MIN(id) AS kb_id
  FROM adh_knowledge_bases
  WHERE kb_type = 'qmind' AND source_config IS NOT NULL
  GROUP BY JSON_UNQUOTE(JSON_EXTRACT(source_config, '$.notebook_id'))
) t ON t.nb = s.notebook_id
SET s.kb_id = t.kb_id,
    -- 回填不是一次真实同步：显式自赋值防止 ON UPDATE CURRENT_TIMESTAMP 误改 synced_at
    s.synced_at = s.synced_at
WHERE s.kb_id = 0 AND s.notebook_id <> '' AND t.nb IS NOT NULL AND t.nb <> '';

-- ============================================================================
-- 应用后核验（只读，按库现状判定，不看脚本退出码）：
--   SHOW CREATE TABLE adh_ontology_kb_sync_state;  -- 应见 PRIMARY KEY (model_id, kb_id)
--   SELECT kb_id, COUNT(*) FROM adh_ontology_kb_sync_state GROUP BY kb_id;
-- ============================================================================
