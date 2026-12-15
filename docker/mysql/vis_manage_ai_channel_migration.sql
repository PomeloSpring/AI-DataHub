-- ============================================================================
-- UI 字模库写面接入 AI 通道（vis:manage → write）
--
-- 背景：对外 MCP 网关开放 screen 组后，`save_vis_component` 会经外部令牌可达。
--   该工具此前**没有任何权限码把关** —— 服务层 `vis_library_service.create_component`
--   只校验数据形状，`is_admin` 只决定能否声明内置字模；任何被 AS-BOT 授权该工具的
--   身份都能改全端样式。而 `vis:manage` 的 ai_access 却声明为 none（ai_note 写的是
--   “写面未接入 AI 通道”），配置与代码口径分裂。字模库是全端样式的唯一事实源
--   （ui-vis-library-style §1），这种分裂必须收口，不能继续沉默。
--
-- 做法：与其它写动作同尺 ——
--   代码侧：`save_vis_component` 补 `perm_link.require_write_perm("vis:manage")`
--           （已登记进 `perm_link.PERM_GATED_ACTION_PERMS`）；
--   配置侧：本迁移把权限点与所在菜单域一并抬到 write。菜单域不抬，`check_write_perm`
--           的 `_cap_by_menu` 会把有效级别压回 read，写动作恒拒（配了不生效）。
--
-- 影响面（诚实记账，不是扩权）：
--   · 收紧：此前无把关（被授权即全权），现在须角色持 vis:manage 且菜单域开放到 write；
--   · 如实化：角色页「AI 访问级别」此前把该码显示成“未接 AI”，实际有工具可调；
--   · 行为变更：已授权 save_vis_component 的 AS-BOT，若其角色未持 vis:manage，
--     **下一次调用即被拒**（fail-closed，不静默降级）；持码角色（role 1/2）不受影响。
--
-- 幂等：UPDATE 带 WHERE 条件，可重复执行；不含 USE（库由连接配置决定）。
-- ============================================================================

-- 1. 权限点抬到 write ---------------------------------------------------
UPDATE adh_perm_registry
SET ai_access = 'write',
    ai_note = '写面已接入 AI 通道: save_vis_component 执行期 require_write_perm("vis:manage") 把关（2026-12-15 补, 此前该工具无任何把关, 属配置与代码口径分裂）'
WHERE perm_code = 'vis:manage';

-- 2. 菜单域抬到 write ---------------------------------------------------
--    `system:vis-library` 域上界若停在 read，_cap_by_menu 会把 vis:manage 压回 read，
--    写动作恒拒。vis:read 自身级别仍是 read，不受本行影响（cap 只收窄不抬高）。
UPDATE adh_menu_registry
SET ai_access = 'write'
WHERE menu_key = 'system:vis-library';
