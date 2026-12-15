-- ============================================================================
-- SOLO 档 SQL 审批闸门：待审批记录（挂起 → 用户决定 → 执行 / 拒绝）
--
-- 背景（2026-12-14 用户拍板）：SOLO 档允许自由写只读 SQL，但执行前要不要人工确认
-- 由**用户自选**（sql_approval=auto|ask，随请求上送、落审计）。ask 档下 execute_sql
-- 不执行，而是把 SQL 与治理预检结论落成一条 pending，等用户在审批卡上看过后决定。
--
-- 为什么必须落库（不能只放进程内 ctx.extra）：
--   审批是**跨 HTTP 请求**的 —— 回合结束（ExecutionContext 销毁）之后用户才点「执行」，
--   进程内的回合上下文活不到那一刻。
--
-- 安全口径（改动本表前必读）：
--   * sql_text 落库与 adh_query_audit.generated_sql 同口径（服务端存储，不是下发面）；
--     前端展示走**专用 REST**（属主 + 会话校验），**不进 SSE / 聊天历史 / 普通图表响应**；
--   * 预览只回 base SQL + 治理结论（verdict / 被拒表 / 隐藏列 / 脱敏列 / RLS 命中表 /
--     warnings），**不回改写后的 secured SQL 与连接凭据**（护栏 §7）；
--   * 用户批准的是 **sql_digest** 而不是"模型这轮想执行的东西" —— 防用户看预览后模型换 SQL；
--   * 决定时服务端**重新校验**（validate_sql + 治理复验），不信任挂起时的结论，也不信任前端；
--     执行仍走 execute_query_with_permission（审批不替代治理）；
--   * 权限：按会话属主 + pending 归属校验（个人自助面，不新增权限码）。
--     将来若要开放给他人复核，必须先补权限码并同批登记菜单 / 角色默认授权。
--
-- 幂等：CREATE TABLE IF NOT EXISTS，可重复执行；不含 USE（库由连接配置决定）。
-- ============================================================================

CREATE TABLE IF NOT EXISTS adh_sql_approvals (
  id BIGINT AUTO_INCREMENT PRIMARY KEY COMMENT '审批单 ID',
  conversation_id BIGINT NOT NULL DEFAULT 0 COMMENT '所属会话 (adh_conversations.id)',
  user_id BIGINT NOT NULL DEFAULT 0 COMMENT '发起人 (adh_users.id)；属主校验用',
  workspace_id BIGINT NOT NULL DEFAULT 0 COMMENT '工作空间',
  as_bot_key VARCHAR(64) NOT NULL DEFAULT '' COMMENT '发起本轮的 AS-BOT',
  chat_mode VARCHAR(32) NOT NULL DEFAULT '' COMMENT '发起时的思考模式（当前仅 solo）',
  sql_text MEDIUMTEXT NOT NULL COMMENT '模型提交的 base SQL（执行前会重新校验）',
  sql_digest CHAR(64) NOT NULL COMMENT 'sha256(归一化 SQL)：批准对象，防看预览后换 SQL',
  datasource_id BIGINT NOT NULL DEFAULT 0 COMMENT '生效数据源（服务端解析结果，不下发前端）',
  check_verdict VARCHAR(16) NOT NULL DEFAULT '' COMMENT '挂起时 check_sql 的 verdict: ok/warn/blocked',
  check_payload MEDIUMTEXT NULL COMMENT '挂起时治理预检结论 JSON（预览面数据源）',
  status VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/approved/rejected/expired/executed/failed',
  decided_by BIGINT NULL COMMENT '决定人 (adh_users.id)',
  decided_at DATETIME NULL COMMENT '决定时间',
  result_summary TEXT NULL COMMENT '执行结果摘要（行数/失败类别；不含数据行与 SQL）',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '挂起时间',
  INDEX idx_conv_user (conversation_id, user_id),
  INDEX idx_status_created (status, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='SOLO 档 SQL 审批单（挂起→人工决定→执行）';
