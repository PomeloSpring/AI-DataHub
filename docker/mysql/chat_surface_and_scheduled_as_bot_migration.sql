-- ============================================================================
-- 会话表面（chat_surface）+ 定时任务选定智能体（adh_scheduled_tasks.as_bot_key）
--
-- 背景一（缺陷，不是风格问题）：前端把「AS-BOT 是**额外授权**拿到的」（grant_source
-- = 'extra'）当成了 Studio 的语义 —— 暗色壳、`/` 面板类别、`@` 目标域、历史抽走、
-- handoff 弹框全按这一条判。可授权表解决的是**可达性**（这个助手你能不能用），不是
-- **表面**（它长在哪个界面上）。于是新建任何一个"问数类"域智能体（如 ChatBI 问数、
-- DataAgent）并授权给角色，它就会错穿 Studio 外壳。本批把表面改成显式字段：
--   chat   = 问数界面（默认；含角色绑定的主助手与新域的问数型助手）
--   studio = Studio 界面（系统能力面，暗色壳 + 能力/目标面板）
-- 存量行里只有 as_bot_key='studio' 那一个是 Studio 表面，迁移语句据此回填一次；
-- 之后新增域 agent 只要不再叫 studio，就不会继承 Studio 外壳。
--
-- 背景二（产品决策：定时任务要支持选智能体）：`as_bot_key` 属**执行配置**，必须走独立列。
-- 塞进 task_config 会与 `TASK_CONFIG_INTERNAL_KEYS` 的剥除口径打架（该清单明写
-- "旧形态（Agent 名称 / MCP 服务绑定）已随 multi-agent 退役"，任何 as_bot_key 都会被
-- sanitize 掉），表现为"保存成功但配置被吞"。NULL = 沿用属主角色的默认 AS-BOT（与改造前逐字一致）。
--
-- 幂等：MySQL 的 ADD COLUMN 不支持 IF NOT EXISTS，先查 information_schema 再执行；
-- 回填语句本身可重复执行。不写 USE，库名随连接配置。
-- ============================================================================

SET @col_exists = (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_as_bots' AND COLUMN_NAME = 'chat_surface'
);
SET @ddl = IF(@col_exists = 0,
    'ALTER TABLE adh_as_bots ADD COLUMN chat_surface VARCHAR(16) NOT NULL DEFAULT ''chat'' COMMENT ''会话表面: chat=问数界面 / studio=Studio 界面（与授权来源无关）'' AFTER permission_mode',
    'SELECT 1');
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- 存量口径：Studio 模式型 bot（role_id IS NULL 且由授权表额外可达）就是今天唯一挂着
-- Studio 外壳的那个，按现网事实回填，不让用户改一次配置才恢复原状。
UPDATE adh_as_bots SET chat_surface = 'studio'
 WHERE as_bot_key = 'studio' AND chat_surface <> 'studio';

SET @tcol_exists = (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_scheduled_tasks' AND COLUMN_NAME = 'as_bot_key'
);
SET @tddl = IF(@tcol_exists = 0,
    'ALTER TABLE adh_scheduled_tasks ADD COLUMN as_bot_key VARCHAR(100) NULL COMMENT ''任务选定的 AS-BOT（NULL=按属主角色默认；保存与执行都按属主角色可达性 fail-closed 复验）'' AFTER task_type',
    'SELECT 1');
PREPARE stmt FROM @tddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
