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

export function createStreamAccumulator(): StreamAccumulator {
  return { streamingText: '', streamingThinking: '', doneData: null, streamError: '' };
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

    case 'ask_user':
      // 模型向用户提问（口径缺失/多义）：渲染选项卡，用户点选或自由输入作答。
      // **不能在这里把 loading 置 false**：本轮流还在收尾（提问后不再放行任何工具，
      // 但 done 还没到），提前解锁会让用户在同一条流未结束时发新消息并撞 409。
      // 作答由 store 的 respondToAsk 在本轮结束后作为**新一轮普通消息**发出，
      // 不走同流 resume，也不存在 /api/pipeline/ask/respond 端点。
      return {
        message: isAssistant
          ? {
              ...last!,
              pendingAsk: {
                request_id: data.request_id,
                question: data.question,
                options: data.options || [],
              },
            }
          : undefined,
      };

    case 'sql_approval':
      // SOLO档 审批档下 execute_sql 挂起：只带审批单 id / digest / 治理结论档位，
      // **SQL 不进 SSE 也不进消息**（审批卡走专用 REST 取）。与 ask_user 同范式：
      // 不在这里把 loading 置 false（本流还没收尾），用户决定后作为**系统事件**回灌。
      return {
        message: isAssistant
          ? {
              ...last!,
              pendingApproval: {
                approval_id: Number(data?.approval_id) || 0,
                digest: String(data?.digest || ''),
                verdict: String(data?.verdict || ''),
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
}): { message: ChatMessage; doneError: string; partialText: string; capacityExhausted: boolean } {
  const { doneData, existing, acc, question, elapsed } = args;
  const { streamingText, streamingThinking, streamError } = acc;
  // done 携带完整清单优先(后端权威);否则保留流式聚合结果
  const finalToolCalls = (doneData.tool_calls && doneData.tool_calls.length > 0)
    ? doneData.tool_calls
    : existing?.tool_calls;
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
    question: question,  // Save original user question for re-execute
    intent: doneData.intent,
    // 错误回合服务端会把错误文案同时塞进 reply；已有正文时不再重复承载，
    // 避免错误文案以「正常回答」的身份进渲染与持久化
    reply: doneError ? undefined : doneData.reply,
    sql: doneData.error ? undefined : doneData.sql,
    warnings: doneData.warnings,
    thinking: doneData.thinking || streamingThinking,
    rag: doneData.rag,
    result: doneData.result,  // Result from SSE stream (auto-executed on backend)
    chart_type: doneData.chart_type,
    brief: doneData.brief,
    tokens: doneData.tokens,
    // 耗时口径以服务端为准（done.stats.elapsed_ms 与 trace.duration_ms 同源）：
    // 浏览器 Date.now() 差值在长回合里会与实际跑满时间差出十几秒，
    // 同一个回合两套数字就没法归因（服务端没给时退回本地计时，仅缺精度不改结论）。
    elapsed_ms: (typeof doneData.stats?.elapsed_ms === 'number' && doneData.stats.elapsed_ms > 0)
      ? doneData.stats.elapsed_ms : elapsed,
    viewMode: doneData.chart_type && doneData.chart_type !== 'table' ? 'chart' : 'table',
    ai_raw_response: doneData.ai_raw_response || streamingText,
    timings: doneData.timings,
    error: doneError,
    progressStages: existing?.progressStages,
    activeStage: 'completed',
    analysis: doneData.analysis,
    workflow_info: doneData.workflow_info,
    tool_calls: finalToolCalls,
    // 本轮技能正文加载事实（服务端决议）：消息落库后聚合进会话侧栏徽标
    skills_loaded: doneData.skills_loaded,
    skills_attached: doneData.skills_attached,
    skills_fetched: doneData.skills_fetched,
    // 可观测关联键:赞踩反馈据此写入 adh_message_feedback 并能在 Trace 详情回显
    trace_id: doneData.trace_id,
    message_uuid: doneData.message_uuid,
    // 前置意图漏斗：处理方与判定快照（历史回放同样带徽章）
    handledBy: doneData.handled_by,
    gate: doneData.gate,
    // 选项卡必须在 done 定稿时**继承**：这里构造的是一条全新消息，漏了这一行，
    // 用户刚要点选项时卡片就在 done 事件里凭空消失（提问内容还在，但点不动了）。
    pendingAsk: existing?.pendingAsk,
    // 审批卡同口径继承（漏了就是 done 一到、用户还没来得及点执行，卡片就没了）
    pendingApproval: existing?.pendingApproval,
    // 报告入口标记(服务端判定, 只有真产出过数据/分析的回合才给按钮)
    reportable: doneData.reportable,
    reportable_reason: doneData.reportable_reason,
    // 决策建议卡（服务端已判定，无该字段=本轮不相关，不渲染）
    decision_advice: doneData.decision_advice,
    // 有序时间线:流式 process 与最终 tool_calls 对齐,对不上则丢弃回落旧展示
    process: reconcileProcess(existing?.process, finalToolCalls),
    executionStats: doneData.stats,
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

// ── ask_user 作答 / 执行权释放轮询（两侧同源） ─────────────────────

// 「等本轮流结束再发下一条消息」的有界等待参数：ask_user 事件发生在回合中间，
// 同一时刻发新消息会撞 409（执行权未释放）。只等一个有限时间，超时必须显式报错，
// 不静默把用户的答案吞掉。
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
