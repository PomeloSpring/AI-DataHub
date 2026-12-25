import { useState, useRef, useEffect, useCallback } from 'react';
import { X, Send, Loader2, Bot, Plus, History, Trash2, ExternalLink } from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
// 单条消息渲染的唯一实现处（与工作空间 Chat 共用）：执行过程限高窗口/全屏查看、
// 执行统计摘要条、ask_user 交互卡、按 errorKind 给下一步的错误卡都在这里。
// 侧边栏过去自写了一份 MessageBubble，这些全都没有 —— 不再各写一套气泡。
import ChatMessageItem from '../chat/ChatMessageItem';
import MessageActions from '../chat/MessageActions';
import { CapacityNotice } from '../chat/CapacityNotice';
import BotAvatar from '../chat/BotAvatar';
import WaitingIndicator from '../chat/WaitingIndicator';
import BackToBottomButton from '../chat/BackToBottomButton';
import { useStickToBottom } from '../../hooks/useStickToBottom';
import { useAsBotStore } from '../../stores/asBotStore';
import { useThemeStore, applyTheme } from '../../stores/themeStore';
import { hasPerm } from '../../stores/permissionStore';
import { useChatStore } from '../../stores/chatStore';
import type { ChatMessage } from '../../stores/chatStore';
import { useTranslation } from 'react-i18next';

/**
 * AS-BOT 聊天面板 — 抽屉(variant=drawer)与全屏独立标签页(fullscreen)复用同一实现.
 *
 * 与工作空间 Chat 的关系：**能力同源、作用域不同**。消息渲染与流式解析都走共享实现
 * （`components/chat/ChatMessageItem` + `lib/chatStream`），本文件只保留侧边栏独有的部分：
 * 面板开关、后台静默任务横幅、历史浮层、跳转工作空间、以及 `workspace_id=0` 的全局语境。
 *
 * 页面级动作（附件、3D 预览、删除本轮、报告草稿、存工作空间、分析/预测、转文档、切换模型）
 * 一律**不传**给共享组件 —— 没传的能力不渲染按钮，不给一个点了调不通的入口。
 */
export default function AsBotPanel({ fullscreen = false }: { fullscreen?: boolean }) {
  const { t } = useTranslation('ui');
  const {
    panelOpen, messages, loading, loadingStep, stopping, capacity,
    sendMessage, cancelMessage, retryLastTurn,
    continueLastTurn, dismissTurnError,
    respondToAsk, cancelAsk, setViewMode,
    closePanel, newConversation,
    conversations, conversationId, switchConversation, deleteConversation, loadConversations,
    backgroundTasks, tasksError, refreshBackgroundTasks, refreshConversation,
    studioAccess, loadStudioAccess,
  } = useAsBotStore();

  const [input, setInput] = useState('');
  const [showHistory, setShowHistory] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const { theme } = useThemeStore();
  const navigate = useNavigate();

  // 跳转到工作空间 Chat 的对应会话：会话 id 经 sessionStorage 一次性携带
  // （与首页 home_question 同惯例），由 Chat 挂载时消费并 switchConversation。
  const jumpToWorkspaceConversation = () => {
    const conv = conversations.find((c) => c.id === conversationId);
    const wsId = conv?.workspace_id || useChatStore.getState().selectedWorkspaceId || 0;
    if (conversationId != null) sessionStorage.setItem('asbot_open_conversation', String(conversationId));
    closePanel();
    navigate(wsId ? `/ws/${wsId}/chat` : '/ask');
  };

  // 全屏独立标签页：挂载即加载会话（不依赖抽屉的 openPanel）
  useEffect(() => {
    if (fullscreen) { void loadConversations(); void refreshBackgroundTasks(); }
  }, [fullscreen]);

  // Studio 授权判据：全屏路由不经过 AsBotButton，这里自己拉一次
  useEffect(() => { void loadStudioAccess(); }, []);

  // 后台静默任务（如『生成本体模型』）：面板只是观察者，开关面板不影响执行；
  // 有任务在跑时轮询任务清单与当前会话转录（进度事实源 = 服务端会话消息）
  const runningTasks = backgroundTasks.filter((t) => t.status === 'running');
  const currentTaskRunning = runningTasks.some((t) => t.conversation_id === conversationId);
  useEffect(() => {
    if (!(fullscreen || panelOpen) || !runningTasks.length) return;
    const timer = setInterval(() => {
      void refreshBackgroundTasks();
      if (conversationId != null) void refreshConversation(conversationId);
    }, 3000);
    return () => clearInterval(timer);
  }, [fullscreen, panelOpen, runningTasks.length, conversationId, refreshBackgroundTasks, refreshConversation]);

  // 应用主题到全屏页面
  useEffect(() => { applyTheme(theme); }, [theme]);

  // 滚动跟随：与工作空间 Chat 同一口径（hooks/useStickToBottom，判定不在这里重写）。
  // 旧实现是无条件 `scrollTop = scrollHeight`，后台 3s 轮询 refreshConversation 一刷新
  // 就把正在上翻看历史的人弹回底部——上翻不打断、只有自己的新提问才主动跳底。
  const getScrollViewport = useCallback(() => scrollRef.current, []);
  const { stickRef, showJumpButton, scrollToBottom, setStick } = useStickToBottom(getScrollViewport, messages.length);
  const prevMsgCountRef = useRef(0);
  const prevConvIdRef = useRef<number | null | undefined>(undefined);
  const lastMsg = messages[messages.length - 1];
  const streamSig = lastMsg
    ? `${(lastMsg.thinking || '').length}:${(lastMsg.content || '').length}:${lastMsg.tool_calls?.length || 0}`
    : '';
  useEffect(() => {
    const convChanged = conversationId !== prevConvIdRef.current;
    const newMessage = messages.length > prevMsgCountRef.current;
    if (convChanged) {
      // 切换/打开会话：整段转录被替换 → 瞬时定位到底部并恢复跟随。
      setStick(true);
      scrollToBottom('auto');
    } else if (newMessage && lastMsg?.role === 'user') {
      // 自己发出的新提问 → 强制跟随到底部。
      setStick(true);
      scrollToBottom('smooth');
    } else if (stickRef.current) {
      // 流式增长 / 助手消息入列 / 轮询刷新 → 仅贴底时跟随。
      scrollToBottom('auto');
    }
    prevMsgCountRef.current = messages.length;
    prevConvIdRef.current = conversationId;
  }, [messages.length, conversationId, streamSig]);

  // Focus input when panel opens
  useEffect(() => {
    if ((fullscreen || panelOpen) && inputRef.current) {
      setTimeout(() => inputRef.current?.focus(), 300);
    }
  }, [panelOpen, fullscreen]);

  const handleSend = () => {
    const text = input.trim();
    if (!text || loading) return;
    setInput('');
    sendMessage(text);
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  // 后台任务在跑时，最后一条同样按“流式中”渲染（面板只是观察者，进度来自轮询）
  const streaming = loading || currentTaskRunning;

  /** 消息操作行：侧边栏只给复制（赞踩/转文档/报告草稿都要工作空间的落库入口，不在这里给死按钮）。 */
  const renderActions = (idx: number, msg: ChatMessage) => {
    const answer = String(msg.reply || '').trim() ? String(msg.reply) : String(msg.content || '');
    if (!answer.trim()) return null;
    return (
      <MessageActions
        markdown={answer}
        disabled={streaming && idx === messages.length - 1}
      />
    );
  };

  if (!fullscreen && !panelOpen) return null;

  // 抽屉：未授权 Studio 不渲染（入口同步隐藏；这里防 openTaskConversation 等旁路打开）
  if (!fullscreen && studioAccess !== true) return null;

  // 全屏标签页权限门禁：菜单与功能权限码(asbot:use) + Studio 授权双重裁决，
  // 任一不满足都不暴露会话能力（侧边 bot 只服务系统能力）
  if (fullscreen && (!hasPerm('asbot:use') || studioAccess !== true)) {
    return (
      <div className="h-screen w-full flex flex-col items-center justify-center gap-2 text-muted-foreground bg-background">
        <Bot className="h-10 w-10 opacity-30" />
        <p className="text-sm">{t("k_00c914423d")}</p>
      </div>
    );
  }

  const contentWidth = fullscreen ? 'max-w-3xl mx-auto w-full' : '';

  return (
    <div className={fullscreen
      ? 'h-screen w-full bg-background flex flex-col overflow-hidden'
      : 'fixed right-0 top-0 bottom-0 w-[420px] bg-background border-l shadow-2xl z-50 flex flex-col overflow-hidden animate-in slide-in-from-right duration-300'}>
      {/* Header */}
      <div className="flex items-center justify-between px-4 h-14 border-b shrink-0">
        <div className="flex items-center gap-2">
          <BotAvatar size={28} active={loading || stopping} />
          <span className="font-semibold text-sm">{t("k_73af8f3acd")}</span>
        </div>
        <div className="flex items-center gap-1">
          <Tooltip>
            <TooltipTrigger asChild>
              <Button variant="ghost" size="sm" className="h-8 w-8 p-0" onClick={() => { newConversation(); setShowHistory(false); }}>
                <Plus className="h-3.5 w-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>{t("k_1b7abf96f8")}</TooltipContent>
          </Tooltip>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button variant="ghost" size="sm" className="h-8 w-8 p-0" aria-pressed={showHistory}
                onClick={() => { setShowHistory(v => !v); if (!showHistory) void loadConversations(); }}>
                <History className="h-3.5 w-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>{t("k_19e0e3f3df")}</TooltipContent>
          </Tooltip>
          {!fullscreen && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button variant="ghost" size="sm" className="h-8 w-8 p-0" aria-label={t("k_f7c613c346")}
                  onClick={jumpToWorkspaceConversation}>
                  <ExternalLink className="h-4 w-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>{t("k_f7c613c346")}</TooltipContent>
            </Tooltip>
          )}
          {!fullscreen && (
            <Button variant="ghost" size="sm" className="h-8 w-8 p-0" onClick={closePanel}>
              <X className="h-4 w-4" />
            </Button>
          )}
        </div>
      </div>

      {/* 历史记录浮层 */}
      {showHistory && (
        <div className="border-b bg-muted/30 px-3 py-2 max-h-56 overflow-y-auto">
          <div className="flex items-center justify-between mb-1">
            <span className="text-xs font-medium text-muted-foreground">{t("k_68387cc3de")}</span>
            <button className="text-xs text-muted-foreground hover:text-foreground" onClick={() => setShowHistory(false)}>{t("k_5d5815647c")}</button>
          </div>
          {conversations.length === 0 ? (
            <p className="text-xs text-muted-foreground py-2">{t("k_77cf867de7")}</p>
          ) : (
            <div className="space-y-1">
              {conversations.map(c => (
                <div key={c.id}
                  className={`group flex items-center gap-2 rounded px-2 py-1.5 cursor-pointer text-sm hover:bg-muted ${c.id === conversationId ? 'bg-primary/10 text-primary' : ''}`}
                  onClick={() => { switchConversation(c.id); setShowHistory(false); }}>
                  <Bot className="h-3.5 w-3.5 shrink-0 opacity-60" />
                  <span className="flex-1 truncate">{c.title || '未命名'}</span>
                  {runningTasks.some((t) => t.conversation_id === c.id) && (
                    <span title={t("k_38dea8158e")} className="shrink-0 text-primary">
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    </span>
                  )}
                  <span className="text-[10px] text-muted-foreground shrink-0">{new Date(c.updated_at).toLocaleDateString()}</span>
                  <button
                    className="opacity-0 group-hover:opacity-100 text-muted-foreground hover:text-destructive shrink-0"
                    title={t("k_3755f56f2f")} aria-label={t("k_3559dc2da3")}
                    onClick={(e) => { e.stopPropagation(); void deleteConversation(c.id); }}>
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* 后台任务横幅：不靠弹层提醒，常驻可见；刷新失败也显式告知 */}
      {(runningTasks.length > 0 || tasksError) && (
        <div className="border-b bg-muted/40 px-3 py-2 space-y-1">
          {runningTasks.map((t) => (
            <button key={t.conversation_id} className="flex w-full items-center gap-2 text-left text-xs"
                    onClick={() => void switchConversation(t.conversation_id)}>
              <Loader2 className="h-3.5 w-3.5 animate-spin text-primary shrink-0" />
              <span className="shrink-0 font-medium">生成本体模型 · {t.datasource_name || '未命名数据源'}</span>
              <span className="flex-1 truncate text-muted-foreground">
                {(t.progress[t.progress.length - 1]?.detail) || '正在启动…'}
              </span>
            </button>
          ))}
          <div className="text-[11px] text-muted-foreground">{t("k_da36f6a15b")}</div>
          {tasksError && (
            <div className="text-[11px] text-amber-600">任务状态刷新失败：{tasksError}（下方进度可能不是最新）</div>
          )}
        </div>
      )}

      {/* Messages */}
      {/* 外层 relative 只承载「回到底部」悬浮层（不随内容滚动）；滚动仍只发生在一个容器里 */}
      <div className="relative flex-1 min-h-0">
      <div className="h-full overflow-y-auto overflow-x-hidden px-4 py-3" ref={scrollRef}>
        <div className={`space-y-4 ${contentWidth}`}>
          {messages.length === 0 && (
            <div className="text-center text-muted-foreground py-12 space-y-3">
              <BotAvatar size={56} className="mx-auto" />
              <div className="space-y-1">
                <p className="text-sm font-medium">{t("k_73af8f3acd")}</p>
                <p className="text-xs">{t("k_d850c2ef5d")}</p>
                <p className="text-xs text-muted-foreground/70">{t("k_1a002a2df9")}</p>
              </div>
              <div className="flex flex-wrap gap-2 justify-center pt-2">
                {['帮我构建本体模型', '查看系统能力', '列出已有本体'].map(q => (
                  <Button
                    key={q}
                    variant="outline"
                    size="sm"
                    className="h-7 text-xs"
                    onClick={() => { setInput(q); setTimeout(() => inputRef.current?.focus(), 100); }}
                  >
                    {q}
                  </Button>
                ))}
              </div>
            </div>
          )}

          {messages.map((msg, idx) => (
            <ChatMessageItem
              key={idx}
              msg={msg}
              idx={idx}
              isLast={idx === messages.length - 1}
              loading={streaming}
              stopping={stopping}
              conversationId={conversationId}
              // 420px 窄栏版式：头像/内边距/字号按窄栏收敛（能力与分支逻辑不变）
              compact
              onDrill={q => { setInput(q); inputRef.current?.focus(); }}
              onDeepAnalysis={(i, m) => {
                // 重发本轮对应的原始输入（不折返改写的文本），并显式绕过漏斗
                const q = m.question
                  || messages.slice(0, i).filter(mm => mm.role === 'user').pop()?.content
                  || '';
                if (q) void sendMessage(q, { forceAgent: true });
              }}
              onAskRespond={(requestId, response, answers) => { void respondToAsk(requestId, response, answers); }}
              onAskCancel={requestId => { void cancelAsk(requestId); }}
              onRetryTurn={() => { void retryLastTurn(); }}
              onContinueTurn={() => { void continueLastTurn(); }}
              onFillInput={q => { setInput(q); inputRef.current?.focus(); }}
              onDismissError={dismissTurnError}
              onResend={q => { void sendMessage(q); }}
              onViewModeChange={setViewMode}
              renderActions={renderActions}
            />
          ))}

          {/* 阶段文案 + 取消：等待指示只在最后一条不是助手气泡时补 ——
              助手气泡里已有同一个指示器（共享组件），两处都画就是双转圈。 */}
          {(loading || stopping) && (
            <div className="flex items-center gap-2">
              {(stopping || messages[messages.length - 1]?.role !== 'assistant') && (
                <WaitingIndicator
                  size="sm"
                  label={stopping ? '正在停止上一轮…' : loadingStep || undefined}
                />
              )}
              <Button
                variant="ghost"
                size="sm"
                className="h-6 text-xs ml-auto"
                onClick={cancelMessage}
                disabled={stopping}
              >
                {stopping ? '正在停止…' : '取消'}
              </Button>
            </div>
          )}
        </div>
      </div>
      {/* 回到底部：离开底部够远才给（与 Chat 同一组件、同一判定）；后台轮询刷新不再把上翻的人拽下去 */}
      <BackToBottomButton
        show={showJumpButton}
        loading={loading || stopping}
        onScrollToBottom={() => scrollToBottom('smooth')}
        className={`px-4 ${contentWidth}`}
      />
      </div>

      {/* Input */}
      <div className="border-t px-4 py-3 shrink-0">
        <div className={contentWidth}>
          {/* 排队/重试提示：与 Chat 同一组件、同一锚位（挂在输入区上方） */}
          <CapacityNotice
            state={capacity}
            onCancel={loading || capacity.phase === 'queued' || capacity.phase === 'retrying' ? cancelMessage : undefined}
            onRetry={() => { void retryLastTurn(); }}
          />
          <div className="flex gap-2">
            <Input
              ref={inputRef}
              value={input}
              onChange={e => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder={stopping ? '上一轮正在停止，请稍候…' : '输入消息... (Enter 发送)'}
              className="flex-1 h-9 text-sm"
              disabled={loading || stopping}
            />
            <Button
              size="sm"
              className="h-9 w-9 p-0"
              disabled={!input.trim() || loading || stopping}
              onClick={handleSend}
            >
              {(loading || stopping) ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Send className="h-4 w-4" />
              )}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}
