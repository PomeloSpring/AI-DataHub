-- 本体 M2/M3/M4 段级变更点：把功能动作 ontology.update_section 镜像到权限登记表（幂等，可重复执行）
--
-- 为什么需要：行为/规则/场景/状态流转/长尾边界此前**只有整份 PUT /models/{id}/draft 一条写通道**，
-- 而读接口按脱敏只回摘要（security-guardrails §7）→ 重建整份必被 `_reject_destructive_overwrite`
-- 拦，AS-BOT 与对外 MCP 等于无法创建/维护这三类建模位（能力缺口，非用法问题）。
-- 本批新增段级局部合并通道：
--   服务层  ontology_service.patch_model_section(model_id, section, items, object_key, remove)
--   REST    PATCH /api/catalog/ontology/models/{model_id}/sections/{section}
--   AI      功能动作 ontology.update_section（tool_name=update_ontology_section）
--
-- 为什么登记成**功能动作**而不是往对外 MCP 网关静态名单加一个工具名：
-- 功能动作清单由 `list_platform_functions` 按当前角色实时下发，可达性 = 角色持 ontology:save
-- ∩ 菜单 ∩ 涉密上界 ∩ AS-BOT 减法（`run_platform_function` 派发时逐动作重裁 check_tool），
-- 与逐工具注册同一条裁决线，且不需要 `GATEWAY_TOOLS` 新增条目（用户口径：继承用户角色权限，
-- 不是白名单）。`external_mcp/server.py` 与 `tests/test_external_mcp_gateway.py` 本批零改动。
--
-- 为什么写进 ai_action_key：`tests/test_function_ai_access.py::test_registry_matches_db_ai_action_keys`
-- 锁「FUNCTION_ACTION_SPECS 与 DB 的 ai_action_key 展开后一一对应，perm_code 也要对得上」；
-- 不回填 = 角色页把它当「配了级别无通道」的空承诺，且该用例直接红。
-- 一个权限点可挂多个动作（逗号分隔，同 report:manage 挂 report.generate + report.save 的既有形态）。
--
-- 权限码不变（ontology:save，只落草案；发布另有 ontology:publish），因此：
-- * 不新增权限点 → 无需菜单登记与角色默认授权迁移（menu-permission-sync §2 的触发面是"新增权限点/菜单"）；
-- * 存量角色持 ontology:save 即可用（管理员可按角色收回，收回后动作带原因不可用）；
-- * ontology:save 同时在 `perm_link.PERM_GATED_ACTION_PERMS`（sdk 工具通道的 require_write_perm
--   调用点），两条通道共存不冲突：`perm_link.ai_channel()` 以 ai_action_key 优先返回 function_action。
--
-- api_pattern 不新增条目：既有方法限定条目 `PATCH /api/catalog/ontology/models/*` 按设计覆盖
-- 将来任何 PATCH /models/... 写动作（见 ontology_save_patch_pattern_migration.sql 注释），
-- 再补一条 `/models/*/sections/*` 是冗余第二份清单。路由归属由
-- `tests/test_ontology_perm_binding.py::test_every_ontology_route_is_owned_by_a_domain_code` 锁定。
--
-- 幂等：FIND_IN_SET 判重，二次执行 0 行变更。
-- 生效：直改 registry 后中间件/角色页缓存 60s，需等过期或重启 web。

UPDATE adh_perm_registry
SET ai_action_key = CONCAT_WS(',', NULLIF(ai_action_key, ''), 'ontology.update_section')
WHERE perm_code = 'ontology:save'
  AND FIND_IN_SET('ontology.update_section', COALESCE(ai_action_key, '')) = 0;

-- 核验（应用后手工执行）：
--   SELECT perm_code, ai_access, ai_action_key FROM adh_perm_registry WHERE perm_code='ontology:save';
--   → ai_action_key 末项应为 ontology.update_section，且重复执行本迁移不再变化。
