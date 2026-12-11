-- ============================================================================
-- AS-BOT「额外授权」通道（Studio / Quest 双模式）（幂等、可重复执行；不写库名）
--
-- 为什么需要它：
--   现状是角色 ↔ AS-BOT 1:1 强绑定（adh_as_bots.role_id + uk_as_bot_role），
--   一个用户在 Chat 端只有「按角色解析出的那一个 AS-BOT」，无法在同一账号下
--   切换「问数（Quest）」与「系统能力（Studio）」两种能力面。
--   本表新增一条**角色级额外授权**通道：角色绑定的 AS-BOT 保持问数定位，
--   另建一个 role_id = NULL 的 Studio AS-BOT（uk_as_bot_role 对 NULL 不冲突，
--   它天然不会进任何人的默认候选集），经本表授予指定角色后，Chat 顶部才出现
--   Studio/Quest 切换器。
--
-- 边界（不得越界）：
--   * 本表只影响「显式传了 as_bot_key」的解析路径。`resolve_as_bots` 不传 key 时
--     **绝不读本表** —— 默认 AS-BOT 解析行为与改造前逐字一致，避免 Studio bot
--     顶掉默认问数 bot（那等于用户无操作即获得系统能力 = 权限放大）。
--   * 只建结构，**不写任何授权行**：「Studio 先给 admin」属业务配置，走
--     /api/admin/as-bots/role-grants 管理入口落库（product-capability-first §2），
--     不进迁移。
--   * 幂等：CREATE TABLE IF NOT EXISTS + 权限码 api_pattern 追加前先判存在，
--     可重复执行；不含 USE（库由连接配置决定）。
--
-- 权限登记（menu-permission-sync §2/§4）：
--   新增的授权读写端点归 asbot:manage。用**方法限定字面量子路径**登记，不靠
--   `/api/admin/as-bots*` 宽前缀兜底 —— 宽前缀一旦被收紧，授权端点会跟着
--   无声失效（表现为「角色页授权保存 403」，且没有任何线索指向登记漂移）。
-- ============================================================================

CREATE TABLE IF NOT EXISTS adh_role_as_bot_grants (
    id          BIGINT       NOT NULL AUTO_INCREMENT,
    role_id     BIGINT       NOT NULL COMMENT '被授权的角色 ID（adh_roles.id）',
    as_bot_key  VARCHAR(64)  NOT NULL COMMENT '额外授权的 AS-BOT 标识（adh_as_bots.as_bot_key）',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_role_as_bot (role_id, as_bot_key),
    KEY idx_as_bot_key (as_bot_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
  COMMENT='角色级 AS-BOT 额外授权（Studio 模式）；默认解析路径不读本表';

-- ── 权限码登记：授权端点归 asbot:manage（方法限定字面量子路径）──────────────
-- 方法限定条目（"METHOD path"）不与本行 api_method 求笛卡尔积，追加它不会放行
-- 同前缀的其它方法/动作。

-- api_pattern 为 NULL/空串时该码什么都不放行（非 admin 一律 403），这里用 COALESCE
-- 兜住：否则 CONCAT(NULL, ...) = NULL、NOT LIKE 也为 NULL，整条 UPDATE 静默 0 行，
-- 授权端点就变成「只有 admin 能用」的空承诺。
UPDATE adh_perm_registry
   SET api_pattern = CONCAT(COALESCE(NULLIF(api_pattern, ''), '/api/admin/as-bots*'),
                            ',GET /api/admin/as-bots/role-grants')
 WHERE perm_code = 'asbot:manage'
   AND COALESCE(api_pattern, '') NOT LIKE '%GET /api/admin/as-bots/role-grants%';

UPDATE adh_perm_registry
   SET api_pattern = CONCAT(COALESCE(NULLIF(api_pattern, ''), '/api/admin/as-bots*'),
                            ',POST /api/admin/as-bots/role-grants')
 WHERE perm_code = 'asbot:manage'
   AND COALESCE(api_pattern, '') NOT LIKE '%POST /api/admin/as-bots/role-grants%';

UPDATE adh_perm_registry
   SET api_pattern = CONCAT(COALESCE(NULLIF(api_pattern, ''), '/api/admin/as-bots*'),
                            ',DELETE /api/admin/as-bots/role-grants/*')
 WHERE perm_code = 'asbot:manage'
   AND COALESCE(api_pattern, '') NOT LIKE '%DELETE /api/admin/as-bots/role-grants/*%';

-- 核验（应用后人工复核）：
-- SHOW CREATE TABLE adh_role_as_bot_grants;
-- SELECT perm_code, api_pattern, api_method FROM adh_perm_registry WHERE perm_code = 'asbot:manage';
-- SELECT COUNT(*) FROM adh_role_as_bot_grants;   -- 迁移本身应保持 0 行
