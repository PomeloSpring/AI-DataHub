-- ============================================================================
-- 统一全库排序规则到 utf8mb4_0900_ai_ci（消除 unicode_ci / 0900_ai_ci 混排）
-- ============================================================================
-- 为什么需要它（不是"整理一下"，是缺陷）:
--   老库 adh 由 init.sql 以 COLLATE=utf8mb4_unicode_ci 建库，16 张核心基础表随之是
--   utf8mb4_unicode_ci；克隆到 adh2 后库级默认已是 utf8mb4_0900_ai_ci，后续新表（142 张）
--   继承 0900，于是同库两族并存。adh_business_terms 更被单独改过「表默认 0900、8 个文本列
--   仍 unicode」，成为全库唯一的半截混合体。
--   实测后果（2026-12-01，adh2 / MySQL 8.0.39）:
--     1) backend/modules/catalog/services/metrics_service.py:_asset_pool_union 三队列
--        UNION ALL 直接 1271 Illegal mix of collations for operation 'UNION'
--        → GET /api/metrics/asset-pool 必 500（前端「字典待办」页签打不开）；
--     2) 跨族表按字符串关联 1267：adh_table_info×adh_sensitive_fields、
--        adh_datasources×adh_evolution_candidates、adh_business_terms.term_cn×adh_dimensions.name、
--        adh_prompts×adh_prompt_versions 均报 Illegal mix of collations。
--   历史手工兜底（task_monitor_service 每列 CONVERT...COLLATE utf8mb4_unicode_ci）正是本缺陷的
--   痕迹；根因在库，不在每一条 SQL 上补 COLLATE。
--
-- 目标口径: 全库 = utf8mb4_0900_ai_ci（库默认、142/158 表多数派、MySQL 8 标准）。
--   两族差异仅排序/比较规则：0900 为 NO PAD（'>' 与 '> ' 不再等价），比 unicode_ci 的
--   PAD SPACE 更宽松，唯一键不会因此冲突；转换前已核验 adh_users.username /
--   adh_datasources.name / adh_prompts.prompt_key 无尾部空格（=TRIM）。
--
-- 用法: 库名只由连接配置决定（本文件不写 USE，adh / adh2 均可执行）。
--   含 DELIMITER，logs/apply_ddl_local.py（按分号切句）无法直接跑；用 mysql CLI
--   （mysql -h.. -u.. -p <db> < collation_unify_migration.sql）或支持 DELIMITER 的执行器。
--
-- 幂等/边界:
--   - 二次执行输出 skip(already-0900)，0 处变更；
--   - adh_knowledge_bases 含 STORED GENERATED + utf8mb4_bin 唯一键列 qmind_notebook_id，
--     不能 CONVERT TO（会把生成列一起改成 0900，破坏大小写敏感的业务 ID 语义与
--     uk_qmind_notebook），改为只 MODIFY 4 个普通文本列 + 改表默认；
--   - adh_agent_sessions.session_key、adh_user_assets.id、adh_workspace_assets.id 的
--     ascii_bin 属业务语义（主键按字节区分大小写），其表默认已是 0900，本迁移不触碰。
-- ============================================================================

SET NAMES utf8mb4;

DROP PROCEDURE IF EXISTS adh_unify_table_collation;
DELIMITER $$
CREATE PROCEDURE adh_unify_table_collation(IN tbl VARCHAR(64))
BEGIN
    DECLARE v_exists INT DEFAULT 0;
    DECLARE v_bad INT DEFAULT 0;
    DECLARE v_table_coll VARCHAR(64) DEFAULT NULL;

    SELECT COUNT(*) INTO v_exists
      FROM information_schema.TABLES
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = tbl;

    IF v_exists = 0 THEN
        SELECT CONCAT('skip(absent): ', tbl) AS note;
    ELSE
        SELECT TABLE_COLLATION INTO v_table_coll
          FROM information_schema.TABLES
         WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = tbl;

        SELECT COUNT(*) INTO v_bad
          FROM information_schema.COLUMNS
         WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = tbl
           AND COLLATION_NAME IS NOT NULL
           AND COLLATION_NAME <> 'utf8mb4_0900_ai_ci';

        IF v_bad = 0 AND v_table_coll = 'utf8mb4_0900_ai_ci' THEN
            SELECT CONCAT('skip(already-0900): ', tbl) AS note;
        ELSE
            SET @ddl = CONCAT('ALTER TABLE `', tbl,
                              '` CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci');
            PREPARE stmt FROM @ddl;
            EXECUTE stmt;
            DEALLOCATE PREPARE stmt;
            SELECT CONCAT('converted: ', tbl) AS note;
        END IF;
    END IF;
END$$
DELIMITER ;

-- 16 张从老库带过来的 unicode_ci 表（无 bin/生成列，可整表 CONVERT）
CALL adh_unify_table_collation('adh_charts');
CALL adh_unify_table_collation('adh_column_metadata');
CALL adh_unify_table_collation('adh_conversations');
CALL adh_unify_table_collation('adh_dashboards');
CALL adh_unify_table_collation('adh_datasources');
CALL adh_unify_table_collation('adh_knowledge_update_proposals');
CALL adh_unify_table_collation('adh_llm_models');
CALL adh_unify_table_collation('adh_ontology_release_runs');
CALL adh_unify_table_collation('adh_prompts');
CALL adh_unify_table_collation('adh_query_audit');
CALL adh_unify_table_collation('adh_sql_corrections');
CALL adh_unify_table_collation('adh_system_config');
CALL adh_unify_table_collation('adh_table_info');
CALL adh_unify_table_collation('adh_table_relations');
CALL adh_unify_table_collation('adh_users');
-- 半截混合体：表默认已 0900、文本列仍 unicode（1271 / 1267 的直接触发点）
CALL adh_unify_table_collation('adh_business_terms');

-- adh_knowledge_bases：跳过生成列 qmind_notebook_id（必须保持 utf8mb4_bin）
ALTER TABLE adh_knowledge_bases
    MODIFY `name`        varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci NOT NULL,
    MODIFY `description` text         CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci,
    MODIFY `kb_type`     varchar(20)  CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci NOT NULL DEFAULT 'local',
    MODIFY `status`      varchar(20)  CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci NOT NULL DEFAULT 'active';
ALTER TABLE adh_knowledge_bases DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;

DROP PROCEDURE IF EXISTS adh_unify_table_collation;
