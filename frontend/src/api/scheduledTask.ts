import client from './client';

// ── Types ──────────────────────────────────────────────────────

export interface ScheduledTask {
  id: number;
  name: string;
  description: string;
  /** 工作空间定时任务只有 Agent 分析形态；SQL 定时任务在数据中台的数据同步里配置 */
  task_type: 'agent';
  /**
   * 任务选定的执行智能体（NULL/缺省 = 沿用属主角色默认）。
   * 选定不等于扩权：保存与执行都按属主角色可达性 fail-closed 复验，Studio 表面不可选。
   */
  as_bot_key?: string | null;
  task_config: TaskConfig;
  report_template_key: string | null;
  cron_expression: string;
  timezone: string;
  trigger_type?: string;
  webhook_token?: string | null;
  webhook_secret?: string;
  channel_id: number | null;
  notify_on_success: boolean;
  notify_on_failure: boolean;
  is_active: boolean;
  workspace_id: number;
  owner_id: number;
  ownership_status?: 'owned' | 'unclaimed';
  last_run_at: string | null;
  last_status: string | null;
  last_error: string | null;
  run_count: number;
  timeout_seconds: number;
  max_retries: number;
  created_at: string;
  updated_at: string;
}

export interface TaskConfig {
  questions: TaskQuestion[];
  /** 给 Agent 的补充说明（口径、语言、范围等） */
  context?: string;
  /** 可选的业务站点提示；不填=按角色授权自动/逐站取数（不是数据源标识） */
  site_code?: string;
  max_iterations?: number;
  /** 任务固化的「既定执行过程」（个人 AI 分析过程）；形状由服务端 core.analysis_process 唯一裁决 */
  process?: AnalysisProcess;
}

/** 固化步骤里的声明式意图：只有业务名（对象/指标/维度/时间/站点），不得含 SQL 与内部标识 */
export interface ProcessIntent {
  object?: string;
  metrics?: string[];
  dimensions?: string[];
  filters?: unknown;
  having?: unknown;
  computed_metrics?: unknown;
  nest?: unknown;
  order?: unknown;
  limit?: number;
  time_grain?: string;
  time_window?: string;
  time_range?: unknown;
  time_column?: string;
  site?: string;
  datasource?: string;
  params?: unknown;
  window?: unknown;
}

export interface ProcessStep {
  tool: string;
  intent: ProcessIntent;
}

export interface AnalysisProcess {
  version: number;
  skills: string[];
  steps: ProcessStep[];
  sql_steps: number;
  incomplete: boolean;
  steps_omitted: number;
}

/** 编辑固化过程时的技能候选（当前用户角色 AS-BOT 绑定的技能） */
export interface SkillOption {
  name: string;
  display_name: string;
  description: string;
}

export interface SkillOptionsResponse {
  items: SkillOption[];
  /** 绑定名全集：候选里没有、但过程点名了它 = 绑了却没有作业正文 */
  bound: string[];
  /** 非空 = 没有候选的原因（不得静默显示空选择框） */
  reason: string;
}

export interface TaskQuestion {
  question?: string;
  title: string;
}

export interface ScheduledLog {
  id: number;
  scheduled_task_id: number;
  workspace_id: number;
  status: string;
  trigger_type: string;
  celery_task_id: string | null;
  run_key?: string;
  stage_error_code?: string;
  report_id?: number;
  result_summary: string | null;
  result_data: any;
  error_message: string | null;
  questions_executed: string[] | null;
  questions_succeeded: number;
  questions_failed: number;
  report_content: string | null;
  channel_response: string | null;
  notify_status: string | null;
  elapsed_ms: number | null;
  token_usage: any;
  worker_id: string | null;
  started_at: string;
  finished_at: string | null;
  created_at: string;
}

export interface NotificationChannel {
  id: number;
  name: string;
  channel_type: string;
  config: Record<string, any>;
  is_active: boolean;
  workspace_id: number;
  owner_id: number;
  last_test_at: string | null;
  last_test_status: string | null;
  created_at: string;
  updated_at: string;
}

export interface ScheduledTaskCreateRequest {
  name: string;
  description?: string;
  /** 任务类型由服务端固定为 agent，请求体不再接受 task_type */
  /** 执行智能体：'' / null = 沿用属主角色默认（显式传才会覆盖既有选择） */
  as_bot_key?: string | null;
  task_config: TaskConfig;
  report_template_key?: string;
  cron_expression: string;
  timezone?: string;
  trigger_type?: string;
  webhook_secret?: string;
  channel_id?: number;
  notify_on_success?: boolean;
  notify_on_failure?: boolean;
  is_active?: boolean;
  workspace_id?: number;
  timeout_seconds?: number;
  max_retries?: number;
}

export type ScheduledTaskUpdateRequest = Partial<ScheduledTaskCreateRequest>;

export interface NotificationChannelCreateRequest {
  name: string;
  channel_type: string;
  config: Record<string, any>;
  is_active?: boolean;
  workspace_id?: number;
}

export type NotificationChannelUpdateRequest = Partial<NotificationChannelCreateRequest>;

// ── Scheduled Tasks API ────────────────────────────────────────

export async function listScheduledTasks(params?: {
  workspace_id?: number;
  page?: number;
  size?: number;
}): Promise<{ items: ScheduledTask[]; total: number }> {
  const { data } = await client.get('/scheduled-tasks/tasks', { params });
  return data;
}

export async function getScheduledTask(id: number): Promise<ScheduledTask> {
  const { data } = await client.get(`/scheduled-tasks/tasks/${id}`);
  return data;
}

export async function createScheduledTask(req: ScheduledTaskCreateRequest): Promise<{ id: number }> {
  const { data } = await client.post('/scheduled-tasks/tasks', req);
  return data;
}

export async function updateScheduledTask(id: number, req: ScheduledTaskUpdateRequest): Promise<void> {
  await client.put(`/scheduled-tasks/tasks/${id}`, req);
}

export async function deleteScheduledTask(id: number): Promise<void> {
  await client.delete(`/scheduled-tasks/tasks/${id}`);
}

export async function toggleScheduledTask(id: number, isActive: boolean): Promise<void> {
  await client.patch(`/scheduled-tasks/tasks/${id}/toggle`, null, { params: { is_active: isActive } });
}

export async function triggerScheduledTask(id: number): Promise<{ status: 'queued'; mode: string; log_id: number; run_key: string }> {
  const { data } = await client.post(`/scheduled-tasks/tasks/${id}/trigger`);
  return data;
}

export async function regenerateWebhookToken(id: number): Promise<{ webhook_token: string }> {
  const { data } = await client.post(`/scheduled-tasks/tasks/${id}/regenerate-webhook-token`);
  return data;
}

export interface TaskAsBotOption {
  as_bot_key: string;
  display_name: string;
  description?: string;
  available?: boolean;
  reason?: string;
  is_default?: boolean;
  grant_source?: string;
}

export interface TaskAsBotOptionsResponse {
  items: TaskAsBotOption[];
  default_as_bot_key?: string;
  reason?: string;
  /** 被排除的 Studio 表面项数（界面要能说明"少掉的那个去哪了"，不静默少列） */
  studio_skipped?: number;
}

/** 任务表单「执行智能体」候选：属主角色可达集，已排除 Studio 表面（与保存/执行同一判据） */
export async function listTaskAsBotOptions(workspaceId?: number): Promise<TaskAsBotOptionsResponse> {
  const { data } = await client.get('/scheduled-tasks/as-bot-options', {
    params: workspaceId ? { workspace_id: workspaceId } : {},
  });
  return data;
}

/** 当前用户角色 AS-BOT 绑定的技能候选（任务不持有 AS-BOT，按角色实时解析） */
export async function listSkillOptions(workspaceId?: number): Promise<SkillOptionsResponse> {
  const { data } = await client.get('/scheduled-tasks/skill-options', {
    params: workspaceId ? { workspace_id: workspaceId } : {},
  });
  return data;
}

// ── Execution Logs API ─────────────────────────────────────────

export async function listScheduledLogs(
  taskId: number,
  params?: { page?: number; size?: number; status?: string }
): Promise<{ items: ScheduledLog[]; total: number }> {
  const { data } = await client.get(`/scheduled-tasks/tasks/${taskId}/logs`, { params });
  return data;
}

export async function getScheduledLog(logId: number): Promise<ScheduledLog> {
  const { data } = await client.get(`/scheduled-tasks/logs/${logId}`);
  return data;
}

export async function getScheduledTaskStats(taskId: number): Promise<{
  total_runs: number;
  success_runs: number;
  failed_runs: number;
  success_rate: number;
  avg_elapsed_ms: number;
}> {
  const { data } = await client.get(`/scheduled-tasks/tasks/${taskId}/stats`);
  return data;
}

export async function cleanupScheduledLogs(days: number = 30): Promise<{ deleted: number }> {
  const { data } = await client.delete('/scheduled-tasks/logs/cleanup', { params: { days } });
  return data;
}

export async function updateLogStatus(logId: number, status: string, errorMessage?: string): Promise<void> {
  await client.patch(`/scheduled-tasks/logs/${logId}/status`, null, {
    params: { status, error_message: errorMessage },
  });
}

export async function cleanupStaleLogs(timeoutMinutes: number = 10): Promise<{ cleaned: number }> {
  const { data } = await client.post('/scheduled-tasks/logs/cleanup-stale', null, {
    params: { timeout_minutes: timeoutMinutes },
  });
  return data;
}

// ── Notification Channels API ──────────────────────────────────

export async function listNotificationChannels(workspaceId?: number): Promise<NotificationChannel[]> {
  const { data } = await client.get('/notification/channels', { params: { workspace_id: workspaceId } });
  return data;
}

export async function getNotificationChannel(id: number): Promise<NotificationChannel> {
  const { data } = await client.get(`/notification/channels/${id}`);
  return data;
}

export async function createNotificationChannel(req: NotificationChannelCreateRequest): Promise<{ id: number }> {
  const { data } = await client.post('/notification/channels', req);
  return data;
}

export async function updateNotificationChannel(id: number, req: NotificationChannelUpdateRequest): Promise<void> {
  await client.put(`/notification/channels/${id}`, req);
}

export async function deleteNotificationChannel(id: number): Promise<void> {
  await client.delete(`/notification/channels/${id}`);
}

export async function testNotificationChannel(id: number): Promise<{ success: boolean; result: any }> {
  const { data } = await client.post(`/notification/channels/${id}/test`);
  return data;
}

// 报告模板的旧入口已退役：/scheduled-tasks/templates 与遗留表 adh_report_templates
// 不再有消费方。报告模板的候选清单与骨架均走 `@/api/report`（/reports/templates*，
// 维护在「系统配置 → 模板中心」）；通知文案则走 `@/api/messageTemplate`（渠道只存引用）。

// 报告中心（含非定时任务产出的报告）的清单/详情/增删改已迁至 `@/api/report`：
// 报告跟随属主且不再只由任务产出，继续挂在 scheduled-tasks 下会误导页面职责边界。
