-- ============================================================================
-- 分析场景可见范围（私有 / 同角色 / 公开）+ 归属人 (scenario_visibility_migration.sql)
-- ----------------------------------------------------------------------------
-- 目标库: 由连接配置决定（**不写 USE**，本环境是 adh2，写死库名会打到另一套 schema）。
--
-- 为什么需要它:
--   分析场景（adh_knowledge_items, knowledge_type='quick_path'）此前**只有**「主体授权」
--   一道门（backend/core/scenario_access.py）：谁能看见 = 谁对场景绑定的本体对象有权限。
--   用户 2026-12-07 拍板要再加一层**归属可见性**：
--     private = 仅创建者自己可见
--     role    = 与创建者同角色的用户可见
--     public  = 全部可见（能问数的人）
--   两道门是 **AND** 关系：公开只放开"谁能看见/选用这条场景"，命中与取数仍受主体授权
--   约束（否则公开就成了越权取数通道）。
--
-- 为什么新增 owner_id 而不是复用现成的 created_by:
--   `created_by` 是死列（全 NULL 且无任何写入逻辑），语义与类型都不可靠；新列独立加，
--   存量行按 owner_id=0（系统/无属主）处理。
--
-- 为什么存量回填不需要 UPDATE:
--   本批**不做分级回填** —— 存量 4 条系统场景的目标语义就是"按现状可见"，
--   因此列默认值直接取目标值（owner_id=0 / visibility='public'），ADD COLUMN 的 DEFAULT
--   一次性填满即为正确结果。**不要**再写 `WHERE visibility IS NULL OR = ''` 之类的回填
--   （NOT NULL + DEFAULT 下恒 0 行，是本仓踩过的坑）；验收看取值分布而不是 affected rows。
--
-- 幂等: DDL 经 information_schema 守卫，UPDATE 带条件，可重复执行。
-- ============================================================================

-- ── 1) 归属人 ───────────────────────────────────────────────────────────────
SET @ddl = IF(
  (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_knowledge_items'
      AND COLUMN_NAME = 'owner_id') = 0,
  'ALTER TABLE adh_knowledge_items ADD COLUMN owner_id BIGINT NOT NULL DEFAULT 0 COMMENT ''创建者用户 id；0=系统/无属主（存量场景）''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ── 2) 可见范围 ─────────────────────────────────────────────────────────────
-- 取值: private(仅创建者) / role(与创建者同角色) / public(全部)。未知值一律按 private 处理
-- （服务端 normalize_visibility 兜底为最严档，fail-closed），这里只约束常见写错。
SET @ddl = IF(
  (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_knowledge_items'
      AND COLUMN_NAME = 'visibility') = 0,
  'ALTER TABLE adh_knowledge_items ADD COLUMN visibility VARCHAR(16) NOT NULL DEFAULT ''public'' COMMENT ''可见范围: private=仅创建者 / role=同角色 / public=全部''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ── 3) 索引（列表/COUNT 的可见性谓词按 owner_id + visibility 过滤）────────────
SET @ddl = IF(
  (SELECT COUNT(*) FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_knowledge_items'
      AND INDEX_NAME = 'idx_knowledge_owner_vis') = 0,
  'ALTER TABLE adh_knowledge_items ADD INDEX idx_knowledge_owner_vis (owner_id, visibility)',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @ddl = IF(
  (SELECT COUNT(*) FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_knowledge_items'
      AND INDEX_NAME = 'idx_knowledge_type_vis') = 0,
  'ALTER TABLE adh_knowledge_items ADD INDEX idx_knowledge_type_vis (knowledge_type, visibility)',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ── 4) 菜单显隐口径: data:scenario 由 knowledge:read 改为 chat:use ───────────
-- 用户 2026-12-07 拍板「复用 chat:use 派生，不新增权限码」: 能问数的人就能看分析场景
-- 清单（并建自己的私有场景）。菜单显隐真值源 = adh_menu_registry.perm_code ⋈ adh_role_perms，
-- 改这里即改 `/roles/current/permissions` 下发的 menus（menu-permission-sync §3）。
--
-- 为什么不会让谁丢入口: 现持有 knowledge:read 的角色（admin / analyst）同时持有 chat:use；
-- 反过来 Operations Manager / viewer 只持有 chat:use，本次是**新增**可见（符合"能问数就能看"）。
-- 核验语句见文件末尾注释。
--
-- knowledge:read / knowledge:manage 的 menu_key 保持 data:scenario 不动 —— 角色页
-- 「菜单与功能」里该菜单下仍要有功能点，否则菜单渲染不出来（规则 §2.2）。
UPDATE adh_menu_registry SET perm_code = 'chat:use'
 WHERE menu_key = 'data:scenario' AND perm_code <> 'chat:use';

-- ============================================================================
-- 应用后核验（只读，按库现状判定，不看脚本退出码）:
--   SELECT COLUMN_NAME, COLUMN_DEFAULT, IS_NULLABLE FROM information_schema.COLUMNS
--    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='adh_knowledge_items'
--      AND COLUMN_NAME IN ('owner_id','visibility');
--   -- 期望: owner_id DEFAULT 0 NOT NULL / visibility DEFAULT 'public' NOT NULL
--
--   SELECT owner_id, visibility, COUNT(*) FROM adh_knowledge_items
--    WHERE knowledge_type='quick_path' GROUP BY owner_id, visibility;
--   -- 期望: 存量全部落在 (0, 'public')，分类数与预期一致（不是"0 行受影响"）
--
--   SELECT menu_key, label, section, sort, perm_code FROM adh_menu_registry
--    WHERE menu_key='data:scenario';   -- 期望 perm_code='chat:use'
--
--   SELECT r.name FROM adh_role_perms rp JOIN adh_roles r ON r.id=rp.role_id
--    WHERE rp.perm_code='chat:use';    -- 期望含 admin/analyst/Operations Manager/viewer
-- ============================================================================
