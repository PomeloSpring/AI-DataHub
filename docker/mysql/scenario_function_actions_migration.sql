-- 分析场景维护动作的 AI 通道镜像（perm_code ↔ ai_action_key 双侧一致）
--
-- 为什么需要它：`adh_perm_registry.ai_action_key` 是角色页判断「这个权限点有没有真的接给 AI」
-- 的唯一依据（perm_link.ai_channel / 徽标）。只在 `FUNCTION_ACTION_SPECS` 里登记动作而不回填 DB，
-- 角色页就会把 `knowledge:read` / `knowledge:manage` 显示成「配了级别但无消费方」的空开关，
-- 管理员收了码也不知道收的是什么能力 —— 与 tests/test_function_ai_access.py
-- ::test_registry_matches_db_ai_action_keys 的一致性口径冲突（多一个/少一个都算缺陷）。
--
-- 权限点不新增：`knowledge:read` 的 label 本就是「查看分析场景」、`knowledge:manage` 是
-- 「编辑分析场景」（menu_key=data:scenario，ai_access 已分别 read/write），与页面同源；
-- 另造 scenario:* 码会出现「两个入口管同一件事」的双口径（menu-permission-sync §3）。
--
-- 幂等：ai_action_key 按代码注册表原样覆盖（绝对值，不做字符串追加）——真值源是
-- `function_tools.FUNCTION_ACTION_SPECS`，DB 只是镜像，追加会把已下线动作留在库里。
-- 可重复执行，第二次 0 变更。

UPDATE adh_perm_registry
   SET ai_action_key = 'scenario.list,scenario.get,scenario.options'
 WHERE perm_code = 'knowledge:read'
   AND ai_action_key <> 'scenario.list,scenario.get,scenario.options';

UPDATE adh_perm_registry
   SET ai_action_key = 'knowledge_proposal.create,scenario.create,scenario.update,scenario.delete'
 WHERE perm_code = 'knowledge:manage'
   AND ai_action_key <> 'knowledge_proposal.create,scenario.create,scenario.update,scenario.delete';

-- 核验（应用后执行，两行都应为 1）：
--   SELECT perm_code, ai_access, ai_action_key FROM adh_perm_registry
--    WHERE perm_code IN ('knowledge:read','knowledge:manage');
