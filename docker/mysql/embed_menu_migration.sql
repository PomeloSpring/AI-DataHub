-- 看板嵌入菜单与权限归属迁移（幂等，可重复执行；不写库名，由目标连接 DATABASE() 决定）
-- 口径（用户拍板）：
--   1. 菜单挂在 系统(module='system') → 集成配置(section='集成配置') → 看板嵌入(menu_key='system:embeds')，
--      排在「通知渠道」(sort=12) 之下，sort=13。
--   2. embed:read / embed:manage 从 system:settings 改挂到 system:embeds；
--      embed:read(GET) 追加 /api/embed/options* 供管理页下拉选看板/绑定用户；
--      embed:manage 保持 POST,PUT,DELETE × /api/embed/applications*（已覆盖 preview-token 与 rotate-key）。
--   3. 两码 ai_access='none' 并写明 ai_note（密钥与嵌入配置仅人工管理，不对 AI 开放）。
--   4. 不自动给任何非 admin 角色授权 embed:*（存量角色授权 adh_role_perms 保持不变）；
--      仅保底 admin 角色(role_id=1)已持有两码（实测已持有，幂等跳过），不动 adh_perm_registry.sort。

INSERT INTO adh_menu_registry
    (menu_key, label, section, module, perm_code, ai_access, sort, is_active)
VALUES
    ('system:embeds', '看板嵌入', '集成配置', 'system', 'embed:read', 'none', 13, 1)
ON DUPLICATE KEY UPDATE
    label = VALUES(label),
    section = VALUES(section),
    module = VALUES(module),
    perm_code = VALUES(perm_code),
    ai_access = VALUES(ai_access),
    -- 不回写 sort：i18n_management_migration 已把 sort>=11 平移 +1（本行终态为 14），
    -- 重跑本文件若把 sort 重置回 13，会与通知渠道并列并排到通知渠道之前（破坏幂等终态）。
    is_active = VALUES(is_active);

UPDATE adh_perm_registry
SET menu_key = 'system:embeds',
    api_pattern = '/api/embed/applications*,/api/embed/logs,/api/embed/options*',
    module = 'system',
    module_label = '系统配置',
    ai_access = 'none',
    ai_note = '嵌入集成与密钥配置仅人工管理，不对 AI 开放'
WHERE perm_code = 'embed:read';

UPDATE adh_perm_registry
SET menu_key = 'system:embeds',
    api_pattern = '/api/embed/applications*',
    module = 'system',
    module_label = '系统配置',
    ai_access = 'none',
    ai_note = '嵌入集成与密钥配置仅人工管理，不对 AI 开放'
WHERE perm_code = 'embed:manage';

INSERT IGNORE INTO adh_role_perms (role_id, perm_code)
SELECT r.id, p.perm_code
FROM adh_roles r
JOIN adh_perm_registry p ON p.perm_code IN ('embed:read', 'embed:manage')
WHERE r.id = 1;
