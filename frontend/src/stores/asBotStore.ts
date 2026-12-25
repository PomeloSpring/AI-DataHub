import { create } from 'zustand';
import client from '../api/client';
import i18n, { localeHeaders } from '@/i18n';
import { listOntologyGenerateTasks, type GenerateTask } from '../api/ontology';
import { toast } from '@/lib/toast';
import { toLocalIso } from '@/lib/format';
// 流式解析/定稿/入库投影的唯一实现处（工作空间 Chat 与侧边 AS-BOT 面板共用）。
// 侧边栏过去自己另写了一份只认 7 种事件的解析：ask_user / capacity / capabilities 被静默丢弃，
// 有序时间线 process 与 errorKind / retryable / executionStats 从来没落到消息上 ——
// 同一句话在两个入口看到的结果不一样，而差异全在“用户以为两边一样”的地方。
import {
  deriveTitle, clipConversationTitle, projectMessagesForPersist,
  createStreamAccumulator, applyStreamEvent,
  finalizeAssistantMessage, interruptedAssistantMessage,
  cancelledAssistantMessage, failedAssistantMessage,
  pollExecutionRelease, waitUntilIdle,
  submitAskResponse, withAskPatch, demoteStaleInteractions,
  STOP_CONFIRM_TIMEOUT_MS,
} from '@/lib/chatStream';
import { IDLE_CAPACITY, useChatStore } from './chatStore';
import type { CapacityState, ChatMessage } from './chatStore';

// AS-BOT 面板与智能问数同一载体、不同入口：会话历史合并共用，
// 设计会话绑定只校验归属（user_id），不再需要入口哨兵。

/**
 * 会话站点范围：与工作空间 Chat **同源**（角色数据源授权的派生视图，不另造第二套裁决）。
 *
 * 为什么侧边栏必须带站点：服务端 `scoped_metadata` 按「会话绑定源 或 聚合态」算可见域。
 * 侧边栏会话 `datasource_id=0` 且不传 `site_code` → 非聚合态 → `src_ids=[0]` →
 * `_model_visible` 里所有 business 本体（要求模型触达源 ∩ src_ids 非空）被整体过滤，
 * 只回系统本体并标 `incomplete_scope`，于是「对比两个业务本体」这类需求在侧边栏
 * **结构上做不了** —— 不是权限问题、也不是没建模。
 *
 * 带上站点后候选仍局限在角色授权集内（`bind_resources` 只在 allowed 内解析），
 * 不放大任何权限；授权集为空时依旧 fail-closed。
 */
/**
 * 侧边 bot 固定使用 Studio（系统能力）AS-BOT —— 侧边 bot 就是为系统能力而用的。
 *
 * 为什么不走「不传 key 的默认解析」：默认路径只读角色绑定（永不读授权表），拿到的是
 * 问数 bot；侧边栏要的是系统能力面，必须**显式点名 Studio**（显式 key 才查
 * adh_role_as_bot_grants）。未授权时后端 `resolve_as_bots` 直接 PermissionError，
 * 前端入口同时不渲染 —— 两条路都 fail-closed，不存在「静默回退成问数 bot」。
 *
 * 点名哪个 key 由后端下发的 `chat_surface === 'studio'` 决定，**不写死字面量**：
 * 表面是配置事实（管理员可改可改名），写死 key 会让改名的 Studio 助手当场失联。
 * 历史缺陷正是拿 `as_bot_key === 'studio'` 与 `grant_source === 'extra'` 当表面判据 ——
 * 前者禁止改名，后者让任何"被额外授权的问数助手"错穿 Studio 外壳。
 */
export const studioSurfaceKeyOf = (list: Array<Record<string, any>> | null | undefined): string =>
  (list || []).find((w: any) => String(w?.chat_surface || '').toLowerCase() === 'studio'
    && w?.available !== false)?.as_bot_key || '';

const resolveSiteCode = async (): Promise<string> => {
  const chat = useChatStore.getState();
  if (!chat.sitesLoaded) {
    // 侧边栏可能从没进过 Chat：主动拉一次可查站点（失败显式记在 chat.siteError，不静默当无站点）
    await chat.loadAuthorizedSites(0);
  }
  return useChatStore.getState().selectedSiteCode || '';
};

// ── Types ──────────────────────────────────────────────────────────

export interface AsBotConversation {
  id: number;
  title: string;
  workspace_id: number;
  datasource_id: number;
  as_bot_key?: string;
  created_at: string;
  updated_at: string;
}

// 侧边 bot 不继承角色默认 AS-BOT：固定 Studio 表面（见 studioSurfaceKeyOf）

interface AsBotState {
  // Panel state
  panelOpen: boolean;
  /** 当前用户是否被授权 Studio（null = 判据尚未加载）。无授权则侧边 bot 不可用。 */
  studioAccess: boolean | null;
  /** Studio 表面 AS-BOT key（'' = 没有可达的 Studio 表面，一切入口 fail-closed 关闭） */
  studioAsBotKey: string;
  /** 判据加载失败原因：失败不得静默当成“无权限”（入口要能告诉用户为什么没了）。 */
  studioAccessError: string;
  // Messages（与工作空间 Chat 同一份消息类型：同一 SSE 端点、同一渲染组件）
  messages: ChatMessage[];
  loading: boolean;
  loadingStep: string;
  abortController: AbortController | null;
  /** 已点“取消”但后端尚未释放执行权（断连后收尾核验中）。 */
  stopping: boolean;
  /** 排队/重试可见状态（SSE `capacity` 事件驱动；与 Chat 同源）。 */
  capacity: CapacityState;
  // Conversation history (persisted to adh_conversations; 两入口合并共用)
  conversationId: number | null;
  conversations: AsBotConversation[];
  executorSessionId: string | null;
  // 后台静默任务（如『生成本体模型』）：执行在服务端，面板开关不影响它，面板只负责呈现
  backgroundTasks: GenerateTask[];
  tasksError: string;

  // Actions
  togglePanel: () => void;
  openPanel: () => void;
  closePanel: () => void;
  /**
   * `systemEvent`：系统产生的事件正文（不是用户输入），服务端注入回合提示词的
   * 「系统事件」段；`resumeAssistant`：本轮输出续写回最后那张卡（撞时长上限后点「继续」）。
   */
  sendMessage: (text: string, opts?: {
    forceAgent?: boolean; systemEvent?: string; resumeAssistant?: boolean;
  }) => Promise<void>;
  cancelMessage: () => void;
  waitForExecutionRelease: (conversationId: number) => Promise<void>;
  /** ask_user 交互卡：作答经 `/chat/ask/{id}/respond` 交回**仍在挂起的那次工具调用**（与 Chat 同源）。 */
  respondToAsk: (requestId: string, response: string, answers?: string[]) => Promise<void>;
  /** 放弃本次提问：告知服务端“用户取消了”，再清卡（不改正文、不发新消息）。 */
  cancelAsk: (requestId: string) => Promise<void>;
  /** 结果卡视图切换（图表/明细/画像/SQL）。 */
  setViewMode: (idx: number, mode: NonNullable<ChatMessage['viewMode']>) => void;
  /** 重试最后一轮：先摘掉待重试的那一轮再原样重发（否则记录里会出现两条一样的提问）。 */
  retryLastTurn: () => Promise<void>;
  /** 继续被时长上限中止的那一轮：不摘原轮次，把「继续」作为新一轮消息发出（与 Chat 同口径）。 */
  continueLastTurn: () => Promise<void>;
  /** 关掉错误卡（选择不继续）：只隐卡片，正文与中断事实保留。 */
  dismissTurnError: (idx: number) => void;
  loadStudioAccess: () => Promise<void>;
  loadConversations: () => Promise<void>;
  newConversation: () => void;
  switchConversation: (convId: number) => Promise<void>;
  deleteConversation: (convId: number) => Promise<void>;
  clearMessages: () => void;
  /** 打开面板并定位到后台任务的会话（生成入口提交后直接看这里） */
  openTaskConversation: (convId: number) => Promise<void>;
  /** 刷新后台任务清单（失败不静默：记 tasksError 供面板提示） */
  refreshBackgroundTasks: () => Promise<void>;
  /** 静默重拉当前会话消息（轮询后台任务进度；不中断交互流） */
  refreshConversation: (convId: number) => Promise<void>;
}

export const useAsBotStore = create<AsBotState>((set, get) => ({
  panelOpen: false,
  messages: [],
  loading: false,
  loadingStep: '',
  abortController: null,
  stopping: false,
  capacity: IDLE_CAPACITY,
  conversationId: null,
  conversations: [],
  executorSessionId: null,
  backgroundTasks: [],
  tasksError: '',
  studioAccess: null,
  studioAccessError: '',
  studioAsBotKey: '',

  togglePanel: () => set(state => ({ panelOpen: !state.panelOpen })),
  openPanel: () => {
    set({ panelOpen: true });
    void get().loadConversations();
    void get().refreshBackgroundTasks();
  },
  closePanel: () => set({ panelOpen: false }),

  clearMessages: () => get().newConversation(),

  newConversation: () => {
    get().abortController?.abort();
    set({
      conversationId: null, messages: [], executorSessionId: null,
      loading: false, loadingStep: '', abortController: null, capacity: IDLE_CAPACITY,
    });
  },

  loadStudioAccess: async () => {
    try {
      // workspace_id=0 → 服务端解析为用户默认工作空间（与建会话同口径）
      const { data } = await client.get('/chat/as-bots', { params: { workspace_id: 0 } });
      const list = Array.isArray(data) ? data : [];
      const studioKey = studioSurfaceKeyOf(list);
      set({ studioAccess: !!studioKey, studioAsBotKey: studioKey, studioAccessError: '' });
    } catch (e: any) {
      set({
        studioAccess: false,
        studioAsBotKey: '',
        studioAccessError: e?.response?.data?.detail || e?.message || 'Studio 授权状态加载失败',
      });
      // 失败不得静默当成“无权限”（入口会消失，用户必须知道为什么）
      toast.error(i18n.t('chat:store.asBotPermsFailed'));
    }
  },

  loadConversations: async () => {
    // 只列 Studio 的会话：侧边 bot 只服务系统能力，混入问数会话会让人以为切过去就能用。
    // 判据尚未加载（面板可能先于 loadStudioAccess 打开）时先补一次；绝不拿空 key 去列 ——
    // 空 key 在服务端走的是"非显式路径"，会把问数会话混进这个只该装系统能力的清单。
    let studioKey = get().studioAsBotKey;
    if (!studioKey) {
      await get().loadStudioAccess();
      studioKey = get().studioAsBotKey;
    }
    if (!studioKey) {
      set({ conversations: [] });
      return;
    }
    try {
      const { data } = await client.get('/chat/conversations',
        { params: { workspace_id: 0, as_bot_key: studioKey } });
      set({ conversations: Array.isArray(data) ? data : [] });
    } catch { toast.error(i18n.t('chat:store.convListFailed')); }
  },

  refreshBackgroundTasks: async () => {
    try {
      const items = await listOntologyGenerateTasks(true);
      set({ backgroundTasks: items, tasksError: '' });
    } catch (e: any) {
      // 轮询失败不弹错（会反复刷），但必须可见：面板横幅提示“状态刷新失败”
      set({ tasksError: e?.response?.data?.detail || e?.message || '后台任务状态刷新失败' });
    }
  },

  openTaskConversation: async (convId) => {
    set({ panelOpen: true });
    await get().loadConversations();
    await get().switchConversation(convId);
    void get().refreshBackgroundTasks();
  },

  refreshConversation: async (convId) => {
    const st = get();
    // 交互流进行中不插手（不得把用户自己的回答刷掉），也不在已切走的会话上回写
    if (st.loading || st.conversationId !== convId) return;
    try {
      const { data } = await client.get(`/chat/conversations/${convId}`);
      if (get().conversationId !== convId) return;
      set({ messages: Array.isArray(data?.messages) ? demoteStaleInteractions(data.messages) : get().messages });
    } catch {
      // 保留上一次成功视图，下轮重试；失败事实由 tasksError 统一提示
    }
  },

  switchConversation: async (convId) => {
    get().abortController?.abort();
    const switching = new AbortController();
    set({ abortController: switching, loading: false });
    try {
      const { data } = await client.get(`/chat/conversations/${convId}`);
      if (get().abortController !== switching) return;
      const msgs = demoteStaleInteractions(Array.isArray(data.messages) ? data.messages : []);
      set({
        conversationId: convId, messages: msgs, executorSessionId: null,
        abortController: null, capacity: IDLE_CAPACITY,
      });
    } catch {
      if (get().abortController !== switching) return;
      set({ abortController: null });
      toast.error(i18n.t('chat:store.switchFailed'));
    }
  },

  deleteConversation: async (convId) => {
    try {
      await client.delete(`/chat/conversations/${convId}`);
      if (get().conversationId === convId) get().newConversation();
      set(state => {
        const conversations = state.conversations.filter(c => c.id !== convId);
        return state.conversationId === convId
          ? { conversations, conversationId: null, messages: [], executorSessionId: null }
          : { conversations };
      });
    } catch (e: any) {
      const detail = e.response?.data?.detail;
      toast.error(typeof detail === 'string' ? detail : i18n.t('chat:store.deleteFailed'));
    }
  },

  sendMessage: async (text: string, opts?: {
    forceAgent?: boolean; systemEvent?: string; resumeAssistant?: boolean;
  }) => {
    const state = get();
    const systemEvent = String(opts?.systemEvent || '').trim();
    // 续跑（点「继续」）：不建新行，输出续写回最后那条 assistant 卡；同时立刻收起错误卡
    // （用户已决定继续，卡片还挂着可点的「取消」是状态没归位）。
    const resumeAssistant = !!opts?.resumeAssistant;
    const resumeIdx = resumeAssistant ? state.messages.length - 1 : -1;
    const resumeTarget = resumeIdx >= 0 ? state.messages[resumeIdx] : undefined;
    if (resumeAssistant && (resumeTarget?.role !== 'assistant' || !systemEvent)) {
      toast.error(i18n.t('chat:store.continueTargetMissing'));
      return;
    }
    if (state.loading || (!resumeAssistant && !text.trim())) return;
    if (state.stopping) {
      toast.error(i18n.t('chat:store.stoppingWait'));
      return;
    }

    const userMsg: ChatMessage = { role: 'user', content: text };
    const currentMessages = state.messages;
    const resumeBase = resumeAssistant && resumeTarget ? { ...resumeTarget } : undefined;

    const abortController = new AbortController();
    const ownsRequest = () => get().abortController === abortController;
    set({
      loading: true,
      loadingStep: i18n.t('chat:store.analyzingIntent'),
      messages: resumeAssistant
        ? currentMessages.map((m, i) => (i === resumeIdx
          ? { ...m, error: '', errorKind: undefined, errorDismissed: false, retryable: undefined } : m))
        : [...currentMessages, userMsg],
      abortController,
    });

    // Studio 表面 key（按 chat_surface 解析，不写死字面量）。解析不到就显式停手：
    // 宁可这一轮不发，也不能悄悄按角色默认（问数）bot 发出去 = 用户以为在用系统能力。
    const studioKey = get().studioAsBotKey;
    if (!studioKey) {
      set(s => ({
        loading: false, loadingStep: '', abortController: null,
        messages: [...s.messages, { role: 'assistant', content: '',
          error: i18n.t('chat:store.asBotStudioSurfaceMissing') }],
      }));
      return;
    }

    // 站点范围（与 Chat 同源）：必须在建会话与发流之前定下来
    const siteCode = await resolveSiteCode();

    // 首次发送惰性建会话(空会话不落库); 建失败不阻断对话, 仅本轮不持久化
    let convId = get().conversationId;
    if (!convId) {
      try {
        const { data } = await client.post('/chat/conversations', {
          workspace_id: 0, datasource_id: 0,  // workspace_id=0 未指定 → 服务端解析为用户默认工作空间
          // 会话归属 Studio：未授权时服务端 403（不静默落成问数 bot 的会话）
          as_bot_key: studioKey,
          site_code: siteCode,
          // 首条提问当初始标题：建会话到本轮结束之间列表不能一直显示“新对话”
          title: clipConversationTitle(resumeBase?.question || text),
        });
        if (!ownsRequest() || abortController.signal.aborted) return;
        convId = data.id;
        set(s => ({
          conversationId: data.id,
          conversations: [{ id: data.id, title: data.title, workspace_id: data.workspace_id || 0, datasource_id: 0,
            as_bot_key: data.as_bot_key || '', created_at: data.created_at, updated_at: data.created_at },
            ...s.conversations],
        }));
      } catch {
        if (ownsRequest()) {
          set(s => ({ loading: false, abortController: null, loadingStep: '',
            messages: [...s.messages, { role: 'assistant', content: '', error: i18n.t('chat:store.createFailedNotSent') }] }));
        }
        return;
      }
    }

    // 持久化当前转录到会话(标题取首条用户消息); 投影口径与 Chat 同源（只裁体积、不删语义字段）
    const persist = async () => {
      if (!convId || get().conversationId !== convId || abortController.signal.aborted) return;
      const msgs = get().messages;
      const title = deriveTitle(msgs);
      try {
        await client.put(`/chat/conversations/${convId}`, {
          messages: projectMessagesForPersist(msgs),
          ...(title ? { title } : {}),
        });
        set(s => ({ conversations: s.conversations.map(c => c.id === convId ? { ...c, updated_at: toLocalIso() } : c) }));
      } catch { toast.error(i18n.t('chat:store.saveFailed')); }
    };

    const history = currentMessages.map(m => ({
      role: m.role,
      content: m.content,
    }));

    const token = localStorage.getItem('token');

    const requestBody = {
      question: text,
      // 系统事件（**不是用户输入**）：续跑指令这类系统产生的内容走这里，与 /api/chat 同口径
      ...(systemEvent ? { system_event: systemEvent } : {}),
      history,
      pipeline_mode: 'agent',
      workspace_id: 0,
      conversation_id: convId || 0,
      // 固定 Studio：每轮都显式传（服务端按显式 key fail-closed 复核授权，不吃会话默认值）
      as_bot_key: studioKey,
      // 会话站点：不带则服务端把业务本体整体排除（见 resolveSiteCode）
      site_code: siteCode,
      // 「转深度分析」：只绕开前置分流，不关任何数据/权限护栏
      force_agent: !!opts?.forceAgent,
    };

    const startTime = Date.now();

    try {
      const response = await fetch('/api/pipeline/send/stream', {
        method: 'POST',
        signal: abortController.signal,
        headers: {
          'Content-Type': 'application/json',
          // fetch 不经过 axios 拦截器：界面语言必须显式带（同 chatStore 的 SSE 入口）
          ...localeHeaders(),
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: JSON.stringify(requestBody),
      });

      if (!ownsRequest()) { await response.body?.cancel(); return; }
      if (!response.ok) {
        // 服务端错误带可诊断 detail（HTTPException），必须透传给用户，不得只报状态码
        let reason = '';
        try {
          const body = await response.json();
          const d = body?.detail ?? body?.error ?? body?.message;
          if (typeof d === 'string') reason = d;
          else if (d != null) reason = JSON.stringify(d);
        } catch { /* 非 JSON 响应体（如网关错误页）忽略 */ }
        throw new Error(reason
          ? i18n.t('chat:store.sendFailedReason', { status: response.status, reason })
          : i18n.t('chat:store.sendFailedHttp', { status: response.status }));
      }

      const reader = response.body!.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      // 跨事件累积量（正文/思考增量、done 快照、error 事件文案）由共享解析层持有
      const acc = createStreamAccumulator(resumeBase
        ? { text: resumeBase.content || '', thinking: resumeBase.thinking || '' } : undefined);

      // Insert empty assistant message for streaming
      // 续跑不插新卡：最后那条 assistant 就是本轮输出目标（事件与定稿都按“最后一条”寻址）。
      if (!resumeAssistant) {
        set(state => ({ messages: [...state.messages, { role: 'assistant', content: '', thinking: '' }] }));
      }

      let currentEvent = '';
      let dataBuffer = '';

      while (true) {
        const { done, value } = await reader.read();
        if (!ownsRequest()) { await reader.cancel(); return; }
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
            try {
              const data = JSON.parse(dataBuffer);
              // 事件语义集中在 lib/chatStream（两侧同一份）：这里只负责把补丁落到本面板的 state。
              const effect = applyStreamEvent(
                currentEvent, data, get().messages[get().messages.length - 1], acc,
              );
              if (effect.message || effect.top || effect.capacity) {
                set(state => {
                  const msgs = [...state.messages];
                  const lastIdx = msgs.length - 1;
                  if (effect.message && msgs[lastIdx]?.role === 'assistant') {
                    msgs[lastIdx] = effect.message;
                  }
                  // 共享层还会给出 capabilities / contextCompacting：侧边栏没有对应 UI，
                  // 排队与重试的可见文案已由 loadingStep 承载，不留“存了不生效”的状态。
                  const top: Partial<AsBotState> = {};
                  if (effect.top?.loadingStep !== undefined) top.loadingStep = effect.top.loadingStep;
                  if (effect.top?.loading !== undefined) top.loading = effect.top.loading;
                  return {
                    messages: msgs,
                    ...top,
                    ...(effect.capacity ? { capacity: { ...state.capacity, ...effect.capacity } } : {}),
                  };
                });
              }
            } catch (e) {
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
      if (!ownsRequest()) return;

      if (!doneData) {
        // 流结束却没收到 done：显式报错，同时保留断流前已输出的正文（不得静默当正常结束）
        console.error('[SSE] No done event received, stream ended unexpectedly');
        set(state => {
          const msgs = [...state.messages];
          const lastIdx = msgs.length - 1;
          if (msgs[lastIdx]?.role === 'assistant') {
            msgs[lastIdx] = interruptedAssistantMessage(msgs[lastIdx], acc);
          }
          return { messages: msgs, loading: false, loadingStep: '', abortController: null, capacity: IDLE_CAPACITY };
        });
        // 同异常收场：有正文就落库，不让刷新后连「跑到哪断的」都看不到
        if (streamingText) await persist();
        return;
      }

      // done 定稿口径在 lib/chatStream（与 Chat 同一份）：失败回合保留已输出正文、分类/可重试/时间线对齐
      const existing = get().messages[get().messages.length - 1];
      const { message: finalMsg, doneError, capacityExhausted } =
        finalizeAssistantMessage({
          doneData, existing, acc, question: text || resumeBase?.question || '',
          elapsed, resumeFrom: resumeBase,
        });

      set(state => {
        const msgs = [...state.messages];
        msgs[msgs.length - 1] = finalMsg;
        return {
          messages: msgs,
          loading: false,
          loadingStep: '',
          abortController: null,
          executorSessionId: null,
          capacity: capacityExhausted
            ? { ...state.capacity, phase: 'exhausted', reason: doneError } : IDLE_CAPACITY,
        };
      });
      await persist();
    } catch (e: any) {
      if (!ownsRequest()) return;
      const elapsed = Date.now() - startTime;

      if (e.name === 'AbortError') {
        set(state => {
          const msgs = [...state.messages];
          const lastIdx = msgs.length - 1;
          if (msgs[lastIdx]?.role === 'assistant') {
            msgs[lastIdx] = cancelledAssistantMessage(msgs[lastIdx], elapsed);
          }
          return { messages: msgs, loading: false, loadingStep: '', abortController: null, capacity: IDLE_CAPACITY };
        });
        await persist();
        return;
      }

      // 异常收场（断连 / 解析失败）同样不得丢掉已输出的正文
      const prev = get().messages[get().messages.length - 1];
      const { message: errorMsg, mergeable } =
        failedAssistantMessage(prev, e?.message || i18n.t('chat:store.serverError'), elapsed);
      set(state => {
        const msgs = [...state.messages];
        if (mergeable) msgs[msgs.length - 1] = errorMsg;
        else msgs.push(errorMsg);
        return { messages: msgs, loading: false, loadingStep: '', abortController: null, capacity: IDLE_CAPACITY };
      });
      // 已输出的正文是用户资产：本轮失败也要落库
      if (errorMsg.content.trim()) await persist();
    }
  },

  cancelMessage: () => {
    const { abortController, conversationId } = get();
    if (!abortController) return;
    // 先置 stopping 再 abort（与 chatStore 同一口径）：取消只是断开 SSE，
    // 后端要先确认工具任务与 SDK 子进程已收尾才会释放执行权。
    set({ stopping: true });
    abortController.abort();
    if (!conversationId) { set({ stopping: false }); return; }
    void get().waitForExecutionRelease(conversationId);
  },

  waitForExecutionRelease: async (conversationId) => {
    const { released, queryFailed } = await pollExecutionRelease(conversationId, STOP_CONFIRM_TIMEOUT_MS);
    // 用户已切走/新开会话：只清 stopping，不弹提示打断新的上下文
    if (get().conversationId !== conversationId) { set({ stopping: false }); return; }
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
    // 与 chatStore 同一套状态机（withAskPatch / submitAskResponse 都是共用的）：
    // 作答先送回答挂起中的那一次工具调用，只有本轮已结束时才退化为新消息。
    set(state => ({ messages: withAskPatch(state.messages, requestId, { status: 'submitting' }) }));
    const res = await submitAskResponse({
      requestId, answer: text, conversationId: get().conversationId, action: 'answer' });
    if (res.outcome === 'delivered') {
      set(state => ({ messages: withAskPatch(state.messages, requestId, {
        status: 'answered', answer: text,
        ...(answers && answers.length ? { answers } : {}),
      }) }));
      return;
    }
    if (res.outcome === 'gone') {
      // 没人在等了：显式告知后把作答作为新一轮普通消息发出，不静默吞掉。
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
    set(state => ({ messages: withAskPatch(state.messages, requestId, { status: 'waiting' }) }));
    toast.error(res.detail || i18n.t('chat:store.askSendFailed'));
  },

  cancelAsk: async (requestId) => {
    // 先告知服务端取消（否则本轮挂到超时），再清卡并落库防刷新复活。
    const convId = get().conversationId;
    const res = await submitAskResponse({
      requestId, answer: '', conversationId: convId, action: 'cancel' });
    const state = get();
    if (res.outcome === 'delivered') {
      const msgs = withAskPatch(state.messages, requestId, { status: 'cancelled' });
      set({ messages: msgs });
      if (!convId) return;
      void client.put(`/chat/conversations/${convId}`, { messages: projectMessagesForPersist(msgs) })
        .catch(() => toast.error(i18n.t('chat:store.saveFailed')));
      return;
    }
    const msgs = withAskPatch(state.messages, requestId, null);
    set({ messages: msgs });
    if (!convId) return;
    void client.put(`/chat/conversations/${convId}`, { messages: projectMessagesForPersist(msgs) })
      .catch(() => toast.error(i18n.t('chat:store.saveFailed')));
  },

  setViewMode: (idx, mode) => {
    set(state => {
      const msgs = [...state.messages];
      if (msgs[idx]) msgs[idx] = { ...msgs[idx], viewMode: mode };
      return { messages: msgs };
    });
  },

  retryLastTurn: async () => {
    const state = get();
    if (state.loading || state.stopping) return;
    const idx = [...state.messages].map(m => m.role).lastIndexOf('user');
    if (idx < 0) return;
    const question = (state.messages[idx].content || '').trim();
    if (!question) return;
    // 先摘掉待重试的那一轮再原样重发：sendMessage 会自己追加一条用户气泡，
    // 不摘就直接重发，记录里会出现两条一模一样的提问。
    set({ messages: state.messages.slice(0, idx) });
    await get().sendMessage(question);
  },

  continueLastTurn: async () => {
    const state = get();
    if (state.loading || state.stopping) return;
    // 本轮仍在收尾时发新消息会撞 409（执行权未释放）：超时必须显式告知，不静默吞掉。
    const idle = await waitUntilIdle(() => get().loading || get().stopping);
    if (!idle) {
      toast.error(i18n.t('chat:store.continueSendTimeout'));
      return;
    }
    // 续跑**不是用户又发了一句**：指令走系统事件，输出续写回原来那张执行过程卡
    // （与 Chat 同源，也与 ask_user 同口径）。
    await get().sendMessage('', {
      systemEvent: i18n.t('chat:store.continuePrompt'), resumeAssistant: true,
    });
  },

  dismissTurnError: (idx) => {
    const state = get();
    const msgs = state.messages.map((m, i) => (i === idx ? { ...m, errorDismissed: true } : m));
    set({ messages: msgs });
    const convId = state.conversationId;
    if (!convId) return;
    void client.put(`/chat/conversations/${convId}`, { messages: projectMessagesForPersist(msgs) })
      .catch(() => toast.error(i18n.t('chat:store.saveFailed')));
  },
}));
