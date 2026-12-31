-- ============================================================================
-- 技能查询与维护接入 AI / MCP 通道（skill:read / skill:manage / 菜单 system:skills）
--
-- 背景：用户要求「让外部工作台连 MCP 就能修改、新增 skills 与分析场景」。
--   分析场景已有 scenario.* 六个功能动作（scenario_function_actions_migration.sql，码 knowledge:*）。
--   技能此前在代码层 SECRET_BOUND_NONE_PERMS 与 DB ai_access='none' 双重封死，理由是「技能含提示词注入面」。
--   现在技能写面补齐四道护栏后按既有权限码开放（不新造权限码、不改任何角色授权）：
--     1) 身份与权限：角色持 skill:read / skill:manage + 菜单 system:skills 可见且域级别放行 +
--        功能动作镜像 ai_action_key；写动作执行期再调 require_write_perm("skill:manage") fail-closed；
--     2) 写前内容校验：正文 / 描述 / references/*.md 统一过出站守卫形态预检（命中库表名 SQL、
--        连接串、password/token 赋值直接拒写），防「写进去却在下发时整份被拒」；
--     3) 事实源与级联同源：只走 skill_loader 服务层（与「系统配置 → 技能配置」管理页同一文件真源），
--        写后清缓存；AS-BOT 绑定（skills 名单）不对 AI 开放（asbot:manage 仍为 none 硬上界），
--        新建技能须由人在 AS-BOT 配置勾选绑定后才注入该助手会话；
--     4) 可回滚与留痕：SKILL.md 覆盖前自动快照旧版到 versions/（可用 rollback_skill 回滚），
--        写动作落 adh_audit_logs（module='mind'）。
--
-- 边界（诚实记账）：
--   · 本迁移只改 adh_perm_registry / adh_menu_registry 的 AI 开放配置与动作镜像，
--     **绝不 INSERT/UPDATE adh_role_perms**：原本不持 skill:read / skill:manage 的角色依然不可用，
--     只有角色管理员在角色页显式授权后才开放；
--   · 全局系统提示词（prompt:read / prompt:manage）仍保持涉密 none 硬上界，不在本次开放范围；
--   · 版本快照与回滚只覆盖 SKILL.md，不含参考文件（工具返回 note 已如实声明）；
--   · 排序：文件名 skill_ 排在所有改写 ai_access 的 perm_ / role_ 迁移之后；不含 USE（库由连接配置决定）。
--
-- 幂等：UPDATE 写绝对目标值（带条件避免无谓刷新），可重复执行，二次执行 0 变更。
-- ============================================================================

-- 1. 读权限点：list_skills / get_skill ---------------------------------------
UPDATE adh_perm_registry
SET ai_access = 'read',
    ai_action_key = 'skill.get,skill.list',
    ai_note = '技能查询已接入 AI 通道：list_skills/get_skill 经功能动作按角色 skill:read 与菜单 system:skills 可见性裁决；返回前过出站形态预检'
WHERE perm_code = 'skill:read'
  AND (ai_access <> 'read'
       OR ai_action_key <> 'skill.get,skill.list'
       OR ai_note <> '技能查询已接入 AI 通道：list_skills/get_skill 经功能动作按角色 skill:read 与菜单 system:skills 可见性裁决；返回前过出站形态预检');

-- 2. 写权限点：create_skill / update_skill / rollback_skill ------------------
UPDATE adh_perm_registry
SET ai_access = 'write',
    ai_action_key = 'skill.create,skill.rollback,skill.update',
    ai_note = '技能维护已接入 AI 通道：create_skill/update_skill/rollback_skill 执行期 require_write_perm("skill:manage") + 写前出站形态预检 + 自动版本快照可回滚；未持码角色仍不可用'
WHERE perm_code = 'skill:manage'
  AND (ai_access <> 'write'
       OR ai_action_key <> 'skill.create,skill.rollback,skill.update'
       OR ai_note <> '技能维护已接入 AI 通道：create_skill/update_skill/rollback_skill 执行期 require_write_perm("skill:manage") + 写前出站形态预检 + 自动版本快照可回滚；未持码角色仍不可用');

-- 3. 菜单域上界：system:skills 抬到 write（不抬菜单上界，_cap_by_menu 会把写动作压回 read）----
--    权限点自身级别仍是 read（skill:read）或 write（skill:manage），菜单 cap 只收窄不抬高。
UPDATE adh_menu_registry
SET ai_access = 'write'
WHERE menu_key = 'system:skills'
  AND ai_access <> 'write';
