-- ============================================================================
-- 看板「进入失效自动刷新」权限登记（幂等；不写库名）
--
-- 为什么需要它：
--   POST /api/dashboard/{id}/refresh-if-stale 是**系统能力**：查看者进入看板发现缓存
--   失效时触发一次整板刷新，只要求「看得见这块板」（服务层 assert_board_visible 与
--   GET 详情同一把 check_dashboard_visible 门），不要求看板管理权限。
--   中间件 fail-closed（无匹配即 403）：不把这条路径登记进 dashboard:read 的
--   api_pattern，非 admin 查看者触发自动刷新会恒 403 —— 表现就是「缓存失效了、
--   进入看板还是旧数据」，正是 2026-12-11 用户反馈的缺陷。
--
-- 口径边界（2026-12-11 用户拍板）：
--   * 手动整板刷新 POST /api/dashboard/{id}/refresh 收紧为**仅管理员**：权限码表达不了
--     「仅管理员」（dashboard:manage 是角色码，analyst 也持有），这道门在服务层
--     assert_manual_refresh_allowed 判角色，不在本迁移里放行；
--   * 本迁移只放行「失效才触发」的系统能力，不给非管理员手动刷取数据的入口；
--   * 方法限定条目（"METHOD path"）不与本行 api_method 求笛卡尔积，追加它不会放行
--     同前缀的其它 POST 动作。
--
-- 幂等/边界：只在 pattern 里还没有该条目时追加，可重复执行；不含 USE（库由连接配置
--   决定）。api_pattern 为空的行不在本迁移处理范围（那意味着该码什么都不放行，
--   属另一批结构性缺口，应用后按下方核验语句人工复核）。
-- ============================================================================

UPDATE adh_perm_registry
   SET api_pattern = CONCAT(api_pattern, ',POST /api/dashboard/*/refresh-if-stale')
 WHERE perm_code = 'dashboard:read'
   AND api_pattern IS NOT NULL
   AND api_pattern <> ''
   AND api_pattern NOT LIKE '%/refresh-if-stale%';

-- 核验（应用后人工复核）：
-- SELECT perm_code, api_pattern, api_method FROM adh_perm_registry
--  WHERE perm_code IN ('dashboard:read','dashboard:manage');
