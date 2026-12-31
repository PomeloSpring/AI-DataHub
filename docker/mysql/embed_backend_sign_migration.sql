-- 看板嵌入「后端签名 + 按次授权 + 非对称令牌」迁移（幂等、可重复执行；不写库名，库由连接决定）
-- 背景：
--   存量嵌入只有裸 api_key 换 token（bcrypt 校验），token 用平台主密钥 HS256 签名，集成方后端无法离线验签；
--   且 token 为应用级范围，拿到即可访问应用 allowed_dashboards 下全部看板，存在改 URL 横向越权面。
-- 口径：
--   1) auth_mode：key_legacy（默认，存量行为不变）/ hmac（后端 HMAC-SHA256 签名请求换受限 token，关闭裸 key 换 token 与 refresh）；
--      取数基准身份为应用绑定的角色（bound_role_id，见 embed_role_binding_migration.sql；grant 只能在 key 设定范围内收窄）。
--   2) app_key_id：非敏感公开应用标识（ak_...），供 HMAC 请求头 X-App-Key-Id 索引定位单行应用；
--      存量行用 MD5(id) 确定性回填，新行由服务端 secrets.token_hex 生成。
--   3) app_secret_enc：HMAC App Secret 密文（AES-256-GCM，经 backend.common.crypto.encrypt_password 加密），
--      绝不明文落库、绝不在列表/详情返回；只在创建/轮换响应展示一次。
--   4) app_key_prefix：存量 api_key（ck_...）前 12 位前缀索引列，先索引粗筛再 bcrypt 单点校验，
--      修复 find_app_by_api_key 全表逐行 bcrypt 线性变慢；bcrypt 哈希不可逆推前缀，存量行留 NULL 并在轮换后写入。
--   5) adh_embed_signing_keys：平台嵌入专用 Ed25519 签名密钥（EdDSA JWT + 公开 JWKS），私钥 PKCS8 PEM 经 encrypt_password 加密落库，
--      kid 为公钥 RFC7638 指纹，支持 active/verify_only 多 kid 验签；绝不使用 ADH_SECRET_KEY 供外部验签。
--   6) adh_embed_nonces：(app_key_id, nonce) 唯一约束防重放，仅在时间戳窗口与 HMAC 验签通过后才写入，挡无密钥垃圾流量灌表。

SET @has_auth_mode := (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND COLUMN_NAME = 'auth_mode'
);
SET @ddl_auth_mode := IF(
    @has_auth_mode = 0,
    'ALTER TABLE adh_applications ADD COLUMN auth_mode VARCHAR(16) NOT NULL DEFAULT ''key_legacy'' COMMENT ''认证模式：key_legacy裸Key换token / hmac后端HMAC签名换受限token''',
    'DO 0'
);
PREPARE stmt_auth_mode FROM @ddl_auth_mode;
EXECUTE stmt_auth_mode;
DEALLOCATE PREPARE stmt_auth_mode;

SET @has_app_key_id := (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND COLUMN_NAME = 'app_key_id'
);
SET @ddl_app_key_id := IF(
    @has_app_key_id = 0,
    'ALTER TABLE adh_applications ADD COLUMN app_key_id VARCHAR(64) DEFAULT NULL COMMENT ''非敏感公开应用标识(ak_...)，HMAC请求头X-App-Key-Id定位用''',
    'DO 0'
);
PREPARE stmt_app_key_id FROM @ddl_app_key_id;
EXECUTE stmt_app_key_id;
DEALLOCATE PREPARE stmt_app_key_id;

SET @has_app_secret_enc := (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND COLUMN_NAME = 'app_secret_enc'
);
SET @ddl_app_secret_enc := IF(
    @has_app_secret_enc = 0,
    'ALTER TABLE adh_applications ADD COLUMN app_secret_enc TEXT DEFAULT NULL COMMENT ''HMAC App Secret的AES-GCM密文，仅创建/轮换时明文返回一次''',
    'DO 0'
);
PREPARE stmt_app_secret_enc FROM @ddl_app_secret_enc;
EXECUTE stmt_app_secret_enc;
DEALLOCATE PREPARE stmt_app_secret_enc;

SET @has_app_key_prefix := (
    SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND COLUMN_NAME = 'app_key_prefix'
);
SET @ddl_app_key_prefix := IF(
    @has_app_key_prefix = 0,
    'ALTER TABLE adh_applications ADD COLUMN app_key_prefix VARCHAR(16) DEFAULT NULL COMMENT ''api_key前12位前缀粗筛索引，仍须bcrypt终验''',
    'DO 0'
);
PREPARE stmt_app_key_prefix FROM @ddl_app_key_prefix;
EXECUTE stmt_app_key_prefix;
DEALLOCATE PREPARE stmt_app_key_prefix;

-- 存量行确定性回填 app_key_id（幂等：只补空值）
UPDATE adh_applications
SET app_key_id = CONCAT('ak_', LOWER(MD5(CONCAT('adh-app-', id))))
WHERE app_key_id IS NULL OR app_key_id = '';

SET @has_uk_app_key_id := (
    SELECT COUNT(*) FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND INDEX_NAME = 'uk_app_key_id'
);
SET @ddl_uk_app_key_id := IF(
    @has_uk_app_key_id = 0,
    'ALTER TABLE adh_applications ADD UNIQUE KEY uk_app_key_id (app_key_id)',
    'DO 0'
);
PREPARE stmt_uk_app_key_id FROM @ddl_uk_app_key_id;
EXECUTE stmt_uk_app_key_id;
DEALLOCATE PREPARE stmt_uk_app_key_id;

SET @has_idx_app_key_prefix := (
    SELECT COUNT(*) FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_applications' AND INDEX_NAME = 'idx_app_key_prefix'
);
SET @ddl_idx_app_key_prefix := IF(
    @has_idx_app_key_prefix = 0,
    'ALTER TABLE adh_applications ADD KEY idx_app_key_prefix (app_key_prefix)',
    'DO 0'
);
PREPARE stmt_idx_app_key_prefix FROM @ddl_idx_app_key_prefix;
EXECUTE stmt_idx_app_key_prefix;
DEALLOCATE PREPARE stmt_idx_app_key_prefix;

CREATE TABLE IF NOT EXISTS adh_embed_signing_keys (
    kid VARCHAR(64) NOT NULL COMMENT 'JWK RFC7638 指纹',
    alg VARCHAR(16) NOT NULL DEFAULT 'EdDSA' COMMENT '签名算法，固定 EdDSA',
    public_jwk TEXT NOT NULL COMMENT '公开 JWK（可对外经 JWKS 下发）',
    private_key_enc TEXT NOT NULL COMMENT 'PKCS8 PEM 私钥的 AES-GCM 密文',
    status VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT 'active当前签发 / verify_only仅验签 / revoked吊销',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (kid),
    KEY idx_embed_signing_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='嵌入令牌Ed25519签名密钥（私钥加密落库，公钥供JWKS）';

CREATE TABLE IF NOT EXISTS adh_embed_nonces (
    id BIGINT NOT NULL AUTO_INCREMENT,
    app_key_id VARCHAR(64) NOT NULL COMMENT '应用 app_key_id',
    nonce VARCHAR(128) NOT NULL COMMENT '请求随机串，5分钟内禁止重复',
    expires_at DATETIME NOT NULL COMMENT '过期时间（本地时间口径，与 _now_str 一致）',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_embed_nonce_app (app_key_id, nonce),
    KEY idx_embed_nonce_exp (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='嵌入后端签名请求 nonce 防重放表';
