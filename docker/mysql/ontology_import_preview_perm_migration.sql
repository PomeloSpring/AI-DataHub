-- 本体 YAML 导入预览端点的权限登记（幂等，可重复执行）
--
-- 为什么需要：P0 新增 `POST /api/catalog/ontology/import-yaml/preview`（只读预览：
-- 解析 + 六类丢弃项 + 与目标模型差异，不写任何库）。该路由原先无任何权限码覆盖——
-- `ontology:read` 的 method 是 GET，`ontology:import` 的 pattern 是**精确**的
-- `/api/catalog/ontology/import-yaml`（无 `*`，fnmatch 不跨段），`catalog:manage`
-- 的 pattern 不含 ontology 前缀 —— 因此除 admin 旁路外全员 403。
--
-- 口径：预览要能解析上传内容、给出与目标模型的差异，属导入动作的前置环节，
-- 归 `ontology:import`（写码），不给 `ontology:read` 加 POST —— `api_pattern` 与
-- `api_method` 是笛卡尔积，在 `ontology:read` 的宽 pattern `/api/catalog/ontology/*`
-- 上加 POST 会连带放行同前缀下全部 POST 动作（publish/activate/archive/restore/
-- kb-sync/generate），那是越权而非收敛（ontology-modeling §9.3-1）。
--
-- 幂等：带 NOT LIKE 条件，重复执行不产生变更；已登记则跳过。
-- 存量角色授权无需变更：preview 与 import 同码，admin/analyst 已持有 ontology:import。

UPDATE adh_perm_registry
SET api_pattern = '/api/catalog/ontology/import-yaml,/api/catalog/ontology/import-yaml/preview'
WHERE perm_code = 'ontology:import'
  AND api_pattern NOT LIKE '%/import-yaml/preview%';
