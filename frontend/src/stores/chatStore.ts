import { create } from 'zustand';
import client from '../api/client';
import { toast } from '@/lib/toast';
import i18n, { localeHeaders } from '@/i18n';
import { toLocalIso } from '@/lib/format';
import { useThemeStore } from './themeStore';
import { useChatModeStore } from './chatModeStore';
import { listAuthorizedSites, type AuthorizedSite } from '../api/sites';
import type { DecisionAdvicePayload } from '../api/decisions';
import { decisionsApi, runToOutcome } from '../api/decisions';
import type { KnowledgeResult } from '../components/InlineDetails';
// 流式解析/定稿/入库投影的唯一实现处（工作空间 Chat 与侧边 AS-BOT 面板共用）
import {
  deriveTitle, clipConversationTitle, projectMessagesForPersist,
  createStreamAccumulator, applyStreamEvent,
  finalizeAssistantMessage, interruptedAssistantMessage,
  cancelledAssistantMessage, failedAssistantMessage,
  pollExecutionRelease, waitUntilIdle,
  submitAskResponse, withAskPatch, demoteStaleInteractions, type AskStatus,
  STOP_POLL_INTERVAL_MS, STOP_CONFIRM_TIMEOUT_MS,
} from '@/lib/chatStream';

export interface ProgressStage {
  stage: string;
  message: string;
  timestamp: number;
  elapsed?: number;  // Step elapsed time in seconds
  step?: number;     // Step number (for agent_exec matching)
}

export interface ToolCall {
  step?: number;
  tool_call_id?: string;  // 执行层工具调用 ID(tool_result 回填匹配)
  tool: string;
  /**
   * 该步产出归属于哪个子智能体（服务端委派记账的展示名，不是 key）。
   * 产物仍归属会话与主 AS-BOT，本字段只用于“这段是谁干的”的透明标记。
   */
  produced_by?: string;
  arguments?: Record<string, any>;
  result?: string;
  result_preview?: string;
  /** 入库投影/保留策略标记（服务端 conversation_store 写入，不是前端产出的字段） */
  result_truncated?: boolean;
  result_omitted?: boolean;
  knowledge?: KnowledgeResult;
  /**
   * 服务端轻量引用摘要（在 knowledge_search **原始结果**上抽取，早于展示限长与落库截断）。
   * 新形态 `sources` 是对象（带正文 excerpt，供侧栏「查看命中内容」）；旧会话是纯标题字符串 ——
   * 读侧两种都得认，不得把旧数据当成“没有出处”。
   */
  citation_summary?: {
    question: string;
    sources: Array<string | {
      title: string;
      knowledge_base?: string;
      excerpt?: string;
      excerpt_truncated?: boolean;
    }>;
  }[];
  error?: string;
  elapsed?: number;
}

// 执行过程有序时间线:思考与工具调用按实际发生顺序穿插记录
export type ProcessSegment =
  | { kind: 'thinking'; text: string }
  | { kind: 'tool'; tool_call_id?: string; step?: number };

export interface AttachmentInfo {
  filename: string;
  category: 'image' | 'table' | 'document' | 'model3d';
  size?: number;
  /** 会话工作区相对路径(如 uploads/x.png);发送后由 done 事件回带,历史预览走 session-file */
  path?: string;
  /** 本地 blob 预览地址(仅待发/刚发送的本轮消息,不持久化) */
  blobUrl?: string;
  /** 来源:上传附件 or `@` 引用的既有文件(云空间归档资产/本会话产物)。
   *  引用类附件要等服务端落盘后才有 path，本轮发送瞬间既无 blobUrl 也无 path——
   *  此时气泡必须说"云空间引用"，不能套"附件已随会话清理"那句话（那是另一回事）。 */
  origin?: 'upload' | 'cloud';
}

/**
 * `@` 引用的文件凭据（随消息提交，服务端展开成附件）。
 *
 * 口径（2026-11-04）：上云 = 备份、归档 = 资产 —— 候选只有归档资产（账号级跨工作空间）
 * 与本会话工作区既有文件；source=asset 的 ref 是资产 id，source=session 的 ref 是工作区
 * 相对路径。文件名只做展示，服务端按 ref 取内容（重名/改名不会引用错文件）。
 */
export interface CloudFileRef {
  source: 'asset' | 'session';
  ref: string;
  filename: string;
  name?: string;
  category?: AttachmentInfo['category'];
  size?: number;
  origin_workspace_name?: string;
  created_at?: string;
}

/** 待发附件:本地文件 + blob 预览,随消息以 multipart/files 上传,由服务端落盘到会话工作区 */
export interface PendingAttachment extends AttachmentInfo {
  file: File;
  blobUrl: string;
}

// 附件本地校验(与后端 send_payload 约束一致:白名单扩展名/20MB/单次 5 个)
export const ATTACH_MAX_FILES = 5;
export const ATTACH_MAX_SIZE = 20 * 1024 * 1024;
const ATTACH_EXT_CATEGORY: Record<string, AttachmentInfo['category']> = {
  '.png': 'image', '.jpg': 'image', '.jpeg': 'image', '.gif': 'image', '.webp': 'image',
  '.csv': 'table', '.xlsx': 'table',
  '.pdf': 'document', '.md': 'document', '.txt': 'document', '.docx': 'document',
  '.obj': 'model3d', '.glb': 'model3d', '.stl': 'model3d',
};

/** 本地校验单个附件并归类;不合规返回错误文案,合规返回 null */
export function validateLocalAttachment(file: File): { error: string } | { category: AttachmentInfo['category'] } {
  const ext = (file.name.match(/\.[^.]+$/)?.[0] || '').toLowerCase();
  const category = ATTACH_EXT_CATEGORY[ext];
  if (!category) return { error: i18n.t('chat:store.attachUnsupported', { ext: ext || i18n.t('chat:store.attachNoExt') }) };
  if (!file.size) return { error: i18n.t('chat:store.attachEmpty', { name: file.name }) };
  if (file.size > ATTACH_MAX_SIZE) return { error: i18n.t('chat:store.attachTooLarge', { name: file.name }) };
  return { category };
}

// 剪贴板粘贴的截图/文件常缺文件名与扩展名(如 image blob),按 MIME 补全,避免本地校验误拒
const CLIPBOARD_MIME_EXT: Record<string, string> = {
  'image/png': '.png', 'image/jpeg': '.jpg', 'image/gif': '.gif', 'image/webp': '.webp',
  'text/csv': '.csv', 'text/plain': '.txt', 'text/markdown': '.md', 'application/pdf': '.pdf',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': '.xlsx',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx',
};

/** 粘贴文件补全上传名:无名截图命名为「截图_时间戳.ext」,无扩展名按 MIME 补后缀;无法补全时保留原样(交给 validateLocalAttachment 显式报错,不静默丢弃) */
export function ensureUploadName(file: File, now: number = Date.now()): File {
  if (file.name && /\.[^.]+$/.test(file.name)) return file;
  const ext = CLIPBOARD_MIME_EXT[file.type] || '';
  const base = file.name || i18n.t('chat:store.screenshotName', { stamp: new Date(now).toISOString().replace(/[-:T]/g, '').slice(0, 14) });
  return new File([file], `${base}${ext}`, { type: file.type });
}

/** 从粘贴事件剪贴板提取文件并补全上传名(items 优先,避免与 files 重复计数);纯文本粘贴返回空数组(走默认粘贴行为) */
export function filesFromClipboard(clipboardData: DataTransfer | null): File[] {
  if (!clipboardData) return [];
  const out: File[] = [];
  for (const item of Array.from(clipboardData.items || [])) {
    if (item.kind === 'file') {
      const f = item.getAsFile();
      if (f) out.push(ensureUploadName(f));
    }
  }
  if (out.length === 0) {
    for (const f of Array.from(clipboardData.files || [])) out.push(ensureUploadName(f));
  }
  return out;
}

/** 批量删除的单条失败（title 供 UI 说清“哪个没删掉”，不拿裸 id 面用户）。 */
export interface ConversationDeleteFailure { id: number; title: string; reason: string }
export interface BatchDeleteResult { deleted: number[]; failed: ConversationDeleteFailure[] }

/**
 * 上下文占用（进度条数据源）。
 *
 * 数字唯一来自执行层 SDK 的 `get_context_usage()`（CLI `/context` 同源），服务端已把
 * 分类 type 映射成中文 label（前后端同源，不在前端再写一份）。
 * `available=false` 意为“从未测量”或“上次测量失败”，此时 `used_percentage` 是 null
 * 而不是 0（0% 会被读成“还有很大余量”，是假信号）。
 */
export interface ContextCategory { type: string; label: string; percentage: number }
export interface ContextUsage {
  available: boolean;
  reason?: string;
  /** 采集/读取失败事实（非空 = “显示不出来”，区别于“还没测过”；后者前端直接不渲染） */
  error?: string;
  used_percentage: number | null;
  threshold_percentage: number | null;
  categories: ContextCategory[];
  auto_compact_enabled?: boolean;
  measured_at?: string;
  compact_count?: number;
  model?: string;
  /** 服务端权威判定的“这一会儿不能压缩”（会话执行权被占），不靠前端自己猜 loading */
  busy?: boolean;
}

/** 手动压缩的成功回执（前后占用对比由服务端给，不由前端自己算差值）。 */
export interface CompactResult {
  before_percentage: number | null;
  after_percentage: number | null;
  saved_percentage: number | null;
  compact_count: number;
}

/**
 * 并发排队/提供商繁忙的可见状态（由 SSE `capacity` 事件驱动）。
 *
 * `phase='idle'` 是“本轮没排队也没重试”；终态耗尽时给 `exhausted`，前端据此展示
 * “重试本轮 / 切换模型”两个出口，而不是只留一个“执行失败”。
 */
export interface CapacityState {
  phase: 'idle' | 'queued' | 'started' | 'retrying' | 'exhausted';
  position?: number;
  limit?: number;
  estimated_wait_s?: number | null;
  attempt?: number;
  max_attempts?: number;
  wait_s?: number;
  waited_ms?: number;
  reason?: string;
}

export const IDLE_CAPACITY: CapacityState = { phase: 'idle' };

/** 失败终止时待回填到输入框的草稿（问题 + 待发附件）：不让用户重新打一遍字。 */
export interface DraftRestore { question: string; attachments: PendingAttachment[] }

/**
 * 回答转成的可编辑文档（「转文档编辑」产物）。
 *
 * 正文以富文本 HTML 承载（工具栏的格式都能原样回来，转 markdown 会丢下划线/颜色）；
 * 随会话消息 JSON 一起落库（adh_conversations.messages 是 LONGTEXT），
 * 因此文档与会话同生命周期：会话删了就没了，不另建一套资产表。
 */
export interface ChatDoc {
  title: string;
  /** 正文 HTML；空串 = 还没从回答初稿化（首次打开面板时播种） */
  html: string;
  created_at: string;
  updated_at: string;
  /** 自动保存次数（面板上的「编辑次数」，不是版本号） */
  revisions: number;
}

/**
 * 报告草稿（「存为报告」的第一段）。
 *
 * 为什么留在会话里而不是直接落报告中心：报告中心清单不过滤 publication_status，
 * 草稿一建行就混进正式产物；而草稿的意义正是“还要继续调”。所以草稿随会话消息 JSON
 * 落库（与会话同生命周期，删会话即消失，不新增存储），**点「归档」才进报告中心**
 * （服务端读这份草稿建报告，见 report_service.save_conversation_report）。
 */
export interface ChatReportDraft {
  title: string;
  /** 报告正文：markdown 草稿，或本轮 HTML 报告产物的原文（看 format） */
  markdown: string;
  /** 正文格式（服务端随草稿给）：'html' = 正文是报告产物，不能在 markdown 框里改 */
  format?: string;
  /** 正文来源的产物文件（报告中心按它渲染 HTML） */
  artifact?: { filename: string; type: string } | null;
  /** 正文来源的交付文档对象（渲染机产出）；与 artifact 两存其一 */
  document?: { doc_id: string; body_kind: string } | null;
  created_at: string;
  updated_at: string;
  /** 保存次数（面板上的「已改 N 次」，不是版本号） */
  revisions: number;
  /** 已归档回执：非空 = 已进报告中心，不再给重复归档入口 */
  archived?: { report_id: number; title: string; archived_at: string } | null;
}

/**
 * 回合 meta 里的分析场景引用（服务端 `secure_sdk` 写入，前端只读不算）。
 *
 * `title` 是当时的场景业务名：侧栏直接用它展示（显示用 name、选择用选择框），
 * 即使事后场景被改名/停用，历史回合仍能看到当时用的是哪一份；
 * `reason` 仅在 `scenes_rejected` 上有值（不存在/未启用/主体无权/超出一轮上限）。
 */
export interface SceneUsageRef {
  id: string;
  title: string;
  /** true = 用户 `/` 显式点名（不看触发词也强制注入）；false = 触发词命中自动建议 */
  pinned?: boolean;
  reason?: string;
}

export interface ChatMessage {
  /**
   * 消息角色。
   *
   * `system` = **系统事件提示条**（如 SOLO 档 SQL 审批结果回灌）：由系统产生、不是用户说的话，
   * 渲染成居中的系统提示而不是用户气泡。它的 `content` 只是给人看的摘要；给模型的事件正文走
   * 请求体 `system_event`（服务端注入回合提示词的「系统事件」段），**不进 history**。
   */
  role: 'user' | 'assistant' | 'system';
  content: string;
  attachments?: AttachmentInfo[];  // Multimodal attachments uploaded with this message
  question?: string;  // Original user question (for assistant messages)
  intent?: string;
  reply?: string;
  sql?: string;
  warnings?: string[];
  thinking?: string;
  rag?: any;
  result?: any;
  error?: string;
  chart_type?: string;
  brief?: string;
  tokens?: { input: number; output: number; total: number };
  elapsed_ms?: number;
  viewMode?: 'chart' | 'table' | 'sql' | 'profile';
  ai_raw_response?: string;
  /** 会话存储侧标记：明细被入库投影截断 / 被保留策略裁剪（正文仍在） */
  thinking_truncated?: boolean;
  tool_results_truncated?: boolean;
  process_truncated?: boolean;
  storage_trimmed?: boolean;
  timings?: Record<string, number>;
  analysis?: string;
  prediction?: string;
  analyzing?: boolean;
  predicting?: boolean;
  feedback?: 'up' | 'down';  // User feedback on this result
  expected_table?: string;   // Expected table from negative feedback
  trace_id?: string;         // 可观测回合 trace ID(done 事件回传,赞踩关联用)
  message_uuid?: string;     // 可观测消息统一主键(赞踩反馈写入 adh_message_feedback)
  /**
   * 本轮发生的时间（服务端拆行表的行级列，**只读**：写回时服务端会剥掉，客户端不得自造）。
   *
   * `time_basis='backfill'` = 该行来自存量 messages 展开回填，created_at 只是迁移执行那一刻，
   * 不是真实对话时间 —— 界面必须显示「时间未记录」，不得把这个时刻当对话时间展示。
   * 缺键（历史客户端写入 / 本地新建尚未落库）同样按「未记录」处理，不拿本地时间充数。
   */
  created_at?: string;
  time_basis?: 'row' | 'backfill';
  // 前置意图漏斗：这一条是谁答的（agent=模型 / intent_gate=本地直答）。
  // 它只驱动「转深度分析」逃生门与归属记录；聊天界面不渲染"未调用模型"类内部术语，
  // 可审计性在管理侧（adh_llm_traces.handled_by / 意图漏斗面板）。
  handledBy?: 'agent' | 'intent_gate';
  gate?: {
    mode: string; layer: string; label: string; reason: string;
    signals?: string[]; latency_ms?: number; gate_error?: string;
  };
  // 「存为报告」入口标记: 由服务端报告域判定(done 事件与会话回放同一口径), 前端不自行推断
  reportable?: boolean;
  reportable_reason?: string;
  /**
   * 本轮的决策建议（服务端 decision 出口判定，前端只消费）。
   * 不回存会话 JSON（与 reportable 同处理）：会话回放按 message_uuid 从
   * adh_decision_runs 读回来 —— 重算要逐回合重新取数，而且口径可能已被人改过，
   * 重算出来的不是“当时那条建议”。
   */
  decision_advice?: DecisionAdvicePayload;
  // 「转文档编辑」产物：一条回答最多一份文档（重复点开会继续编辑而不是重复新建）
  doc?: ChatDoc;
  // 「存为报告」草稿：一条回答最多一份，归档后才算报告中心的报告
  reportDraft?: ChatReportDraft;
  progressStages?: ProgressStage[];  // Workflow execution stage history
  activeStage?: string;              // Current active stage key
  workflow_info?: any;               // Deep mode workflow info
  tool_calls?: ToolCall[];           // Agent tool call history
  process?: ProcessSegment[];        // 思考/工具穿插的有序时间线(流式构建,done 对齐)
  executionStats?: {                 // 执行层统计(时间线摘要条)
    num_turns?: number;
    tool_call_count?: number;
    duration_ms?: number;
    // 服务端单调钟口径的回合耗时（与 trace.duration_ms 同源，消息 elapsed 以此为准）
    elapsed_ms?: number;
    // 撞线/触顶时的实况：中止文案要能回答「跑了多久、发了多少次工具、其中取数几次」
    queries?: number;
    timed_out?: boolean;
    turn_limit_seconds?: number;
    tool_rounds?: { limit?: number; count?: number; blocked?: number };
    // 提供商繁忙时服务端自动重试的次数（本轮是"试了几次才成"要看得见）
    retry_attempts?: number;
  };
  pendingAsk?: {                     // Agent ask_user interactive state（同流挂起）
    request_id: string;
    /** 单项提问（旧消息/兼容字段；多项时由 questions 承载） */
    question: string;
    options: string[];
    /** 多问题结构化载荷：每项自带 question/options，前端逐项选择或自定义后一并提交 */
    questions?: { question: string; options: string[] }[];
    /** 服务端给的等待上限（秒），卡片据此显示“还能等多久” */
    waitSeconds?: number;
    /** waiting/submitting/answered/expired/cancelled（不写 = waiting） */
    status?: AskStatus;
    /** 已提交的作答（answered 时回显，让用户看见模型拿到的是哪句话） */
    answer?: string;
    /** 多问题逐项作答（与 questions 顺序一致；单项不写） */
    answers?: string[];
  };
  /**
   * SOLO档 SQL 审批卡（`sql_approval=ask` 档下 execute_sql **同流挂起**）。
   *
   * **只带审批单 id / digest / 治理结论档位**：SQL 本身不进 SSE、不进聊天历史，
   * 由审批卡走专用 REST（`GET /chat/sql-approvals/{id}`）取（护栏 §7）。
   * 决定由 store 的 `decideSqlApproval` 调专用 REST；服务端唤得醒本轮的 execute_sql
   * 就直接回到本轮推理（resumed=true），唤不醒（已超时/回合已结束）才作为**系统事件**新一轮回灌。
   */
  pendingApproval?: {
    approval_id: number;
    digest: string;
    verdict: string;
    waitSeconds?: number;
    /** waiting / expired（本轮不再等，决定将作为系统事件回灌） */
    status?: string;
  };
  /**
   * 本轮思考模式档位 key（rigorous / explore / solo；不写 = 本轮不指定模式）。
   * 随消息落库：回放历史时仍能看出"这一轮是在哪一档下问的"。
   */
  chatMode?: string;
  /**
   * 相对上一轮的档位切换标记：渲染成对话历史里的虚线分隔（"思考模式切换至 X"）。
   * 只在本轮档位与上一轮**都存在且不同**时才写 —— 首次发问（无上一轮）与回落空档
   * （一档都不可用）不画线，否则用户会把"会话刚开始"误读成"模式变过"。
   */
  modeSwitch?: { from: string; to: string };
  // 输入框 `/` 显式选中的技能名、分析场景 id 与快捷指令 key（随会话消息落库，回放时仍能看到“本轮用了什么”）
  // scenes 必须记：服务端把场景方案注入提示词后，答案看不出“按哪个场景做的”，
  // 不记下来就无法核对“选了没生效”（与 skills/command 同口径）。
  skills?: string[];
  /** 本轮**实际常驻**进系统提示词的技能正文（服务端装载决议，不是用户勾选）。
   *  与上面的 `skills`（`/` 显式选中）是两件事：只有用户 `/` 点名、单职责角色、无人值守
   *  三类场景会常驻，常规多技能回合这里是空数组。 */
  skills_loaded?: string[];
  /** 本轮**随工具结果附带**过正文的技能名（工具边界披露：首次用到该域动作时细则自动到达） */
  skills_attached?: string[];
  /** 本轮由模型自己调 `load_skill_guide` 取回正文的技能名（主动取回那一层） */
  skills_fetched?: string[];
  scenes?: string[];
  /** 本轮 `/` 点名的可协调智能体 key（= 告诉主 AS-BOT 必须协调它，不是换助手）。 */
  agents?: string[];
  /** 本轮实际发生的委派（服务端事实：主 as_bot_key + 子 agent + 耗时与结局）。 */
  delegations?: { agent_key: string; display_name: string; status: string,
                  duration_ms?: number, parent_as_bot_key?: string }[];
  /** 点名了但本轮没能协调上的智能体与原因（no-silent-degradation）。 */
  agents_rejected?: { key: string; display_name?: string; reason?: string }[];
  /** 本轮**实际生效**的分析场景（服务端注入决议：用户点名 + 触发词命中），只带 id 与业务名。
   *  与上面的 `scenes`（用户 `/` 点了哪几个）是两件事：点了可能因无权限/已停用/超上限而没生效，
   *  那些进 `scenes_rejected` —— 不记这一层，用户只能盯着 chip 却不知道方案根本没进提示词。 */
  scenes_used?: SceneUsageRef[];
  /** 选了但未生效的场景与原因（会话侧栏必须可见，no-silent-degradation） */
  scenes_rejected?: SceneUsageRef[];
  command?: string;
  /**
   * 本轮 Studio `@` 指定的目标资源（与 skills/scenes/command 同一口径：随消息记下来）。
   *
   * 不记会怎样：发送后输入框上方的 chip 立即清空，消息里又没痕迹 —— 用户看不到“这轮
   * 指定了谁”，也无从核对模型有没有照做（目标只进提示词，不进答案）。
   */
  studioTargets?: { kind: string; id: string | number; name: string }[];
  // 失败分类（服务端归类，前端不猜错误文案）：繁忙/限流/超时/中止/失败
  errorKind?: 'provider_busy' | 'rate_limited' | 'timeout' | 'aborted' | 'capacity' | 'failed';
  // 服务端认为可重试时才给“重试本轮”按钮（避免把重复取数当无害操作）
  retryable?: boolean;
  retry_after_s?: number;
  retry_attempts?: number;
  /**
   * 用户已在错误卡上点「取消」：卡片不再渲染。不清 `error` —— 已输出的中断正文靠它走保留
   * 分支，且落库要留下“本轮被中断”的事实。该键随消息落库，刷新后不复活。
   */
  errorDismissed?: boolean;
  /**
   * 本张卡被「继续」续跑过几次（撞时长上限后点继续）。随消息落库：
   * 续跑不是重来，卡片合并了两个回合的产出，这个事实必须看得见（no-silent-degradation §2）。
   */
  resumedTurns?: number;
}

interface Conversation {
  id: number;
  title: string;
  datasource_id: number;
  workspace_id?: number;
  /** 会话查询站点(adh_sites.site_code)；空=未选定 */
  site_code?: string;
  /** 本会话加载过的技能正文 → 回合数（resident=随提示词常驻，attached=随工具结果附带，
   *  fetched=模型主动取回）。服务端整页一次聚合（`GET /chat/conversations`）。
   *  注意：对话列表不再渲染这些徽标（会把清单变成信息墙），会话技能列表在右侧
   *  「会话侧栏」，由消息里的回合 meta 现场派生（lib/conversationInsights.collectSkills），
   *  能随本轮即时更新并定位到首次加载的那一轮；本字段作为列表接口的事实快照保留。 */
  skill_usage?: Record<string, { resident: number; attached: number; fetched: number }>;
  created_at: string;
  updated_at: string;
}

interface LLMModel {
  id: number;
  name: string;
  provider: string;
  model_name: string;
  is_default: number;
}

export interface WorkspaceExecutionLayer {
  layer_id: number;
  name: string;
  display_name: string;
  layer_type: string;  // cli | docker | remote
  allowed_tools: string[];
  model_source: 'system' | 'execution_layer';
  models: string[];  // cli 执行层的模型候选(如 provider/model_name)
}

// Chat 端可选的 AS-BOT(按 工作空间+角色 解析,含各自可用模型)
/** Studio 表面判据的唯一前端实现（外壳/面板/历史都复用它，不各写各的字符串比较）。 */
export const isStudioSurface = (bot: { chat_surface?: string } | null | undefined): boolean =>
  String(bot?.chat_surface || '').trim().toLowerCase() === 'studio';

export interface ChatAsBot {
  id: number;
  as_bot_key: string;
  name: string;
  display_name: string;
  description: string;
  models: string[];
  is_default: boolean;
  available?: boolean;
  unavailable_reason?: string;
  /**
   * 来源：role = 角色 1:1 绑定的默认 AS-BOT（问数定位）；
   * extra = 经 adh_role_as_bot_grants 额外授权的 AS-BOT（Studio 系统能力模式）。
   * 只有存在 extra 项时 Chat 顶部才渲染 Studio/Quest 切换器。
   */
  grant_source?: 'role' | 'extra';
  /**
   * 会话表面（后端显式字段）：chat=问数界面 / studio=Studio 界面。
   * 外壳、`/` 面板类别、`@` 目标域、历史作用域一律按它判；**与 grant_source 正交**
   * （后者只回答"这个助手你怎么拿到的"，默认选中的安全门仍要读它）。
   */
  chat_surface?: 'chat' | 'studio';
}

interface ChatState {
  reset: () => void;
  conversationError: string | null;
  conversations: Conversation[];
  /** 会话历史分页（滚动加载）：服务端总数 / 还有没有下一页 / 下一页起点 / 续载中。 */
  convTotal: number;
  convHasMore: boolean;
  convNextOffset: number;
  loadingMoreConversations: boolean;
  currentConvId: number | null;
  messages: ChatMessage[];
  /**
   * 分页读窗口（长会话不再一次拉全部）。
   * `messageBaseSeq` = 本地 messages[0] 对应的服务端 seq（0 = 整份历史）；
   * `hasMoreEarlier` = 服务端还有更早的消息没加载（渲染“加载更早消息”）。
   * 写回必须带上窗口起点：否则服务端会把“没加载进来的更早消息”当成
   * “数组变短”而删掉 —— 那是抹历史，不是同步。
   */
  messageBaseSeq: number;
  messageTotal: number;
  hasMoreEarlier: boolean;
  loadingEarlier: boolean;
  loading: boolean;
  loadingStep: string;
  abortController: AbortController | null;
  /** 已点“停止”但后端尚未释放执行权（断连后收尾核验中）；期间不得再发送。 */
  stopping: boolean;
  selectedDsId: number;
  datasources: { id: number; name: string; db_type: string }[];
  /** 可查站点 = 角色数据源授权的派生视图（不是第二套授权） */
  authorizedSites: AuthorizedSite[];
  /** 站点清单是否已拉到过（与 asBotsLoaded 同目的：控件一次定形，不逐个弹入） */
  sitesLoaded: boolean;
  siteError: string;
  /** 会话查询站点（全部站点=逐站汇总）；只影响默认取数范围 */
  selectedSiteCode: string;
  selectedModelId: number | null;
  llmModels: LLMModel[];
  pipelineMode: 'agent' | null;  // null = use legacy endpoints
  retrievalStrategy: string;  // hybrid only

  // Workspace state (for Agent mode)
  selectedWorkspaceId: number;
  workspaces: any[];
  workspaceConfig: {
    allowed_retrieval_strategies?: string[];
    allowed_pipeline_modes?: string[];
  };

  // 工作空间绑定的执行层(每工作空间至多一个)与运行时模型选择
  executionLayer: WorkspaceExecutionLayer | null;
  selectedModelRef: string | null;
  // Chat 端可选的 AS-BOT 清单与当前选中(空=未配置 AS-BOT,模型候选回退执行层)
  asBots: ChatAsBot[];
  selectedAsBotKey: string | null;
  /** AS-BOT 清单是否已拉到过：区分「还没加载」与「确实没配 AS-BOT」。
   *  不区分会让头部模型选择器先按兜底渲染、清单回来又消失（闪烁）。 */
  asBotsLoaded: boolean;
  capabilities: { tools: { name: string; description: string }[]; version: string; empty: boolean;
    unavailable_tools?: { name: string; reason: string }[] } | null;
  // 执行层 SDK 会话 ID(多轮对话 resume,done 事件回传)
  executorSessionId: string | null;

  // MCP tools state
  mcpServers: any[];

  /**
   * 本会话上下文占用（聊天框下进度条）。null = 还没拉过或本会话尚未测量过。
   * 只读服务端采集值，不在前端估算 token、不写第二套阈值。
   */
  contextUsage: ContextUsage | null;
  /** CLI autoCompact 正在压缩（SSE `context` 事件驱动）：进度条走 indeterminate 动画。 */
  contextCompacting: boolean;
  /** 手动压缩进行中（按钮自己的 pending 态，不与 contextCompacting 混用）。 */
  compacting: boolean;
  /** 排队/重试可见状态（SSE `capacity` 事件驱动）。 */
  capacity: CapacityState;
  /**
   * 本轮失败/排队后待回填的输入草稿。
   * 现状是失败后正文只剩错误气泡、用户要重新打字 —— 这里把问题与待发附件送回输入框。
   */
  draftRestore: DraftRestore | null;

  loadConversations: () => Promise<void>;
  /** 往下滚到底时续一页更早的会话（append，已加载的不重复）。 */
  loadMoreConversations: () => Promise<void>;
  loadDatasources: () => Promise<void>;
  loadAuthorizedSites: (workspaceId: number) => Promise<void>;
  setSelectedSiteCode: (code: string) => void;
  loadLLMModels: () => Promise<void>;
  loadSystemConfig: () => Promise<void>;
  loadWorkspaces: () => Promise<void>;
  loadWorkspaceConfig: (workspaceId: number) => Promise<void>;
  loadExecutionLayer: (workspaceId: number) => Promise<void>;
  loadAsBots: (workspaceId: number) => Promise<void>;
  setSelectedAsBotKey: (key: string | null) => void;
  setSelectedModelRef: (ref: string | null) => void;
  setSelectedDsId: (id: number) => void;
  setSelectedModelId: (id: number | null) => void;
  setPipelineMode: (mode: 'agent' | null) => void;
  setRetrievalStrategy: (strategy: string) => void;
  setSelectedWorkspaceId: (id: number) => void;
  loadMcpTools: () => Promise<void>;
  /**
   * 建会话（首条消息发送时调用）。
   * `title` 用首条提问截断，随创建请求一起落库：不传时服务端回落“新对话”，
   * 要等整轮结束随 messages 一起改——那段时间列表只能显示“新对话”。
   */
  createConversation: (title?: string) => Promise<number>;
  startNewConversation: () => void;
  switchConversation: (convId: number) => Promise<void>;
  /** 往前翻一页更早的消息（prepend），并同步后移写回窗口起点。 */
  loadEarlierMessages: () => Promise<void>;
  deleteConversation: (convId: number) => Promise<void>;
  /** 批量删除会话：返回逐条结果，失败原因必须让调用方看得见（不静默丢）。 */
  deleteConversations: (convIds: number[]) => Promise<BatchDeleteResult>;
  renameConversation: (convId: number, title: string) => Promise<void>;
  sendMessage: (question: string, mcpTools?: string[], attachments?: PendingAttachment[],
                opts?: { forceAgent?: boolean; skills?: string[]; scenes?: string[]; command?: string;
                         /** `/` 点名的可协调智能体 key（服务端按生效集复验，越界 403） */
                         agents?: string[];
                         cloudFiles?: CloudFileRef[];
                         /** Studio `@` 指定的目标资源；服务端按可见性复验并取权威 name */
                         studioTargets?: { kind: string; id: string | number; name: string }[];
                         /**
                          * **系统事件**（不是用户输入）：审批结果这类系统产生的内容走这里 ——
                          * 不建用户气泡、不占「用户问题」槽位，服务端把它注入回合提示词的
                          * 「系统事件」段。`systemNote` 是给人看的那条系统提示（落库 + 渲染）。
                          */
                         systemEvent?: string; systemNote?: string;
                         /**
                          * 续跑上一张卡（撞时长上限后点「继续」）：**不建新行**，本轮输出
                          * 直接续写进最后那条 assistant 消息（同一张执行过程卡）。
                          * 必须与 `systemEvent` 同用：给模型的“别重跑”指令不是用户说的话。
                          */
                         resumeAssistant?: boolean }) => Promise<void>;
  cancelMessage: () => void;
  /** 拉本会话最近一次上下文占用（切换/新建会话与回合结束后重拉）。 */
  loadContextUsage: (conversationId: number | null) => Promise<void>;
  /** 手动压缩上下文；失败显式抛错（由调用方 toast），不返回“假成功”。 */
  compactContext: () => Promise<CompactResult | null>;
  /** 回填输入框后清空草稿（一次性消费，避免下次失败时重复回填旧问题）。 */
  consumeDraftRestore: () => DraftRestore | null;
  /**
   * 重试本轮：先摘掉待重试的那一轮（用户气泡 + 它的错误回复）再原样重发。
   *
   * 为什么要先摘：`sendMessage` 会自己追加一条用户气泡，并把它之前的内容当 history 带走。
   * 不摘就直接重发，记录里会出现两条一模一样的提问（看上去像发了两次），history 里还夹着
   * 那条失败轮次。附件取失败时递回的草稿（与输入框回填同源），无草稿则只重试正文。
   */
  retryLastTurn: () => Promise<void>;
  /**
   * 继续被时长上限中止的那一轮：把「继续」作为新一轮普通消息发出。
   *
   * 不复用 `retryLastTurn`：重试是摘掉原轮次从头再跑（已发的几十次取数重来一遍）；
   * 续跑要保留原轮次的半段正文（它已在 history 里）。技能/场景/指令/Studio 目标随原轮次带上。
   */
  continueLastTurn: () => Promise<void>;
  /** 关掉错误卡（选择不继续）：只隐卡片，正文与中断事实保留。 */
  dismissTurnError: (idx: number) => void;
  waitForExecutionRelease: (conversationId: number) => Promise<void>;
  /** ask_user 选项卡作答：经 `/chat/ask/{id}/respond` 把作答交回**仍在挂起的那次工具调用**（本轮不中断）。 */
  respondToAsk: (requestId: string, response: string, answers?: string[]) => Promise<void>;
  /** 放弃本次提问：告知服务端“用户取消了”（卡片不会停在“等人作答”），并清卡。 */
  cancelAsk: (requestId: string) => Promise<void>;
  /**
   * SQL 审批卡决定：调**专用 REST**（不走 SSE）。服务端能唤醒本轮挂起的 execute_sql
   * （`resumed=true`）时，结果直接回到本轮推理，不再新开一轮；唤不醒（已超时/回合已结束）
   * 才把服务端生成的回灌文案作为**系统事件**上送（不占「用户问题」槽位、不渲染成用户气泡）。
   *
   * `digest` 必须是审批卡上**实际预览到的那一条**的指纹：服务端据此防“看完预览后 SQL 被换掉”。
   * 失败（digest 不一致 / 复验不过 / 已处理）显式报错且**不清卡**，用户可改选或重试。
   */
  decideSqlApproval: (approvalId: number, decision: 'approve' | 'reject', digest: string) => Promise<void>;
  updateMessageFeedback: (idx: number, feedback: 'up' | 'down' | undefined, expectedTable?: string, messageUuid?: string) => void;
  /**
   * 写回某条回答的文档并持久化（「转文档编辑」的自动保存走这里）。
   * 返回是否真的落库：面板要据此显示「已保存 / 保存失败」，不能默默假装成功。
   */
  saveMessageDoc: (idx: number, doc: ChatDoc) => Promise<boolean>;
  /** 写报告草稿（存草稿 / 改稿 / 回填归档回执），落库口径与 saveMessageDoc 一致 */
  saveMessageReportDraft: (idx: number, draft: ChatReportDraft) => Promise<boolean>;
  setViewMode: (idx: number, mode: 'chart' | 'table' | 'sql' | 'profile') => void;
  /**
   * 建议卡上的「完整评估」：由人显式发起，经语义层重新取数并完整判定。
   * turn 模式拿不出完整结论时不自动补这一枪（那会拖慢首答还没人说清），
   * 但必须留下这个入口，否则 partial 就是一句无法行动的公告。
   */
  evaluateTurnDecision: (idx: number, treeKey: string) => Promise<void>;
  analyzeData: (msgIdx: number, question: string) => Promise<void>;
  predictData: (msgIdx: number, question: string) => Promise<void>;
  clear: () => Promise<boolean>;
  /** 删除某一轮（用户提问 + 其回答）；返回是否已落库。 */
  deleteTurn: (idx: number) => Promise<boolean>;
}

// ── 执行层统计展示辅助 ────────────────────────────────────────────
// 有序时间线(process)、排队/重试(capacity)与入库投影的解析已收进 `@/lib/chatStream`：
// 工作空间 Chat 与侧边 AS-BOT 面板共用同一份，两侧不得再各写一套。

/**
 * 执行层统计是否有可展示内容。
 *
 * 必须显式转布尔：`stats && (a || b || c) && <div/>` 在三项全 0 时整表达式求值为
 * 数字 0，React 会把它当文本渲染到气泡上方（前置意图层直答回合就是全 0）。
 */
export function hasModelStats(stats?: {
  num_turns?: number; tool_call_count?: number; duration_ms?: number;
} | null): boolean {
  if (!stats) return false;
  return (Number(stats.num_turns) || 0) + (Number(stats.tool_call_count) || 0)
    + (Number(stats.duration_ms) || 0) > 0;
}

/**
 * SQL 审批结果回灌的**系统提示**（给人看的那一条）。
 *
 * 审批结果是系统产生的内容、不是用户说的话：这里只给可读摘要（拒绝 / 行数 / 结果文件 /
 * 落盘失败原因），给模型的完整事件正文是服务端返回的 `followup`，走请求体 `system_event`。
 * 结果文件写不进去时**必须显式说**（服务端已把原因带回来），不能只显示“已执行”。
 */
export function approvalSystemNote(data: any): string {
  const status = String(data?.status || '');
  if (status === 'rejected') return i18n.t('chat:sqlApproval.systemNote.rejected');
  const parts = [i18n.t('chat:sqlApproval.systemNote.executed', {
    rows: Number(data?.row_count || 0),
  })];
  if (data?.result_file) {
    parts.push(i18n.t('chat:sqlApproval.systemNote.file', { file: String(data.result_file) }));
  }
  if (data?.result_file_error) {
    parts.push(i18n.t('chat:sqlApproval.systemNote.fileError', {
      reason: String(data.result_file_error),
    }));
  }
  return parts.join(' · ');
}

/** 长会话详情页首屏只读最近这么多条（更早的按需“加载更早消息”）。 */
export const MSG_PAGE_SIZE = 60;

/**
 * 会话历史列表每页条数：首屏只取最近 20 条，往下滚到底再续一页。
 *
 * 为什么不让服务端一次给全量：会话越积越多，一次拉几百行既慢又会把侧栏撑成一条长纸；
 * 旧口径服务端还写死 `LIMIT 50`——第 51 条往后的历史永远看不到（用户以为被删了）。
 */
export const CONV_PAGE_SIZE = 20;

/**
 * 会话历史的作用域参数：问数与 Studio 的历史分开看（各自只列自己的）。
 *
 * - Studio（额外授权模式）：只列当前那个额外授权 AS-BOT 的会话（既有 `as_bot_key` 精确过滤）。
 * - 问数：排除 Studio 表面（`chat_surface='studio'`）的 AS-BOT 会话，key 清单由服务端解析
 *   （前端不猜：asBots 清单与列表首屏是并发加载的，传 key 会先把 Studio 会话画进问数历史再抽走）。
 *   未绑定 as_bot_key 的老会话留在问数侧，不会因换过角色而凭空消失。
 *
 * 「现在是不是 Studio」只读 chatModeStore（Chat 页是唯一判定处），这里不重算。
 */
function convScopeParams(): Record<string, unknown> {
  const { studioMode, asBotKey } = useChatModeStore.getState();
  return studioMode && asBotKey ? { as_bot_key: asBotKey } : { exclude_studio_surface: true };
}

/** 服务端分页信封（`GET /chat/conversations?limit=…`）；不传 limit 时服务端回裸数组。 */
interface ConvPage {
  items: Conversation[];
  total: number;
  nextOffset: number;
  hasMore: boolean;
}

/**
 * 解析会话列表响应：信封（分页）与裸数组（旧口径）都认。
 *
 * 格式不对直接抛：拿不到 items 就把空数组当“没有会话”会让用户以为历史丢了。
 * `has_more` 只认服务端给的布尔，缺失才按 offset 推——不替服务端猜还有没有下一页。
 */
function parseConvPage(data: any, offset: number): ConvPage {
  if (Array.isArray(data)) {
    return { items: data, total: data.length, nextOffset: offset + data.length, hasMore: false };
  }
  const items = Array.isArray(data?.items) ? data.items : null;
  if (!items) throw new Error(i18n.t('chat:store.convListBadFormat'));
  const nextOffset = offset + items.length;
  const total = Number.isFinite(Number(data.total)) ? Number(data.total) : items.length;
  return {
    items,
    total,
    nextOffset,
    hasMore: typeof data.has_more === 'boolean' ? data.has_more : nextOffset < total,
  };
}

/**
 * 会话回放：把已落的决策建议挂到对应助手消息上（按 message_uuid 对齐）。
 *
 * 为何要单独拉一次：建议不回存会话 JSON（否则同一份结论会在会话正文与
 * 实例表各存一份，一边改了另一边就是双口径）；服务端也不重算（重算=逐回合
 * 重新取数，而且口径可能已被人改过，得到的不是“当时那条建议”）。
 *
 * 拉不到就当没有：未授 decision:read 时这里本来就该 403，而“看不到建议”
 * 正是权限给出的答案（侧栏入口也同步不在），不能为了这个弹错打断开会话。
 */
async function attachDecisionAdvice(convId: number, msgs: ChatMessage[]): Promise<ChatMessage[]> {
  const uuids = msgs.filter(m => m.role === 'assistant' && m.message_uuid).map(m => m.message_uuid!);
  if (!convId || !uuids.length) return msgs;
  try {
    const { data } = await decisionsApi.turnAdvice(Number(convId), uuids);
    const advice = (data && data.advice) || {};
    if (!Object.keys(advice).length) return msgs;
    return msgs.map(m => {
      const rows = m.role === 'assistant' && m.message_uuid ? advice[m.message_uuid] : undefined;
      if (!rows || !rows.length) return m;
      const payload: DecisionAdvicePayload = { items: rows.map(runToOutcome), skipped_reason: '' };
      return { ...m, decision_advice: payload };
    });
  } catch (e) {
    console.debug('[decision] advice replay unavailable (no permission or no instance)', e);
    return msgs;
  }
}

export async function saveMessages(
  convId: number, messages: ChatMessage[], title?: string, baseSeq?: number,
): Promise<boolean> {
  const slimMessages = projectMessagesForPersist(messages);
  const payload: any = { messages: slimMessages };
  if (title) payload.title = title;
  // 窗口起点：不传就是“整份历史”旧口径。分页加载后本地数组并不完整，
  // 必须告诉服务端从哪个 seq 开始，否则服务端会把更早的消息删掉。
  const base = Math.max(0, Math.floor(baseSeq ?? useChatStore.getState().messageBaseSeq ?? 0));
  if (base > 0) payload.message_base_seq = base;
  try {
    await client.put(`/chat/conversations/${convId}`, payload);
    return true;
  } catch (e: any) {
    const detail = String(e?.response?.data?.detail || '');
    // 后端 422 detail 的固定前缀是服务端契约文案（功能性匹配，不随界面语言变）
    if (e?.response?.status === 422 && detail.includes('\u4f1a\u8bdd\u5386\u53f2\u5df2\u53d8\u5316')) {
      // 本地窗口与服务端对不上（例如别处刚清空）：重拉会话，不拿旧窗口继续写
      console.warn('Conversation window stale, reloading:', detail);
      await useChatStore.getState().switchConversation(convId);
      toast.error(i18n.t('chat:store.historyChanged'));
      return false;
    }
    console.error('Failed to save conversation:', e);
    toast.error(i18n.t('chat:store.saveFailed'));
    return false;
  }
}

// 标题派生与截断已收进 `@/lib/chatStream`（两个入口同一口径），这里只做再导出：
// 既有 import 路径（`from '../stores/chatStore'`）保持不变。
export { deriveTitle, clipConversationTitle };

let chatContextVersion = 0;
let conversationListVersion = 0;

// 空会话回滚前的执行权释放等待上限（清理是后台动作，不值得像"续聊"那样等 120s）
const EMPTY_CONV_RELEASE_TIMEOUT_MS = 20000;

/** 有界轮询会话执行权是否已释放；查不到状态按"未确认"处理（不假装可以安全删除）。 */
async function waitForEmptyConvRelease(conversationId: number): Promise<boolean> {
  const deadline = Date.now() + EMPTY_CONV_RELEASE_TIMEOUT_MS;
  while (Date.now() < deadline) {
    try {
      const { data } = await client.get('/pipeline/send/status', {
        params: { conversation_id: conversationId },
      });
      if (!data?.busy) return true;
    } catch {
      return false;
    }
    await new Promise(r => setTimeout(r, STOP_POLL_INTERVAL_MS));
  }
  return false;
}
export const useChatStore = create<ChatState>((set, get) => ({
  reset: () => { ++chatContextVersion; ++conversationListVersion; get().abortController?.abort(); set(useChatStore.getInitialState()); },
  conversationError: null,
  conversations: [],
  convTotal: 0,
  convHasMore: false,
  convNextOffset: 0,
  loadingMoreConversations: false,
  currentConvId: null,
  messages: [],
  messageBaseSeq: 0,
  messageTotal: 0,
  hasMoreEarlier: false,
  loadingEarlier: false,
  loading: false,
  loadingStep: '',
  abortController: null,
  stopping: false,
  selectedDsId: 0,
  datasources: [],
  authorizedSites: [],
  sitesLoaded: false,
  siteError: '',
  selectedSiteCode: '',
  selectedModelId: null,
  llmModels: [],
  pipelineMode: 'agent',
  retrievalStrategy: 'hybrid',
  mcpServers: [],

  contextUsage: null,
  contextCompacting: false,
  compacting: false,
  capacity: IDLE_CAPACITY,
  draftRestore: null,

  // Workspace state
  selectedWorkspaceId: 0,
  workspaces: [],
  workspaceConfig: {},
  executionLayer: null,
  selectedModelRef: null,
  asBots: [],
  selectedAsBotKey: null,
  asBotsLoaded: false,
  capabilities: null,
  executorSessionId: null,

  loadMcpTools: async () => {
    const context = chatContextVersion;
    try {
      const { data } = await client.get('/chat/mcp-tools');
      if (context !== chatContextVersion) return;
      set({ mcpServers: data.servers || [] });
    } catch {
      // silently fail - MCP is optional
    }
  },

  loadWorkspaces: async () => {
    const context = chatContextVersion;
    try {
      const { data } = await client.get('/workspaces');
      if (context !== chatContextVersion) return;
      set({ workspaces: data || [] });
      // Auto-select default workspace
      if (data.length > 0 && !get().selectedWorkspaceId) {
        const defaultWs = data.find((w: any) => w.is_default) || data[0];
        set({ selectedWorkspaceId: defaultWs.id });
      }
    } catch {
      // silently fail - workspaces are optional
    }
  },

  setSelectedWorkspaceId: (id: number) => {
    ++chatContextVersion; ++conversationListVersion;
    get().abortController?.abort();
    set({ selectedWorkspaceId: id, currentConvId: null, messages: [], conversations: [], conversationError: null, executorSessionId: null,
      convTotal: 0, convHasMore: false, convNextOffset: 0, loadingMoreConversations: false,
      workspaceConfig: {}, executionLayer: null, asBots: [], selectedAsBotKey: null, selectedModelRef: null,
      capabilities: null, loading: false, abortController: null,
      contextUsage: null, contextCompacting: false, capacity: IDLE_CAPACITY });
  },

  loadWorkspaceConfig: async (workspaceId: number) => {
    const context = chatContextVersion;
    try {
      const { data } = await client.get(`/workspaces/${workspaceId}`);
      if (context !== chatContextVersion || workspaceId !== get().selectedWorkspaceId) return;
      const config = data?.config || {};
      set({ workspaceConfig: config });
      // 全面转向 Qoder 执行层:锁定 agent 模式,忽略旧 allowed_pipeline_modes
      set({ pipelineMode: 'agent' });
    } catch {
      if (context !== chatContextVersion || workspaceId !== get().selectedWorkspaceId) return;
      set({ workspaceConfig: {} });
      toast.error(i18n.t('chat:store.wsConfigFailed'));
    }
  },

  loadExecutionLayer: async (workspaceId: number) => {
    const context = chatContextVersion;
    // 工作空间生效的执行层,含模型候选
    try {
      const { data } = await client.get(`/admin/execution-layers/workspaces/${workspaceId}/execution-layer`);
      if (context !== chatContextVersion || workspaceId !== get().selectedWorkspaceId) return;
      set({ executionLayer: data, selectedModelRef: null, executorSessionId: null });
    } catch {
      if (context !== chatContextVersion || workspaceId !== get().selectedWorkspaceId) return;
      set({ executionLayer: null, selectedModelRef: null, executorSessionId: null });
      toast.error(i18n.t('chat:store.wsModelConfigFailed'));
    }
  },

  setSelectedModelRef: (ref) => set({ selectedModelRef: ref }),

  loadAsBots: async (workspaceId: number) => {
    const context = chatContextVersion;
    // Chat 端可选 AS-BOT 清单(按 工作空间+当前用户角色 解析,与后端 resolve_as_bots 口径一致)
    try {
      const { data } = await client.get('/chat/as-bots', { params: { workspace_id: workspaceId } });
      const list: ChatAsBot[] = Array.isArray(data) ? data : [];
      const usable = list.filter(w => w.available !== false);
      // 默认选中**必须**同时满足两条：来自角色绑定（不是额外授权）+ 不是 Studio 表面。
      // 少第一条 = 用户什么都没做就拿到系统能力（权限放大，后端默认解析同样不读授权表）；
      // 少第二条 = 历史缺陷：新域助手只要走额外授权就被当成 Studio，错穿暗色外壳。
      const roleBound = usable.filter(w => (w.grant_source || 'role') === 'role'
        && isStudioSurface(w) === false);
      const def = roleBound.find((w) => w.is_default) || roleBound[0] || null;
      // 默认选中 is_default(或首个);selectedModelRef 置空→发送时派生为该 AS-BOT 首个模型
      if (context !== chatContextVersion || get().selectedWorkspaceId !== workspaceId) return;
      set({ asBots: list, selectedAsBotKey: get().currentConvId ? get().selectedAsBotKey : def?.as_bot_key ?? null, selectedModelRef: null, asBotsLoaded: true });
    } catch {
      if (context !== chatContextVersion || get().selectedWorkspaceId !== workspaceId) return;
      // 失败也算“已定形”：按无 AS-BOT 的兜底分支渲染，不保留一个永远转圈的空位
      set({ asBots: [], asBotsLoaded: true });
      toast.error(i18n.t('chat:store.asBotPermsFailed'));
    }
  },

  setSelectedAsBotKey: (key) => {
    const { currentConvId, selectedAsBotKey, abortController } = get();
    if (key === selectedAsBotKey) return;            // 未变化: Radix 不会触发, 双保险
    abortController?.abort();
    // 打开的历史会话尚未绑定 AS-BOT(selectedAsBotKey 为空): 本次选择视为"绑定/继续该会话",
    // 保留已加载的消息, 不新开会话(修复: 点开历史→选 AS-BOT 消息被清空)。
    if (currentConvId != null && !selectedAsBotKey) {
      set({ selectedAsBotKey: key, selectedModelRef: null, capabilities: null,
        abortController: null, loading: false });
      return;
    }
    // 其余情况(新会话空选 / 从已绑定 AS-BOT 切到不同 AS-BOT): 会话与 AS-BOT 一一绑定,
    // 切换即开启新会话, 清空上下文与 resume 会话。
    set({ selectedAsBotKey: key, selectedModelRef: null, currentConvId: null, messages: [],
      executorSessionId: null, capabilities: null, loading: false, abortController: null });
  },

  loadConversations: async () => {
    const workspaceId = get().selectedWorkspaceId;
    if (!workspaceId) return;
    const version = ++conversationListVersion;
    const context = chatContextVersion;
    // 首屏只取最近 CONV_PAGE_SIZE 条；更早的靠 loadMoreConversations 往下滚。
    // 重新拉首屏时把在途的续载作废（version 不匹配）并复位分页游标，否则两路响应会互相覆盖。
    set({ conversationError: null, convHasMore: false, convNextOffset: 0, loadingMoreConversations: false });
    try {
      const { data } = await client.get('/chat/conversations', {
        params: { workspace_id: workspaceId, ...convScopeParams(), limit: CONV_PAGE_SIZE, offset: 0 },
      });
      if (version !== conversationListVersion || context !== chatContextVersion) return;
      const page = parseConvPage(data, 0);
      set({ conversations: page.items, convTotal: page.total, convHasMore: page.hasMore,
        convNextOffset: page.nextOffset });
    } catch {
      if (version === conversationListVersion && context === chatContextVersion) set({ conversationError: i18n.t('chat:store.convListFailed') });
    }
  },

  loadMoreConversations: async () => {
    const { selectedWorkspaceId: workspaceId, convHasMore, convNextOffset, loadingMoreConversations } = get();
    if (!workspaceId || !convHasMore || loadingMoreConversations) return;
    const version = conversationListVersion;
    const context = chatContextVersion;
    set({ loadingMoreConversations: true });
    try {
      const { data } = await client.get('/chat/conversations', {
        params: { workspace_id: workspaceId, ...convScopeParams(), limit: CONV_PAGE_SIZE, offset: convNextOffset },
      });
      if (version !== conversationListVersion || context !== chatContextVersion) return;
      const page = parseConvPage(data, convNextOffset);
      set(state => {
        // 翻页期间若有新会话插到最前（或本地删过行），服务端偏移与本地数组会差一两位：
        // 按 id 去重保证不重行；游标只跟服务端给的下一页走，不拿本地长度猜（会漏行）。
        const seen = new Set(state.conversations.map(c => c.id));
        const appended = page.items.filter(c => !seen.has(c.id));
        return {
          conversations: [...state.conversations, ...appended],
          convTotal: page.total,
          convHasMore: page.hasMore,
          convNextOffset: page.nextOffset,
          loadingMoreConversations: false,
        };
      });
    } catch {
      if (version === conversationListVersion && context === chatContextVersion) {
        set({ loadingMoreConversations: false, conversationError: i18n.t('chat:store.convMoreFailed') });
      }
    }
  },

  loadDatasources: async () => {
    const context = chatContextVersion;
    try {
      // 纯角色裁决: 选择器只列当前用户角色授权的数据源(空授权→空列表)。
      const { data } = await client.get('/datasources/authorized');
      if (context !== chatContextVersion) return;
      set({ datasources: data });
      // Auto-select default datasource
      if (data.length > 0 && !get().selectedDsId) {
        const defaultDs = data.find((d: any) => d.is_default) || data[0];
        set({ selectedDsId: defaultDs.id });
      }
    } catch {}
  },

  setSelectedDsId: (id) => set({ selectedDsId: id }),

  /**
   * 可查站点候选（聊天站点选择器）。空清单 = 该角色没有站点化数据源（如只接
   * 平台库），此时不渲染站点选择器，而不是摆一个选不出东西的死开关。
   * 加载失败显式记错并保留重试（不静默当成“无站点”）。
   */
  loadAuthorizedSites: async (workspaceId) => {
    const context = chatContextVersion;
    set({ siteError: '' });
    try {
      const sites = await listAuthorizedSites(workspaceId);
      if (context !== chatContextVersion) return;
      set({ authorizedSites: sites, sitesLoaded: true });
      const cur = get().selectedSiteCode;
      if (cur && sites.some((s) => s.site_code === cur)) return;
      // 默认站点：唯一具体站点直接选中；多站取聚合态「全部站点」（可用时）；否则清单首个
      const concrete = sites.filter((s) => !s.is_aggregate);
      const aggregate = sites.find((s) => s.is_aggregate);
      const fallback = concrete.length === 1 ? concrete[0].site_code
        : (aggregate ? aggregate.site_code : (concrete[0]?.site_code || ''));
      set({ selectedSiteCode: fallback });
    } catch (e: any) {
      if (context !== chatContextVersion) return;
      set({ authorizedSites: [], sitesLoaded: true, siteError: e?.response?.data?.detail || i18n.t('chat:store.sitesFailed') });
    }
  },

  setSelectedSiteCode: (code) => {
    set({ selectedSiteCode: code });
    // 站点是会话属性：已落库的会话同步持久化，重进/切回不丢选择
    const convId = get().currentConvId;
    if (convId) {
      client.put(`/chat/conversations/${convId}`, { site_code: code }).catch(() => {
        toast.error(i18n.t('chat:store.siteSaveFailed'));
      });
    }
  },

  loadLLMModels: async () => {
    const context = chatContextVersion;
    try {
      const { data } = await client.get('/model-config/llm');
      if (context !== chatContextVersion) return;
      set({ llmModels: data });
      // Auto-select default model
      if (data.length > 0 && !get().selectedModelId) {
        const defaultModel = data.find((m: any) => m.is_default) || data[0];
        set({ selectedModelId: defaultModel.id });
      }
    } catch {}
  },

  loadSystemConfig: async () => {
    const context = chatContextVersion;
    try {
      const { data } = await client.get('/model-config/system');
      if (context !== chatContextVersion) return;
      if (data?.retrieval_strategy) {
        set({ retrievalStrategy: data.retrieval_strategy });
      }
    } catch {}
  },

  setSelectedModelId: (id) => set({ selectedModelId: id }),
  setPipelineMode: (mode) => set({ pipelineMode: mode }),
  setRetrievalStrategy: (strategy) => set({ retrievalStrategy: strategy }),

  createConversation: async (title?: string) => {
    const origin = get();
    const workspaceId = get().selectedWorkspaceId;
    const siteCode = get().selectedSiteCode;
    // 选定站点后不再带 datasource_id：否则会话行会同时持久化一个自动选中的默认源，
    // 与站点冲突时会把 A 站数据当 B 站答案（服务端也会重算，不依赖前端正确）。
    const dsId = siteCode ? 0 : get().selectedDsId;
    const { data } = await client.post('/chat/conversations', {
      datasource_id: dsId,
      workspace_id: workspaceId,
      site_code: siteCode,
      // 会话归属的 AS-BOT 必须随建会话上送：后端按它在角色绑定/额外授权里 fail-closed 收窄
      // （不传 = 按角色取默认问数 bot 落库）。漏传会让 Studio 首条消息必炸：会话行落成问数 bot，
      // 紧接着 send 上送当前选中的 Studio key，validate_conversation 判不一致 → 409
      // 「切换 AS-BOT 需要新建会话」。取值与 sendMessage 上送的同一份 selectedAsBotKey。
      as_bot_key: origin.selectedAsBotKey || '',
      // 首条提问当初始标题：建会话与首轮结束之间的列表现刻显示真实标题
      // （旧形态一直写死“新对话”，看起来像“记录没建/新会话没进去”）。
      ...(title ? { title } : {}),
    });
    if (get().selectedWorkspaceId !== origin.selectedWorkspaceId ||
        get().selectedAsBotKey !== origin.selectedAsBotKey || get().messages !== origin.messages ||
        get().abortController !== origin.abortController) {
      throw new Error(i18n.t('chat:store.contextChanged'));
    }
    const conv: Conversation = {
      id: data.id,
      title: data.title,
      datasource_id: data.datasource_id || dsId,
      workspace_id: data.workspace_id || workspaceId,
      site_code: data.site_code || siteCode,
      created_at: data.created_at,
      updated_at: data.created_at,
    };
    set(state => ({
      conversations: [conv, ...state.conversations],
      // 新会话插到最前：服务端集合整体后移一位，续载游标不动（下一页可能重一条，靠 id 去重）；
      // 总数跟着 +1，否则“已加载 / 共 N 条”会少报。
      convTotal: state.convTotal + 1,
      currentConvId: conv.id, messages: [], executorSessionId: null, capabilities: null,
    }));
    return data.id;
  },

  // “新建对话”不预先落库：仅重置为未保存的新会话（currentConvId=null），
  // 首条消息发送时由 sendMessage 懒创建，避免点击/放弃留下空“新对话”。
  startNewConversation: () => {
    get().abortController?.abort();
    set({ currentConvId: null, messages: [], executorSessionId: null, capabilities: null,
      loading: false, loadingStep: '', abortController: null,
      messageBaseSeq: 0, messageTotal: 0, hasMoreEarlier: false, loadingEarlier: false,
      // 新会话 = 零上下文：进度条必须跟着归零（不能拿上一个会话的占用冒充本会话）
      contextUsage: null, contextCompacting: false, capacity: IDLE_CAPACITY });
  },

  switchConversation: async (convId) => {
    get().abortController?.abort();
    const switching = new AbortController();
    set({ abortController: switching, loading: false, loadingStep: '' });
    try {
      const { data } = await client.get(`/chat/conversations/${convId}`,
        { params: { msg_limit: MSG_PAGE_SIZE } });
      if (get().abortController !== switching) return;
      const msgs = await attachDecisionAdvice(convId, Array.isArray(data.messages) ? data.messages : []);
      // 历史会话里的选项卡/审批卡属于已断掉的上一回合：归位成 expired，不留“正在等你作答”的假卡
      const staleFree = demoteStaleInteractions(msgs);
      // 会话未绑定 AS-BOT(早期数据/创建时未带)时, 默认展示当前工作空间首个可用 AS-BOT, 而非空"选择 AS-BOT"。
      // 全局会话(ws=0, 面板等全局入口所建)跨工作空间互见: 允许用当前工作空间清单兜底; 跨工作空间交由工作空间切换重载处理。
      const sameWs = !data.workspace_id || data.workspace_id === get().selectedWorkspaceId;
      const usable = sameWs ? (get().asBots || []).filter((w) => w.available !== false) : [];
      // 兜底默认 bot 与 loadAsBots 完全同口径（角色绑定 ∩ 非 Studio 表面）：两条路一旦
      // 分叉，"刷新后是 A、点进历史会话变 B"就成了常态，用户以为权限会随界面漂移。
      const roleBound = usable.filter((w) => (w.grant_source || 'role') === 'role'
        && isStudioSurface(w) === false);
      const defaultAsBot = roleBound.find((w) => w.is_default)?.as_bot_key || roleBound[0]?.as_bot_key || null;
      set({
        currentConvId: convId,
        messages: staleFree,
        // 分页窗口：首屏只拿最近 MSG_PAGE_SIZE 条，写回起点与“还有更早”跟着走
        messageBaseSeq: Number.isFinite(data.oldest_seq) ? data.oldest_seq : 0,
        messageTotal: Number.isFinite(data.message_total) ? data.message_total : msgs.length,
        hasMoreEarlier: !!data.has_more_earlier,
        loadingEarlier: false,
        abortController: null,
        // 上下文占用属于“当前会话”视图：先清空，由页面据 currentConvId 重拉
        contextUsage: null, contextCompacting: false, capacity: IDLE_CAPACITY,
        // 恢复持久化的执行层会话 ID,重新打开对话即可 resume qoder 会话
        executorSessionId: null,
        // 全局会话不改变当前工作空间上下文（仅归属标记为 ws=0）
        selectedWorkspaceId: data.workspace_id || get().selectedWorkspaceId,
        selectedAsBotKey: data.as_bot_key || defaultAsBot,
        capabilities: null,
        selectedDsId: data.datasource_id || 0,
        // 会话站点回填：持久化行没有站点时保留当前选择（新会话未落库的常见情形）
        selectedSiteCode: data.site_code || get().selectedSiteCode,
      });
    } catch (e) {
      if (get().abortController !== switching) return;
      set({ abortController: null });
      console.error('Failed to load conversation:', e);
      toast.error(i18n.t('chat:store.switchFailed'));
    }
  },

  /**
   * 往前翻一页更早的消息（prepend）。
   *
   * 游标只用服务端给的 oldest_seq，不拿本地数组长度猜（本地可能删过回合，两者会差）。
   * 翻完同步后移写回起点：否则下一次 saveMessages 会拿着旧窗口起点 + 变长的数组
   * 去 diff，把刚拉到的旧消息当成“新增”插到错误位置。
   */
  loadEarlierMessages: async () => {
    const currentConvId = get().currentConvId;
    const oldestSeq = get().messageBaseSeq;
    if (!currentConvId || get().loadingEarlier) return;
    if (oldestSeq <= 0) { set({ hasMoreEarlier: false }); return; }
    set({ loadingEarlier: true });
    try {
      const { data } = await client.get(`/chat/conversations/${currentConvId}`, {
        params: { msg_limit: MSG_PAGE_SIZE, before_seq: oldestSeq },
      });
      const older = demoteStaleInteractions(await attachDecisionAdvice(currentConvId,
        Array.isArray(data.messages) ? data.messages : []));
      const state = get();
      if (state.currentConvId !== currentConvId) { set({ loadingEarlier: false }); return; }
      set({
        messages: [...older, ...state.messages],
        messageBaseSeq: Number.isFinite(data.oldest_seq) ? data.oldest_seq : oldestSeq,
        messageTotal: Number.isFinite(data.message_total) ? data.message_total : state.messageTotal,
        hasMoreEarlier: !!data.has_more_earlier,
        loadingEarlier: false,
      });
    } catch (e: any) {
      set({ loadingEarlier: false });
      const detail = e?.response?.data?.detail;
      toast.error(typeof detail === 'string' ? detail : i18n.t('chat:store.earlierFailed'));
    }
  },

  deleteConversation: async (convId) => {
    try {
      await client.delete(`/chat/conversations/${convId}`);
      set(state => {
        const conversations = state.conversations.filter(c => c.id !== convId);
        const isCurrent = state.currentConvId === convId;
        return {
          conversations,
          convTotal: Math.max(conversations.length, state.convTotal - 1),
          currentConvId: isCurrent ? null : state.currentConvId,
          messages: isCurrent ? [] : state.messages,
          executorSessionId: isCurrent ? null : state.executorSessionId,
        };
      });
    } catch (e: any) {
      const detail = e.response?.data?.detail;
      toast.error(typeof detail === 'string' ? detail : i18n.t('chat:store.deleteFailed'));
    }
  },

  deleteConversations: async (convIds) => {
    const ids = Array.from(new Set(convIds.filter(id => Number.isFinite(id) && id > 0)))
    if (!ids.length) return { deleted: [], failed: [] }
    try {
      const { data } = await client.post('/chat/conversations/batch-delete', { conversation_ids: ids })
      const deleted: number[] = data?.deleted || []
      const failed: ConversationDeleteFailure[] = data?.failed || []
      if (deleted.length) {
        set(state => {
          // 当前会话在删除名单里：回到“未保存的新会话”，与单条删除同一语义
          const currentGone = state.currentConvId != null && deleted.includes(state.currentConvId)
          const remaining = state.conversations.filter(c => !deleted.includes(c.id))
          return {
            conversations: remaining,
            convTotal: Math.max(remaining.length, state.convTotal - deleted.length),
            ...(currentGone
              ? { currentConvId: null, messages: [], executorSessionId: null, capabilities: null }
              : {}),
          }
        })
      }
      return { deleted, failed }
    } catch (e: any) {
      const detail = e?.response?.data?.detail
      // 整批被拒（超限/身份异常/网络）= 一条都没删，全部记为失败，不得报成功
      return {
        deleted: [],
        failed: ids.map(id => ({
          id, title: '',
          reason: typeof detail === 'string' ? detail : i18n.t('chat:store.batchDeleteFailed'),
        })),
      }
    }
  },

  renameConversation: async (convId, title) => {
    try {
      await client.put(`/chat/conversations/${convId}`, { title });
      set(state => ({
        conversations: state.conversations.map(c =>
          c.id === convId ? { ...c, title } : c
        ),
      }));
    } catch {}
  },

  sendMessage: async (question, mcpTools, attachments, opts) => {
    const state = get();
    if (state.loading) return;
    if (state.stopping) {
      toast.error(i18n.t('chat:store.stoppingWait'));
      return;
    }
    // 系统事件回合（审批结果回灌等）：**没有用户问题**，不建用户气泡、不占「用户问题」槽位。
    const systemEvent = String(opts?.systemEvent || '').trim();
    const systemNote = String(opts?.systemNote || '').trim();
    // 续跑（点「继续」）：本轮输出不新建卡片，而是续写最后那条 assistant 卡。
    // 目标不在（用户已发新提问/已切会话）就显式拒，不静默退化成“另起一轮”——
    // 那正是本次要消除的行为。
    const resumeAssistant = !!opts?.resumeAssistant;
    const resumeIdx = resumeAssistant ? (state.messages.length - 1) : -1;
    const resumeTarget = resumeIdx >= 0 ? state.messages[resumeIdx] : undefined;
    if (resumeAssistant && (resumeTarget?.role !== 'assistant' || !systemEvent)) {
      toast.error(i18n.t('chat:store.continueTargetMissing'));
      return;
    }
    if (systemEvent && !state.currentConvId) {
      // 系统事件必须挂在已有会话上：没有会话就没有"上一轮问题"可继续，凭空建一个
      // 空会话只会留下一条没有任何用户提问的记录。
      toast.error(i18n.t('chat:store.systemEventNoConversation'));
      return;
    }
    // 本轮没跑出来时把**用户问题**送回输入框；系统事件回合没有用户问题可回填
    // （事件正文不是用户输入，塞回输入框等于诱导用户把它当问题重发）。
    const restoreDraft = () => (
      systemEvent ? get().draftRestore : { question, attachments: attachments || [] }
    );
    const abortController = new AbortController();
    set({ loading: true, abortController });
    let convId = state.currentConvId;
    let createdHere = false;
    let persisted = false;
    // 本次新建但最终未落库(失败/取消/切走)的会话 → 回滚删除，避免留下空"新对话"。
    // 保留当前 messages，用户仍能看到本次提问与错误。
    const rollbackEmptyConv = async () => {
      if (!createdHere || !convId || persisted) return;
      // 断连/异常收场时服务端还要收尾（停 SDK 子进程、释放执行权）几秒到几十秒，
      // 立刻 DELETE 会撞上 409「会话仍在执行」。历史写法是 `catch {}` best-effort：
      // 前端把会话从列表里抹掉、库里那条 messages=[] 的行永远留着（刷新又冒出来，
      // 用户既不知道它存在也没法清理）—— 静默留存视同缺陷。
      // 现在：等执行权释放（有界轮询）→ 删 → 失败重试一次 → 仍失败就显式提醒可手动删除，
      // 并把会话留在列表里（记录确实还在库里，藏起来等于撒谎）。
      const released = await waitForEmptyConvRelease(convId);
      let lastError = '';
      for (let attempt = 0; attempt < 2; attempt++) {
        try {
          await client.delete(`/chat/conversations/${convId}`);
          lastError = '';
          break;
        } catch (e: any) {
          lastError = e?.response?.data?.detail || e?.message || i18n.t('chat:store.unknownError');
          if (!released && attempt === 0) continue;
          break;
        }
      }
      if (lastError) {
        toast.warning(i18n.t('chat:store.emptyConvCleanupFailed', { error: lastError }));
        return;
      }
      set(st => ({
        conversations: st.conversations.filter(c => c.id !== convId),
        convTotal: Math.max(0, st.convTotal - 1),
        currentConvId: st.currentConvId === convId ? null : st.currentConvId,
      }));
    };
    try {
      if (!convId) {
        // 首条提问直接作为初始标题落库：否则列表在整轮结束前一直是“新对话”
        convId = await get().createConversation(clipConversationTitle(question));
        createdHere = true;
      }
    } catch {
      if (get().abortController === abortController) {
        set({ loading: false, abortController: null });
        toast.error(i18n.t('chat:store.createFailed'));
      }
      return;
    }
    if (get().abortController !== abortController) { await rollbackEmptyConv(); return; }
    let requestFinished = false;

    // Helper: check if we're still in the same conversation
    const isSameConv = () => get().currentConvId === convId &&
      (get().abortController === abortController || (requestFinished && get().abortController === null));

    // `@` 引用的文件也进本轮附件气泡（origin=cloud，此刻还没有落盘路径，
    // done 事件回带真实 path 后自动换成可预览的普通附件）
    const cloudAtts: AttachmentInfo[] = (opts?.cloudFiles || []).map(c => ({
      filename: c.filename,
      category: c.category || 'document',
      size: c.size,
      origin: 'cloud' as const,
    }));
    const curMode = useChatModeStore.getState().thinkMode || '';
    // 上一轮实际用的档位：从后往前找最后一条记了档位的消息（历史老消息没记就继续往前找）。
    const prevMode = [...(state.messages || [])].reverse().find(m => m.chatMode)?.chatMode || '';
    const modeSwitch = curMode && prevMode && curMode !== prevMode
      ? { from: prevMode, to: curMode }
      : undefined;
    const userMsg: ChatMessage = systemEvent
      ? {
          role: 'system',
          // 只放给人看的摘要；给模型的事件正文走请求体 system_event，不落这条消息
          content: systemNote || i18n.t('chat:store.systemEventDefaultNote'),
        }
      : {
        role: 'user',
        content: question,
        ...(attachments?.length || cloudAtts.length
          ? {
              attachments: [
                ...(attachments || []).map(a => ({ filename: a.filename, category: a.category, size: a.size, blobUrl: a.blobUrl })),
                ...cloudAtts,
              ],
            }
          : {}),
        ...(opts?.skills?.length ? { skills: opts.skills } : {}),
        ...(opts?.scenes?.length ? { scenes: opts.scenes } : {}),
        // 本轮 `/` 点名的可协调智能体同样随消息落库：不记下来，“我请了销售协助”在
        // 发出后就看不见了（输入框 chip 发送即清空），也就无从核对模型有没有照做。
        ...(opts?.agents?.length ? { agents: opts.agents } : {}),
        ...(opts?.command ? { command: opts.command } : {}),
        // Studio `@` 目标同口径随消息记下来：否则 chip 一清空就无从核对模型照做没有
        ...(opts?.studioTargets?.length ? { studioTargets: opts.studioTargets } : {}),
        // 本轮思考模式档位 + 切换标记：落库后回放仍能看到“这一轮是在哪一档下问的”
        ...(curMode ? { chatMode: curMode } : {}),
        ...(modeSwitch ? { modeSwitch } : {}),
      };
    const currentMessages = state.messages;
    // 续跑基线快照：done 定稿要把上一回合的工具清单/耗时/内容型字段合进来，
    // 而 `existing` 在流式过程中已被改过（已含本回合新追的工具），不能再当“上一回合”用。
    const resumeBase = resumeAssistant && resumeTarget ? { ...resumeTarget } : undefined;

    // Create abort controller for cancellation
    // 续跑不追任何新行（不建用户气泡、也不建系统提示条）：卡片就是原来那张。
    // 同时立刻收起错误卡：用户已经决定继续，卡片还挂着可点的「取消」是状态没归位。
    const startedMessages = resumeAssistant
      ? currentMessages.map((m, i) => (i === resumeIdx
        ? { ...m, error: '', errorKind: undefined, errorDismissed: false, retryable: undefined } : m))
      : [...currentMessages, userMsg];
    set({ loading: true, loadingStep: i18n.t('chat:store.analyzingIntent'), messages: startedMessages, abortController });

    const history = currentMessages
      // 系统事件提示条不是对话内容：给模型的事件正文由服务端注入回合提示词，
      // 把这条摘要当 history 上送会让模型以为用户说过这句话。
      .filter(m => m.role !== 'system')
      .map(m => ({
        role: m.role,
        content: m.content,
        sql: m.sql,
        result: m.result ? { row_count: m.result.row_count, elapsed_ms: m.result.elapsed_ms } : undefined,
        feedback: m.feedback,
        expected_table: m.expected_table,
      }));

    const startTime = Date.now();
    const token = localStorage.getItem('token');

    // Choose API endpoint: pipeline > loop engine > default
    let apiEndpoint: string;
    const requestBody: any = {
      question,
      // 系统事件（**不是用户输入**）：审批结果这类系统产生的内容走这里，服务端注入回合
      // 提示词的「系统事件」段，不占「用户问题」槽位。普通提问不带这个键。
      ...(systemEvent ? { system_event: systemEvent } : {}),
      history,
      // 站点已选时不传 datasource_id（会话作用域由站点决定，避免默认源静默压过站点）
      datasource_id: state.selectedSiteCode ? 0 : state.selectedDsId,
      site_code: state.selectedSiteCode || '',
      model_id: state.selectedModelId,
      mcp_tools: mcpTools || [],
      workspace_id: state.selectedWorkspaceId,
      // 报告交付主题: 选择"跟随"(空)时回落当前 App 主题
      report_theme: useThemeStore.getState().theme,  // 对话内切换已移除：默认继承用户主题
      // 「转深度分析」：只绕过分流，不关任何数据/权限护栏（服务端同样只认这一个开关）
      force_agent: !!opts?.forceAgent,
      // `/` 选中的技能与指令：只影响提示词组装（展开哪份作业细则 / 本轮要做什么），
      // 不是权限开关；服务端对未登记指令显式拒（400）。
      selected_skills: opts?.skills || [],
      // `/` 选中的分析场景 id：服务端按“场景所绑主体”裁决后强制注入查询方案，
      // 无权/不存在的连同原因写进提示词告知用户（不静默丢弃）
      selected_scenes: opts?.scenes || [],
      // `/` 点名的可协调智能体：语义是“本轮必须协调它”（pinned），不是替换主 AS-BOT；
      // 服务端用与运行时同一个生效集复验，不在集内 403 显式拒（不静默忽略）。
      selected_agents: opts?.agents || [],
      slash_command: opts?.command || '',
      // `@` 选中的文件引用：服务端在 send_payload 收口点展开成 attachments
      // （归档资产由对象存储取回落盘 uploads/，会话文件沿用工作区校验）
      ...(opts?.cloudFiles?.length
        ? { cloud_files: opts.cloudFiles.map(c => ({ source: c.source, ref: c.ref })) }
        : {}),
      // Studio `@` 指定的目标资源（具体看板/数据集/知识库/本体对象）：服务端按各资源自己的
      // 可见性裁决复验一遍并取权威 name，再写进提示词的「本轮用户指定的目标资源」段
      ...(opts?.studioTargets?.length
        ? { studio_targets: opts.studioTargets.map(t => ({ kind: t.kind, id: t.id, name: t.name })) }
        : {}),
      // 思考模式档位（rigorous / explore / solo）与SOLO档的 SQL 审批档位（auto / ask）：
      // **每轮上送**、用户可逐轮切换（档位存在 chatModeStore，不持久化到会话）。
      // 空串 = 本轮不指定模式（当前 AS-BOT 一档都不可用时的显式回落，输入框会写明原因，
      // 不是静默降级）；服务端对未知档位显式 400 拒。
      chat_mode: useChatModeStore.getState().thinkMode || '',
      sql_approval: useChatModeStore.getState().sqlApproval || 'auto',
    };

    if (state.pipelineMode) {
      // Use pipeline endpoint with mode selection
      apiEndpoint = '/api/pipeline/send/stream';
      requestBody.pipeline_mode = state.pipelineMode;
      requestBody.retrieval_strategy = state.retrievalStrategy;
      // Agent(执行层)模式需要工作空间上下文
      if (state.pipelineMode === 'agent' && state.selectedWorkspaceId) {
        requestBody.workspace_id = state.selectedWorkspaceId;
      }
      if (state.pipelineMode === 'agent') {
        // Agent 模式仍透传会话已选数据源作为 ExecutionContext 权威作用域(不进 LLM 视野、数据源对工具黑盒不变)。
        // 旧写法 `delete requestBody.datasource_id` 会让语义层以 datasource_id=0 命中空目录 → 取不到数。
        // execute_sql 若需临时换源, 仍可用业务名 datasource 参数按查询覆盖。
        // 会话选了站点时传 0：生效源由服务端按站点重算（站点是作用域权威，
        // 不能拿自动选中的默认源去压过它——那会把英国站的提问查出中国数据）。
        requestBody.datasource_id = state.selectedSiteCode ? 0 : (state.selectedDsId || 0);
      }
      // AS-BOT 选择: 发送 as_bot_key;模型候选优先取自选中 AS-BOT 的可用模型,
      // 未显式选择时派生为其首个模型(仅 1 个时无需选择框);无 AS-BOT 配置时
      // 回退到执行层运行时模型(model_ref)。上一轮会话 ID 以 session_id 回传 resume。
      if (state.pipelineMode === 'agent') {
        const asBot = state.asBots.find(w => w.as_bot_key === state.selectedAsBotKey) || null;
        // 会话归属的 AS-BOT 必须上送：后端靠它在角色绑定与额外授权里 fail-closed 收窄
        // （不传 = 按角色取默认问数 bot）。漏传会让 Studio/Quest Tab 形同虚设 ——
        // 切换只换了模型，能力面没变。
        requestBody.as_bot_key = state.selectedAsBotKey || '';
        if (asBot) {
          const wm = asBot.models || [];
          const ref = state.selectedModelRef || (wm.length >= 1 ? wm[0] : '');
          if (ref) requestBody.model_ref = ref;
        } else if (state.executionLayer?.layer_type === 'cli' && state.selectedModelRef) {
          requestBody.model_ref = state.selectedModelRef;
        }
      } else if (state.executionLayer?.layer_type === 'cli' && state.selectedModelRef) {
        requestBody.model_ref = state.selectedModelRef;
      }
      // qoder 长对话池 key: 后端按 chat 会话维护持久 qodercli 进程,
      // 同会话后续轮次免起进程/恢复会话/重连 MCP, 显著降低首字延迟
      if (convId) requestBody.conversation_id = convId;
    } else {
      apiEndpoint = '/api/chat/send/stream';
    }

    try {
      // 有附件时整体改 multipart(payload + files),由服务端落盘到会话工作区;
      // 无附件保持 JSON(AS-BOT 同形态)。multipart 时不能手设 Content-Type(需带 boundary)。
      let reqBody: BodyInit;
      // SSE 用 fetch 不经过 axios 拦截器，界面语言必须在这里显式带上（否则后端拿不到 Accept-Language，
      // 只能回退到提问语言判定，英文界面下用中文提问依旧回中文）。
      const reqHeaders: Record<string, string> = {
        ...localeHeaders(),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      };
      if (attachments && attachments.length > 0) {
        const form = new FormData();
        form.append('payload', JSON.stringify(requestBody));
        attachments.forEach(a => form.append('files', a.file));
        reqBody = form;
      } else {
        reqHeaders['Content-Type'] = 'application/json';
        reqBody = JSON.stringify(requestBody);
      }
      const response = await fetch(apiEndpoint, {
        method: 'POST',
        signal: abortController.signal,
        headers: reqHeaders,
        body: reqBody,
      });

      if (!response.ok) {
        // 服务端错误带可诊断 detail（HTTPException），必须透传给用户，不得只报状态码
        let reason = '';
        try {
          const body = await response.json();
          const d = body?.detail ?? body?.error ?? body?.message;
          if (typeof d === 'string') reason = d;
          else if (d != null) reason = JSON.stringify(d);
        } catch { /* 非 JSON 响应体（如网关错误页）忽略 */ }
        throw new Error(reason ? i18n.t('chat:store.sendFailedReason', { status: response.status, reason }) : i18n.t('chat:store.sendFailedHttp', { status: response.status }));
      }

      const reader = response.body!.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      // 跨事件累积量（正文/思考增量、done 快照、error 事件文案）由共享解析层持有；
      // 事件 → 消息补丁也由它算（与侧边 AS-BOT 面板同一份实现）。
      const acc = createStreamAccumulator(resumeBase
        ? { text: resumeBase.content || '', thinking: resumeBase.thinking || '' } : undefined);

      // Insert empty assistant message for streaming (only if still same conversation)
      // 续跑不插新卡：最后那条 assistant 就是本轮的输出目标（applyStreamEvent
      // 与定稿都按“最后一条 assistant”寻址，不插就是续写）。
      if (isSameConv() && !resumeAssistant) {
        const streamingMsg: ChatMessage = { role: 'assistant', content: '', thinking: '' };
        set({ messages: [...get().messages, streamingMsg] });
      }

      let currentEvent = '';
      let dataBuffer = '';

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';

        for (const line of lines) {
          if (line.startsWith('event: ')) {
            currentEvent = line.slice(7).trim();
          } else if (line.startsWith('data: ')) {
            dataBuffer = line.slice(6);
          } else if (line === '' && dataBuffer) {
            // Empty line after data: means end of SSE event — process it
            try {
              const data = JSON.parse(dataBuffer);
              console.debug('[SSE]', currentEvent, data);

              // 事件语义集中在 lib/chatStream（两侧同一份）：这里只负责把补丁落到本会话的 state。
              // acc 无条件累积（与旧实现一致），但只有仍在同一会话时才写 state。
              const effect = applyStreamEvent(
                currentEvent, data, get().messages[get().messages.length - 1], acc,
              );
              if (isSameConv() && (effect.message || effect.top || effect.capacity)) {
                set(state => {
                  const msgs = [...state.messages];
                  const lastIdx = msgs.length - 1;
                  if (effect.message && msgs[lastIdx]?.role === 'assistant') {
                    msgs[lastIdx] = effect.message;
                  }
                  return {
                    messages: msgs,
                    ...(effect.top || {}),
                    ...(effect.capacity ? { capacity: { ...state.capacity, ...effect.capacity } } : {}),
                  };
                });
              }
            } catch (e: any) {
              if (currentEvent === 'error' || currentEvent === 'done' || !currentEvent) {
                console.error('[SSE] Parse error on', currentEvent, e);
                throw e;
              }
            } finally {
              dataBuffer = '';
              currentEvent = '';
            }
          }
        }
      }

      const elapsed = Date.now() - startTime;
      const { streamingText, doneData } = acc;
      console.debug('[SSE] Stream ended, doneData=', doneData, 'streamingTextLen=', streamingText.length);

      // User switched conversation during streaming — just clean up loading state
      if (!isSameConv()) return;

      if (!doneData) {
        // Stream ended without a 'done' event — show fallback error message
        console.error('[SSE] No done event received, stream ended unexpectedly');
        set(state => {
          const msgs = [...state.messages];
          const lastIdx = msgs.length - 1;
          if (msgs[lastIdx]?.role === 'assistant') {
            msgs[lastIdx] = interruptedAssistantMessage(msgs[lastIdx], acc);
          }
          return { messages: msgs, loading: false, loadingStep: '', abortController: null,
            capacity: IDLE_CAPACITY, contextCompacting: false,
            // 本轮没跑出来：问题与待发附件送回输入框，不让用户重新打一遍
            draftRestore: restoreDraft() };
        });
        // 同异常收场：有正文就落库，不让刷新后连「跑到哪断的」都看不到
        if (streamingText) {
          const msgs = get().messages;
          await saveMessages(convId, msgs, deriveTitle(msgs));
          persisted = true;
        }
        return;
      }

      // Finalize the assistant message with done data (result now comes from SSE)
      console.debug('[SSE] Building finalMsg: intent=', doneData.intent, 'sql=', doneData.sql?.substring(0, 100), 'hasResult=', !!doneData.result, 'hasError=', !!doneData.error);
      // 定稿口径在 lib/chatStream（与侧边 AS-BOT 面板同一份）：失败回合保留已输出正文、
      // 分类/可重试/时间线对齐都在那里算。
      const existingMsg = get().messages[get().messages.length - 1];
      const { message: finalMsg, doneError, partialText, capacityExhausted } =
        finalizeAssistantMessage({
          doneData, existing: existingMsg, acc, question: question || resumeBase?.question || '',
          elapsed, resumeFrom: resumeBase,
        });

      requestFinished = true;
      set(state => {
        const msgs = [...state.messages];
        msgs[msgs.length - 1] = finalMsg;
        // done 回带落盘后的附件清单(工作区相对路径)→ 回填用户消息附件引用,
        // 历史预览改走 session-file;文件名可能被服务端去重改名,以回带为准
        if (Array.isArray(doneData.attachments) && doneData.attachments.length > 0) {
          const uIdx = msgs.length - 2;
          if (uIdx >= 0 && msgs[uIdx].role === 'user' && msgs[uIdx].attachments?.length) {
            const prev = msgs[uIdx].attachments || [];
            msgs[uIdx] = {
              ...msgs[uIdx],
              attachments: doneData.attachments.map((a: any, i: number) => ({
                filename: a.filename,
                category: a.category,
                size: a.size,
                path: a.path,
                blobUrl: prev[i]?.blobUrl,
              })),
            };
          }
        }
        return {
          messages: msgs,
          loading: false,
          loadingStep: '',
          abortController: null,
          // 执行层会话 ID 留存,下一轮回传以 resume 会话
          executorSessionId: null,
          capabilities: doneData.capabilities || get().capabilities,
          // 本轮客户端还活着时采集的上下文占用：直接落状态，进度条不必额外请求就能更新
          contextUsage: doneData.context_usage
            ? { ...doneData.context_usage, available: true, reason: '' } as ContextUsage
            : state.contextUsage,
          contextCompacting: false,
          capacity: capacityExhausted
            ? { ...state.capacity, phase: 'exhausted', reason: doneError } : IDLE_CAPACITY,
          draftRestore: doneError && (!partialText.trim() || doneData.retryable === true)
            ? restoreDraft() : state.draftRestore,
        };
      });

      // Save conversation (连同 qoder 会话 ID 一并持久化)
      if (isSameConv()) {
        const msgs = get().messages;
        const title = deriveTitle(msgs);
        await saveMessages(convId, msgs, title);
        persisted = true;
        if (title) {
          set(s => ({
            conversations: s.conversations.map(c =>
              c.id === convId ? { ...c, title, updated_at: toLocalIso() } : c
            ),
          }));
        }
      }
    } catch (e: any) {
      const elapsed = Date.now() - startTime;

      // User cancelled — mark message as cancelled
      if (e.name === 'AbortError') {
        if (isSameConv()) {
          set(state => {
            const msgs = [...state.messages];
            const lastIdx = msgs.length - 1;
            if (msgs[lastIdx]?.role === 'assistant') {
              msgs[lastIdx] = cancelledAssistantMessage(msgs[lastIdx], elapsed);
            }
            return { messages: msgs, loading: false, loadingStep: '', abortController: null };
          });
        }
        return;
      }

      // 异常收场（断连 / 解析失败 / error 事件后没等到 done）同样不得丢掉已输出的正文：
      // 流式 token 已逐个写进最后一条 assistant 消息，这里只补错误、不重置正文。
      const prev = isSameConv() ? get().messages[get().messages.length - 1] : undefined;
      const { message: errorMsg } = failedAssistantMessage(prev, e.message, elapsed);
      if (isSameConv()) {
        set(state => {
          const msgs = [...state.messages];
          if (msgs[msgs.length - 1]?.role === 'assistant' && !msgs[msgs.length - 1]?.sql) {
            msgs[msgs.length - 1] = errorMsg;
          } else {
            msgs.push(errorMsg);
          }
          return { messages: msgs, loading: false, loadingStep: '', abortController: null,
            capacity: IDLE_CAPACITY, contextCompacting: false,
            // 断连/解析异常同样不能把问题丢在错误气泡里让用户重打
            draftRestore: restoreDraft() };
        });
        // 已输出的正文是用户资产：本轮失败也要落库，刷新后仍能看到中断前的内容
        if (errorMsg.content.trim()) {
          const msgs = get().messages;
          await saveMessages(convId, msgs, deriveTitle(msgs));
          persisted = true;
        }
      }
    } finally {
      // 本次新建但未成功落库的会话统一回滚(成功保存过则 persisted=true 不删)。
      await rollbackEmptyConv();
    }
  },

  loadContextUsage: async (conversationId) => {
    const context = chatContextVersion;
    if (!conversationId) { set({ contextUsage: null, contextCompacting: false }); return; }
    try {
      const { data } = await client.get('/chat/context-usage', {
        params: { conversation_id: conversationId },
      });
      if (context !== chatContextVersion || get().currentConvId !== conversationId) return;
      set({ contextUsage: (data as ContextUsage) || null });
    } catch (e: any) {
      if (context !== chatContextVersion || get().currentConvId !== conversationId) return;
      // 读不到就是读不到：进度条要改说“取不到”并带上原因，不能拿上一轮的旧数字冒充当前值，
      // 也不能显示 0%（那会被读成“还有很大余量”）。
      set({ contextUsage: { available: false, used_percentage: null, threshold_percentage: null,
        categories: [],
        reason: e?.response?.data?.detail || i18n.t('chat:store.usageReadFailed'),
        error: e?.response?.data?.detail || i18n.t('chat:store.usageReadFailed') } });
    }
  },

  compactContext: async () => {
    const { currentConvId, loading, stopping } = get();
    if (!currentConvId) throw new Error(i18n.t('chat:store.compactNoConv'));
    // 前端先拦一层（按钮本应已禁用），服务端仍是权威：两边拿的是同一个执行权事实。
    if (loading || stopping) throw new Error(i18n.t('chat:store.compactBusy'));
    set({ compacting: true });
    try {
      const { data } = await client.post('/chat/context-compact', {
        conversation_id: currentConvId,
      });
      const result = data as CompactResult & {
        categories?: ContextCategory[]; threshold_percentage?: number | null;
      };
      // 先用回执立即更新条（用户点它就是要立刻看到效果），再后台重拉服务端权威值
      set(state => (state.contextUsage ? {
        contextUsage: {
          ...state.contextUsage,
          available: result.after_percentage != null,
          used_percentage: result.after_percentage ?? null,
          threshold_percentage: result.threshold_percentage != null
            ? result.threshold_percentage : state.contextUsage.threshold_percentage,
          categories: result.categories?.length ? result.categories : state.contextUsage.categories,
          compact_count: result.compact_count,
        },
      } : {}));
      void get().loadContextUsage(currentConvId);
      return result;
    } finally {
      set({ compacting: false });
    }
  },

  consumeDraftRestore: () => {
    const draft = get().draftRestore;
    if (draft) set({ draftRestore: null });
    return draft;
  },

  retryLastTurn: async () => {
    const state = get();
    if (state.loading || state.stopping) return;
    const idx = [...state.messages].map(m => m.role).lastIndexOf('user');
    if (idx < 0) return;
    const last = state.messages[idx];
    const draft = state.draftRestore;
    const question = (draft?.question || last.question || last.content || '').trim();
    if (!question) return;
    // 技能/场景/指令随原轮次一起重试：只重发正文会变成“同样句话走了另一套作业细则”的隐形改变。
    // Studio `@` 目标同口径：不带上就是重试后模型不知道这轮指的是哪个对象，消息里的 chip 也没了。
    set({ messages: state.messages.slice(0, idx), draftRestore: null });
    await get().sendMessage(question, undefined, draft?.attachments,
      { skills: last.skills, scenes: last.scenes, command: last.command,
        studioTargets: last.studioTargets });
  },

  continueLastTurn: async () => {
    const state = get();
    if (state.loading || state.stopping) return;
    const idx = [...state.messages].map(m => m.role).lastIndexOf('user');
    const origin = idx >= 0 ? state.messages[idx] : undefined;
    // 本轮仍在收尾时发新消息会撞 409（执行权未释放）：超时必须显式告知，不静默吞掉。
    const idle = await waitUntilIdle(() => get().loading || get().stopping);
    if (!idle) {
      toast.error(i18n.t('chat:store.continueSendTimeout'));
      return;
    }
    // 续跑**不是用户又发了一句**：“继续、别重跑已完成的查询”是给模型的系统事件，
    // 输出续写回原来那张执行过程卡（否则一次中止被拆成两轮对话，与 ask_user 同口径）。
    await get().sendMessage('', undefined, undefined, {
      systemEvent: i18n.t('chat:store.continuePrompt'),
      resumeAssistant: true,
      skills: origin?.skills, scenes: origin?.scenes, command: origin?.command,
      studioTargets: origin?.studioTargets,
    });
  },

  dismissTurnError: (idx) => {
    // 纯本地隐卡片：不改正文、不发新消息。落库是为了刷新后不再把已取消的提示弹回来。
    const state = get();
    const msgs = state.messages.map((m, i) => (i === idx ? { ...m, errorDismissed: true } : m));
    set({ messages: msgs });
    if (state.currentConvId) void saveMessages(state.currentConvId, msgs);
  },

  cancelMessage: () => {
    const { abortController, currentConvId } = get();
    if (!abortController) return;
    // 先置 stopping 再 abort：abort 会同步触发 sendMessage 的 AbortError 收尾，
    // 顺序颠倒会让输入框在“已断连但后端仍在收尾”的窗口里可用。
    set({ stopping: true });
    abortController.abort();
    if (!currentConvId) { set({ stopping: false }); return; }
    void get().waitForExecutionRelease(currentConvId);
  },

  waitForExecutionRelease: async (conversationId) => {
    const { released, queryFailed } = await pollExecutionRelease(conversationId, STOP_CONFIRM_TIMEOUT_MS);
    // 用户已切走/新开会话：只清 stopping，不弹提示打断新的上下文
    if (get().currentConvId !== conversationId) { set({ stopping: false }); return; }
    set({ stopping: false });
    if (!released) {
      toast.error(queryFailed
        ? i18n.t('chat:store.stopUnconfirmedQuery')
        : i18n.t('chat:store.stopUnconfirmed'));
    }
  },

  respondToAsk: async (requestId, response, answers) => {
    const text = (response || '').trim();
    if (!text) return;
    // 同流挂起：作答不是这条回答的内容，也不是用户的新提问 —— 先置 submitting，
    // 送达后只改卡片状态，正文与本轮流继续跑。
    set(state => ({ messages: withAskPatch(state.messages, requestId, { status: 'submitting' }) }));
    const res = await submitAskResponse({
      requestId, answer: text, conversationId: get().currentConvId, action: 'answer' });
    if (res.outcome === 'delivered') {
      set(state => ({ messages: withAskPatch(state.messages, requestId, {
        status: 'answered', answer: text,
        ...(answers && answers.length ? { answers } : {}),
      }) }));
      return;
    }
    if (res.outcome === 'gone') {
      // 已经没有 handler 在等（等待超时 / 本轮已结束 / 服务重启）：显式告知后把作答
      // 退化为新一轮普通消息（旧通道）—— 不静默吞掉用户刚刚点下的答案。
      toast.info(i18n.t('chat:store.askTurnEndedFallback'));
      set(state => ({ messages: withAskPatch(state.messages, requestId, null) }));
      const idle = await waitUntilIdle(() => get().loading || get().stopping);
      if (!idle) {
        toast.error(i18n.t('chat:store.askSendTimeout'));
        return;
      }
      await get().sendMessage(text);
      return;
    }
    // 其它错误（网络/服务端异常）：卡片退回可重提，不丢用户输入
    set(state => ({ messages: withAskPatch(state.messages, requestId, { status: 'waiting' }) }));
    toast.error(res.detail || i18n.t('chat:store.askSendFailed'));
  },

  cancelAsk: async (requestId) => {
    // 先告知服务端“用户取消了”：否则本轮会一直挂到超时，模型拿不到“没人在答”这个事实。
    const convId = get().currentConvId;
    const res = await submitAskResponse({
      requestId, answer: '', conversationId: convId, action: 'cancel' });
    const state = get();
    if (res.outcome === 'delivered') {
      // 卡片留在原地标成已取消（本轮会自己收尾），并落库防刷新复活成“等待作答”。
      const msgs = withAskPatch(state.messages, requestId, { status: 'cancelled' });
      set({ messages: msgs });
      if (convId) void saveMessages(convId, msgs);
      return;
    }
    // 没人在等（或送达失败）：纯本地清卡，不发新消息、不改正文。
    const msgs = withAskPatch(state.messages, requestId, null);
    set({ messages: msgs });
    if (convId) void saveMessages(convId, msgs);
  },

  decideSqlApproval: async (approvalId, decision, digest) => {
    const state = get();
    if (!approvalId) return;
    // 审批对象指纹必须由审批卡给出：拿不到就不提交，先显式说清原因
    if (!digest) {
      toast.error(i18n.t('chat:sqlApproval.noDigest'));
      return;
    }
    let data: any;
    try {
      const resp = await client.post(`/chat/sql-approvals/${approvalId}/decide`, {
        decision, digest, conversation_id: state.currentConvId || 0,
      });
      data = resp?.data;
    } catch (e: any) {
      // 硬阻断（digest 不一致 / 复验不过 / 已处理 / 过期）一律显式报错，**不清卡**：
      // 用户还能改成拒绝或重看预览；悄悄把卡抹掉等于把一次失败演成“没这回事”。
      toast.error(e?.response?.data?.detail || i18n.t('chat:sqlApproval.failed'));
      return;
    }
    // 决定不属于这条回答的内容：先清卡并落库（刷新后不再把已处理的卡显示回来）
    const msgs = get().messages.map(m =>
      m.pendingApproval?.approval_id === approvalId ? { ...m, pendingApproval: undefined } : m
    );
    set({ messages: msgs });
    if (state.currentConvId) void saveMessages(state.currentConvId, msgs);
    if (data?.resumed === true) {
      // 本轮的 execute_sql 还挂在那里等：结果已作为该次工具调用的返回值回到本轮推理，
      // 时间线接着跑在本条消息里——**不得**再发一轮系统事件消息（那会把同一件事说两遍）。
      return;
    }
    const followup = String(data?.followup || '').trim();
    if (!followup) {
      // 服务端没给回灌文案就不能假装成功：显式报错，让用户自己决定怎么继续
      toast.error(i18n.t('chat:sqlApproval.noFollowup'));
      return;
    }
    // 审批结果是**系统事件**，不是用户输入：系统提示条只放可读摘要（行数 / 结果文件 /
    // 落盘失败原因），给模型的完整事件正文是服务端返回的 followup，走 system_event。
    const idle = await waitUntilIdle(() => get().loading || get().stopping);
    if (!idle) {
      toast.error(i18n.t('chat:store.askSendTimeout'));
      return;
    }
    await get().sendMessage('', undefined, undefined, {
      systemEvent: followup,
      systemNote: approvalSystemNote(data),
    });
  },

  setViewMode: (idx, mode) => {
    set(state => {
      const msgs = [...state.messages];
      if (msgs[idx]) {
        msgs[idx] = { ...msgs[idx], viewMode: mode };
      }
      return { messages: msgs };
    });
  },

  evaluateTurnDecision: async (idx, treeKey) => {
    const state = get();
    const msg = state.messages[idx];
    if (!msg || !treeKey) return;
    try {
      const { data } = await decisionsApi.evaluateOne(
        treeKey, Number(state.selectedWorkspaceId || 0));
      set(s => {
        const msgs = [...s.messages];
        const cur = msgs[idx];
        if (!cur) return {};
        const items = (cur.decision_advice?.items || [])
          .map(it => (it.tree_key === data.tree_key ? data : it));
        msgs[idx] = { ...cur, decision_advice: { items, skipped_reason: '' } };
        return { messages: msgs };
      });
    } catch (e: any) {
      // 评估失败必须当场面告知：不能把“没跑起来”演成“这次没问题”
      const detail = e?.response?.data?.detail;
      toast.error(typeof detail === 'string' ? detail : i18n.t('chat:store.evaluateFailed'));
    }
  },

  saveMessageDoc: async (idx, doc) => {
    const state = get();
    const msgs = [...state.messages];
    if (!msgs[idx]) return false;
    msgs[idx] = { ...msgs[idx], doc };
    set({ messages: msgs });
    if (!state.currentConvId) return false;
    return await saveMessages(state.currentConvId, msgs);
  },

  saveMessageReportDraft: async (idx, draft) => {
    const state = get();
    const msgs = [...state.messages];
    if (!msgs[idx]) return false;
    msgs[idx] = { ...msgs[idx], reportDraft: draft };
    set({ messages: msgs });
    if (!state.currentConvId) return false;
    return await saveMessages(state.currentConvId, msgs);
  },

  updateMessageFeedback: (idx, feedback, expectedTable, messageUuid) => {
    const state = get();
    const msgs = [...state.messages];
    if (msgs[idx]) {
      msgs[idx] = {
        ...msgs[idx], feedback, expected_table: expectedTable,
        // 服务端对旧消息可能新生成主键：写回后“撤回/重填”才有可定位的键
        ...(messageUuid ? { message_uuid: messageUuid } : {}),
      };
      set({ messages: msgs });
      // Persist to backend
      if (state.currentConvId) {
        saveMessages(state.currentConvId, msgs);
      }
    }
  },

  analyzeData: async (msgIdx, question) => {
    const msg = get().messages[msgIdx];
    if (!msg?.result) return;

    set(state => {
      const msgs = [...state.messages];
      if (msgs[msgIdx]) msgs[msgIdx] = { ...msgs[msgIdx], analyzing: true };
      return { messages: msgs };
    });

    try {
      const { data } = await client.post('/chat/analyze', {
        question,
        columns: msg.result.columns || [],
        rows: (msg.result.rows || []).slice(0, 100),
      });
      set(state => {
        const msgs = [...state.messages];
        if (msgs[msgIdx]) msgs[msgIdx] = { ...msgs[msgIdx], analysis: data.reply, analyzing: false };
        return { messages: msgs };
      });
    } catch {
      set(state => {
        const msgs = [...state.messages];
        if (msgs[msgIdx]) msgs[msgIdx] = { ...msgs[msgIdx], analyzing: false };
        return { messages: msgs };
      });
    }
  },

  predictData: async (msgIdx, question) => {
    const msg = get().messages[msgIdx];
    if (!msg?.result) return;

    set(state => {
      const msgs = [...state.messages];
      if (msgs[msgIdx]) msgs[msgIdx] = { ...msgs[msgIdx], predicting: true };
      return { messages: msgs };
    });

    try {
      const { data } = await client.post('/chat/predict', {
        question,
        columns: msg.result.columns || [],
        rows: (msg.result.rows || []).slice(0, 100),
      });
      set(state => {
        const msgs = [...state.messages];
        if (msgs[msgIdx]) msgs[msgIdx] = { ...msgs[msgIdx], prediction: data.reply, predicting: false };
        return { messages: msgs };
      });
    } catch {
      set(state => {
        const msgs = [...state.messages];
        if (msgs[msgIdx]) msgs[msgIdx] = { ...msgs[msgIdx], predicting: false };
        return { messages: msgs };
      });
    }
  },

  /**
   * 删除会话中的一轮：以用户提问为锚点，连同该提问之后的回答一起删。
   *
   * 为什么不只删问题：只删提问会留下一个没有上文的回答，回放与后续 history
   * 数组都会错乱（模型会把那句回答当成上一题的继续）。
   * 诚实边界：这只影响展示记录与下一轮上送的 history；执行层 SDK 会话记忆不会
   * 回退（要彻底重来请用 clear / 新建会话），因此调用方的确认框必须把这句说出来。
   * 删到空等价于“清空当前会话”，走 clear() 以同语义重置模型上下文。
   */
  deleteTurn: async (idx: number): Promise<boolean> => {
    const state = get();
    if (state.loading || state.stopping) {
      toast.error(i18n.t('chat:store.deleteTurnBusy'));
      return false;
    }
    const target = state.messages[idx];
    if (!target || target.role !== 'user') {
      toast.error(i18n.t('chat:store.deleteTurnNotOwn'));
      return false;
    }
    let end = idx + 1;
    while (end < state.messages.length && state.messages[end].role !== 'user') end += 1;
    const next = [...state.messages.slice(0, idx), ...state.messages.slice(end)];
    if (next.length === 0) {
      // 删完 = 清空：必须走 clear()，它会把执行层会话一并重置（PUT messages=[] 的语义）
      await state.clear();
      return true;
    }
    set({ messages: next });
    if (!state.currentConvId) return true;
    return saveMessages(state.currentConvId, next);
  },

  clear: async () => {
    const { currentConvId, abortController } = get();
    abortController?.abort();
    // 清空 = 擦除「当前会话」的历史消息并重置模型上下文，但**不脱离/新开窗口**：
    // 保留 currentConvId，下一轮仍在同一会话以零上下文继续（后端 PUT messages=[] 已按此语义实现，
    // 会把会话 sdk_session_id 置空但不关闭）。旧实现将 currentConvId 置 null 会让 sendMessage
    // 懒建新会话，表现为“清空后再对话跳出一个新窗口”——那是错误行为。
    set({ messages: [], loading: false, loadingStep: '', executorSessionId: null,
      capabilities: null, abortController: null,
      // 清空后本地就是完整历史（空），窗口起点回到 0：留着旧起点会让下一次
      // 写回把新消息插到已不存在的 seq 上
      messageBaseSeq: 0, messageTotal: 0, hasMoreEarlier: false, loadingEarlier: false,
      // 清空历史同时重置模型上下文，占用条不能还留着压缩前的百分比
      contextUsage: null, contextCompacting: false });
    // 已落库会话：清库历史消息；未落库的新会话（currentConvId=null）无需请求。
    // 返回值供调用方区分“真清完了”与“没清成”（旧实现只 console.error + toast，
    // 调用方无法知道结果，会给用户报一条假的“已清空”）。
    if (!currentConvId) return true;
    try {
      await client.put(`/chat/conversations/${currentConvId}`, { messages: [] });
      return true;
    } catch (e) {
      console.error('Failed to clear conversation:', e);
      toast.error(i18n.t('chat:store.clearFailed'));
      return false;
    }
  },
}));
