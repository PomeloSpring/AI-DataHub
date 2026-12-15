-- ============================================================================
-- AS-BOT 回合时限：给单个 AS-BOT 配「回合时长上限」与「单轮工具调用上限」
--
-- 为什么需要（缺陷由来，不是"加个字段"）：
--   这两个上限原来只有 Harness（adh_execution_layers.config.timeout / .max_turns）
--   一个配置面。实测会话被「本轮已跑满 Harness 时长上限 300s 被中止：已发出 18 次
--   工具调用，其中取数 0 次」硬切 —— Studio 这类要探索/构建本体的长回合，300s 大概率
--   不够用；而为了让 Studio 跑完就得把整条层的 timeout 调大，同层其它 AS-BOT 一起被
--   放宽（并发闸门名额被长回合长时间占住）。
--
-- 口径（唯一解析口：backend/modules/mind/execution/secure_sdk.py: resolve_turn_limits）：
--   AS-BOT（本迁移新增两列） > Harness（config.timeout / config.max_turns） > 系统默认
--   （300 秒 / 20 次）。NULL = 该 AS-BOT 不覆盖，沿用 Harness 配置。
--   值域：turn_timeout_s 1~900（服务端天花板 900s 不变）；max_tool_rounds 1~200。
--   越界 / 非整数在写入口就拒（backend/modules/platform/api/as_bots.py），
--   消费点不再用 `or` 静默回落成默认值（配了没用 = 空承诺）。
--
-- 纪律：
--   * 只加列，**不预置任何 AS-BOT 的值** —— 具体取值由管理员在「AS-BOT 配置」页自行
--     配置（走产品写入口），不在迁移里刷数（product-capability-first §4）。
--   * 不写库名（库由连接配置决定）；幂等：information_schema 守卫，可重复执行。
-- ============================================================================

-- ── 1) 回合时长上限（秒）────────────────────────────────────────────────────
SET @has_turn_timeout = (
    SELECT COUNT(*) FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE()
       AND TABLE_NAME = 'adh_as_bots'
       AND COLUMN_NAME = 'turn_timeout_s'
);
SET @ddl = IF(@has_turn_timeout = 0,
    'ALTER TABLE adh_as_bots ADD COLUMN turn_timeout_s INT NULL COMMENT ''本 AS-BOT 的回合墙钟上限(秒, 1~900)；NULL=不覆盖，沿用 Harness 配置的 timeout'' AFTER execution_layer_id',
    'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ── 2) 单轮工具调用次数上限 ────────────────────────────────────────────────
SET @has_tool_rounds = (
    SELECT COUNT(*) FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE()
       AND TABLE_NAME = 'adh_as_bots'
       AND COLUMN_NAME = 'max_tool_rounds'
);
SET @ddl = IF(@has_tool_rounds = 0,
    'ALTER TABLE adh_as_bots ADD COLUMN max_tool_rounds INT NULL COMMENT ''本 AS-BOT 的单轮工具调用次数上限(1~200)；NULL=不覆盖，沿用 Harness 配置的 max_turns'' AFTER turn_timeout_s',
    'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ============================================================================
-- 应用后核验（只读，按库现状判定，不看脚本退出码）：
--   SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_COMMENT
--     FROM information_schema.COLUMNS
--    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_as_bots'
--      AND COLUMN_NAME IN ('turn_timeout_s', 'max_tool_rounds');
--   -- 期望：两行均存在、int、IS_NULLABLE=YES
--
--   SELECT as_bot_key, turn_timeout_s, max_tool_rounds FROM adh_as_bots;
--   -- 期望：迁移本身不写值，存量行两列均为 NULL（= 沿用 Harness，行为零变化）
-- ============================================================================
