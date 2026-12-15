-- ============================================================================
-- 对外 MCP 网关访问令牌（PAT）+ mcp:token 权限码
--
-- 背景：外部 Agent 客户端（Codex / Qoder 等）要接本系统的**查询与检索**能力（语义检索、
--   语义查询、元数据/本体/血缘），而 `/mcp` 不在 `api_permission` 中间件的 `/api/`
--   覆盖范围内（该中间件对非 `/api/` 路径直接放行），网关必须**自带**鉴权，
--   不能靠"内网可达"当安全边界。
--   网关面**不提供工作空间与 AI 层能力、也不开放写动作**，令牌范围固定只读。
--
-- 令牌只解决「token → 身份」这一段；工具与数据权限**不存令牌**，每次调用按身份
-- 实时解析（`tool_policy.resolve_policy` + `resource_guard.bind_resources`），
-- 令牌上只留一个**收窄**用的 `tool_scope`（readonly/full），不得据此扩权。
--
-- 为什么用 sha256 而不是 bcrypt：令牌是随机高熵串（无字典攻击面），且网关要在
-- 每个请求上按 token 定位行；bcrypt 只能逐行比对（`embed_auth.find_app_by_api_key`
-- 遍历全部 active 应用逐个 verify 就是反例）。哈希入库后明文只在签发时回一次。
--
-- 幂等：CREATE TABLE IF NOT EXISTS + INSERT ... ON DUPLICATE KEY UPDATE +
--   INSERT IGNORE 授权；可重复执行；不含 USE（库由连接配置决定）。
-- ============================================================================

-- 1. 令牌表 ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS adh_mcp_access_tokens (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(128) NOT NULL DEFAULT '' COMMENT '令牌用途备注(给人看)',
  token_prefix VARCHAR(32) NOT NULL DEFAULT '' COMMENT '令牌前缀(仅展示用, 不可用于鉴权)',
  token_hash CHAR(64) NOT NULL COMMENT 'sha256(令牌全文) hex',
  user_id BIGINT NOT NULL COMMENT '令牌代表的用户(adh_users.id) —— 身份唯一来源',
  workspace_id BIGINT NOT NULL DEFAULT 0 COMMENT '工作空间(0=全局, 由 authorize_workspace 裁决)',
  as_bot_key VARCHAR(64) NOT NULL DEFAULT '' COMMENT '指定 AS-BOT(空=按角色默认; 非空走 adh_role_as_bot_grants 严格校验)',
  tool_scope VARCHAR(16) NOT NULL DEFAULT 'readonly' COMMENT 'readonly|full —— 只能收窄 policy.allowed, 不得扩权; 网关面已无写动作, full 仅为历史值',
  status VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT 'active|revoked',
  expires_at DATETIME NULL COMMENT 'NULL=长期有效',
  last_used_at DATETIME NULL,
  created_by BIGINT NOT NULL DEFAULT 0 COMMENT '签发人(服务端从会话身份注入, 不信请求体)',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_token_hash (token_hash),
  KEY idx_user (user_id),
  KEY idx_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='对外 MCP 网关访问令牌(PAT)';

-- 2. 权限码：令牌签发/吊销 ------------------------------------------------
-- 归属 system:mcp（与 mcp:read 1011 / mcp:manage 1012 同菜单块，sort 接在 1013）；
-- api_pattern 用**字面量前缀**锚定，方法集写实（GET 清单 / POST 签发与预览 /
-- DELETE 吊销），不用宽模式兜底（同菜单块同一行的方法集是跨 pattern 求笛卡尔积）。
-- ai_access=none：令牌即身份凭据，可被诱导签发提权，绝不开放给 AI。
INSERT INTO adh_perm_registry
    (perm_code, label, module, module_label, description, api_pattern, api_method,
     menu_key, sort, is_active, ai_access, ai_action_key, ai_note)
VALUES
    ('mcp:token', '外部MCP令牌', 'system', '系统配置',
     '签发/查看/吊销对外 MCP 网关访问令牌（外部 Agent 客户端接入本系统查询与检索能力的凭据；网关不提供工作空间、AI 层与写动作）',
     '/api/admin/mcp-tokens*', 'GET,POST,DELETE', 'system:mcp', 1013, 1, 'none', '',
     '访问令牌本身即身份凭据, 可被诱导签发提权; 不开放给 AI')
ON DUPLICATE KEY UPDATE
    label = VALUES(label), module = VALUES(module), module_label = VALUES(module_label),
    description = VALUES(description), api_pattern = VALUES(api_pattern),
    api_method = VALUES(api_method), menu_key = VALUES(menu_key), sort = VALUES(sort),
    is_active = 1, ai_access = VALUES(ai_access), ai_action_key = '',
    ai_note = VALUES(ai_note);

-- 3. 存量角色默认授权：已能管 MCP 服务的角色直接获得令牌管理权 ----------------
--    （不漏这步 = 存量管理员入口凭空消失；管理员仍可按角色收回）
INSERT IGNORE INTO adh_role_perms (role_id, perm_code)
SELECT role_id, 'mcp:token' FROM adh_role_perms WHERE perm_code = 'mcp:manage';
