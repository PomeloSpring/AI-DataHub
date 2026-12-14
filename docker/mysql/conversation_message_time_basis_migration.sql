-- ============================================================================
-- 会话消息行的时间可信度标注（time_basis）
-- ============================================================================
-- 动因：消息级时间要下发给前端展示「这一轮是什么时候聊的」，而拆行表里的
--       created_at 对**两类行**含义完全不同：
--         * 真实写入的行（INSERT 落库）→ created_at 就是对话发生时刻；
--         * 存量 adh_conversations.messages 展开回填的行 → created_at 只是
--           **迁移执行那一刻**（单条 INSERT ... SELECT，整批同秒），
--           拿它当对话时间展示就是把假事实给用户看（no-silent-degradation）。
--       因此加一列显式标注时间来源，读路径据此决定「显示时间」还是「显示时间未记录」。
--
-- 口径：
--   row      = 行由真实写入产生，created_at 可信（DEFAULT，新行自动取此值）；
--   backfill = 回填行，created_at 不可信。
--   写入侧（save_messages / append_message / replace_message_by_key）**不写这一列**，
--   所以客户端回传、改写、保留策略裁剪都不会把标注冲掉 —— 必须放列上而不是 meta。
--
-- 幂等：DDL 走 information_schema 守卫；UPDATE 带 time_basis='row' 条件，可重复执行。
-- 不写库名（库由连接配置决定），不猜不回填业务数据。
-- ============================================================================

-- ── 1) 加列 ───────────────────────────────────────────────────────────────
SET @has_col = (
    SELECT COUNT(*) FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE()
       AND TABLE_NAME = 'adh_conversation_messages'
       AND COLUMN_NAME = 'time_basis'
);
SET @ddl = IF(@has_col = 0,
    'ALTER TABLE adh_conversation_messages ADD COLUMN time_basis VARCHAR(16) NOT NULL DEFAULT ''row'' COMMENT ''created_at 的可信度: row=真实写入(时间可信) / backfill=存量 messages 回填(时间只是迁移执行时刻, 不得当对话时间展示)'' AFTER storage_state',
    'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ── 2) 存量回填行标注 ─────────────────────────────────────────────────────
-- 判据（全部取库内事实，不硬编码时间）：
--   * 回填是单条 INSERT ... SELECT，MySQL 的 NOW() 对整条语句取同一时刻
--     → 该批所有行 created_at **完全相同**（本库实测 160 行同为 2026-11-06 20:20:39）；
--   * 回填不算 digest（digest='' 表示"未算"，首次改写才自愈补上），
--     故以 digest='' 行的最早 created_at 作为**回填批次时刻**锚点，
--     用它覆盖同批中已被改写自愈、digest 已补齐的行（否则这些行会被当成可信时间）。
--   * 库里已无 digest='' 行时锚点为 NULL → 命中 0 行，**不误标**真实消息。
--     （该情形只能人工核对：全部回填行都已被改写，库内已无判定依据。）
-- 派生表包一层是 MySQL 的 1093 限制（UPDATE 的子查询不得直接引用被更新表）。
UPDATE adh_conversation_messages
   SET time_basis = 'backfill'
 WHERE time_basis = 'row'
   AND created_at = (SELECT anchor FROM (
        SELECT MIN(created_at) AS anchor
          FROM adh_conversation_messages
         WHERE digest = ''
   ) d);

-- ============================================================================
-- 应用后核验（只读，按库现状判定，不看脚本退出码）
-- ============================================================================
-- ① 列已生效：期望一行，DEFAULT 'row'
--   SELECT COLUMN_NAME, COLUMN_DEFAULT, IS_NULLABLE FROM information_schema.COLUMNS
--    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='adh_conversation_messages'
--      AND COLUMN_NAME='time_basis';
--
-- ② 取值分布：backfill 行数应等于"回填批次"的行数（本库实测 160），
--    且这些行的 created_at 应集中在同一时刻；其余为 row。
--   SELECT time_basis, COUNT(*) AS c, MIN(created_at) AS mn, MAX(created_at) AS mx
--     FROM adh_conversation_messages GROUP BY time_basis;
--
-- ③ 反向核对：digest='' 的行必须**全部**是 backfill（漏标 = 会把迁移时刻当对话时间展示）
--   SELECT COUNT(*) AS must_be_zero FROM adh_conversation_messages
--    WHERE digest = '' AND time_basis <> 'backfill';
