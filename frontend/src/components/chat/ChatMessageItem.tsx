/**
 * ChatMessageItem — 工作空间 Chat 与侧边 AS-BOT 面板**共用**的单条消息渲染（唯一实现处）。
 *
 * 为什么必须共用：两个入口打的是同一个 SSE 端点、拿到的是同一种消息（`ChatMessage`）。
 * 过去侧边栏自己另写了一份 `MessageBubble`，于是「执行过程」是裸 `ProcessTimeline`
 * （没有限高窗口、没有全屏查看）、没有执行统计摘要条、没有 ask_user 交互卡、
 * 错误卡只有一行红字（拿不到 errorKind 的下一步建议）—— 同一句话在两个入口看到的
 * 样子不一样，而差异全在“用户以为两边一样”的地方。
 *
 * 这里把一条消息（用户气泡 + 助手气泡的全部分支）收成唯一实现；
 * **页面级**动作（存报告草稿、转文档、赞踩、结果卡存工作空间……）一律走可选 props：
 * Chat 传全量，侧边栏只传它真能兑现的那几个 —— 没传的能力**不渲染按钮**，
 * 不给一个点了调不通的入口（空承诺比没有更糟）。
 *
 * 纪律：新增/改动消息渲染分支只改这里一处；两侧不得再各写一套气泡。
 */
import { useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import {
  User, FileText, Box, Boxes, Workflow, Sparkles, Terminal, Trash,
  X, RefreshCw, BarChart3, Table, ClipboardList, Code,
  Download, Save, Lightbulb, TrendingUp, Clock, Zap, CheckCircle, Play, ChevronDown, Users,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Spinner } from '@/components/ui/spinner';
import ChartPicker from '../ChartPicker';
import { chartTypeLabel } from '../DashboardChart';
import MarkdownWithCharts from '../MarkdownWithCharts';
import ExecutionProcess from '../ExecutionProcess';
import { TurnScreenPreview } from '../ScreenPreviewEntry';
import InlineDetails from '../InlineDetails';
import DataGrid from '../DataGrid';
import DataProfileCard from '../DataProfileCard';
import SqlCard from '../SqlCard';
import { toCsv } from '@/lib/dataGrid';
import { extractFollowupHints, mergeFollowupHints } from '@/lib/followupHints';
import { formatDateTime } from '@/lib/format';
import StageCard from './StageCard';
import SqlApprovalCard from './SqlApprovalCard';
import BotAvatar from './BotAvatar';
import WaitingIndicator from './WaitingIndicator';
import MessageActions from './MessageActions';
import DocCard from './DocCard';
import { IntentGateBadge } from './IntentGateBadge';
import { kindLabelOf } from './StudioTargetMenu';
import type { SlashOptionsPayload } from './SlashCommandMenu';
import { hasModelStats, useChatStore } from '../../stores/chatStore';
import type { AttachmentInfo, ChatMessage } from '../../stores/chatStore';

// 附件 URL:待发/刚发送的本轮附件用本地 blob 预览;
// 历史消息附件按工作区相对路径走 session-file 伺服(带 token,供 <img>/three.js 加载)
export function attUrl(att: AttachmentInfo, conversationId?: number | null): string {
  if (att.blobUrl) return att.blobUrl;
  if (!att.path || !conversationId) return '';
  const token = localStorage.getItem('token');
  const base = `/api/chat/session-file?conversation_id=${conversationId}&path=${encodeURIComponent(att.path)}`;
  return token ? `${base}&token=${encodeURIComponent(token)}` : base;
}

// 图表类型标签与看板共用同一套 CHART_TYPES（经 chartTypeLabel 渲染期解析）；
// 前置为历史消息的旧类型别名（仅用于旧消息回放），文案只存 key。
const LEGACY_CHART_LABEL_KEYS: Record<string, 'page.chartLegacy.timeseries_table' | 'page.chartLegacy.timeseries_percent'
  | 'page.chartLegacy.timeseries_pivot' | 'page.chartLegacy.chord' | 'page.chartLegacy.map_heat'> = {
  timeseries_table: 'page.chartLegacy.timeseries_table',
  timeseries_percent: 'page.chartLegacy.timeseries_percent',
  timeseries_pivot: 'page.chartLegacy.timeseries_pivot',
  chord: 'page.chartLegacy.chord',
  // 地图热力(chat 图表卡专属,字模库地图瓦片 + 热力层)及其 LLM 常用别名
  map_heat: 'page.chartLegacy.map_heat', map: 'page.chartLegacy.map_heat', heatmap_map: 'page.chartLegacy.map_heat',
  geo_heatmap: 'page.chartLegacy.map_heat', map_heatmap: 'page.chartLegacy.map_heat',
};

// 错误卡按服务端分类给下一步（分类码与 capacity.classify_failure 同源）：
// 繁忙/限流是“平台过载”（稍后再试/换模型），failed 才是查配置。
// timeout 不列在这里：服务端文案已是一句“已达时长上限”，再补一行只是堆字，它的下一步是按钮。
// 文案只存 key，渲染期经 t() 取。
type ErrorKindKey = 'page.errorHint.provider_busy' | 'page.errorHint.rate_limited' | 'page.errorHint.capacity'
  | 'page.errorHint.aborted' | 'page.errorHint.failed';
const ERROR_KIND_HINT_KEYS: Record<string, ErrorKindKey> = {
  provider_busy: 'page.errorHint.provider_busy',
  rate_limited: 'page.errorHint.rate_limited',
  capacity: 'page.errorHint.capacity',
  aborted: 'page.errorHint.aborted',
  failed: 'page.errorHint.failed',
};

/**
 * ask_user 交互卡（**同流挂起**）：逐项确认/自定义 → 一并确认发送，作答送回本轮推理。
 *
 * 为什么仍是两段式：过去点一下选项就立刻把答案发出去，手滑没有任何反悔机会。
 * 现在点选只切换选中态（可改选、可再点一下取消、也可继续手输覆盖），按「确认发送」
 * 才上送；上送走 `/chat/ask/{id}/respond`，**不新开一轮**（本轮 SSE 还开着，时间线接着跑）。
 *
 * 多问题（questions 逐项带候选）：模型一次要确认多个互相独立的项时（通道/筛选口径/区间），
 * 每一项各自渲染候选与自定义输入，**逐项确认或自定义**，全部答完后点一次「确认发送」
 * 把整组答案一并送出（仍属于同一次 ask_user 调用的返回值）。单项旧消息（只有
 * question/options）按「一项」归一，渲染与提交口径与多问题同源。
 *
 * 状态机（与服务端 pending_interactions 同源）：waiting 可编辑 / submitting 已点确认在送达 /
 * answered 已交回本轮（回显作答）/ cancelled 用户取消 / expired 本轮不再等（再点一次会
 * 退化为新消息，store 里显式告知）。
 *
 * 独立成组件的两个理由：① 选中态随 `request_id` 重新挂载而自动重置（同一消息换一轮提问不会
 * 带着上一轮的旧选择）；② 替掉原先用 `document.querySelector('input[data-ask-reply]')` 跨组件
 * 取输入框值的写法 —— 同页出现多张卡时会拿错别人的输入。
 */
function AskUserCard({
  ask, enterClass, onSubmit, onCancel,
}: {
  ask: NonNullable<ChatMessage['pendingAsk']>;
  enterClass: string;
  onSubmit: (requestId: string, response: string, answers?: string[]) => void;
  onCancel: (requestId: string) => void;
}) {
  const { t } = useTranslation(['chat', 'common']);
  const questions = (ask.questions && ask.questions.length)
    ? ask.questions
    : [{ question: ask.question, options: ask.options || [] }];
  const multi = questions.length > 1;
  // 每项各自的作答草稿：选项点选与手输共享同一槽位（手输覆盖选项，再点选项覆盖手输）
  const [drafts, setDrafts] = useState<string[]>(() => questions.map(() => ''));
  // 答完后的展开态（默认收起）：用户口径「问题打完就不用再显示了」——
  // 选项卡是过程物，不是结论；但必须留展开入口，否则事后无法核对
  // “模型拿到的是哪句话、当初给了哪些候选”。
  const [open, setOpen] = useState(false);
  const status = ask.status || 'waiting';
  // 已送达/已取消的卡不得再改（本轮正在按这个口径跑）；expired 保留可提交，
  // 因为 store 会把它退化为新一轮消息 —— 不让用户的答案无处可去。
  const locked = status === 'submitting' || status === 'answered' || status === 'cancelled';
  const settled = status === 'answered' || status === 'cancelled';
  const trimmed = questions.map((_, i) => (drafts[i] || '').trim());
  // 多问题必须**逐项**都有答案（全选完/自定义完）才能一并发送，不允许拿空项冒充「确认过」
  const allAnswered = trimmed.length > 0 && trimmed.every(Boolean);
  const notice = status === 'submitting' ? t('page.askSubmitting')
    : status === 'answered' ? t('page.askAnswered')
      : status === 'cancelled' ? t('page.askCancelled')
        : status === 'expired' ? t('page.askExpired')
          : ask.waitSeconds ? t('page.askWaiting', { seconds: ask.waitSeconds }) : '';
  // answered 时回写各题选中态：多问题用 store 记下的逐项答案，单项兼容旧消息的 answer
  const submitted = (Array.isArray(ask.answers) && ask.answers.length)
    ? ask.answers
    : (multi ? [] : [ask.answer || '']);
  const selectedOf = (i: number, opt: string) => (status === 'answered'
    ? (submitted[i] || '') === opt
    : trimmed[i] === opt);
  const setDraftAt = (i: number, value: string) => {
    setDrafts(prev => questions.map((_, idx) => (idx === i ? value : (prev[idx] || ''))));
  };
  const clearDrafts = () => setDrafts(questions.map(() => ''));
  const submit = () => {
    if (!allAnswered || locked) return;
    if (multi) {
      // 整组答案一并送出：每项带上自己的问题文本与作答（顺序与 questions 一致）
      const response = questions
        .map((q, i) => `${i + 1}) ${q.question}\n答：${trimmed[i]}`)
        .join('\n');
      onSubmit(ask.request_id, response, trimmed);
    } else {
      onSubmit(ask.request_id, trimmed[0]);
    }
    clearDrafts();
  };
  // 折叠条里的作答是单行摘要：多问题的换行拼成「；」，完整原文展开可看
  const answerForChip = (ask.answer || '').replace(/\s*\n\s*/g, '；');
  if (settled && !open) {
    return (
      <div className={`mt-3 rounded-xl border bg-card shadow-sm ${enterClass}`}>
        <button
          type="button"
          onClick={() => setOpen(true)}
          aria-expanded={false}
          className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-muted/40"
        >
          <span className={`w-6 h-6 rounded-md flex items-center justify-center shrink-0 ${
            status === 'answered' ? 'bg-green-500/10 text-green-600' : 'bg-muted text-muted-foreground'
          }`}>
            {status === 'answered' ? <CheckCircle className="h-3.5 w-3.5" /> : <X className="h-3.5 w-3.5" />}
          </span>
          <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground">
            {status === 'cancelled'
              ? t('page.askCancelled')
              : `${t('page.askAnsweredChip')}${answerForChip ? `：${answerForChip}` : ''}`}
          </span>
          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
        </button>
      </div>
    );
  }
  return (
    <div className={`mt-3 p-3 rounded-xl border bg-card shadow-sm space-y-2 ${enterClass}`}>
      <div className="flex items-start gap-2">
        <span className="text-sm">🤔</span>
        {multi
          ? <p className="text-sm">{t('page.askMultiTitle', { count: questions.length })}</p>
          : <p className="text-sm">{questions[0].question}</p>}
      </div>
      <div className="space-y-2 pl-6">
        {questions.map((q, i) => (
          <div key={i} className="space-y-1.5" data-ask-question={i}>
            {multi && <p className="text-sm">{`${i + 1}. ${q.question}`}</p>}
            {q.options.length > 0 && (
              <div className="flex flex-wrap gap-2">
                {q.options.map((opt, oi) => {
                  const selected = selectedOf(i, opt);
                  return (
                    <Button
                      key={oi}
                      variant={selected ? 'default' : 'outline'}
                      size="sm"
                      disabled={locked}
                      aria-pressed={selected}
                      // 只切换选中，不发送：再点一次取消选中
                      onClick={() => setDraftAt(i, selected ? '' : opt)}
                    >
                      {opt}
                    </Button>
                  );
                })}
              </div>
            )}
            {!locked && (
              <Input
                placeholder={multi
                  ? t('page.askMultiPlaceholder', { index: i + 1 })
                  : t('page.askPlaceholder')}
                data-ask-reply={multi ? undefined : true}
                data-ask-reply-index={multi ? i : undefined}
                className="text-sm"
                value={drafts[i] || ''}
                onChange={(e) => setDraftAt(i, e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter') submit(); }}
              />
            )}
          </div>
        ))}
      </div>
      {!locked && questions.some(q => q.options.length > 0) && (
        <p className="pl-6 text-xs text-muted-foreground">
          {multi ? t('page.askMultiSelectHint') : t('page.askSelectHint')}
        </p>
      )}
      {!locked && (
        <div className="flex gap-2 pl-6">
          <Button variant="default" size="sm" disabled={!allAnswered} onClick={submit}>
            {t('page.askConfirm')}
          </Button>
          <Button
            variant="destructive"
            size="sm"
            onClick={() => { clearDrafts(); onCancel(ask.request_id); }}
          >
            {t('common:action.cancel')}
          </Button>
        </div>
      )}
      {notice && (
        <p role="status" className="pl-6 text-xs text-muted-foreground">{notice}</p>
      )}
      {status === 'answered' && ask.answer && (
        <p className="pl-6 text-xs whitespace-pre-line">{ask.answer}</p>
      )}
      {settled && (
        <button
          type="button"
          onClick={() => setOpen(false)}
          className="pl-6 text-xs text-muted-foreground hover:text-foreground"
        >
          {t('page.askCollapse')}
        </button>
      )}
    </div>
  );
}

export interface ChatMessageItemProps {
  msg: ChatMessage;
  /** 消息在列表中的下标（结果卡文件名 / 重发 / 页面级回调都以它定位） */
  idx: number;
  /** 是否为列表最后一条：流式与等待判定只跟随它（Chat 传 idx === messages.length - 1） */
  isLast?: boolean;
  /** 本轮是否仍在流式（store.loading） */
  loading?: boolean;
  /** 已点停止但后端尚未释放执行权（删除本轮等 destructive 动作要禁用） */
  stopping?: boolean;
  conversationId?: number | null;
  /** 外层容器 ref（Chat 的 msgRefs / TurnNavigator 定位用） */
  containerRef?: (el: HTMLDivElement | null) => void;
  /** 卡片入场 class（Chat 经 useMotion 解析；不传 = 不播） */
  enterClass?: string;
  /**
   * 紧凑档（侧边 AS-BOT 面板 420px 窄栏）：头像/内边距/正文字号按窄栏收敛。
   * 只调尺寸，不改任何分支逻辑 —— 两侧能力仍然同源，只是版式适配容器宽度。
   */
  compact?: boolean;

  // ── 用户气泡 ────────────────────────────────────────────────────
  /** 历史附件已随会话清理的标记（键含会话与位置），不传 = 不跟踪加载失败 */
  brokenAtts?: Record<string, boolean>;
  onAttBroken?: (key: string) => void;
  /** `/` 候选清单：回放时把 scenes/skills/command 的 id 还原成业务名（不传 = 只显示 id） */
  slashOptions?: SlashOptionsPayload | null;
  onPreview3d?: (att: AttachmentInfo) => void;
  /** 删除这一轮（destructive，页面负责二次确认）；不传 = 不给入口 */
  onDeleteTurn?: (idx: number) => void;

  // ── 助手气泡 ────────────────────────────────────────────────────
  /** 图上下钻：点击图表元素回传下钻问题（不传 = 不启用） */
  onDrill?: (question: string) => void;
  /** 「存为报告草稿」入口（与消息操作行同一份流程）；不传 = 本轮不给报告入口 */
  saveReportOf?: (idx: number, msg: ChatMessage) => { label?: string; busy?: boolean; onSave: () => void } | undefined;
  /** 前置意图漏斗本地直答的「转深度分析」逃生门；不传 = 不渲染徽标 */
  onDeepAnalysis?: (idx: number, msg: ChatMessage) => void;
  /** ask_user 交互卡：作答 / 取消（不传 = 不渲染交互卡） */
  onAskRespond?: (requestId: string, response: string, answers?: string[]) => void;
  onAskCancel?: (requestId: string) => void;
  /**
   * SOLO档 SQL 审批卡：执行 / 拒绝（不传 = 不渲染审批卡）。
   * digest 必须由卡片给出 —— 批准的对象是卡片上实际预览到的那条 SQL（防 TOCTOU）。
   */
  onSqlApprovalDecide?: (approvalId: number, decision: 'approve' | 'reject', digest: string) => void;
  /** 重试最后一轮（服务端递回原文原样重发）；不传 = 错误卡只给「重发本轮提问」 */
  onRetryTurn?: () => void;
  /** 继续被时长上限中止的那一轮（不摘原轮次，接着做）；不传 = 不给「继续」 */
  onContinueTurn?: () => void;
  /** 收起错误卡（选择不继续）；不传 = 不给「取消」 */
  onDismissError?: (idx: number) => void;
  /** 重发指定问题（错误卡回溯 / 结果卡重跑 / 转深度分析共用） */
  onResend?: (question: string) => void;
  /**
   * 「建议追问」chip：把完整问题**填进输入框**（不直接发送）。
   * 不传 = 只列成不可点的文本，不给一个点了没反应的按钮（空承诺比没有更糟）。
   * 为什么不直接发：手滑一下就是一次完整取数，与 ask_user 同口径先给人改的机会。
   */
  onFillInput?: (question: string) => void;
  onSwitchModel?: () => void;
  /** 结果卡视图切换（图表/明细/画像/SQL）；不传 = 不渲染 Tabs */
  onViewModeChange?: (idx: number, mode: NonNullable<ChatMessage['viewMode']>) => void;
  savingResult?: boolean;
  onSaveResult?: (result: any, n: number) => void;
  onAnalyze?: (idx: number, brief: string) => void;
  onPredict?: (idx: number, brief: string) => void;
  onOpenDoc?: (idx: number) => void;
  /** 消息操作行（复制 / 赞踩 / 更多）；不传 = 不渲染 */
  renderActions?: (idx: number, msg: ChatMessage) => ReactNode;
}

export default function ChatMessageItem({
  msg, idx, isLast = false, loading = false, stopping = false, conversationId = null,
  containerRef, enterClass = '', compact = false,
  brokenAtts, onAttBroken, slashOptions, onPreview3d, onDeleteTurn,
  onDrill, saveReportOf, onDeepAnalysis, onAskRespond, onAskCancel, onSqlApprovalDecide,
  onRetryTurn, onResend, onSwitchModel, onViewModeChange,
  onContinueTurn, onDismissError, onFillInput,
  savingResult = false, onSaveResult, onAnalyze, onPredict, onOpenDoc, renderActions,
}: ChatMessageItemProps) {
  const { t } = useTranslation(['chat', 'common']);
  // 点名智能体的业务名回显源：slash-options 只在开过 `/` 面板后才有，历史消息回放时
  // 靠 AS-BOT 清单解析名字（必须订阅而不是 getState，否则清单晚于首帧到达不会重渲染）。
  const asBots = useChatStore(s => s.asBots);
  // 旧类型别名 → 历史文案 key；column/table 归一到看板同名类型，其余走 chartTypeLabel
  const chartLabelOf = (type: string): string => {
    const legacyKey = LEGACY_CHART_LABEL_KEYS[type];
    if (legacyKey) return t(legacyKey);
    if (type === 'column') return chartTypeLabel('bar');
    if (type === 'table') return t('page.category.table');
    return chartTypeLabel(type);
  };
  // 卡片出场只播在「内容首次就绪」那一刻：msg.sql 在流式阶段就到了、结果集还要等几秒，
  // 外壳若在容器挂载时就播，用户看到图时入场早已结束 —— 剩下的只有图表自己在动。
  // class 由空变非空只发生一次：后续刷新数据不重播，空结果也算内容（它确实出现了）。
  const cardEnterOf = (m: ChatMessage) => (m.result || m.viewMode === 'sql' ? enterClass : '');
  const streaming = loading && isLast;
  const saveReport = saveReportOf ? saveReportOf(idx, msg) : undefined;
  // 本轮发生的时间（服务端拆行表的行级列，前端不自造）：
  // 回填行的 created_at 只是迁移执行那一刻 —— 显式标「时间未记录」，绝不把那个时刻
  // 当对话时间展示；本地新建 / 流式中尚未落库的消息没有该键，不渲染时间行。
  const showTurnTime = msg.time_basis === 'backfill' || !!msg.created_at;
  const turnTimeText = msg.time_basis === 'backfill'
    ? t('page.msgTimeUnknown')
    : formatDateTime(msg.created_at);
  // 正文里的「建议追问」结构化块（模型即兴输出的 `[{label,question}]`）：平台没有
  // 任何渲染器认这个形状，过去直接画成一横条裸 JSON（用户读到的是内部结构）。
  // 能解析就摘成 chips，摘不动就逐字保留正文 —— 绝不“猜个近似形状”把文字吃掉。
  const replyShown = extractFollowupHints(msg.reply || '');
  const contentShown = extractFollowupHints(msg.content || '');
  const followups = mergeFollowupHints(replyShown.hints, contentShown.hints);

  // 系统事件提示条（SQL 审批结果回灌等）：**不是用户说的话** —— 居中一行、不带头像与气泡。
  // 渲染成用户气泡会让用户以为是自己发的，也会让模型把它当成用户的新指令。
  if (msg.role === 'system') {
    return (
      <div ref={containerRef} className={`flex justify-center ${compact ? 'mb-3' : 'mb-5'}`}>
        <div
          className="max-w-[78%] rounded-full bg-muted px-3 py-1.5 text-xs text-muted-foreground"
          title={msg.content}
        >
          {msg.content}
        </div>
      </div>
    );
  }

  return (
    <div
      ref={containerRef}
      className={`flex ${compact ? 'gap-2 mb-3' : 'gap-3 mb-5'} ${msg.role === 'user' ? 'flex-row-reverse' : ''}`}
    >
      {msg.role === 'user' ? (
        <div className={`${compact ? 'w-7 h-7' : 'w-9 h-9'} rounded-full flex-shrink-0 flex items-center justify-center bg-primary text-primary-foreground`}>
          <User className={compact ? 'h-3.5 w-3.5' : 'h-4 w-4'} />
        </div>
      ) : (
        <BotAvatar size={compact ? 28 : 36} active={streaming} />
      )}

      {/* 卡片宽度固定为容器的固定比例(不随内容变化)：流式思考与最终答案等宽，
          避免流式期被内容撑到全屏、答案出来又缩窄的宽度跳变。AI 回复占满内容列
          （头像栏之外），与底部输入卡片左右对齐；用户气泡限宽并右靠同一列边。 */}
      <div className={`min-w-0 overflow-hidden ${msg.role === 'user' ? (compact ? 'max-w-[88%]' : 'max-w-[78%]') : 'flex-1'}`}>
        {/* 本轮时间：用户气泡靠右、助手靠左，与气泡同侧对齐 */}
        {showTurnTime && (
          <div className={`mb-1 flex ${msg.role === 'user' ? 'justify-end' : 'justify-start'}`}>
            <span className="text-[11px] text-muted-foreground">{turnTimeText}</span>
          </div>
        )}
        {msg.role === 'user' && (
          <>
          <div className={`bg-primary text-primary-foreground rounded-2xl rounded-tr-sm ${compact ? 'px-3 py-2 text-[13px] leading-relaxed' : 'px-4 py-3'}`}>
            {msg.attachments && msg.attachments.length > 0 && (
              <div className="flex flex-wrap gap-2 mb-2">
                {msg.attachments.map((att, ai) => {
                  const key = `${conversationId}:${idx}:${ai}`;
                  const url = attUrl(att, conversationId);
                  const gone = brokenAtts?.[key] || !url;
                  if (gone && att.origin === 'cloud' && !att.path) {
                    // 本轮刚 @ 引用、服务端还没回带落盘路径：标"云空间引用"，
                    // 不能套下面那句"附件已随会话清理"（那是另一回事，会误导排查）
                    return (
                      <div key={key} className="flex items-center gap-1.5 bg-white/15 rounded-md px-2 py-1 text-xs opacity-90" title={att.filename}>
                        <FileText className="h-3.5 w-3.5" />
                        <span className="max-w-[140px] truncate">{att.filename}</span>
                        <span className="opacity-70">{t('page.cloudRefBadge')}</span>
                      </div>
                    );
                  }
                  if (gone) {
                    // 文件已随会话清理(或旧记录无工作区路径):显式标注,不回退裸 ID
                    return (
                      <div key={key} className="flex items-center gap-1.5 bg-white/15 rounded-md px-2 py-1 text-xs opacity-80" title={att.filename}>
                        <FileText className="h-3.5 w-3.5" />
                        <span className="max-w-[140px] truncate">{att.filename}</span>
                        <span className="opacity-70">{t('page.attCleaned')}</span>
                      </div>
                    );
                  }
                  return att.category === 'image' ? (
                    <img
                      key={key}
                      src={url}
                      alt={att.filename}
                      className="max-h-40 max-w-[200px] rounded-md object-contain bg-white/10 cursor-pointer"
                      onClick={() => window.open(url, '_blank')}
                      onError={() => onAttBroken?.(key)}
                    />
                  ) : (
                    <div
                      key={key}
                      className={`flex items-center gap-1.5 bg-white/15 rounded-md px-2 py-1 text-xs ${att.category === 'model3d' && onPreview3d ? 'cursor-pointer hover:bg-white/25' : ''}`}
                      onClick={att.category === 'model3d' && onPreview3d ? () => onPreview3d(att) : undefined}
                      title={att.category === 'model3d' ? t('page.preview3dTitle') : att.filename}
                    >
                      {att.category === 'model3d' ? <Box className="h-3.5 w-3.5" /> : <FileText className="h-3.5 w-3.5" />}
                      <span className="max-w-[140px] truncate">{att.filename}</span>
                      {att.category === 'model3d' && onPreview3d && <span className="opacity-70">{t('common:action.preview')}</span>}
                    </div>
                  );
                })}
              </div>
            )}
            {/* 本轮用 `/` 显式选中的场景/技能/指令：回放时仍能看到“这题是按哪个场景/技能答的”，
                否则“选了场景”在服务端注入了方案却从答案里看不出来，用户只能猜生效没有 */}
            {((msg.scenes?.length || 0) > 0 || (msg.skills?.length || 0) > 0
              || (msg.agents?.length || 0) > 0 || !!msg.command) && (
              <div className="flex flex-wrap gap-1.5 mb-1.5">
                {(msg.scenes || []).map(id => (
                  <span key={id} className="inline-flex items-center gap-1 rounded bg-white/20 px-1.5 py-0.5 text-[11px]">
                    <Workflow className="h-3 w-3" />
                    {slashOptions?.scenes?.find(s => s.key === id)?.name || t('page.sceneFallback')}
                  </span>
                ))}
                {/* 本轮 `/` 点名的可协调智能体：用户要说的是“我请了谁协助”，发送后必须在
                    这轮对话里看得见（输入框 chip 发送即清空）。名字只从 slash-options /
                    AS-BOT 清单解析，拿不到就给可读标注而不是裸 key */}
                {(msg.agents || []).map(key => (
                  <span key={key} title={key}
                        className="inline-flex items-center gap-1 rounded bg-white/20 px-1.5 py-0.5 text-[11px]">
                    <Users className="h-3 w-3" />
                    {slashOptions?.agents?.find(a => a.key === key)?.display_name
                      || asBots.find(b => String(b.as_bot_key) === String(key))?.display_name
                      || t('page.agentChipUnknown')}
                  </span>
                ))}
                {(msg.skills || []).map(s => (
                  <span key={s} className="inline-flex items-center gap-1 rounded bg-white/20 px-1.5 py-0.5 text-[11px]">
                    <Sparkles className="h-3 w-3" />
                    {slashOptions?.skills.find(o => o.name === s)?.display_name || s}
                  </span>
                ))}
                {msg.command && (
                  <span className="inline-flex items-center gap-1 rounded bg-white/20 px-1.5 py-0.5 text-[11px]">
                    <Terminal className="h-3 w-3" />
                    {slashOptions?.commands.find(c => c.key === msg.command)?.label || msg.command}
                  </span>
                )}
              </div>
            )}
            {/* 本轮 Studio `@` 指定的目标资源：发送后输入框 chip 立即清空，不记在消息上
                用户既看不到“这轮指定了谁”，也无从核对模型有没有照做（目标只进提示词，
                不进答案）—— 与上面的场景/技能 chip 同一口径。id 只放 title 供排查 */}
            {(msg.studioTargets?.length || 0) > 0 && (
              <div className="flex flex-wrap gap-1.5 mb-1.5">
                {(msg.studioTargets || []).map(tg => (
                  <span key={`${tg.kind}:${tg.id}`} title={String(tg.id)}
                    className="inline-flex items-center gap-1 rounded bg-white/20 px-1.5 py-0.5 text-[11px]">
                    <Boxes className="h-3 w-3" />
                    {kindLabelOf(tg.kind)}：{tg.name}
                  </span>
                ))}
              </div>
            )}
            {msg.content}
          </div>
          {/* 提问可复制（重问同款问题、存档都用得上），也可删除这一轮。
              删除是 destructive：走确认框且说清“模型已读过的内容不会回退”，
              不让人以为了“删了就当没发生过”。 */}
          {!!msg.content && (
            <div className="mt-1 flex items-center justify-end gap-1">
              <MessageActions markdown={msg.content} />
              {onDeleteTurn && (
                <Button variant="ghost" size="icon" className="h-7 w-7 text-muted-foreground"
                  disabled={loading || stopping}
                  title={loading || stopping
                    ? t('page.deleteTurnBlocked')
                    : t('page.deleteTurnTitle')}
                  onClick={() => onDeleteTurn(idx)}>
                  <Trash className="h-3.5 w-3.5" />
                </Button>
              )}
            </div>
          )}
          </>
        )}
        {msg.role === 'assistant' && (
          <div className={`bg-muted rounded-2xl rounded-tl-sm overflow-hidden ${compact
            ? 'px-3 py-2.5 [&_.prose_p]:text-[13px] [&_.prose_li]:text-[13px] [&_.prose_h1]:text-base [&_.prose_h2]:text-sm [&_.prose_h3]:text-[13px] [&_.prose_blockquote]:text-[13px]'
            : 'px-4 py-3'}`}>
            {/* 等待模型响应:气泡还没有任何可见输出时给明确提示(而非空白) */}
            {/* 仅对当前正在流式的最后一条生效;否则历史里被取消/清空的空 assistant 气泡会随任意新请求的 loading 再次转圈 */}
            {streaming && !msg.content && !msg.reply && !msg.intent && !msg.error && !msg.thinking && !(msg.tool_calls && msg.tool_calls.length > 0) && (
              <WaitingIndicator />
            )}

            {/* 执行过程:思考与工具调用收敛进限高窗口, 执行中自动跟随、结束自动折叠。
                运行中状态只跟随 done(loading) —— agent loop 中模型会先输出中间文本
                再续调工具, “出现文本”不等于回合结束(旧口径用 !msg.content 兜底,
                把运行中误渲成“已完成”、看不出在跑)。思考块转圈另用 thinkingActive:
                开始出正文即停(done 要等后端收尾核验才发, 否则“结果已输出还在转圈”)。 */}
            <ExecutionProcess
              conversationId={conversationId}
              process={msg.process}
              toolCalls={msg.tool_calls}
              progressStages={msg.progressStages}
              thinking={msg.thinking}
              isStreaming={streaming && !msg.sql}
              thinkingActive={streaming && !msg.sql && !msg.content}
            />

            {/* 本轮被「继续」续跑过：一张卡代两个服务端回合，这个事实必须看得见
                （no-silent-degradation §2：行为可区分），否则用户以为一次就跑完了。 */}
            {typeof msg.resumedTurns === 'number' && msg.resumedTurns > 0 && (
              <p className="mb-2 text-[10px] text-muted-foreground">
                {t('page.resumedTurnNote', { count: msg.resumedTurns })}
              </p>
            )}

            {/* 工具已全部结束但模型还在组织最终回答 → 同样给等待提示 */}
            {streaming && !msg.content && !msg.reply && (msg.tool_calls?.length ?? 0) > 0 && msg.tool_calls!.every(tc => tc.result || tc.error) && (
              <WaitingIndicator size="sm" stage="composing" className="mt-1" />
            )}

            {/* 执行层统计摘要条(轮次/工具调用/耗时)。hasModelStats 显式转布尔：
                全 0 时写 `a || b || c` 会把数字 0 当文本渲染到气泡上方。 */}
            {msg.executionStats && hasModelStats(msg.executionStats) && (
              <div className="flex items-center gap-2 mb-2 text-[10px] text-muted-foreground">
                {msg.executionStats.num_turns != null && (
                  <span className="px-1.5 py-0.5 rounded bg-muted">{t('page.statsTurns', { count: msg.executionStats.num_turns })}</span>
                )}
                {msg.executionStats.tool_call_count != null && msg.executionStats.tool_call_count > 0 && (
                  <span className="px-1.5 py-0.5 rounded bg-muted">{t('page.statsToolCalls', { count: msg.executionStats.tool_call_count })}</span>
                )}
                {msg.executionStats.duration_ms != null && (
                  <span className="px-1.5 py-0.5 rounded bg-muted">
                    {t('page.statsDuration', { value: (msg.executionStats.duration_ms / 1000).toFixed(1) })}
                  </span>
                )}
              </div>
            )}

            {/* Inline: RAG/timings/workflow details */}
            {(msg.timings || msg.rag || msg.workflow_info) && (
              <InlineDetails
                rag={msg.rag}
                timings={msg.timings}
                elapsedMs={msg.elapsed_ms}
                workflowInfo={msg.workflow_info}
              />
            )}

            {/* 流式 token 输出(intent 未确定前,如执行层 CLI 的流式回复,含内嵌图表/设计卡片块)。
                回答内容按章节切成阶段卡片(卡头滑动展开/收起,逐段滑入)。
                出错/超时中断的回合同样走这里：已输出的正文是用户读到的内容，
                不能因为结尾报错就整段丢弃只剩错误卡（下方错误卡说明中断原因）。 */}
            {(!msg.intent || msg.error) && contentShown.clean && (
              <>
                <MarkdownWithCharts
                  text={contentShown.clean}
                  sections
                  streaming={streaming}
                  conversationId={conversationId}
                  onSaveReport={saveReport}
                />
                {msg.error && (
                  <p className="mt-1 text-xs text-muted-foreground">{t('page.interruptedNote')}</p>
                )}
              </>
            )}

            {msg.intent && ['chat', 'explain'].includes(msg.intent) && replyShown.clean && (
              <MarkdownWithCharts text={replyShown.clean} sections conversationId={conversationId} />
            )}
            {replyShown.clean && !msg.sql && !msg.error && msg.intent === 'query' && (
              <MarkdownWithCharts text={replyShown.clean} sections conversationId={conversationId} />
            )}

            {/* Agent/执行层最终回复(无 SQL 结果,如 qoder 执行层,含内嵌图表/设计卡片块)+ 赞踩打标 */}
            {msg.reply && !msg.sql && !msg.error && msg.intent === 'agent' && (
              <MarkdownWithCharts text={replyShown.clean} sections streaming={streaming} conversationId={conversationId} onDrill={onDrill} onSaveReport={saveReport} />
            )}

            {/* 前置意图漏斗本地直答：界面上只留「转深度分析」这个逃生门，
                不打“未调用模型”类内部术语标记（归属看 handled_by，管理侧可审计）。
                出错回合的正文由上面的中断分支渲染，此处排除避免双份。 */}
            {msg.intent === 'intent_gate' && !msg.error && (replyShown.clean || contentShown.clean) && (
              <>
                <MarkdownWithCharts
                  text={replyShown.clean || contentShown.clean}
                  sections
                  streaming={streaming}
                  conversationId={conversationId}
                />
                <IntentGateBadge
                  gate={msg.gate}
                  deepAnalysisDisabled={loading}
                  onDeepAnalysis={onDeepAnalysis ? () => onDeepAnalysis(idx, msg) : undefined}
                />
              </>
            )}

            {/* Agent mode: show analysis text above chart when both reply and sql exist */}
            {replyShown.clean && msg.sql && !msg.error && (
              <div className="mb-3">
                <MarkdownWithCharts text={replyShown.clean} sections conversationId={conversationId} />
              </div>
            )}

            {/* 「建议追问」：模型给出的下一步候选（从正文里的结构化块摘出来）。
                点一下只把完整问题填进输入框，给人改口径的机会，不直接发问。 */}
            {followups.length > 0 && (
              <div className="mt-2 flex flex-wrap items-center gap-2">
                <span className="text-xs text-muted-foreground">{t('page.followupHint')}</span>
                {onFillInput
                  ? followups.map(h => (
                    <Button
                      key={h.question}
                      variant="outline"
                      size="sm"
                      title={h.question}
                      onClick={() => onFillInput(h.question)}
                    >
                      {h.label}
                    </Button>
                  ))
                  : followups.map(h => (
                    <span key={h.question} className="text-xs text-muted-foreground" title={h.question}>{h.label}</span>
                  ))}
              </div>
            )}

            {/* Agent ask_user 交互卡（同流挂起）：点选项只是选中，再点「确认发送」才把作答送回本轮 */}
            {msg.pendingAsk && onAskRespond && onAskCancel && (
              <AskUserCard
                key={msg.pendingAsk.request_id}
                ask={msg.pendingAsk}
                enterClass={enterClass}
                onSubmit={onAskRespond}
                onCancel={onAskCancel}
              />
            )}

            {/* SOLO档 SQL 审批卡：SQL 不走 SSE，由卡片自己走专用 REST 取（护栏 §7） */}
            {msg.pendingApproval && onSqlApprovalDecide && (
              <SqlApprovalCard
                approvalId={msg.pendingApproval.approval_id}
                conversationId={conversationId}
                verdict={msg.pendingApproval.verdict}
                status={msg.pendingApproval.status}
                onDecide={onSqlApprovalDecide}
              />
            )}
            {msg.error && !msg.errorDismissed && (
              <div className={`rounded-xl border border-destructive/40 bg-destructive/5 px-4 py-3 shadow-sm ${enterClass}`}>
                <div className="flex items-center gap-2">
                  <span className="w-6 h-6 rounded-md flex items-center justify-center shrink-0 bg-destructive/10">
                    <X className="h-3.5 w-3.5 text-destructive" />
                  </span>
                  <span className="text-sm font-medium text-destructive">{msg.error}</span>
                </div>
                {/* 分类文案：过去的“一句通用错误”同时背“模型过载”与“配置坏了”，
                    用户只能反复重发。这里把“不是你的问题”与下一步说清楚。 */}
                {msg.errorKind && ERROR_KIND_HINT_KEYS[msg.errorKind] && (
                  <p className="mt-1.5 pl-8 text-xs text-muted-foreground">
                    {t(ERROR_KIND_HINT_KEYS[msg.errorKind])}
                  </p>
                )}
                {/* 撞时长上限：「继续」接着刚才没做完的跑（不重跑已完成的查询）、「取消」就此停下。
                    只最后一轮可继续（store 续的是最近那一轮），更早的中止回合只给收起。 */}
                {msg.errorKind === 'timeout' && (isLast ? onContinueTurn : onDismissError) && (
                  <div className="mt-2 flex flex-wrap gap-2 pl-8">
                    {isLast && onContinueTurn && (
                      <Button variant="outline" size="sm" disabled={loading} onClick={onContinueTurn}>
                        <Play className="mr-1 h-3.5 w-3.5" />{t('page.continueTurn')}
                      </Button>
                    )}
                    {onDismissError && (
                      <Button variant="ghost" size="sm" onClick={() => onDismissError(idx)}>
                        {t('common:action.cancel')}
                      </Button>
                    )}
                  </div>
                )}
                {msg.errorKind && msg.errorKind !== 'timeout' && (onRetryTurn || onResend || onSwitchModel) && (
                  <div className="mt-2 flex flex-wrap gap-2 pl-8">
                    {(onRetryTurn || onResend) && (
                      <Button variant="outline" size="sm" disabled={loading}
                        onClick={() => (isLast && onRetryTurn
                          ? onRetryTurn()
                          : onResend?.(msg.question || msg.content))}>
                        <RefreshCw className="mr-1 h-3.5 w-3.5" />{t('page.retryTurn')}
                      </Button>
                    )}
                    {(msg.errorKind === 'provider_busy' || msg.errorKind === 'rate_limited') && onSwitchModel && (
                      <Button variant="outline" size="sm" onClick={onSwitchModel}>{t('page.switchModel')}</Button>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* 数据结果卡:查询结果集(图表/明细/画像/SQL 多视图) */}
            {msg.sql && msg.intent !== 'chat' && !msg.error && (
              <div className={`rounded-xl border bg-card shadow-sm overflow-hidden ${cardEnterOf(msg)}`}>
                {/* 卡头:结果摘要徽标 + 视图切换 */}
                <div className="flex items-center justify-between gap-2 px-3 py-2 border-b bg-muted/30 flex-wrap">
                  <div className="flex gap-1.5 flex-wrap items-center">
                    {msg.brief && <Badge variant="default">{msg.brief}</Badge>}
                    {msg.intent === 'correction' && <Badge variant="secondary">{t('page.correctedBadge')}</Badge>}
                    {msg.chart_type && msg.chart_type !== 'table' && (
                      <Badge variant="outline">{chartLabelOf(msg.chart_type)}</Badge>
                    )}
                    {msg.warnings?.map((w: string, i: number) => (
                      <Badge key={i} variant="outline" className="text-yellow-500">{w}</Badge>
                    ))}
                  </div>

                  {msg.result && !msg.result.error && onViewModeChange && (
                    <Tabs value={msg.viewMode || 'chart'} onValueChange={(v) => onViewModeChange(idx, v as NonNullable<ChatMessage['viewMode']>)}>
                      <TabsList>
                        <TabsTrigger value="chart"><BarChart3 className="h-4 w-4 mr-1" />{t('page.viewChart')}</TabsTrigger>
                        <TabsTrigger value="table"><Table className="h-4 w-4 mr-1" />{t('page.viewTable')}</TabsTrigger>
                        <TabsTrigger value="profile"><ClipboardList className="h-4 w-4 mr-1" />{t('page.viewProfile')}</TabsTrigger>
                        <TabsTrigger value="sql"><Code className="h-4 w-4 mr-1" />SQL</TabsTrigger>
                      </TabsList>
                    </Tabs>
                  )}
                </div>

                {/* 卡体:视图内容(切换视图滑入；与外壳同一份「内容就绪才播」口径) */}
                <div key={msg.viewMode || 'chart'} className={`p-3 ${cardEnterOf(msg)}`}>
                  {msg.viewMode === 'chart' && msg.result && !msg.result.error && (
                    <ChartPicker data={msg.result} defaultType={msg.chart_type} onDrill={onDrill} />
                  )}
                  {msg.viewMode === 'table' && msg.result && !msg.result.error && (
                    <DataGrid
                      columns={msg.result.columns || []}
                      rows={msg.result.rows || []}
                      field_formats={msg.result.field_formats}
                      height={400}
                      filename={`chatbi_${idx + 1}`}
                    />
                  )}
                  {msg.viewMode === 'profile' && msg.result && !msg.result.error && (
                    <DataProfileCard columns={msg.result.columns || []} rows={msg.result.rows || []} />
                  )}
                  {msg.viewMode === 'sql' && (
                    <SqlCard code={msg.sql || ''} maxHeight={400} />
                  )}

                  {!msg.result && !msg.error && (
                    <div className="flex items-center gap-2 py-3">
                      <Spinner size={16} />
                      <span className="text-sm text-muted-foreground">{t('page.executingQuery')}</span>
                    </div>
                  )}

                  {/* 预测结果子卡 */}
                  {msg.prediction && (
                    <StageCard
                      icon={TrendingUp}
                      title={t('page.predictionTitle')}
                      tone="green"
                      className="mt-3"
                      extra={onPredict ? (
                        <Button variant="ghost" size="sm" disabled={msg.predicting}
                          onClick={() => onPredict(idx, msg.brief || t('page.predictBrief'))}>
                          <RefreshCw className="h-3 w-3 mr-1" />{t('page.repredict')}
                        </Button>
                      ) : undefined}
                    >
                      <div className="text-sm leading-relaxed whitespace-pre-wrap">{msg.prediction}</div>
                    </StageCard>
                  )}

                  {/* 结果分析子卡 */}
                  {msg.analysis && typeof msg.analysis === 'string' && msg.analysis.trim() && (
                    <StageCard icon={Lightbulb} title={t('page.analysisTitle')} className="mt-3">
                      <div className="text-sm leading-relaxed whitespace-pre-wrap">{msg.analysis}</div>
                    </StageCard>
                  )}
                </div>

                {/* 卡脚:结果操作 */}
                {msg.result && !msg.result.error && (
                  <div className="flex gap-2 px-3 py-2 border-t bg-muted/20 flex-wrap items-center">
                    <Button variant="outline" size="sm" onClick={() => {
                      const { columns, rows } = msg.result;
                      if (!columns || !rows) return;
                      const blob = new Blob([toCsv(columns, rows)], { type: 'text/csv;charset=utf-8;' });
                      const url = URL.createObjectURL(blob);
                      const a = document.createElement('a');
                      a.href = url;
                      a.download = `chatbi_export_${new Date().toISOString().slice(0,10)}.csv`;
                      a.click();
                      URL.revokeObjectURL(url);
                    }}>
                      <Download className="h-4 w-4 mr-1" />{t('common:action.export')}
                    </Button>
                    {onSaveResult && (
                      <Button variant="outline" size="sm" disabled={savingResult || !conversationId}
                        title={conversationId ? t('page.saveWorkspaceTitle') : t('page.saveWorkspaceDisabled')}
                        onClick={() => onSaveResult(msg.result, idx + 1)}>
                        <Save className="h-4 w-4 mr-1" />{t('page.saveToWorkspace')}
                      </Button>
                    )}
                    {onAnalyze && (
                      <Button variant="outline" size="sm" disabled={msg.analyzing}
                        onClick={() => onAnalyze(idx, msg.brief || t('page.analyzeBrief'))}>
                        <Lightbulb className="h-4 w-4 mr-1" />{t('page.analyzeData')}
                      </Button>
                    )}
                    {onPredict && (
                      <Button variant="outline" size="sm" disabled={msg.predicting}
                        onClick={() => onPredict(idx, msg.brief || t('page.predictBrief'))}>
                        <TrendingUp className="h-4 w-4 mr-1" />{t('page.predictData')}
                      </Button>
                    )}
                    {onResend && (
                      <Button variant="outline" size="sm" onClick={() => onResend(msg.question || msg.content)}>
                        <RefreshCw className="h-4 w-4 mr-1" />{t('page.rerun')}
                      </Button>
                    )}
                  </div>
                )}

                {/* 卡底:耗时/行数/Token */}
                <div className="flex gap-4 px-3 py-2 border-t text-xs text-muted-foreground flex-wrap">
                  {msg.elapsed_ms && <span><Clock className="h-3 w-3 inline mr-1" />{t('page.totalDuration', { value: (msg.elapsed_ms / 1000).toFixed(1) })}</span>}
                  {msg.result?.elapsed_ms && <span><Zap className="h-3 w-3 inline mr-1" />{t('page.queryMs', { value: msg.result.elapsed_ms })}</span>}
                  {msg.result?.row_count !== undefined && <span><CheckCircle className="h-3 w-3 inline mr-1" />{t('page.rowCount', { count: msg.result.row_count })}</span>}
                  {msg.tokens && <span><Code className="h-3 w-3 inline mr-1" />Token: {msg.tokens.input}+{msg.tokens.output}={msg.tokens.total}</span>}
                </div>
              </div>
            )}

            {/* 已转出的文档卡片：点进去继续编辑/复制或下载 */}
            {msg.doc && (
              <div className="mt-3 space-y-1.5">
                <p className="text-xs text-muted-foreground">{t('page.docConvertedNote')}</p>
                <DocCard
                  title={msg.doc.title}
                  createdAt={msg.doc.created_at}
                  onOpen={() => onOpenDoc?.(idx)}
                />
              </div>
            )}

            {/* 整回合的产物入口：建/改大屏任务完成后**只给一次**「预览大屏」。
                不挂在每条 MCP 工具结果下（逐图 update 会冒出好几个，看着像每步各交付一屏）。 */}
            <TurnScreenPreview
              toolCalls={msg.tool_calls}
              streaming={streaming}
            />

            {/* 消息操作行（复制 / 赞踩 / 更多）：整条回答只有这一行，不分两端也不分两行 */}
            {renderActions?.(idx, msg)}
          </div>
        )}
      </div>
    </div>
  );
}
