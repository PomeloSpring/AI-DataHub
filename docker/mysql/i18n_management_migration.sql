-- 多语言管理（双入口共用同一份 i18n 真源）迁移
--
-- 为什么需要它：
--   看板/图表/指标/维度的英文展示文案此前只能靠各编辑页零散录入，且字典表缺 i18n 列、
--   术语表只硬编码在 backend/common/i18n.py 的 METADATA_GLOSSARY（27 条）里，无法在线维护。
--   用户拍板「双入口模式并互相生效」：独立「多语言管理」管理台 + 看板/字典就地英文位，
--   读写同一份 i18n JSON 覆盖层；英文枚举标签另存 i18n.value_labels['en-US'][code]，
--   只改展示不改 SQL/筛选/下钻使用的原始值。
--
-- 口径与边界：
--   * 不写 USE <库>，目标库完全由连接指定（本环境为 adh2，重跑幂等）。
--   * adh_metrics / adh_dimensions 增 i18n JSON 列（adh_dashboards / adh_charts 已由 bilingual_metadata_migration.sql 建好）。
--   * adh_i18n_glossary 为线上术语真源，初始用 INSERT IGNORE 播种 METADATA_GLOSSARY 27 条（不覆盖人工修改）。
--   * 菜单 system:i18n 挂在 system / 可视化配置，位于 UI 字模库与模板中心之间；
--     首次插入前把 system 模块 sort >= 11 的存量行整体 +1 让位（仅首次执行，重跑不漂移、无并列）。
--   * 权限码 i18n:read / i18n:manage 均 ai_access='none'（AI 起草由管理页人工触发并确认保存，不开放 AS-BOT 自主调用）；
--     api_pattern 全部用「METHOD path」字面量/精确后缀条目，避免 * 跨斜杠与方法笛卡尔积越权。
--   * 存量角色默认授权：持有 dashboard:manage 的角色同时获得 i18n:read 与 i18n:manage（INSERT IGNORE 幂等）。
--   * 不写遗留表 adh_role_menus。字符串字面量内不含 ASCII 分号，兼容按分号切句的执行器。

-- 1. 指标/维度字典表补 i18n JSON 覆盖列
SET @ddl = IF(
  (SELECT COUNT(*) FROM information_schema.COLUMNS
   WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_metrics' AND COLUMN_NAME = 'i18n') = 0,
  'ALTER TABLE adh_metrics ADD COLUMN i18n JSON NULL COMMENT ''多语言覆盖层 {name: {en-US}, ...}'' AFTER description',
  'DO 0'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @ddl = IF(
  (SELECT COUNT(*) FROM information_schema.COLUMNS
   WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_dimensions' AND COLUMN_NAME = 'i18n') = 0,
  'ALTER TABLE adh_dimensions ADD COLUMN i18n JSON NULL COMMENT ''多语言覆盖层 {name: {en-US}, value_labels: {en-US: {code: label}}}'' AFTER value_labels',
  'DO 0'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 2. 术语对照表（线上真源）与初始种子
CREATE TABLE IF NOT EXISTS adh_i18n_glossary (
  id BIGINT NOT NULL AUTO_INCREMENT,
  zh_term VARCHAR(128) NOT NULL COMMENT '中文术语',
  en_term VARCHAR(128) NOT NULL COMMENT '英文标准译法',
  notes VARCHAR(255) NOT NULL DEFAULT '' COMMENT '语境说明（可选）',
  is_active TINYINT(1) NOT NULL DEFAULT 1 COMMENT '1=启用参与 AI 起草约束，0=停用',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_i18n_glossary_zh (zh_term)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='多语言术语对照表（AI 起草同词同译约束真源）';

INSERT IGNORE INTO adh_i18n_glossary (zh_term, en_term, notes) VALUES
  ('站点', 'Site', '初始种子 METADATA_GLOSSARY'),
  ('推送', 'Push', '初始种子 METADATA_GLOSSARY'),
  ('推送成功率', 'Push Success Rate', '初始种子 METADATA_GLOSSARY'),
  ('获取', 'Fetch', '初始种子 METADATA_GLOSSARY'),
  ('获取次数', 'Fetch Count', '初始种子 METADATA_GLOSSARY'),
  ('绑定', 'Bound', '初始种子 METADATA_GLOSSARY'),
  ('未绑定', 'Unbound', '初始种子 METADATA_GLOSSARY'),
  ('绑定率', 'Binding Rate', '初始种子 METADATA_GLOSSARY'),
  ('覆盖率', 'Coverage', '初始种子 METADATA_GLOSSARY'),
  ('合作方', 'Partner', '初始种子 METADATA_GLOSSARY'),
  ('外部合作方', 'External Partner', '初始种子 METADATA_GLOSSARY'),
  ('应用', 'App', '初始种子 METADATA_GLOSSARY'),
  ('接入', 'Integration', '初始种子 METADATA_GLOSSARY'),
  ('榜', 'Ranking', '初始种子 METADATA_GLOSSARY'),
  ('明细', 'Details', '初始种子 METADATA_GLOSSARY'),
  ('趋势', 'Trend', '初始种子 METADATA_GLOSSARY'),
  ('概览', 'Overview', '初始种子 METADATA_GLOSSARY'),
  ('成功率', 'Success Rate', '初始种子 METADATA_GLOSSARY'),
  ('活跃', 'Active', '初始种子 METADATA_GLOSSARY'),
  ('设备', 'Device', '初始种子 METADATA_GLOSSARY'),
  ('扫描仪', 'Scanner', '初始种子 METADATA_GLOSSARY'),
  ('工作台', 'Workbench', '初始种子 METADATA_GLOSSARY'),
  ('看板', 'Dashboard', '初始种子 METADATA_GLOSSARY'),
  ('大屏', 'Screen', '初始种子 METADATA_GLOSSARY'),
  ('报表', 'Report', '初始种子 METADATA_GLOSSARY'),
  ('内容中心', 'Content Center', '初始种子 METADATA_GLOSSARY'),
  ('字模库', 'Style Library', '初始种子 METADATA_GLOSSARY');

-- 3. 菜单登记（可视化配置：UI 字模库 与 模板中心 之间）
UPDATE adh_menu_registry
   SET sort = sort + 1
 WHERE module = 'system' AND sort >= 11
   AND NOT EXISTS (SELECT 1 FROM (SELECT 1 FROM adh_menu_registry WHERE menu_key = 'system:i18n') AS existing_i18n);

INSERT INTO adh_menu_registry (menu_key, label, section, module, perm_code, ai_access, sort, is_active)
VALUES ('system:i18n', '多语言管理', '可视化配置', 'system', 'i18n:read', 'none', 11, 1)
ON DUPLICATE KEY UPDATE
  label = VALUES(label),
  section = VALUES(section),
  module = VALUES(module),
  perm_code = VALUES(perm_code),
  ai_access = VALUES(ai_access),
  sort = VALUES(sort),
  is_active = VALUES(is_active);

-- 4. 权限点登记（归属 system:i18n，方法限定条目防越权）
INSERT INTO adh_perm_registry
  (perm_code, label, module, module_label, description, api_pattern, api_method, menu_key, sort, is_active, ai_access, ai_action_key, ai_note)
VALUES
  ('i18n:read', '查看多语言配置', 'system', '系统配置', '查看多语言文案对照盘点、术语表与导出',
   'GET /api/i18n-admin/overview,GET /api/i18n-admin/items,GET /api/i18n-admin/export,GET /api/i18n-admin/glossary',
   'GET', 'system:i18n', 1093, 1, 'none', '',
   '多语言批量 AI 翻译由管理页人工触发并确认保存，不开放给 AS-BOT 自主调用（避免未确认译文直接写入展示层）'),
  ('i18n:manage', '管理多语言与术语', 'system', '系统配置', '批量保存/导入多语言文案、触发 AI 起草、维护术语表（保存时逐条叠加原域写权限）',
   'PUT /api/i18n-admin/batch-save,POST /api/i18n-admin/ai-draft,POST /api/i18n-admin/import,POST /api/i18n-admin/glossary,PUT /api/i18n-admin/glossary/*,DELETE /api/i18n-admin/glossary/*',
   'POST,PUT,DELETE', 'system:i18n', 1094, 1, 'none', '',
   '多语言批量 AI 翻译由管理页人工触发并确认保存，不开放给 AS-BOT 自主调用（避免未确认译文直接写入展示层）')
ON DUPLICATE KEY UPDATE
  label = VALUES(label),
  module = VALUES(module),
  module_label = VALUES(module_label),
  description = VALUES(description),
  api_pattern = VALUES(api_pattern),
  api_method = VALUES(api_method),
  menu_key = VALUES(menu_key),
  sort = VALUES(sort),
  is_active = VALUES(is_active),
  ai_access = VALUES(ai_access),
  ai_action_key = VALUES(ai_action_key),
  ai_note = VALUES(ai_note);

-- 5. 存量角色默认授权：持有 dashboard:manage 的角色维持可见可管（幂等 INSERT IGNORE）
INSERT IGNORE INTO adh_role_perms (role_id, perm_code, granted_at)
SELECT r.id, p.perm_code, NOW()
FROM adh_roles r
JOIN adh_role_perms rp ON rp.role_id = r.id AND rp.perm_code = 'dashboard:manage'
CROSS JOIN (
  SELECT 'i18n:read' AS perm_code
  UNION ALL SELECT 'i18n:manage'
) p
GROUP BY r.id, p.perm_code;
