-- ============================================================================
-- 本体平台独立一级模块：菜单登记（module='ontology'）+ 权限点归属改绑 + 存量角色维持现状
--
-- 为什么需要它：
--   用户拍板把本体做成**独立一级模块**（顶部模块切换器「本体平台」），菜单真值必须从
--   data 模块迁到 ontology 模块：原 data:ontology / data:metrics 等 data:* 行的 is_active
--   置 0（保留行便于回滚与审计），新登记 7 个 ontology:* 菜单（label/section/sort 与
--   OntologyLayout 侧栏逐字一致，menu-permission-sync §2.1）。
--   同时把挂在旧菜单下的权限点（ontology:* / graph:* / metrics:* / glossary:* / tags:* /
--   evolution:* / capability:run）改绑到各自新菜单，并把 module/module_label 改成
--   'ontology'/'本体平台' —— 不改的话角色页「菜单与功能」会按 menu.module='ontology'
--   分桶却显示旧 module_label「数据中台」，且排序落到最后（roles.py menu_groups）。
--   kb:manage / kb:read **不搬**：知识库管理页仍在系统配置（/system/knowledge-base），
--   它们的菜单归属 system:knowledge-base 原样保留（避免 KB 菜单丢权限点）。
--
-- 本体建模段：ontology:modeling(本体建模) → ontology:graph(关系图谱)
-- 语义层段：  ontology:metrics(指标与维度) → ontology:glossary(业务术语) → ontology:tags(标签管理)
-- 治理段：    ontology:health(建模体检) → ontology:evolution(进化中心)
--
-- 用法：
--   MIRROR_DB_PASSWORD=*** PYTHONPATH=. venv/bin/python temp/apply_migration.py \
--       --target local --file docker/mysql/ontology_platform_menu_migration.sql --apply
--   不写 `USE <db>;`（库名只由连接配置决定，script-hygiene §2）。
--   应用后跑文件末尾核验 SELECT + 模拟各角色 menus 反查，以库现状为准，不以退出码为凭。
--
-- 幂等/边界：
--   * 菜单登记走 INSERT ... ON DUPLICATE KEY UPDATE（menu_key 唯一键），可重复执行；
--   * 旧 data:* 行只改 is_active=0（不清空 perm_code/不删行，保留回滚线索与审计；
--     is_active=0 的行不参与 roles.py 两路反查）；
--   * 权限点只改 menu_key/module/module_label，**不动 api_pattern/api_method/ai_access/
--     ai_action_key/ai_note** —— 接口裁决路径与 AI 能力配置一个字节都不变；
--   * 存量角色授权维持现状：INSERT IGNORE 只补「原本就持有该权限码」的授权行
--     （活库实测仅 admin 持有这些码），不扩权、不收权；uk_role_perm 唯一键保证幂等；
--   * 不新增任何权限码（ontology:health 是 ontology:read 的只读页签，显隐走同一码，
--     另立空码会变成没有接口绑定的空承诺）。
-- ============================================================================

-- ── 1. 本体平台 7 个菜单登记（module='ontology'，ai_access 逐行显式取值）────────
--    ai_access 与旧菜单行保持同一口径（data:knowledge-graph/data:evolution 原为 none，
--    不因迁菜单而抬高域级 AI 上限；graph/evolution 的权限点 ai_access 由 perm_registry 管）。
INSERT INTO adh_menu_registry
  (menu_key, label, section, module, perm_code, ai_access, sort, is_active)
VALUES
  ('ontology:modeling',  '本体建模',   '本体建模', 'ontology', 'ontology:read',  'write', 1, 1),
  ('ontology:graph',     '关系图谱',   '本体建模', 'ontology', 'graph:read',     'none',  2, 1),
  ('ontology:metrics',   '指标与维度', '语义层',   'ontology', 'metrics:read',   'write', 3, 1),
  ('ontology:glossary',  '业务术语',   '语义层',   'ontology', 'glossary:read',  'read',  4, 1),
  ('ontology:tags',      '标签管理',   '语义层',   'ontology', 'tags:read',      'none',  5, 1),
  ('ontology:health',    '建模体检',   '治理',     'ontology', 'ontology:read',  'read',  6, 1),
  ('ontology:evolution', '进化中心',   '治理',     'ontology', 'evolution:read', 'none',  7, 1)
ON DUPLICATE KEY UPDATE
  label     = VALUES(label),
  section   = VALUES(section),
  module    = VALUES(module),
  perm_code = VALUES(perm_code),
  ai_access = VALUES(ai_access),
  sort      = VALUES(sort),
  is_active = 1;

-- ── 2. 旧 data 模块菜单下线（is_active=0，保留行；两类反查都带 is_active=1）────
UPDATE adh_menu_registry
SET is_active = 0
WHERE menu_key IN ('data:ontology', 'data:metrics', 'data:knowledge-graph',
                   'data:evolution', 'data:tags', 'data:glossary')
  AND is_active <> 0;

-- ── 3. 权限点归属改绑到新菜单 + module/module_label 同批迁到「本体平台」──────
--   3a. 本体建模：本体读写码 + capability:run（流程编排入口在本体建模页）
UPDATE adh_perm_registry
SET menu_key = 'ontology:modeling', module = 'ontology', module_label = '本体平台'
WHERE perm_code IN ('ontology:read', 'ontology:save', 'ontology:publish', 'ontology:activate',
                    'ontology:generate', 'ontology:import', 'ontology:create', 'capability:run');

--   3b. 关系图谱
UPDATE adh_perm_registry
SET menu_key = 'ontology:graph', module = 'ontology', module_label = '本体平台'
WHERE perm_code IN ('graph:read', 'graph:manage');

--   3c. 指标与维度（P2 迁入同批落地：权限码 metrics:read/metrics:manage 本身不动 → 不构成扩权）
UPDATE adh_perm_registry
SET menu_key = 'ontology:metrics', module = 'ontology', module_label = '本体平台'
WHERE perm_code IN ('metrics:read', 'metrics:manage');

--   3d. 业务术语
UPDATE adh_perm_registry
SET menu_key = 'ontology:glossary', module = 'ontology', module_label = '本体平台'
WHERE perm_code = 'glossary:read';

--   3e. 标签管理
UPDATE adh_perm_registry
SET menu_key = 'ontology:tags', module = 'ontology', module_label = '本体平台'
WHERE perm_code IN ('tags:read', 'tags:manage');

--   3f. 进化中心
UPDATE adh_perm_registry
SET menu_key = 'ontology:evolution', module = 'ontology', module_label = '本体平台'
WHERE perm_code IN ('evolution:read', 'evolution:manage');

-- ── 4. 存量角色默认授权：维持迁移前入口可见现状（只补原本已持有者的同码行）────
--    新菜单的 7 个 perm_code 全是既有码（无新码），原本持有该码的角色迁移后继续可见；
--    空集时本语句是空操作（不编造授权）。
INSERT IGNORE INTO adh_role_perms (role_id, perm_code)
SELECT DISTINCT rp.role_id, rp.perm_code
FROM adh_role_perms rp
JOIN adh_perm_registry p ON p.perm_code = rp.perm_code
WHERE p.menu_key LIKE 'ontology:%';

-- ----------------------------------------------------------------------------
-- 核验（应用后人工确认，勿删）
-- ----------------------------------------------------------------------------
-- 目标库必须是 adh2：
-- SELECT DATABASE();
--
-- 1) 本体平台菜单 7 行按 sort 排列，label/section/perm_code/ai_access 与侧栏逐字一致：
-- SELECT menu_key,label,section,module,perm_code,ai_access,sort,is_active
--   FROM adh_menu_registry WHERE module='ontology' ORDER BY sort;
--
-- 2) 旧 data 菜单已下线（应全为 is_active=0）：
-- SELECT menu_key,label,is_active FROM adh_menu_registry
--   WHERE menu_key IN ('data:ontology','data:metrics','data:knowledge-graph',
--                      'data:evolution','data:tags','data:glossary');
--
-- 3) 权限点归属已改绑且 module_label='本体平台'（kb:read/kb:manage 仍在 system:knowledge-base）：
-- SELECT perm_code,menu_key,module,module_label,ai_access
--   FROM adh_perm_registry
--   WHERE perm_code LIKE 'ontology:%' OR perm_code LIKE 'graph:%' OR perm_code LIKE 'metrics:%'
--      OR perm_code LIKE 'glossary:%' OR perm_code LIKE 'tags:%' OR perm_code LIKE 'evolution:%'
--      OR perm_code IN ('capability:run','kb:read','kb:manage')
--   ORDER BY menu_key, perm_code;
--
-- 4) 模拟目标角色 menus 反查（与 roles.py:get_current_user_permissions 同口径的两路并集）：
-- SELECT DISTINCT m.menu_key, m.label, m.sort
--   FROM adh_menu_registry m
--   LEFT JOIN adh_role_perms rp ON rp.perm_code = m.perm_code AND rp.role_id = <ROLE_ID>
--   LEFT JOIN adh_perm_registry p ON p.menu_key = m.menu_key AND p.perm_code IN (
--          SELECT perm_code FROM adh_role_perms WHERE role_id = <ROLE_ID>)
--  WHERE m.is_active = 1
--    AND (rp.perm_code IS NOT NULL OR p.perm_code IS NOT NULL)
--    AND m.module = 'ontology'
--  ORDER BY m.sort;
--   （admin 预期 7 项；analyst/viewer 预期 0 项 —— 迁移前它们本就不持有任何本体码）
