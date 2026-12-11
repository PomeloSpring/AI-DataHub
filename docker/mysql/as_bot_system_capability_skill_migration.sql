-- ============================================================================
-- AS-BOT 绑定「系统能力」技能 (幂等)
--
-- 背景
-- ----
-- 系统能力面（策略授权 system 工具组：system_usage / system_overview /
-- system_capability_plan）此前**没有对应技能**：11 个 SKILL.md 里元数据管理
-- (metadata-manager) 与本体构建 (ontology-builder) 各管一摊，平台「有哪些能力、
-- 谁能用、这件事分几步走」没有任何技能承载 —— 模型只能凭通用印象编造权限码与流程步骤。
--
-- 同批修掉的根因（见 sdk_tools/compat.py 的 _as_bot_can_read_physical_metadata）：
-- 物理元数据通道的判据原本只看「能不能写 SQL」，系统能力面 AS-BOT（admin：system 组
-- 已授权、query 组为空）被归成语义层，search_metadata / get_table_schema 全被换成
-- 业务本体投影 —— 查物理表名在业务投影里查不到，元数据能力「凭空消失」，本体建模也做不了
-- （物理形状 primary_table / column_map 是建模的必需输入）。读 catalog 元数据不返回
-- 数据行、不经取数治理入口，与 execute_sql 是两件事。
--
-- 调整
-- ----
-- * 新增 backend/modules/mind/config/skills/system-capability/SKILL.md（总纲）：
--   系统能力本体怎么查 / 权限码口径 / 多步任务先取计划 / 六条硬规则 / 平台运营问题；
--   并声明元数据管理与本体构建是它的两个子域。
-- * metadata-manager / ontology-builder 正文补通道分域口径：投影通道的
--   physical_schema_available=false 是**通道口径**，不是「表不存在」或「工具不可用」。
--
-- 为什么只绑 admin
-- ----------------
-- 只有 admin 的工具配置含 system 组；其余 AS-BOT（analyst / viewer / sales2 /
-- Operations Manager）没有 system 工具，绑了会被 requires_any 能力门控挡住、只在
-- 「已绑定技能」清单里多一行「本会话未授权」的空承诺入口。
--
-- 幂等
-- ----
-- JSON_ARRAY_APPEND + JSON_CONTAINS 守卫：已绑定则不重复追加；不覆盖 skills 里的其它项。
-- ============================================================================

UPDATE adh_as_bots
SET skills = JSON_ARRAY_APPEND(skills, '$', 'system-capability')
WHERE as_bot_key = 'admin'
  AND skills IS NOT NULL
  AND JSON_CONTAINS(skills, '"system-capability"') = 0;
