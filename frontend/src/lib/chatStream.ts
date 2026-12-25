/**
 * chatStream — 工作空间 Chat 与侧边 AS-BOT 面板**共用**的流式解析层（唯一实现处）。
 *
 * 为什么必须共用：两个入口打的是同一个 SSE 端点（`/api/pipeline/send/stream`）、
 * 解析出的是同一种消息（`ChatMessage`）。过去侧边栏自己另写了一份只认 7 种事件的解析，
 * 于是 `ask_user` / `capacity` / `capabilities` 被静默丢弃、有序时间线 `process` 与
 * `errorKind` / `retryable` 等失败分类从来没落到消息上 —— 同一句话在两个入口看到的结果
 * 不一样，而差异全在“看不见的那一层”。
 *
 * 这里把「事件 → 消息补丁」「done 定稿」「断流/取消收场」「入库投影」全部收成纯函数，
 * 两个 store 只保留各自的会话作用域、请求体与持久化调用，**不得再各写一套解析**。
 *
 * 纪律：新增/改动 SSE 事件语义只改这里一处；两侧行为必须逐字等价，
 * 差异只允许出现在“会话作用域”（工作空间 vs 全局 workspace_id=0）上。
 */
import client from '../api/client';
import i18n from '@/i18n';
import { toSceneRefs } from './conversationInsights';
import type {
  CapacityState, ChatMessage, ProcessSegment, ToolCall,
} from '../stores/chatStore';

// ── 有序时间线(process)辅助 ────────────────────────────────────────

/** 追加思考增量:连续的 thinking 事件合并进同一段,被工具打断后另起新段。 */
export function appendThinkingToProcess(
  process: ProcessSegment[] | undefined, text: string,
): ProcessSegment[] {
  const prev = process || [];
  const last = prev[prev.length - 1];
  if (last && last.kind === 'thinking') {
    return [...prev.slice(0, -1), { kind: 'thinking', text: last.text + text }];
  }
  return [...prev, { kind: 'thinking', text }];
}

/** 把流式构建的 process 与 done 的后端权威 tool_calls 对齐:
 *  1) tool_call_id 全部可匹配 → 保留;
 *  2) done 清单无 id 且数量一致 → 按位次回填 step;
 *  3) 对不上 → 丢弃,前端回落旧的分开展示。 */
export function reconcileProcess(
  process: ProcessSegment[] | undefined,
  toolCalls: ToolCall[] | undefined,
): ProcessSegment[] | undefined {
  if (!process || process.length === 0) return undefined;
  const toolSegs = process.filter(p => p.kind === 'tool');
  const tc = toolCalls || [];
  if (toolSegs.length === 0) return tc.length === 0 ? process : undefined;
  if (tc.length === toolSegs.length) {
    const ids = new Set(tc.map(t => t.tool_call_id).filter(Boolean));
    if (toolSegs.every(s => s.kind === 'tool' && s.tool_call_id && ids.has(s.tool_call_id))) {
      return process;
    }
    if (tc.every(t => !t.tool_call_id)) {
      let idx = -1;
      return process.map(s => s.kind === 'tool'
        ? { kind: 'tool' as const, step: tc[++idx].step ?? idx + 1 }
        : s);
    }
  }
  return undefined;
}

/** 把排队/重试的 SSE 事件翻译成可见状态 + 进度文案。
 *
 * 为什么不只看 loading："正在思考"掩盖了三种完全不同事实（在排队、提供商繁忙在重试、
 * 已耗尽），用户面对同样的转圈只能反复刷新。排队位置与预计等待由服务端给出真实值
 * （基于已完成回合均值），前端不自己编倒计时。
 */
export function capacityPatch(data: any): { patch: Partial<CapacityState>; step: string } {
  const event = data?.event;
  if (event === 'queued') {
    const pos = Number(data.position) || 1;
    const wait = data.estimated_wait_s;
    return {
      patch: { phase: 'queued', position: pos, limit: Number(data.limit) || 0,
               estimated_wait_s: (typeof wait === 'number' ? wait : null) },
      step: typeof wait === 'number'
        ? i18n.t('chat:capacity.queued', { position: pos, estimate: i18n.t('chat:capacity.queuedEstimate', { seconds: Math.max(1, Math.round(wait)) }) })
        : i18n.t('chat:capacity.queued', { position: pos, estimate: i18n.t('chat:capacity.queuedNoEstimate') }),
    };
  }
  if (event === 'started') {
    const waited = Math.round((Number(data.waited_ms) || 0) / 1000);
    return { patch: { phase: 'started', waited_ms: Number(data.waited_ms) || 0 },
             step: waited > 0 ? i18n.t('chat:capacity.startedWaited', { seconds: waited }) : i18n.t('chat:capacity.started') };
  }
  if (event === 'retrying') {
    const attempt = Number(data.attempt) || 1;
    const max = Number(data.max_attempts) || attempt;
    const wait = Math.max(1, Math.round(Number(data.wait_s) || 5));
    return {
      patch: { phase: 'retrying', attempt, max_attempts: max, wait_s: wait,
               reason: data.reason || i18n.t('chat:capacity.modelBusy') },
      step: i18n.t('chat:capacity.retrying', {
        reason: data.reason || i18n.t('chat:capacity.modelBusy'),
        attempt, max, wait: i18n.t('chat:capacity.stepRetryWait', { seconds: wait }),
      }),
    };
  }
  return { patch: { phase: 'idle' }, step: '' };
}

// ── 标题派生 ──────────────────────────────────────────────────────

/**
 * 标题截断口径（与 `deriveTitle` 同一个 30 字上限）。
 * 单独提出是为了让建会话时还能用首条提问直接当初始标题（那时消息数组还没成形）。
 */
export function clipConversationTitle(text: string): string {
  const t = String(text || '').slice(0, 30);
  return t.length < String(text || '').length ? t + '...' : t;
}

/** 从会话首条用户消息派生标题；没有用户消息时返回 undefined（不编造“新对话”）。 */
export function deriveTitle(messages: ChatMessage[]): string | undefined {
  const firstUser = messages.find(m => m.role === 'user');
  return firstUser ? clipConversationTitle(firstUser.content) : undefined;
}

// ── 会话入库投影 ──────────────────────────────────────────────────

/**
 * 会话入库投影的前端侧镜像（只省带宽，不是权威口径）。
 *
 * 权威规则在 backend/core/conversation_store.py:project_message()（服务端写入前必过），
 * 这里的上限与它保持一致：工具原始返回体/思考链不是用户资产而是中间产物，
 * 实测占会话体积 ~50%（tool_calls.result 22% + process 14% + thinking 13%），
 * 把整份数组 PUT 上去时先截一刀，避免每次保存都上传几百 KB 无人可看的明细。
 */
export const PERSIST_TOOL_RESULT_MAX = 4000;
export const PERSIST_THINKING_MAX = 4000;

export function clipForPersist(value: unknown, max: number): { value: unknown; clipped: boolean } {
  if (typeof value !== 'string') return { value, clipped: false };
  return value.length > max ? { value: value.slice(0, max) + '…', clipped: true } : { value, clipped: false };
}

/**
 * 写回会话前的消息投影（两个入口同一口径）。
 *
 * 侧边栏过去用的是一份**白名单**投影（只留 role/content/thinking/error/tool_calls/
 * progressStages/handledBy/gate），于是 process 时间线、trace_id、message_uuid、
 * executionStats、errorKind 等字段在侧边栏的会话里从来没落过库 —— 刷新一次就丢。
 * 改成与 Chat 同源的黑名单式投影：只裁体积、不删语义字段。
 */
export function projectMessagesForPersist(messages: ChatMessage[]): any[] {
  return messages.map(m => {
    const slim: any = { ...m };
    // Keep full result (SQL already has LIMIT 1000)
    if (slim.result) {
      slim.result = {
        columns: slim.result.columns,
        row_count: slim.result.row_count,
        elapsed_ms: slim.result.elapsed_ms,
        rows: slim.result.rows || [],
      };
    }
    // 工具原始返回体按上限截断（预览仍在 result_preview，明细在工作区产物里）
    if (Array.isArray(slim.tool_calls) && slim.tool_calls.length) {
      slim.tool_calls = slim.tool_calls.map((tc: any) => {
        if (!tc || typeof tc !== 'object' || tc.result === undefined) return tc;
        const raw = typeof tc.result === 'string' ? tc.result : JSON.stringify(tc.result);
        const { value, clipped } = clipForPersist(raw, PERSIST_TOOL_RESULT_MAX);
        return clipped ? { ...tc, result: value, result_truncated: true } : { ...tc, result: value };
      });
    }
    // 思考链同理截断
    if (typeof slim.thinking === 'string' && slim.thinking) {
      const { value, clipped } = clipForPersist(slim.thinking, PERSIST_THINKING_MAX);
      slim.thinking = value;
      if (clipped) slim.thinking_truncated = true;
    }
    // 原始模型输出与正文同值就是同一份文本的第三份拷贝，不重复上传
    if (typeof slim.ai_raw_response === 'string'
      && slim.ai_raw_response === (slim.content ?? slim.reply)) {
      delete slim.ai_raw_response;
    }
    // Keep RAG detail arrays for inline details
    if (slim.rag) {
      slim.rag = {
        rag_source: slim.rag.rag_source,
        table_info: slim.rag.table_info,
        table_info_count: slim.rag.table_info_count,
        column_metadata: slim.rag.column_metadata,
        column_metadata_count: slim.rag.column_metadata_count,
        saved_datasets: slim.rag.saved_datasets,
        business_terms: slim.rag.business_terms,
        business_terms_count: slim.rag.business_terms_count,
        datasets_count: slim.rag.datasets_count,
      };
    }
    // 附件仅持久化工作区引用,本地 blob 预览地址不入库
    if (slim.attachments) {
      slim.attachments = slim.attachments.map(({ blobUrl: _blobUrl, ...rest }: any) => rest);
    }
    // reportable 是服务端读取时重算的展示派生标记, 不回存会话 JSON
    delete slim.reportable;
    delete slim.reportable_reason;
    // 决策建议同样不回存：回放走 /decisions/query/turn-advice（实例是唯一来源，
    // 不把同一份建议复制进会话历史正文）
    delete slim.decision_advice;
    return slim;
  });
}

// ── SSE 事件 → 消息补丁 ───────────────────────────────────────────

/** 一次流式回合里跨事件累积的量（思考/正文增量、done 快照、error 事件文案）。 */
export interface StreamAccumulator {
  streamingText: string;
  streamingThinking: string;
  doneData: any | null;
  /**
   * error 事件**不中断读流**：后端每条 error 之后必发同文案的 done（带 tool_calls / gate /
   * trace_id 等元信息）。提前 throw 会让已流式输出的正文连同这些元信息一起被丢弃，
   * 用户只看到一张错误卡 —— 中断要显式暴露，但不该把跑出来的结果一并抹掉。
   */
  streamError: string;
}

export function createStreamAccumulator(seed?: {
  text?: string; thinking?: string;
}): StreamAccumulator {
  // seed 只有一处用途：**续跑同一张卡**（撞时长上限后点「继续」）。增量累加器从空串
  // 起步会让新回合的第一个 token 把已输出的半截正文整体盖掉（历史缺陷口径），所以
  // 续跑时要把上一条的正文/思考灌进起点，让“接着写”真的是接着写。
  return {
    streamingText: seed?.text || '',
    streamingThinking: seed?.thinking || '',
    doneData: null, streamError: '',
  };
}

/** 单个事件的副作用：消息替换 + 顶层状态补丁 + 排队/重试可见状态。 */
export interface StreamEffect {
  /** 替换最后一条 assistant 消息；本事件不涉及消息时为 undefined */
  message?: ChatMessage;
  /** 可直接并入 set() 的顶层状态补丁（只含本事件真正要改的键） */
  top?: {
    loadingStep?: string;
    loading?: boolean;
    capabilities?: any;
    contextCompacting?: boolean;
  };
  /** 排队/重试可见状态（与现有 capacity 合并，不整体覆盖） */
  capacity?: Partial<CapacityState>;
}

/**
 * 把一个 SSE 事件折成「最后一条 assistant 消息的新值 + 顶层副作用」。
 *
 * 纯函数（只写 acc）：不碰 store，调用方各自决定怎么 set。
 * `last` 不是 assistant 消息时一律不改消息（与两侧旧实现一致）。
 */
export function applyStreamEvent(
  event: string, data: any, last: ChatMessage | undefined, acc: StreamAccumulator,
): StreamEffect {
  const isAssistant = !!last && last.role === 'assistant';
  switch (event) {
    case 'capabilities':
      return { top: { capabilities: data } };

    case 'progress': {
      const stage = data.stage || '';
      const prev = last?.progressStages || [];
      return {
        top: { loadingStep: data.message },
        message: isAssistant
          ? {
              ...last!,
              progressStages: [...prev, {
                stage, message: data.message || '', timestamp: Date.now(),
                elapsed: data.elapsed, step: data.step,
              }],
              activeStage: stage,
            }
          : undefined,
      };
    }

    case 'thinking': {
      acc.streamingThinking += data.text;
      return {
        message: isAssistant
          ? {
              ...last!,
              thinking: acc.streamingThinking,
              process: appendThinkingToProcess(last!.process, data.text),
            }
          : undefined,
      };
    }

    case 'token': {
      acc.streamingText += data.text;
      return { message: isAssistant ? { ...last!, content: acc.streamingText } : undefined };
    }

    case 'tool_start': {
      // 执行层工具调用开始:时间线追加 pending 步骤,并记入有序 process
      if (!isAssistant) return {};
      const prev = last!.tool_calls || [];
      return {
        message: {
          ...last!,
          tool_calls: [...prev, {
            step: prev.length + 1,
            tool_call_id: data.tool_call_id,
            tool: data.tool,
            arguments: data.arguments,
            // 委派产生的步骤带归属徽标（服务端只给展示名）：不带上它就看不出“这段是外援干的”。
            ...(data.produced_by ? { produced_by: data.produced_by } : {}),
          }],
          process: [...(last!.process || []), {
            kind: 'tool' as const,
            tool_call_id: data.tool_call_id,
            step: prev.length + 1,
          }],
        },
      };
    }

    case 'tool_result': {
      // 执行层工具调用结果:按 tool_call_id 回填对应步骤
      if (!isAssistant) return {};
      const updated = (last!.tool_calls || []).map(tc =>
        tc.tool_call_id && tc.tool_call_id === data.tool_call_id
          ? {
              ...tc,
              result: data.error ? undefined : data.output,
              result_preview: (data.output || '').slice(0, 200),
              knowledge: data.knowledge || undefined,
              error: data.error || undefined,
              elapsed: data.elapsed,
            }
          : tc
      );
      return { message: { ...last!, tool_calls: updated } };
    }

    case 'ask_user': {
      // 模型向用户提问（口径缺失/多义）：渲染选项卡，**本轮不收尾** —— 工具调用同流挂起，
      // 作答经 /chat/ask/{id}/respond 交回那次调用，模型接着本轮推理。
      // 同一个 request_id 会再来一次（status=answered/expired/cancelled）：按位合并，不重建卡片。
      // **不能在这里把 loading 置 false**：本轮还在等作答，提前解锁会让用户发新消息并撞 409。
      if (!isAssistant) return {};
      const prev = last!.pendingAsk;
      const incomingQuestions = Array.isArray(data.questions) && data.questions.length
        ? data.questions.map((q: any) => ({
          question: String(q?.question || ''),
          options: Array.isArray(q?.options) ? q.options.map((o: any) => String(o)) : [],
        })) : null;
      return {
        message: {
          ...last!,
          pendingAsk: {
            request_id: data.request_id || prev?.request_id || '',
            // 状态更新事件（answered/cancelled）不带问题与候选，而 chat_service 会把缺失
            // 字段填成 ""/[]：必须用 || 与长度判，不能 ?? —— 否则空串把原问题抹掉（卡片变空）。
            question: data.question || prev?.question || '',
            options: (Array.isArray(data.options) && data.options.length)
              ? data.options : (prev?.options ?? []),
            questions: incomingQuestions || prev?.questions,
            waitSeconds: data.wait_seconds ?? prev?.waitSeconds,
            status: (data.status || 'waiting') as AskStatus,
            // 服务端状态事件不带已提交答案：保留本地已记的回显（模型拿到的是哪句话）
            answer: data.answer || prev?.answer,
            answers: data.answers || prev?.answers,
          },
        },
      };
    }

    case 'sql_approval':
      // SOLO档 审批档下 execute_sql 同流挂起：只带审批单 id / digest / 治理结论档位，
      // **SQL 不进 SSE 也不进消息**（审批卡走专用 REST 取）。与 ask_user 同范式：
      // 不在这里把 loading 置 false（本流还在等决定），超时才把卡片标成 expired。
      return {
        message: isAssistant
          ? {
              ...last!,
              pendingApproval: {
                // 同口径：expired 状态事件不带 digest/verdict（服务端会填 ""），
                // 拿 || + prev 兜住，否则 approval_id 被抹成 0、审批卡去取 /sql-approvals/0。
                approval_id: Number(data?.approval_id) || last!.pendingApproval?.approval_id || 0,
                digest: String(data?.digest || last!.pendingApproval?.digest || ''),
                verdict: String(data?.verdict || last!.pendingApproval?.verdict || ''),
                waitSeconds: data?.wait_seconds ?? last!.pendingApproval?.waitSeconds,
                status: String(data?.status || 'waiting'),
              },
            }
          : undefined,
      };

    case 'context':
      // CLI autoCompact 正在进行/已压缩：进度条走 indeterminate 动画。
      // 压缩后的占用数值由 done 事件带回（回合中间发控制请求会抢同一读流，不值得冒险）
      return { top: { contextCompacting: data?.event === 'compacting' } };

    case 'capacity': {
      // 排队 / 自动重试：位置、预计等待、第几次重试都是服务端给的实况
      const { patch, step } = capacityPatch(data);
      return { capacity: patch, ...(step ? { top: { loadingStep: step } } : {}) };
    }

    case 'done':
      // 延后到流结束统一结算（正文/工具清单/统计都以此为准）
      acc.doneData = data;
      return {};

    case 'error':
      acc.streamError = data.message || i18n.t('chat:store.serverError');
      console.error('[SSE] error event:', acc.streamError);
      return {};

    default:
      return {};
  }
}

// ── 回合收场 ──────────────────────────────────────────────────────

/**
 * 续跑回合的统计合并（只用于 resumeFrom 分支）。
 *
 * 一张卡现在代两个服务端回合：时长/次数求和（否则“跑了 300s 又跑 180s”显示成 180s，
 * 与 trace 对不上），`timed_out`/`turn_limit_seconds` 取新一回合的事实（旧的已被继续接掉）。
 * 不猜：两边都没给的键保持 undefined。
 */
function mergeResumeStats(prev: any, next: any): any {
  if (!prev) return next;
  if (!next) return prev;
  const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : 0);
  const has = (v: unknown) => typeof v === 'number' && Number.isFinite(v);
  const merged: any = { ...next };
  if (has(prev.num_turns) || has(next.num_turns)) merged.num_turns = num(prev.num_turns) + num(next.num_turns);
  if (has(prev.duration_ms) || has(next.duration_ms)) merged.duration_ms = num(prev.duration_ms) + num(next.duration_ms);
  if (has(prev.elapsed_ms) || has(next.elapsed_ms)) merged.elapsed_ms = num(prev.elapsed_ms) + num(next.elapsed_ms);
  if (has(prev.queries) || has(next.queries)) merged.queries = num(prev.queries) + num(next.queries);
  if (prev.timed_out || next.timed_out) merged.timed_out = true;
  const pr = prev.tool_rounds; const nr = next.tool_rounds;
  if (pr || nr) {
    merged.tool_rounds = {
      limit: nr?.limit ?? pr?.limit,
      count: num(pr?.count) + num(nr?.count),
      blocked: num(pr?.blocked) + num(nr?.blocked),
    };
  }
  return merged;
}

/** 续跑时合并工具清单：上一回合已完成的在前，新回合的接在后并重排 step 序号。 */
function mergeResumeToolCalls(prevCalls: any[], nextCalls: any[]): any[] {
  const prev = prevCalls || [];
  const seen = new Set(prev.map(tc => tc?.tool_call_id).filter(Boolean));
  const fresh = (nextCalls || []).filter(tc => !tc?.tool_call_id || !seen.has(tc.tool_call_id));
  return [...prev, ...fresh.map((tc, i) => ({ ...tc, step: prev.length + i + 1 }))];
}

/**
 * done 定稿：用服务端权威快照重写最后一条 assistant 消息。
 *
 * 失败回合（超时/中断/执行失败）**不得清空已流式输出的正文**：错误必须显式暴露，
 * 但不是把已经跑出来的答案一并抹掉只剩错误卡。
 */
export function finalizeAssistantMessage(args: {
  doneData: any;
  existing: ChatMessage | undefined;
  acc: StreamAccumulator;
  question: string;
  elapsed: number;
  /**
   * 撞时长上限后点「继续」：新回合的输出**续写进原来那张卡**（而不是另起一轮对话）。
   * 传进来的是发起续跑那一刻的上一回合快照（`existing` 在流式过程中已被改过，
   * 不能再拿来当“上一回合”）。
   */
  resumeFrom?: ChatMessage;
}): { message: ChatMessage; doneError: string; partialText: string; capacityExhausted: boolean } {
  const { doneData, existing, acc, question, elapsed, resumeFrom } = args;
  const { streamingText, streamingThinking, streamError } = acc;
  // done 携带完整清单优先(后端权威);否则保留流式聚合结果
  const rawDoneCalls = (doneData.tool_calls && doneData.tool_calls.length > 0)
    ? doneData.tool_calls : undefined;
  // 续跑：done 只带本回合的清单，直接拿它会抹掉上一回合已完成的 11 次调用（用户
  // 看着像“工具全丢了”）；流式期间已累在 existing 上，所以没 done 清单时用 existing。
  const finalToolCalls = resumeFrom
    ? mergeResumeToolCalls(resumeFrom.tool_calls || [], rawDoneCalls || existing?.tool_calls || [])
    : (rawDoneCalls || existing?.tool_calls);
  // 内容型字段：新回合有则以新为准，没有则保留上一回合（续跑不是重来，
  // 不能把已经取到的表/SQL/分析抹掉只剩一张空卡）。
  const keep = <T,>(next: T, prev: T | undefined): T | undefined => (next === undefined || next === null || next === '' ? prev : next);
  const finalChartType = resumeFrom ? keep(doneData.chart_type, resumeFrom.chart_type) : doneData.chart_type;
  // streamError 只在 done 本身没给出成功回复时才生效（避免先到的 error 事件覆盖正常结果）
  const doneError = doneData.error || doneData.result?.error
    || (streamError && !doneData.reply ? streamError : '');
  const partialText = streamingText || existing?.content || '';
  // 失败分类由服务端给（前端不猜错误文案）：繁忙/限流类才拿“重试本轮/切换模型”出口，
  // 否则用户分不清是自己问法问题还是平台过载。
  const doneKind = doneData.error_kind || (doneError ? 'failed' : undefined);
  const capacityExhausted = !!doneError && (doneData.retryable === true
    || doneKind === 'provider_busy' || doneKind === 'rate_limited' || doneKind === 'capacity');
  const message: ChatMessage = {
    role: 'assistant',
    content: doneError ? partialText : (doneData.reply || streamingText),
    question: resumeFrom ? (resumeFrom.question || question) : question,  // Save original user question for re-execute
    intent: resumeFrom ? keep(doneData.intent, existing?.intent ?? resumeFrom.intent) : doneData.intent,
    // 错误回合服务端会把错误文案同时塞进 reply；已有正文时不再重复承载，
    // 避免错误文案以「正常回答」的身份进渲染与持久化
    reply: doneError ? undefined : doneData.reply,
    sql: resumeFrom
      ? (doneData.error ? undefined : keep(doneData.sql, resumeFrom.sql))
      : (doneData.error ? undefined : doneData.sql),
    warnings: resumeFrom
      ? [...new Set([...(resumeFrom.warnings || []), ...(doneData.warnings || [])])]
      : doneData.warnings,
    thinking: doneData.thinking || streamingThinking,
    rag: resumeFrom ? keep(doneData.rag, resumeFrom.rag) : doneData.rag,
    result: resumeFrom ? keep(doneData.result, resumeFrom.result) : doneData.result,  // Result from SSE stream (auto-executed on backend)
    chart_type: finalChartType,
    brief: resumeFrom ? keep(doneData.brief, resumeFrom.brief) : doneData.brief,
    tokens: resumeFrom ? keep(doneData.tokens, resumeFrom.tokens) : doneData.tokens,
    // 耗时口径以服务端为准（done.stats.elapsed_ms 与 trace.duration_ms 同源）：
    // 浏览器 Date.now() 差值在长回合里会与实际跑满时间差出十几秒，
    // 同一个回合两套数字就没法归因（服务端没给时退回本地计时，仅缺精度不改结论）。
    // 续跑时两个回合都要算进来，否则“跑了 300s 又跑 180s”的卡只显示 180s。
    elapsed_ms: ((typeof doneData.stats?.elapsed_ms === 'number' && doneData.stats.elapsed_ms > 0)
      ? doneData.stats.elapsed_ms : elapsed) + (resumeFrom ? (resumeFrom.elapsed_ms || 0) : 0),
    viewMode: finalChartType && finalChartType !== 'table' ? 'chart' : 'table',
    ai_raw_response: doneData.ai_raw_response || streamingText,
    timings: doneData.timings,
    error: doneError,
    progressStages: existing?.progressStages,
    activeStage: 'completed',
    analysis: resumeFrom ? keep(doneData.analysis, resumeFrom.analysis) : doneData.analysis,
    workflow_info: resumeFrom ? keep(doneData.workflow_info, resumeFrom.workflow_info) : doneData.workflow_info,
    tool_calls: finalToolCalls,
    // 本轮技能正文加载事实（服务端决议）：消息落库后聚合进会话侧栏徽标
    skills_loaded: doneData.skills_loaded,
    skills_attached: doneData.skills_attached,
    skills_fetched: doneData.skills_fetched,
    // 本轮生效的分析场景与“点了但没生效”的拒因（服务端注入决议）：侧栏卡片的事实源。
    // 键缺失时**保持缺失**（对旧服务端：那是“没记账”而不是“没选场景”，侧栏要分开说）；
    // 键在则走 toSceneRefs 归一（裸 id 数组/JSON 字符串不归一会让渲染层直接抛错）。
    scenes_used: doneData.scenes_used == null ? undefined
      : toSceneRefs(doneData.scenes_used).map(r => ({ id: r.id, title: r.title, pinned: r.pinned })),
    scenes_rejected: doneData.scenes_rejected == null ? undefined
      : toSceneRefs(doneData.scenes_rejected).map(r => ({ id: r.id, title: r.title, reason: r.reason })),
    // 本轮委派事实（主 AS-BOT 协调了谁）与“点名了但没能协调上”的智能体：同样区分
    // “键缺失 = 旧服务端没记账”与“空数组 = 本轮真的没委派”。
    delegations: doneData.delegations == null ? undefined : doneData.delegations,
    agents_rejected: doneData.agents_rejected == null ? undefined : doneData.agents_rejected,
    // 可观测关联键:赞踩反馈据此写入 adh_message_feedback 并能在 Trace 详情回显
    trace_id: doneData.trace_id,
    message_uuid: doneData.message_uuid,
    // 前置意图漏斗：处理方与判定快照（历史回放同样带徽章）
    handledBy: doneData.handled_by,
    gate: doneData.gate,
    // 选项卡必须在 done 定稿时**继承**：这里构造的是一条全新消息，漏了这一行，
    // 用户刚要点选项时卡片就在 done 事件里凭空消失（提问内容还在，但点不动了）。
    // 同流挂起下 done 意味着本轮已结束（墙钟到点/模型提前收尾）：仍标 expired，
    // 否则卡片会停在“等待作答”而已经没有 handler 在接，用户点了只会报错。
    pendingAsk: expireIfWaiting(existing?.pendingAsk),
    // 审批卡同口径继承（漏了就是 done 一到、用户还没来得及点执行，卡片就没了）
    pendingApproval: existing?.pendingApproval && (existing.pendingApproval.status || 'waiting') === 'waiting'
      ? { ...existing.pendingApproval, status: 'expired' } : existing?.pendingApproval,
    // 报告入口标记(服务端判定, 只有真产出过数据/分析的回合才给按钮)
    reportable: doneData.reportable,
    reportable_reason: doneData.reportable_reason,
    // 决策建议卡（服务端已判定，无该字段=本轮不相关，不渲染）
    decision_advice: doneData.decision_advice,
    // 有序时间线:流式 process 与最终 tool_calls 对齐,对不上则丢弃回落旧展示
    process: reconcileProcess(existing?.process, finalToolCalls),
    executionStats: resumeFrom
      ? { ...mergeResumeStats(resumeFrom.executionStats, doneData.stats),
          tool_call_count: finalToolCalls?.length ?? doneData.stats?.tool_call_count }
      : doneData.stats,
    // 续跑事实：卡片上要看得见“这一轮曾撞上限并被告知继续”（no-silent-degradation §2）
    resumedTurns: resumeFrom ? (resumeFrom.resumedTurns || 0) + 1 : undefined,
    errorKind: doneError ? (doneKind as ChatMessage['errorKind']) : undefined,
    retryable: doneError ? !!doneData.retryable : undefined,
    retry_after_s: doneError ? doneData.retry_after_s : undefined,
    retry_attempts: doneData.stats?.retry_attempts ?? doneData.retry_attempts,
  };
  return { message, doneError, partialText, capacityExhausted };
}

/**
 * 流结束却没收到 done：显式报错，同时保留断流前已输出的正文。
 *
 * 「没收到 done 就是异常」不能因为已有部分正文就静默当正常结束 —— 用户必须知道
 * 这条回答没跑完；已经读到的内容也不能丢。
 */
export function interruptedAssistantMessage(
  existing: ChatMessage | undefined, acc: StreamAccumulator,
): ChatMessage {
  const base = existing && existing.role === 'assistant' ? existing : { role: 'assistant' as const, content: '' };
  return {
    ...base,
    content: acc.streamingText || base.content || '',
    error: acc.streamError || i18n.t('chat:store.noDoneEvent'),
    warnings: [...(base.warnings || []), i18n.t('chat:store.sseIncomplete')],
  };
}

/** 用户取消：只补「已取消」提示与耗时，不动已输出的正文。 */
export function cancelledAssistantMessage(
  existing: ChatMessage | undefined, elapsed: number,
): ChatMessage {
  const base = existing && existing.role === 'assistant' ? existing : { role: 'assistant' as const, content: '' };
  return {
    ...base,
    warnings: [...(base.warnings || []), i18n.t('chat:store.cancelled')],
    elapsed_ms: elapsed,
  };
}

/**
 * 异常收场（断连 / 解析失败）：补错误但不重置正文。
 *
 * `mergeable=false`（上一条是用户消息，或已有 SQL 结果卡）时返回一条新的空 assistant，
 * 由调用方决定是覆盖还是追加。
 */
export function failedAssistantMessage(
  prev: ChatMessage | undefined, errorMessage: string, elapsed: number,
): { message: ChatMessage; mergeable: boolean } {
  const mergeable = !!prev && prev.role === 'assistant' && !prev.sql;
  return {
    mergeable,
    message: {
      ...(mergeable ? prev! : {}),
      role: 'assistant',
      content: prev?.content || '',
      error: errorMessage,
      elapsed_ms: elapsed,
    },
  };
}

// ── ask_user 作答 / 执行权释放轮询（两侧同源）─────────────────────

/**
 * 选项卡状态机（同流挂起）：
 * waiting=本轮在等你作答、submitting=已点确认正在送达、answered=已交回本轮推理、
 * expired=等待超时或本轮已结束（作答退化为新一轮消息）、cancelled=用户主动取消。
 */
export type AskStatus = 'waiting' | 'submitting' | 'answered' | 'expired' | 'cancelled';

/** done 已到但卡片还停在“等作答”：标成 expired（不静默留一张点不动的卡）。 */
export function expireIfWaiting<T extends { status?: string }>(ask: T | undefined): T | undefined {
  if (!ask) return ask;
  const status = ask.status || 'waiting';
  return status === 'waiting' || status === 'submitting'
    ? { ...ask, status: 'expired' } as T : ask;
}

/**
 * 载入历史会话时的交互卡归位（选项卡 + 审批卡）。
 *
 * 随消息落库的 pendingAsk/pendingApproval 属于**上一回合**，而那条 SSE 已随刷新/切会话
 * 断掉，没人在等。留着 waiting 会让卡片显示“本轮正在等你作答”，点下去只能报错 ——
 * 一律标 expired，让用户看到真实的可用出口（再点会作为新消息发出）。
 */
export function demoteStaleInteractions(messages: ChatMessage[]): ChatMessage[] {
  return messages.map(m => {
    const ask = expireIfWaiting(m.pendingAsk);
    const ap = expireIfWaiting(m.pendingApproval);
    if (ask === m.pendingAsk && ap === m.pendingApproval) return m;
    return { ...m, pendingAsk: ask, pendingApproval: ap };
  });
}

/**
 * 把作答交回**仍在挂起的那次 ask_user 调用**（POST /chat/ask/{id}/respond）。
 *
 * 返回三种事实，调用方必须分开处理：
 * - delivered：本轮继续推理，不新开一轮（不渲染用户气泡）；
 * - gone：已没人在等（超时/回合结束/服务重启）→ 退化为新一轮消息并**显式告知**；
 * - failed：其它错误（网络/服务端异常）→ 保留卡片可重试，不丢用户输入。
 */
export async function submitAskResponse(args: {
  requestId: string; answer: string; conversationId: number | null; action?: 'answer' | 'cancel';
}): Promise<{ outcome: 'delivered' | 'gone' | 'failed'; detail: string }> {
  try {
    await client.post(`/chat/ask/${args.requestId}/respond`, {
      answer: args.answer, action: args.action || 'answer',
      conversation_id: args.conversationId || 0,
    });
    return { outcome: 'delivered', detail: '' };
  } catch (e: any) {
    const status = Number(e?.response?.status || 0);
    const detail = String(e?.response?.data?.detail || '').trim();
    if (status === 404 || status === 409 || status === 410) return { outcome: 'gone', detail };
    return { outcome: 'failed', detail };
  }
}

/**
 * 按 request_id 更新选项卡（传 null = 整张卡抹掉）：Chat 与侧边 AS-BOT 共用一份实现。
 *
 * 两侧过去各写一份 `messages.map(...)`，其中一侧漏落库、另一侧多点一下就直接发送；
 * 收进这里之后，状态机只有一处可变。
 */
export function withAskPatch(
  messages: ChatMessage[], requestId: string,
  patch: Partial<NonNullable<ChatMessage['pendingAsk']>> | null,
): ChatMessage[] {
  return messages.map(m => {
    if (m.pendingAsk?.request_id !== requestId) return m;
    if (!patch) return { ...m, pendingAsk: undefined };
    return { ...m, pendingAsk: { ...m.pendingAsk, ...patch } };
  });
}

// 「本轮已结束、只能作为新消息重发」时的有界等待参数：同流挂起下正常不会走到这里，
// 只有 gone 分支需要等旧流真正收尾（执行权释放）才能发新消息；超时必须显式报错。
export const ASK_WAIT_POLL_INTERVAL_MS = 200;
export const ASK_WAIT_TIMEOUT_MS = 180000;

/**
 * 有界等待某个「还在忙」的判定变为不忙；返回是否真的空闲了。
 *
 * `isBusy` 由调用方从自己的 store 读（loading / stopping）；这里只负责轮询与上限，
 * 保证两个入口的等待口径逐字相同。
 */
export async function waitUntilIdle(
  isBusy: () => boolean, timeoutMs: number = ASK_WAIT_TIMEOUT_MS,
): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (!isBusy()) return true;
    await new Promise(r => setTimeout(r, ASK_WAIT_POLL_INTERVAL_MS));
  }
  return !isBusy();
}

// 「正在停止…」轮询参数：点停止只是断开 SSE，后端要先确认在跑的工具任务与
// SDK 子进程已收尾才会释放执行权（典型几秒，最坏到整轮跑完）。
// 超过上限就如实报错，不静默放开输入框让用户反复撞 409。
export const STOP_POLL_INTERVAL_MS = 1000;
export const STOP_CONFIRM_TIMEOUT_MS = 120000;

/**
 * 有界轮询会话执行权是否已释放。
 *
 * 查不到状态 ≠ 已停止：按“未确认”返回，由调用方显式提示，不假装成功。
 */
export async function pollExecutionRelease(
  conversationId: number, timeoutMs: number = STOP_CONFIRM_TIMEOUT_MS,
): Promise<{ released: boolean; queryFailed: boolean }> {
  const deadline = Date.now() + timeoutMs;
  let released = false;
  let queryFailed = false;
  while (Date.now() < deadline) {
    try {
      const { data } = await client.get('/pipeline/send/status', {
        params: { conversation_id: conversationId },
      });
      if (!data?.busy) { released = true; break; }
    } catch {
      queryFailed = true;
      break;
    }
    await new Promise(r => setTimeout(r, STOP_POLL_INTERVAL_MS));
  }
  return { released, queryFailed };
}
