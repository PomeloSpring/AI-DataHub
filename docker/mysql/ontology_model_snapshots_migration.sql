-- 本体「发布前快照」表 + 回滚端点的权限绑定（幂等，可重复执行）
--
-- 为什么需要：发布（publish_draft）会把草案提升为生效版并级联（重展开 objects / 重建图谱 /
-- 同步知识库）。此前**没有任何发布前留底** —— 发错了只能靠「版本管理」里另起一个版本，
-- 而版本家族按 `datasource_id + name` 归组，救不回「同一个模型刚发坏的那一版」。
-- 快照 = 每次发布前把**生效版正文**留一份，回滚 = 以快照内容落新草案（走同一条审阅→发布链），
-- **不直写生效内容**（no-silent-degradation：回滚也必须让人看见会丢什么）。
--
-- 口径（与 backend/modules/catalog/services/ontology_snapshots.py 同批）：
--   * base_fingerprint = 发布前生效版的 `_doc_fingerprint`（md5 hex，32 位）；
--   * 与最近一份快照的 base_fingerprint 相同时**不再插重复行**（二次发布幂等，不吃满 20 份额度）；
--   * 每模型只保留最近 20 份（写入后按 id 倒序清理）；
--   * 快照写失败 = 发布失败（显式报错，不静默跳过：没有留底的发布等于把安全网拆了还报成功）。
--
-- 权限绑定：回滚端点 `POST /models/{id}/snapshots/{sid}/rollback` 落草案 → 归 `ontology:save`。
--   写成**方法限定条目** `POST /api/catalog/ontology/models/*/snapshots/*/rollback`：
--   - 后缀字面量锚定（ontology-modeling §9.3-1），不会连带放行 `POST /models/*/publish|
--     activate|archive|restore|kb-sync`；
--   - 方法写在 pattern 里，**不与本行 api_method 求笛卡尔积**（api_permission.py §7），
--     所以 `api_method` 维持 `PUT,DELETE` 不动。
--   读侧 `GET /models/{id}/snapshots` 由 `ontology:read`（`/api/catalog/ontology/*` + GET）自动覆盖。
--
-- 建表不写 COLLATE：跟随库默认（口径见 common_pitfalls「三层 collation 漂移」）。

CREATE TABLE IF NOT EXISTS adh_ontology_model_snapshots (
  id               BIGINT      NOT NULL AUTO_INCREMENT,
  model_id         BIGINT      NOT NULL COMMENT '本体模型 id',
  base_fingerprint VARCHAR(32) NOT NULL COMMENT '发布前生效版正文指纹(_doc_fingerprint, md5 hex)',
  object_count     INT         NOT NULL DEFAULT 0 COMMENT '快照内对象数(列表给人看, 免解析正文)',
  json_content     LONGTEXT    NOT NULL COMMENT '发布前生效版 canonical 正文(唯一可编辑事实源的拷贝)',
  created_by       VARCHAR(64) NOT NULL DEFAULT '' COMMENT '触发发布的用户名(服务端注入)',
  created_at       DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_model_id_desc (model_id, id DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
  COMMENT='本体发布前快照(回滚=以快照内容落新草案, 不直写生效内容)';

-- 回滚端点归 ontology:save（幂等：已含该条目则 0 行）
UPDATE adh_perm_registry
SET api_pattern = CONCAT(api_pattern, ',POST /api/catalog/ontology/models/*/snapshots/*/rollback')
WHERE perm_code = 'ontology:save'
  AND api_pattern NOT LIKE '%/snapshots/%/rollback%';
