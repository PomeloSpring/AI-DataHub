-- ontology:save 增 P1 变更点通道的 PATCH 能力（幂等，可重复执行）
--
-- 为什么需要：P1 新增两条**只落草案**的变更点端点（`api/ontology.py`）：
--   PATCH /models/{id}                       doc 顶层标量白名单（domain/description/sources）
--   PATCH /models/{id}/objects/{object_key}  对象级局部合并（含显式删除声明）
-- 不登记 = 角色页勾了 ontology:save、接口 403（「看得见点不动」）。
--
-- 为什么写成**方法限定条目**而不是往 `api_method` 加 `PATCH`：
--   `api_method` 与每条**纯路径** pattern 求笛卡尔积（ontology-modeling §9.3-1）。当前
--   ontology:save 的三条 pattern 已全部是 `METHOD path` 形态（见
--   `ontology_save_pattern_narrow_migration.sql`），方法限定条目**不吃** api_method，
--   所以往 api_method 加 PATCH 本身不产生新放行；但一旦将来有人补一条纯路径 pattern，
--   加过 PATCH 的 api_method 就会把 `POST /models/*/publish|activate|archive|restore|kb-sync`
--   一并放行（持 save = 持 publish/activate/kb:manage）。保持「方法只写在 pattern 里」，
--   `api_method` 维持 `PUT,DELETE` 不动（角色页只读展示该字段，置空会显示成 `*` 误导）。
--
-- 一条 pattern 覆盖两条 PATCH 路由：fnmatch 的 `*` **跨 `/`**，所以
--   `PATCH /api/catalog/ontology/models/*` 同时命中 `/models/{id}` 与
--   `/models/{id}/objects/{object_key}`（也命中将来任何 `PATCH /models/...` 写动作，
--   与 PUT/DELETE 条目同边界口径）。
--
-- 能力不丢（迁移后 ontology:save 共 8 条，逐条核过）：
--   PUT    /models/{id} | /models/{id}/draft | /models/{id}/objects/{object_key}/scalars
--   PUT    /models/{id}/sites | /models/{id}/kb（kb 另有路由层第二道闸，见下）
--   DELETE /models/{id} | /models/{id}/draft
--   PATCH  /models/{id} | /models/{id}/objects/{object_key}          ← 本迁移新增
--
-- 读侧不登记：`GET /models/{id}/objects/{object_key}`（对象片段 + 指纹）由
-- `ontology:read` 的 `/api/catalog/ontology/*` + GET 自动覆盖（`*` 跨 `/`）。
-- 回归锁：tests/test_ontology_perm_binding.py
--   * test_every_ontology_route_is_owned_by_a_domain_code（PATCH 路由必须被本体域码覆盖）
--   * test_save_code_keeps_its_capabilities（8 条一条不能丢）
--   * test_save_code_never_covers_a_post_route / test_save_code_never_covers_a_get_route
--
-- 已知残留（**不是**本迁移能解决的）：`PUT /models/{id}/kb` 归 `kb:manage` 却仍被 save 的
-- PUT 条目命中（`*` 跨 `/`，fnmatch 无法表达「恰好一段」）→ 靠 `set_model_kb` 的
-- `role_has_perm_code(role, "kb:manage")` 第二道闸（与中间件同源读 adh_role_perms）。
--
-- 幂等：带条件（已含 PATCH 条目则 0 行），重复执行不产生变更。
--
-- 为什么用 **CONCAT 追加** 而不是整体覆盖 SET（2026-12-09 实测缺陷后改）：
-- 整体覆盖会把 `ontology_model_snapshots_migration.sql` 用 CONCAT 追加的
-- `POST /models/*/snapshots/*/rollback` 条目**抹掉** —— 按「narrow → patch → snapshots」
-- 跑完后单独重跑本迁移，rollback 条目先被抹（回滚端点 403）再由 snapshots 补回，
-- 两个迁移互相覆盖、谁单独重跑都不安全。追加式与 snapshots 正交，任意顺序重跑都收敛到同一状态。
--
-- 前置：WHERE 要求已含 `PUT /api/catalog/ontology/models/*`（即 narrow 已收窄）。未收窄时
-- 本迁移 0 行不命中 —— 不会把 PATCH 挂到宽 pattern `models*` 上触发笛卡尔积地雷。
-- 存量角色：analyst/admin 持 ontology:save，8 条能力一条不少。

UPDATE adh_perm_registry
SET api_pattern = CONCAT(api_pattern, ',PATCH /api/catalog/ontology/models/*')
WHERE perm_code = 'ontology:save'
  AND api_pattern LIKE '%PUT /api/catalog/ontology/models/*%'
  AND api_pattern NOT LIKE '%PATCH /api/catalog/ontology/models/*%';
