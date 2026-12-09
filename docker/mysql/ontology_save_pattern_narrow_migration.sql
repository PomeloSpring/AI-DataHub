-- ontology:save 宽 pattern 收窄为「方法限定条目」（幂等，可重复执行）
--
-- 为什么需要：`ontology:save` 现状是**宽模式** `api_pattern='/api/catalog/ontology/models*'`
-- + `api_method='PUT,DELETE'`。两个问题：
--
-- 1. **前缀误匹配**：`models*` 的 `*` 紧贴 `models`，会匹配 `/api/catalog/ontology/models`
--    （列表端点）与任何 `/api/catalog/ontology/models-xxx` 兄弟路径；虽然当前 method 集
--    （PUT/DELETE）下这些路径无对应路由，但 pattern 本身声明的边界比实际能力宽。
-- 2. **笛卡尔积地雷**（ontology-modeling §9.3-1）：`api_method` 与每条纯路径 pattern 求
--    笛卡尔积。只要有人为 P1/P2 的 `PATCH /models/{id}`、`PATCH /models/{id}/objects/*`、
--    `POST /models/{id}/validate` 往 `api_method` 里加 PATCH/POST，宽 pattern 就会**连带**
--    放行 `POST /models/*/publish`、`.../activate|archive|restore`、`.../kb-sync`
--    —— 持 save 码即等于持 publish/activate/kb:manage。顺序必须是「先收窄 → 再加方法」。
--
-- 口径：`api_permission` 中间件已支持**方法限定条目**（api_pattern 里形如 `METHOD path`
-- 的条目含空格 → method 精确、不与本行 api_method 求笛卡尔积，见 api_permission.py §7）。
-- 因此把两条能力逐条写成方法限定条目，`api_method` 保留 `PUT,DELETE`（角色页只读展示该
-- 字段，置空会显示成 `*` 误导管理员）。
--
-- 能力不丢（收窄后仍覆盖的 6 条，逐条核过）：
--   PUT    /models/{id}                              （save_draft 直改，端点保留界面不接）
--   PUT    /models/{id}/draft
--   PUT    /models/{id}/objects/{object_key}/scalars
--   PUT    /models/{id}/sites
--   DELETE /models/{id}/draft
--   DELETE /models/{id}                              （删模型；归属 2026-11-28 已裁决归
--                                                     ontology:save，测试例外集合已撤销）
--
-- 已知残留（**不是**本迁移能解决的，需路由层第二道闸）：
--   `PUT /models/{id}/kb` 按 §9.2 归 `kb:manage`，但 save 的 PUT 条目同样命中它（`*` 跨 `/`，
--   fnmatch 无法表达「恰好一段」）。中间件口径是「任一持码 pattern 命中即放行」，表达不了
--   「这条必须是 kb:manage」→ 已在 `api/ontology.py: set_model_kb` 补
--   `role_has_perm_code(role, "kb:manage")` 第二道闸（与中间件同源读 adh_role_perms）。
--
-- 幂等：带条件，重复执行不产生变更；已是方法限定形态则跳过。
-- 存量角色：analyst/admin 持 ontology:save，6 条能力一条不少（回归见
-- tests/test_ontology_perm_binding.py::test_ontology_save_patterns_are_method_qualified
-- 与 test_save_code_never_covers_a_post_route）。

UPDATE adh_perm_registry
SET api_pattern = 'PUT /api/catalog/ontology/models/*,DELETE /api/catalog/ontology/models/*'
WHERE perm_code = 'ontology:save'
  AND api_pattern = '/api/catalog/ontology/models*';
