-- ============================================================================
-- 「报告固化任务」（process-freeze）技能绑定迁移
--
-- 为什么需要它：
--   用户在 Chat 里让 AI 把一次分析固化成定时任务时，写死的绝对时间区间被原样带进任务，
--   于是「用最新数据重新生成」永远停在同一天（真机：报告连续两版都写着「截至 11 月 17 日」）。
--   可变量闸（backend/core/analysis_process.py）已能确定性拦下这类固化，但闸只负责「拒收」，
--   「怎么问用户、问到之后怎么落地」必须由技能正文教给模型 —— 否则模型只会反复重试或自己猜一个窗口。
--   技能正文事实源是文件：backend/modules/mind/config/skills/process-freeze/SKILL.md；
--   AS-BOT 只存「绑定了哪些技能名」，所以必须把名字绑上去，技能才会随会话加载。
--
-- 绑给谁（判据 = 谁能真的建定时任务）：
--   AI 建定时任务由权限码 scheduled:manage 裁决（FUNCTION_ACTION_SPECS.scheduled_task.create）。
--   当前只有 admin / analyst 两个角色持有该码，viewer / Operations Manager / sales2 不持有 →
--   给它们绑技能等于「配了用不上」的空承诺（模型会照着细则去问口径，却没有任何工具能落地）。
--   若日后别的角色拿到 scheduled:manage，需同批补一条对应 as_bot_key 的追加。
--
-- 幂等：NOT JSON_CONTAINS + JSON_ARRAY_APPEND（JSON 追加，不整列重写），
--   管理员在 AS-BOT 配置页勾过的其它技能不会被抹掉；二次执行 0 处变更。
--   注意：as_bot_migration.sql 是整列硬赋值（重跑它会重置技能清单），若重跑那条需再跑一次本迁移。
--
-- 生效窗口：AS-BOT 配置有 60s TTL 缓存（config_cache），直连 DB 写入不走失效钩子，最多等一分钟；
--   从 AS-BOT 配置页保存则当场失效。
-- ============================================================================

UPDATE adh_as_bots
SET skills = JSON_ARRAY_APPEND(COALESCE(skills, JSON_ARRAY()), '$', 'process-freeze'),
    updated_at = NOW()
WHERE as_bot_key IN ('admin', 'analyst')
  AND NOT JSON_CONTAINS(COALESCE(skills, JSON_ARRAY()), '"process-freeze"', '$');

-- ----------------------------------------------------------------------------
-- 核验（迁移后执行，应看到 admin/analyst 含 process-freeze，viewer 等不含）
-- ----------------------------------------------------------------------------
-- SELECT as_bot_key, skills FROM adh_as_bots ORDER BY id;
--
-- 负向核对（应为空）：绑了技能但角色没有 scheduled:manage 的助手
-- SELECT b.as_bot_key FROM adh_as_bots b
--  WHERE JSON_CONTAINS(COALESCE(b.skills, JSON_ARRAY()), '"process-freeze"', '$')
--    AND b.as_bot_key NOT IN (
--      SELECT r.name FROM adh_roles r JOIN adh_role_perms rp ON rp.role_id = r.id
--       WHERE rp.perm_code = 'scheduled:manage');
