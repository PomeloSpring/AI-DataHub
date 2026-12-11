-- ════════════════════════════════════════════════════════════════════════════
-- 平台功能动作登记 + 菜单 AI 上界对齐迁移（幂等；不写库名，禁止 USE xxx）
--
-- 为什么需要它：
--   1) list_platform_functions / run_platform_function 的能力面补了 6 个只读动作
--      （report_template.list / quality_result.list / data_standard.list /
--       vis_component.list / saved_query.list / dashboard_design.list），
--      但 adh_perm_registry.ai_action_key 未镜像 → 权限管理页「AI 访问级别」看不到
--      这 6 个动作，tests/test_function_ai_access.py::
--      test_registry_matches_db_ai_action_keys 判红（注册表有 DB 无）。
--   2) 功能能力新增了**菜单功能权限**这道裁剪：域上界 = min(权限点 ai_access,
--      菜单 ai_access, 涉密硬上界)，只能更严。库里 12 个写权限点自身
--      ai_access=write，但归属菜单的 ai_access 仍是 read —— 菜单门控此前没有任何
--      消费方，read 属于死配置；门控一上线，这 12 个写动作会被降到 read，
--      等于**打掉既有 AI 写能力**。本迁移把 5 个菜单的上界对齐到权限点既有的
--      write 口径（恢复原状，不是新放开 AI 写权限）。
--
-- 幂等/边界：
--   - ai_action_key 用 FIND_IN_SET 判重后追加：重复执行不产生重复项。
--     一个权限点可挂多个动作（逗号分隔，如 report:manage 挂 generate + save），
--     因此 quality:read / dashboard:read 是**追加**，不是覆盖既有动作。
--   - 菜单只改 ai_access，不动 label / section / sort / perm_code；不新建菜单、
--     不删除既有授权（存量角色入口不消失）；不改 api_pattern / api_method。
--   - 第 2 段是**口径对齐**：若要维持「AI 对这些域只读」的口径，跳过第 2 段即可
--     —— 此时 12 个写动作会以 reason_code=menu_ai_level 被**显式拒绝**（清单里
--     出现在 unavailable 并给出原因），不静默降级成只读。
--   - 前置依赖：adh_perm_registry.ai_action_key 与 adh_menu_registry.ai_access
--     两列须已存在（由 perm_ai_access_migration.sql 引入）。列不存在时本迁移
--     直接报错而非静默跳过 —— 静默跳过会让"迁移跑成功"掩盖能力面没登记。
--
-- 执行: mysql -u root -p < platform_function_action_migration.sql
-- ════════════════════════════════════════════════════════════════════════════

-- ── 1) 6 个只读动作登记到 ai_action_key（判重追加）────────────────────────────

-- 报告模板清单 → report-template:read（现为空）
UPDATE adh_perm_registry
SET ai_action_key = CASE
        WHEN ai_action_key IS NULL OR ai_action_key = '' THEN 'report_template.list'
        WHEN FIND_IN_SET('report_template.list', REPLACE(ai_action_key, ' ', '')) > 0 THEN ai_action_key
        ELSE CONCAT(ai_action_key, ',report_template.list')
    END
WHERE perm_code = 'report-template:read';

-- 质量检查结果清单 → quality:read（已有 quality_rule.list，追加）
UPDATE adh_perm_registry
SET ai_action_key = CASE
        WHEN ai_action_key IS NULL OR ai_action_key = '' THEN 'quality_result.list'
        WHEN FIND_IN_SET('quality_result.list', REPLACE(ai_action_key, ' ', '')) > 0 THEN ai_action_key
        ELSE CONCAT(ai_action_key, ',quality_result.list')
    END
WHERE perm_code = 'quality:read';

-- 数据标准清单 → standard:read（现为空）
UPDATE adh_perm_registry
SET ai_action_key = CASE
        WHEN ai_action_key IS NULL OR ai_action_key = '' THEN 'data_standard.list'
        WHEN FIND_IN_SET('data_standard.list', REPLACE(ai_action_key, ' ', '')) > 0 THEN ai_action_key
        ELSE CONCAT(ai_action_key, ',data_standard.list')
    END
WHERE perm_code = 'standard:read';

-- UI 字模库清单 → vis:read（现为空）
UPDATE adh_perm_registry
SET ai_action_key = CASE
        WHEN ai_action_key IS NULL OR ai_action_key = '' THEN 'vis_component.list'
        WHEN FIND_IN_SET('vis_component.list', REPLACE(ai_action_key, ' ', '')) > 0 THEN ai_action_key
        ELSE CONCAT(ai_action_key, ',vis_component.list')
    END
WHERE perm_code = 'vis:read';

-- 已保存查询清单 → playground:read（现为空）
UPDATE adh_perm_registry
SET ai_action_key = CASE
        WHEN ai_action_key IS NULL OR ai_action_key = '' THEN 'saved_query.list'
        WHEN FIND_IN_SET('saved_query.list', REPLACE(ai_action_key, ' ', '')) > 0 THEN ai_action_key
        ELSE CONCAT(ai_action_key, ',saved_query.list')
    END
WHERE perm_code = 'playground:read';

-- 看板设计清单 → dashboard:read（已有 dashboard.list，追加）
UPDATE adh_perm_registry
SET ai_action_key = CASE
        WHEN ai_action_key IS NULL OR ai_action_key = '' THEN 'dashboard_design.list'
        WHEN FIND_IN_SET('dashboard_design.list', REPLACE(ai_action_key, ' ', '')) > 0 THEN ai_action_key
        ELSE CONCAT(ai_action_key, ',dashboard_design.list')
    END
WHERE perm_code = 'dashboard:read';

-- ── 2) 5 个菜单 AI 上界对齐到权限点既有 write 口径 ──────────────────────────
-- 受影响的 12 个写权限点（全部已存在且 ai_access=write）：
--   data:ontology  → ontology:generate / save / activate / import / create /
--                    publish、evolution:manage、capability:run
--   data:metrics   → metrics:manage
--   data:datasets  → dataset:manage
--   data:quality   → quality:manage
--   data:scenario  → knowledge:manage
-- 只抬这 5 个菜单；其余菜单（read / none）不动，同菜单下的只读权限点
-- 因 min(权限点, 菜单) 仍为 read，不受影响。

UPDATE adh_menu_registry
SET ai_access = 'write'
WHERE menu_key IN ('data:ontology', 'data:metrics', 'data:datasets', 'data:quality', 'data:scenario')
  AND ai_access <> 'write';
