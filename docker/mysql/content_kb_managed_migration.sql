-- ============================================================================
-- 内容知识库标记（知识库以内容管理为主体）
--
-- 需求（用户 2026-12-12）：Studio「知识库」面板要以内容管理为主体，只展示**内容知识库**
-- 里允许用户编辑的具体内容；增量链路是「内容管理建条目 → 审核 → 发布 → 同步进内容知识库」。
--
-- 为什么需要一列显式标记：
--   代码与库里此前**没有任何「内容知识库」这个概念** —— 两个库都是 kb_type='qmind' +
--   status='active'，`kb_docs_service.list_bases()` 对两者都回 `can_edit=True`（它只看
--   类型/绑定/启用状态）。靠名称或 source_config 推导等于把产品决策写死在代码里，
--   换库要改代码、界面上也无法表达；所以认定方式必须是**可登记的结构化真源**。
--
-- 标记口径：
-- · `is_content_kb=1` = 内容知识库：内容中心的稿件**只**同步进这类库，Studio 面板也只列
--   归属这类库的条目。系统知识库是本体派生语料（`source_config.sync_ontology`），把门户
--   稿件混进去会让 AS-BOT 检索口径混乱，所以它必须留在 0。
-- · 存量不动：本次不反向收编云端文档、不清理孤儿水位线，只加列并标记当前那个内容库。
--
-- 幂等：可重复执行（加列前查 information_schema；标记按业务名精确命中，
--       不依赖 `IS NULL` 判据 —— `DEFAULT 0` 已把列填满，NULL 判据会恒 0 行）。
-- 不写 `USE <库名>`：库由连接配置决定（本环境是 adh2，写死 USE 会静默打到另一套 schema）。
-- ============================================================================

DELIMITER $$

DROP PROCEDURE IF EXISTS adh_ckb_add_column$$
CREATE PROCEDURE adh_ckb_add_column(IN tbl VARCHAR(64), IN col VARCHAR(64), IN definition TEXT)
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema=DATABASE() AND table_name=tbl AND column_name=col) THEN
        SET @ddl=CONCAT('ALTER TABLE `', tbl, '` ADD COLUMN `', col, '` ', definition);
        PREPARE stmt FROM @ddl;
        EXECUTE stmt;
        DEALLOCATE PREPARE stmt;
    END IF;
END$$

DELIMITER ;

CALL adh_ckb_add_column('adh_knowledge_bases', 'is_content_kb',
                        "TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1=内容知识库(内容中心稿件的同步目标, Studio 面板只列它的条目)'");
DROP PROCEDURE adh_ckb_add_column;

-- 标记当前的内容知识库。判据是**业务名精确命中**，重复执行结果一致（幂等）。
-- 若该库被改名/删除重建，这一行会 0 行受影响 —— 届时必须按新名字重跑本迁移，
-- 不要改成 `IS NULL` 之类的兜底判据（DEFAULT 0 已填满列，那类判据恒 0 行）。
UPDATE adh_knowledge_bases SET is_content_kb = 1 WHERE name = 'AI-Datahub内容知识库';
