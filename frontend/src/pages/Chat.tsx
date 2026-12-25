import { useState, useRef, useEffect, useMemo, useCallback, Fragment } from 'react';
import { createPortal } from 'react-dom';
import { useParams, useLocation, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  Send, Bot, User,
  Plus, MessageSquare, Trash, X,
  MoreHorizontal, Pencil, Check, Cpu,
  Loader2, Maximize2, Minimize2, Paperclip, FileText, Box, FolderOpen,
  Globe, AlertTriangle, Sparkles, Terminal, ListChecks, Archive, Square, Workflow, UsersRound,
  Search, Wrench, Boxes, PanelLeftClose, ChevronDown, Target, Compass, Zap, ShieldCheck,
} from 'lucide-react';
import { toast } from '@/lib/toast';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';

/**
 * 思考模式三档的视觉口径：配色只表达这档在「自由度 ↔ 准确度」轴上的位置 ——
 * 严谨=青（准确度优先）、探索=琥珀（均衡）、SOLO=品红（自由度优先）。
 *
 * 底面一律走主题令牌（`bg-card` / `bg-popover` / `text-foreground`），九套主题换肤时跟着走；
 * 档位色只落在**描边 + 淡色底 + 图标 + 光晕**上，不抢主题底色，也不用写死的深色舱。
 * 文字永远 `text-foreground`（不拿霓虹色当字，浅底上读不清）；图标用饱和色。
 * 键来自服务端 `slash_commands.MODES`；未知键走中性主色，不静默冒充某一档。
 */
const MODE_VISUAL: Record<string, {
  icon: typeof Target;
  trigger: string;
  iconColor: string;
  itemActive: string;
  dot: string;
}> = {
  rigorous: {
    icon: Target,
    trigger: 'border-cyan-500/45 bg-cyan-500/10 text-foreground shadow-[0_0_10px_-4px_rgba(34,211,238,0.5)] hover:bg-cyan-500/15',
    iconColor: 'text-cyan-500',
    itemActive: 'bg-cyan-500/10 text-foreground ring-1 ring-inset ring-cyan-500/35',
    dot: 'bg-cyan-500 shadow-[0_0_8px_rgba(34,211,238,0.9)]',
  },
  explore: {
    icon: Compass,
    trigger: 'border-amber-500/45 bg-amber-500/10 text-foreground shadow-[0_0_10px_-4px_rgba(251,191,36,0.5)] hover:bg-amber-500/15',
    iconColor: 'text-amber-500',
    itemActive: 'bg-amber-500/10 text-foreground ring-1 ring-inset ring-amber-500/35',
    dot: 'bg-amber-500 shadow-[0_0_8px_rgba(251,191,36,0.9)]',
  },
  solo: {
    icon: Zap,
    trigger: 'border-fuchsia-500/45 bg-fuchsia-500/10 text-foreground shadow-[0_0_10px_-4px_rgba(232,121,249,0.5)] hover:bg-fuchsia-500/15',
    iconColor: 'text-fuchsia-500',
    itemActive: 'bg-fuchsia-500/10 text-foreground ring-1 ring-inset ring-fuchsia-500/35',
    dot: 'bg-fuchsia-500 shadow-[0_0_8px_rgba(232,121,249,0.9)]',
  },
};
const MODE_VISUAL_FALLBACK = {
  icon: Sparkles,
  trigger: 'border-border bg-card text-foreground shadow-sm hover:bg-accent',
  iconColor: 'text-primary',
  itemActive: 'bg-accent text-foreground ring-1 ring-inset ring-border',
  dot: 'bg-primary',
};
const modeVisual = (key: string) => MODE_VISUAL[key] || MODE_VISUAL_FALLBACK;
/** 轴上的位置短标签（只给 2~4 个字，不写整句说明）；未知键不显示。 */
const MODE_TAG_KEYS = {
  rigorous: 'thinkMode.tagRigorous',
  explore: 'thinkMode.tagExplore',
  solo: 'thinkMode.tagSolo',
} as const;
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';

import { Spinner } from '@/components/ui/spinner';
import { ScrollArea } from '@/components/ui/scroll-area';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { TOUR } from '@/lib/onboarding/guides';
import { useChatStore } from '../stores/chatStore';
import type { AttachmentInfo, PendingAttachment, CloudFileRef, ChatReportDraft } from '../stores/chatStore';
import { ATTACH_MAX_FILES, isStudioSurface, validateLocalAttachment, filesFromClipboard } from '../stores/chatStore';
import { setThemeOverride } from '../stores/themeStore';
import { useChatModeStore } from '../stores/chatModeStore';
import Model3DViewer from '../components/chat/Model3DViewer';
import ConversationSidePanel from '../components/chat/ConversationSidePanel';
import ReportDraftEditor from '../components/chat/ReportDraftEditor';
import { ContextUsageChip } from '../components/chat/ContextUsageChip';
import { CapacityNotice } from '../components/chat/CapacityNotice';
import { useMotion } from '../hooks/useMotion';
import { enterClass } from '../lib/motion';
import { formatDateTime } from '@/lib/format';
import BotAvatar from '../components/chat/BotAvatar';
import ChatMessageItem, { attUrl } from '../components/chat/ChatMessageItem';
import WaitingIndicator from '../components/chat/WaitingIndicator';
import SlashCommandMenu, {
  slashQueryOf, stripSlashToken, useSlashMenu, recordSlashUsage,
  slashTriggerHint, slashTriggerNote, CAPABILITY_KEY_PREFIX,
  type SlashItem, type SlashOptionsPayload, type SlashSkillOption, type SlashModeOption,
} from '../components/chat/SlashCommandMenu';
import MessageActions from '../components/chat/MessageActions';
import TurnNavigator, { jumpToTurnAnchor } from '../components/chat/TurnNavigator';
import type { TurnNavItem } from '../components/chat/TurnNavigator';
import BackToBottomButton from '../components/chat/BackToBottomButton';
import { useStickToBottom } from '../hooks/useStickToBottom';
import DocEditorPanel from '../components/chat/DocEditorPanel';
import CloudFileMenu, {
  mentionQueryOf, stripMentionToken, useCloudFileMenu, formatSize,
  mentionTriggerHint,
  type CloudFileItem,
} from '../components/chat/CloudFileMenu';
import StudioTargetMenu, {
  studioQueryOf, stripStudioToken, applyStudioKind, studioTriggerHint,
  MAX_STUDIO_TARGETS,
  type StudioQuery, type StudioTarget, type StudioTargetItem, type StudioTargetKind,
} from '../components/chat/StudioTargetMenu';
import StudioCapabilityPanel, {
  studioDetailPath, type StudioPanelItem,
} from '../components/chat/StudioCapabilityPanel';
import StudioSkillCards from '../components/chat/StudioSkillCards';
import StudioSurfaceEntry, { CHAT_HEADER_SLOT_ID } from '../components/chat/StudioSurfaceEntry';
// 「知识库」面板的逐条「编辑」复用内容中心的编辑器，不另造第二套（两套必飘）
import ArticleEditor from './content/ArticleEditor';
import client from '../api/client';
// 首页/阅读页带问题跳入问数页的一次性契约（与首页共用同一份实现，不各写一套 sessionStorage 键）
import { consumeStashedQuestion, type StashedQuestion } from './home/shared';
import { saveConversationAsReport, createReportDraft } from '../api/report';
import { createSceneDraft } from '../api/scenario';
import ScenarioEditorDialog, {
  useScenarioFormOptions, type ScenarioPrefill,
} from '../components/ScenarioEditorDialog';
import { t as tr } from '@/i18n/runtime';
// 问数 → Studio 的会话交接：切换模式会新开会话并清空消息，内容必须先在切换前构建好
import { buildHandoffDraft, renderHandoffText, type HandoffDraft } from '@/lib/chatHandoff';

// 附件类别文案只存 key，渲染期经 t() 取（模块顶层常量会冻结语言）
const CATEGORY_LABEL_KEYS: Record<string, 'page.category.image' | 'page.category.table' | 'page.category.document' | 'page.category.model3d'> = {
  image: 'page.category.image', table: 'page.category.table', document: 'page.category.document', model3d: 'page.category.model3d',
};

/**
 * 右侧栏展开偏好的 localStorage 键（个人视图偏好，不进账号配置）。
 * **按模式分键**：问数沿用既有键（默认收起，用户拍板）；Studio 是开发态，产物面板默认展开，
 * 只有用户显式收过才记住收起 —— 两套偏好互不覆盖。
 */
const SIDE_PANEL_KEY = 'chat.sidePanel.open';
const SIDE_PANEL_KEY_STUDIO = 'chat.sidePanel.open.studio';

/** 读展开偏好：问数默认收起（存了 '1' 才展开），Studio 默认展开（存了 '0' 才收起）。 */
const readSidePanelPref = (studio: boolean): boolean => {
  try {
    const raw = localStorage.getItem(studio ? SIDE_PANEL_KEY_STUDIO : SIDE_PANEL_KEY);
    return studio ? raw !== '0' : raw === '1';
  } catch {
    // 隐私模式读不到：按各模式默认值走（Studio 展开、问数收起）
    return studio;
  }
};

/** 对话历史折叠偏好按模式分键存：问数与 Studio 各记各的，切模式不互相覆盖 */
const CONV_COLLAPSED_KEY_QUERY = 'chat.convCollapsed.query';
const CONV_COLLAPSED_KEY_STUDIO = 'chat.convCollapsed.studio';

/**
 * 首页带入的待自动发送问题最多等多久。上下文（工作空间/站点/AS-BOT）正常情况下几百毫秒就定形，
 * 超阈值说明请求挂住了 —— 与其把问题无限期悬着，不如退回预填并说出来。
 */
const PENDING_ASK_FALLBACK_MS = 6000;

/**
 * 一条回答的正文（复制 / 转文档编辑的唯一取值口径）。
 *
 * reply 是服务端定稿正文；content 是流式原文（出错回合是中断前的部分正文）。
 * 两者同文时取 reply，不拼接（拼一次就把同一件事复制两遍）。
 */
function answerMarkdownOf(msg: any): string {
  const reply = String(msg?.reply || '').trim();
  return reply ? String(msg.reply) : String(msg?.content || '');
}

// 单轮最多指定几个技能：与后端 prompt_composer.MAX_SKILL_BODIES 同口径，
// 超出部分正文不会展开，选了等于没选，所以在选择环节就提醒而不是静默丢弃。
const MAX_PINNED_SKILLS = 2;

// 单轮最多指定几个分析场景：与技能同口径（多份查询方案同时注入会相互干扰，
// 模型会挑一份先执行，结果取决于它先读到哪份），所以超上限在选择环节就提醒。
const MAX_PINNED_SCENES = 2;

// 单轮最多指定几个可协调智能体：服务端 `tools.delegates` 上限就是 3（E2BIG 与成本），
// 这里取 2：同时点两个会让“本轮必须协调谁”变成含糊指令（与场景同一理由）。
const MAX_PINNED_AGENTS = 2;

// 一次批量删除的上限：与服务端 _MAX_BATCH_DELETE 同口径。前端先卡住而不是递上去
// 被整批 400 拒回（那会连带已勾选项也删不了）。
const MAX_BATCH_DELETE = 50;

export default function Chat() {
  const { t } = useTranslation(['chat', 'common', 'menu']);
  const { workspaceId: urlWorkspaceId } = useParams<{ workspaceId: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const independent = location.pathname.startsWith('/ask/');
  const [conversationsOpen, setConversationsOpen] = useState(false);
  const conversationError = useChatStore(s => s.conversationError);
  const [input, setInput] = useState('');
  // 输入框 `/` 快捷检索：候选清单（场景 / 技能 / 定时任务 / 指令）+ 当前检索词。
  // 候选只在挂载与工作空间变化时拉一次，后续过滤在本地做（不每敲一个字就多一次往返）。
  // 类别栏与栏内高亮位由 useSlashMenu 管（←→ 切类别、↑↓ 选条目），页面不再自己数下标。
  const [slashOptions, setSlashOptions] = useState<SlashOptionsPayload | null>(null);
  // 思考模式下拉：开合只影响这个局部，不动输入框焦点
  const [modeMenuOpen, setModeMenuOpen] = useState(false);
  // 切档瞬间的“闪一下”反馈：纯 CSS 过渡（不写页面级 @keyframes），重复点击只保留最后一次
  const [modeFlash, setModeFlash] = useState(false);
  const modeFlashTimer = useRef<number | undefined>(undefined);
  const [slashError, setSlashError] = useState('');
  const [slashQuery, setSlashQuery] = useState<string | null>(null);
  // 输入框 `@` 文件引用：候选 = 归档资产（账号级跨工作空间）+ 本会话工作区文件。
  // 口径：上云是备份、归档才是资产 —— 备份副本不摊进 @ 清单，免得选到没打算留的中间产物。
  const [cloudRefs, setCloudRefs] = useState<CloudFileRef[]>([]);
  const [mentionQuery, setMentionQuery] = useState<string | null>(null);
  const [mentionPayload, setMentionPayload] = useState<{ assets: CloudFileItem[]; session_files: CloudFileItem[] } | null>(null);
  const [mentionLoading, setMentionLoading] = useState(false);
  const [mentionError, setMentionError] = useState('');
  // 已选中的技能名与指令 key（发送时随 selected_skills / slash_command 上送）
  const [pickedSkills, setPickedSkills] = useState<string[]>([]);
  // `/` 选中的分析场景 id（与候选同源下发）：服务端按主体权限裁决后强制注入查询方案
  const [pickedScenes, setPickedScenes] = useState<string[]>([]);
  // `/` 点名的可协调智能体 key（= 告诉主 AS-BOT 本轮必须协调它，不是切到另一个助手）：
  // 服务端按与运行时同一个生效集 403 复验，不在集内不候选。
  const [pickedAgents, setPickedAgents] = useState<string[]>([]);
  const [pickedCommand, setPickedCommand] = useState('');
  // Studio `@` 目标资源：两段式（先选类型 → 输入名称关键字搜索），服务端契约层同样拒绝全量列表
  const [studioQuery, setStudioQuery] = useState<StudioQuery | null>(null);
  const [studioKinds, setStudioKinds] = useState<StudioTargetKind[]>([]);
  // 类型展示名（目标 chip 用）：`@` 类型菜单与能力清单面板都会带回 —— 不管目标从哪条路选进来，
  // chip 都显示业务名而不是裸 kind key（ui-resource-display）。
  const [studioKindLabels, setStudioKindLabels] = useState<Record<string, string>>({});
  const [studioItems, setStudioItems] = useState<StudioTargetItem[]>([]);
  const [studioTotal, setStudioTotal] = useState(0);
  const [studioTruncated, setStudioTruncated] = useState(false);
  const [studioNotes, setStudioNotes] = useState<string[]>([]);
  const [studioLoading, setStudioLoading] = useState(false);
  const [studioError, setStudioError] = useState('');
  const [studioRow, setStudioRow] = useState(0);
  // 已选中的目标（随请求体上送；服务端按可见性复验并取权威 name，前端递的 name 不可信）
  const [studioTargets, setStudioTargets] = useState<StudioTarget[]>([]);
  // 对话历史折叠态（问数与 Studio 各存一份偏好）
  const [convCollapsed, setConvCollapsed] = useState(false);
  const [renamingId, setRenamingId] = useState<number | null>(null);
  const [renameValue, setRenameValue] = useState('');
  const [focusMode, setFocusMode] = useState(false);
  const [pendingAtts, setPendingAtts] = useState<PendingAttachment[]>([]);
  // 历史附件文件已随会话清理(session-file 404/无路径)的标记,键含会话与位置
  const [brokenAtts, setBrokenAtts] = useState<Record<string, boolean>>({});
  const [preview3d, setPreview3d] = useState<AttachmentInfo | null>(null);
  // 会话右侧栏（产物 + 关键知识）的展开偏好按模式分键存，声明在 studioMode 判定之后（初值要读对模式的键）
  // 会话产物落盘后递增（侧栏文件清单只靠 conversationId 变化会漏掉同会话新产物）
  const [filesRefreshKey, setFilesRefreshKey] = useState(0);
  // 会话历史批量管理：批量模式开关 + 已勾选项 + 确认弹框与进行中标记。
  // 勾选是视图态，不进 store（避免跨工作空间/刷新残留一堆待删项）。
  const [batchMode, setBatchMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [batchConfirm, setBatchConfirm] = useState(false);
  const [batchDeleting, setBatchDeleting] = useState(false);
  // 删除单轮（提问+其回答）与「/清空当前会话」的确认态：destructive 动作走 Dialog，不用原生 confirm
  const [deleteTurnIdx, setDeleteTurnIdx] = useState<number | null>(null);
  const [clearConfirm, setClearConfirm] = useState(false);
  // 从问数切到 Studio 的交接：切换即新开会话（会话与 AS-BOT 一一绑定，后端对中途换 bot 恒 409），
  // 当前消息会被清空 —— 问过的问题与生成的图表是接下来开发的起点，所以先问用户要不要带过去。
  // 草稿在**点 Tab 的那一刻**构建（确认期间消息可能还在流式变化，快照才是对话框里展示的那一份）。
  const [handoffAsk, setHandoffAsk] = useState<{ key: string; label: string; draft: HandoffDraft } | null>(null);
  // 已带入的内容：挂在输入卡片上方的可编辑块，发送时与输入框里写的要求一并发出。
  // **不能预填进输入框**：输入框是单行 <input>，浏览器会把换行全部剥掉 ——
  // ```chart 围栏被压成一行后图表就废了（静默改内容，比不带更坏）。
  const [handoff, setHandoff] = useState<{ text: string; draft: HandoffDraft } | null>(null);
  // 助手切换（问数↔问数、Studio→问数）的确认态：切换会新开会话，必须先提醒（用户拍板 2026-12-24）。
  const [switchAsk, setSwitchAsk] = useState<{ key: string; label: string; turns: number } | null>(null);
  // 顶栏挂载槽（WorkspaceLayout 的 header）：拿到就把 Studio 入口 portal 过去，
  // 拿不到（独立外壳 / jsdom 无 shell）则回退到页内原位渲染 —— 不因为换壳就没入口。
  const [headerSlot, setHeaderSlot] = useState<HTMLElement | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  // 首页/阅读页带入的问题（sessionStorage 一次性契约）：挂载时只取进 state，不在那一步写输入框——
  // 同一次 commit 里下面的工作空间同步 effect 会 setInput('')（登录后 selectedWorkspaceId=0 → 必然不相等），
  // 先写后清等于把刚带进来的问题抹掉（历史缺陷：首页问数带不进问题）。
  const [pendingAsk, setPendingAsk] = useState<(StashedQuestion & { sent?: boolean }) | null>(null);
  const {
    conversations, currentConvId, messages, loading,
    selectedDsId,
    selectedWorkspaceId, setSelectedWorkspaceId, loadWorkspaceConfig,
    executionLayer, selectedModelRef, loadExecutionLayer, setSelectedModelRef,
    asBots, loadAsBots, asBotsLoaded, selectedAsBotKey, setSelectedAsBotKey,
    loadConversations, loadDatasources, loadLLMModels, loadSystemConfig,
    // 会话历史滚动加载：首屏只取最近 20 条，滚到底再续一页
    convTotal, convHasMore, loadingMoreConversations, loadMoreConversations,
    loadAuthorizedSites, authorizedSites, selectedSiteCode, setSelectedSiteCode, siteError, sitesLoaded,
    setSelectedDsId, setSelectedModelId,
    startNewConversation, switchConversation, deleteConversation, renameConversation,
    deleteConversations, deleteTurn, clear,
    // 分页读窗口：长会话首屏只拿最近一页，“加载更早消息”往前翻
    hasMoreEarlier, loadingEarlier, messageTotal, loadEarlierMessages,
    sendMessage, cancelMessage, respondToAsk, cancelAsk, decideSqlApproval, updateMessageFeedback, setViewMode, analyzeData, predictData,
    saveMessageDoc,
    saveMessageReportDraft,
    stopping,
    // 上下文占用（进度条）与并发/繁忙提示（排队、重试）——数据只来自服务端
    contextUsage, contextCompacting, compacting, capacity, draftRestore,
    loadContextUsage, compactContext, consumeDraftRestore, retryLastTurn,
    continueLastTurn, dismissTurnError,
  } = useChatStore();
  const modelPickerRef = useRef<HTMLDivElement>(null);
  const convListRef = useRef<HTMLDivElement>(null);
  // 「已加载 / 共 N 个会话」沉在列表底边，但只在滚动时浮现、停手 1.5s 后隐去：
  // 静止时它不该在清单里占一行（列表不满屏时更像悬在半空），只在用户翻的时候告诉人到底没有、还差多少。
  const [convScrolling, setConvScrolling] = useState(false);
  const convScrollIdleTimer = useRef<number | null>(null);
  useEffect(() => {
    const viewport = convListRef.current?.querySelector('[data-radix-scroll-area-viewport]') as HTMLElement | null;
    if (!viewport) return;
    const onScroll = () => {
      setConvScrolling(true);
      if (convScrollIdleTimer.current) window.clearTimeout(convScrollIdleTimer.current);
      convScrollIdleTimer.current = window.setTimeout(() => setConvScrolling(false), 1500);
    };
    viewport.addEventListener('scroll', onScroll, { passive: true });
    return () => {
      viewport.removeEventListener('scroll', onScroll);
      if (convScrollIdleTimer.current) window.clearTimeout(convScrollIdleTimer.current);
    };
  }, []);
  // 会话历史滚动加载：滚到离底 40px 内就续下一页。
  // 不用 IntersectionObserver 自动续载：一屏放得下 20 条时哨兵立即可见，会把“默认 20 条”
  // 悄悄变成“能装多少装多少”。没滚动条时靠列表末尾的「加载更多」按钮兜底。
  useEffect(() => {
    const viewport = convListRef.current?.querySelector('[data-radix-scroll-area-viewport]') as HTMLElement | null;
    if (!viewport || !convHasMore) return;
    const onScroll = () => {
      if (viewport.scrollTop + viewport.clientHeight >= viewport.scrollHeight - 40) void loadMoreConversations();
    };
    viewport.addEventListener('scroll', onScroll, { passive: true });
    return () => viewport.removeEventListener('scroll', onScroll);
  }, [convHasMore, loadMoreConversations, conversations.length]);
  // “切换模型”不新造第二套模型入口：引导到页头已有的选择器（打不开就明说去哪找）
  const openModelPicker = () => {
    const trigger = modelPickerRef.current?.querySelector('button');
    if (trigger) { trigger.click(); return; }
    toast.info(t('page.switchModelHint'));
  };
  // 进度条属于“当前会话”视图：切会话/新开会话都重拉（新会话无值时组件会说“未测量”）
  useEffect(() => { void loadContextUsage(currentConvId); }, [currentConvId, loadContextUsage]);
  // 每轮结束重拉会话文件清单：首轮里图表/表格是在执行过程中才落盘的，
  // 而侧栏在“建会话后、执行前”就已挂载（那一刻确实还没有文件）——不重拉就停在空清单。
  const wasLoadingRef = useRef(false);
  useEffect(() => {
    const finished = wasLoadingRef.current && !loading;
    wasLoadingRef.current = loading;
    if (finished && currentConvId) setFilesRefreshKey(k => k + 1);
  }, [loading, currentConvId]);
  // 本轮失败后服务端递回的草稿：回填输入框与待发区（一次性消费，不重复回填）。
  // 用函数式更新：用户在这空档里已经敲了新问题时，不能把刚敲的盖掉（覆盖比不回填更让人丢数据）。
  useEffect(() => {
    const draft = consumeDraftRestore();
    if (!draft) return;
    setInput(prev => prev || draft.question);
    if (draft.attachments.length) setPendingAtts(prev => (prev.length ? prev : draft.attachments));
  }, [draftRestore, consumeDraftRestore]);
  // 「重试本轮」：服务端递回的原文+附件原样重发（store 会先摘掉待重试那一轮，不重复出现同一提问）。
  // 输入框要清：那句已被重试发出去，留着会让用户以为没发成功而再按一次发送。
  const retryTurn = () => {
    setInput('');
    setPendingAtts([]);
    void retryLastTurn();
  };
  // 「继续」：不从头重跑（那等于把已完成的几十次取数再来一遍），而是把“继续”作为新一轮发出去。
  const continueTurn = () => {
    setInput('');
    setPendingAtts([]);
    void continueLastTurn();
  };
  // 切工作空间时退出批量态：勾选属于上一个清单，带过来会变成“看不见却待删”的隐患。
  useEffect(() => {
    setBatchMode(false); setSelectedIds([]); setBatchConfirm(false);
  }, [selectedWorkspaceId]);

  // 顶部**不再放助手切换器**（用户拍板 2026-12-24）：它与输入框里的 `/` 快捷方式歧义 ——
  // 两处都能“选智能体”，但语义不同：切换器换的是**会话归属的主助手**（必新开会话），
  // `/` 选的是**本轮要协调的子智能体**（会话仍归主助手）。同名控件两套语义就是误导。
  // 真要用某个领域助手 → `/` 里选它（pinned 语义）；要换会话主助手 → 从角色默认/历史进入。
  //
  // 外壳语义按会话表面 chat_surface 判，不再按 grant_source：后者回答"你怎么拿到这个助手"
  // （可达性），与"它长在哪个界面上"无关。历史缺陷是拿额外授权当 Studio —— 任何新域的
  // 问数助手一授权就错穿暗色外壳、`/` 换成能力面板、`@` 换成目标域、历史还被抽走。
  // 问数落点：首个可用的非 Studio 表面助手（角色 1:1 绑定的默认项优先）。
  // 它是“从 Studio 回问数”的唯一目标 —— 没有它就会“进得去 Studio、回不来”。
  const queryAnchor = useMemo(() => {
    const usable = asBots.filter(w => w.available !== false && !isStudioSurface(w));
    const hit = usable.find(w => w.is_default) || usable[0];
    if (!hit) return null;
    return {
      key: String(hit.as_bot_key || ''),
      label: String(hit.display_name || hit.name || hit.as_bot_key || t('page.modeQuery')),
      hint: String(hit.description || ''),
      kind: 'query' as const,
    };
  }, [asBots, t]);

  // Studio 会话表面入口（可达才非空）：与切换器同源判定（isStudioSurface），
  // 由 Chat 唯一一处算出后 portal 到顶栏槽位；不可达的用户这里恒为 null = 顶栏零变化。
  const studioEntry = useMemo(() => {
    const hit = asBots.filter(w => w.available !== false).find(w => isStudioSurface(w));
    if (!hit) return null;
    return {
      key: String(hit.as_bot_key || ''),
      label: String(hit.display_name || hit.name || hit.as_bot_key || ''),
      hint: String(hit.description || ''),
    };
  }, [asBots]);

  // 当前所处模式：**只由 Studio 入口 + 会话生效助手判定** —— Studio 不可达就没有
  // "第二种会话表面"，外观零变化（单助手用户不该因为后端多登记了一个 bot 就冒出徽标）。
  // 徽章显示的是**会话归属的主助手**（不是 `/` 点名的子智能体）：后者只影响本轮协调，
  // 会话仍归主助手 —— 把两者混进一个徽章就是上一轮切换器歧义的根源。
  const activeModeTab = useMemo(() => {
    if (!studioEntry) return null;
    const key = selectedAsBotKey || queryAnchor?.key || studioEntry.key || '';
    if (!key) return null;
    if (key === studioEntry.key) {
      return { key, label: studioEntry.label, hint: studioEntry.hint, kind: 'studio' as const };
    }
    const hit = asBots.find(w => String(w.as_bot_key) === String(key) && w.available !== false);
    if (!hit) return null;
    const label = String(hit.display_name || hit.name || hit.as_bot_key || t('page.modeQuery'));
    return {
      key: String(hit.as_bot_key || ''),
      label,
      hint: String(hit.description || ''),
      kind: isStudioSurface(hit) ? ('studio' as const) : ('query' as const),
    };
  }, [studioEntry, queryAnchor, selectedAsBotKey, asBots, t]);
  // Studio 外壳（暗色主题 / 能力面板 / `@` 目标域 / 历史作用域）的唯一判据：
  // **当前生效助手是不是 Studio 表面**，与它怎么被授权到手无关。
  const studioMode = activeModeTab?.kind === 'studio';

  /**
   * 会话表面切换（问数 ↔ Studio）。**切换必然新开会话**（会话与 AS-BOT 一一绑定，
   * 后端对中途换 bot 恒 409），所以不能点了就走：
   * - 目标会话会保留消息（绑着无 AS-BOT 的历史会话）→ 直接切，无损失；
   * - 问数 → Studio 且有可带内容 → 交接确认框（可带入 / 不带入 / 取消）；
   * - 其余方向且当前会话有内容 → 新开会话确认框（必须提醒会开新窗口）；
   * - 当前会话是空的 → 直接切 + toast 告知"新会话已开始"（没有东西会丢，不制造无谓打断）。
   */
  const requestModeSwitch = (tab: { key: string; label: string; kind: 'query' | 'studio' }) => {
    const curKey = selectedAsBotKey || queryAnchor?.key || studioEntry?.key || '';
    if (tab.key === curKey) return;
    const { messages: msgs, currentConvId: convId, selectedAsBotKey: boundKey } = useChatStore.getState();
    // 与 chatStore.setSelectedAsBotKey 同口径：未绑定 AS-BOT 的历史会话切换后消息仍在
    const keepsMessages = convId != null && !boundKey;
    const turnCount = msgs.filter(m => (m as any).role === 'user').length;
    const clearHandoff = () => { setHandoff(null); };
    if (keepsMessages || turnCount === 0) {
      clearHandoff();
      setSelectedAsBotKey(tab.key);
      if (!keepsMessages) {
        toast.success(t('page.modeSwitch.switchedToast', { name: tab.label }));
      }
      return;
    }
    if (tab.kind === 'studio') {
      const draft = buildHandoffDraft(msgs);
      if (!draft.turns.length) {
        // 没有任何可带的内容（全是空占位气泡）：退到通用新开会话确认，不弹一个"带入空东西"的框
        setSwitchAsk({ key: tab.key, label: tab.label, turns: turnCount });
        return;
      }
      setHandoffAsk({ key: tab.key, label: tab.label, draft });
      return;
    }
    setSwitchAsk({ key: tab.key, label: tab.label, turns: turnCount });
  };

  // 返回问数时的落点已前置到 queryAnchor（activeModeTab 需要它）。

  /** Studio 入口点击：已在 Studio 表面就切回问数，否则切进 Studio —— 同一个入口两面都能回。 */
  const toggleStudioSurface = () => {
    if (studioMode) {
      if (!queryAnchor) return;      // 角色只能到 Studio：没有可回的问数助手，不猜目标
      requestModeSwitch(queryAnchor);
      return;
    }
    if (!studioEntry) return;
    requestModeSwitch({ key: studioEntry.key, label: studioEntry.label, kind: 'studio' });
  };

  /** 确认切换（非 Studio 方向）：只切换并新开会话，不带内容。 */
  const applyQuerySwitch = () => {
    const ask = switchAsk;
    if (!ask) return;
    setSwitchAsk(null);
    setHandoff(null);
    setSelectedAsBotKey(ask.key);
    toast.success(t('page.modeSwitch.switchedToast', { name: ask.label }));
  };

  /** 确认切换：带入 = 先渲染交接文本再切（切换会清空消息，顺序不能反）。 */
  const applyModeSwitch = (carry: boolean) => {
    const ask = handoffAsk;
    if (!ask) return;
    setHandoffAsk(null);
    setHandoff(null);
    setSelectedAsBotKey(ask.key);
    if (!carry) return;
    const text = renderHandoffText(ask.draft, {
      header: t('page.handoff.header'),
      turnTitle: n => t('page.handoff.turnTitle', { n }),
      question: t('page.handoff.question'),
      answer: t('page.handoff.answer'),
      noAnswer: t('page.handoff.noAnswer'),
      droppedTurns: (dropped, max) => t('page.handoff.droppedTurns', { dropped, max }),
      answerTruncated: max => t('page.handoff.answerTruncated', { max }),
      chartRowsTruncated: (kept, total) => t('page.handoff.chartRowsTruncated', { kept, total }),
    });
    setHandoff({ text, draft: ask.draft });
    // 光标落在输入框：用户接着写自己的开发要求（带入内容已在卡片上方，可改可删）
    requestAnimationFrame(() => inputRef.current?.focus());
  };

  /** 移除带入内容：只撤掉带入块，不动输入框里用户自己写的字。 */
  const removeHandoff = () => setHandoff(null);

  // 顶栏挂载槽查找：WorkspaceLayout 与 Chat 同一次 commit 渲染，以 DOM 就绪后取一次；
  // 路由切换（工作空间变更 / 进出 ask 外壳）后重取，避免 portal 到已卸载的节点。
  useEffect(() => {
    const grab = () => setHeaderSlot(document.getElementById(CHAT_HEADER_SLOT_ID));
    grab();
    const raf = requestAnimationFrame(grab);
    return () => cancelAnimationFrame(raf);
  }, [location.pathname]);

  // 会话右侧栏（产物 + 关键知识）：偏好按模式分键存（问数默认收起 / Studio 默认展开），
  // 所以声明必须落在 studioMode 之后 —— 初值要读对模式的键，切模式时再读回该模式的偏好。
  const sidePanelKey = studioMode ? SIDE_PANEL_KEY_STUDIO : SIDE_PANEL_KEY;
  const [sidePanelOpen, setSidePanelOpen] = useState(() => readSidePanelPref(studioMode));
  useEffect(() => { setSidePanelOpen(readSidePanelPref(studioMode)); }, [studioMode]);
  const toggleSidePanel = () => setSidePanelOpen(prev => {
    const next = !prev;
    try { localStorage.setItem(sidePanelKey, next ? '1' : '0'); } catch {
      // 隐私模式/配额写不进去：本次展开照常生效，只是不跨刷新记住
    }
    return next;
  });
  /** 产物刚生成时主动展开一次（藏在收起的侧栏里等于没告知） */
  const openSidePanel = () => setSidePanelOpen(prev => {
    if (prev) return prev;
    try { localStorage.setItem(sidePanelKey, '1'); } catch { /* 同上：本次照常生效 */ }
    return true;
  });

  // Studio 侧栏当前选中的系统能力（菜单码）：最左侧菜单点的那一项，这里只读不重算
  // （判定留在导航唯一一处，两处各算一遍必然漂移）。
  const studioCapability = useChatModeStore(s => s.capability);
  const setStudioCapability = useChatModeStore(s => s.setCapability);
  // 思考模式档位（自由度 ↔ 准确度三档）与SOLO档的 SQL 审批档位：每轮随请求上送、不落会话。
  // 选项与可用性全部来自服务端同源清单（/chat/slash-options 的 modes），前端不写死档位。
  const thinkMode = useChatModeStore(s => s.thinkMode);
  const setThinkMode = useChatModeStore(s => s.setThinkMode);
  const sqlApproval = useChatModeStore(s => s.sqlApproval);
  const setSqlApproval = useChatModeStore(s => s.setSqlApproval);
  const modeOptions = slashOptions?.modes || [];
  const selectedMode = modeOptions.find(m => m.key === thinkMode);
  /** 只有带审批档位的那一档（SOLO）才渲染 SQL 审批开关；其余档位根本不写 SQL。 */
  const selectedModeApproval = selectedMode?.approval || '';
  /** 触发胶囊与下拉共用当前档的视觉；回落态（未指定档位）走中性色。 */
  const activeVisual = modeVisual(thinkMode);
  const ActiveIcon = activeVisual.icon;
  /** 切档：关下拉 + 触发一次闪光反馈（380ms 后收掉） */
  const switchMode = (key: string) => {
    setThinkMode(key);
    setModeMenuOpen(false);
    setModeFlash(true);
    if (modeFlashTimer.current) window.clearTimeout(modeFlashTimer.current);
    modeFlashTimer.current = window.setTimeout(() => setModeFlash(false), 380);
  };
  // 内容条目就地编辑：编辑器只挂载在打开时（关着也挂会每次进页面都白拉一次栏目/标签）
  const [articleEditorOpen, setArticleEditorOpen] = useState(false);
  const [editingArticleSlug, setEditingArticleSlug] = useState('');
  // 保存成功后刷新清单当前页：改动必须立刻反映在面板上，否则用户会以为没存上
  const [studioPanelRefresh, setStudioPanelRefresh] = useState(0);

  /** 清单面板的「对话」：把这一条挂成本轮目标（技能走技能 chip，其余走 `@` 目标 chip） */
  const pickStudioPanelItem = (kind: string, item: StudioPanelItem, label: string) => {
    if (label) setStudioKindLabels(prev => (prev[kind] ? prev : { ...prev, [kind]: label }));
    if (kind === 'skill') {
      const name = String(item.id);
      if (pickedSkills.includes(name)) return;
      if (pickedSkills.length >= MAX_PINNED_SKILLS) {
        toast.error(t('page.skillLimit', { max: MAX_PINNED_SKILLS }));
        return;
      }
      setPickedSkills(prev => [...prev, name]);
      return;
    }
    if (studioTargets.some(x => x.kind === kind && String(x.id) === String(item.id))) return;
    if (studioTargets.length >= MAX_STUDIO_TARGETS) {
      toast.error(t('page.studioTargetLimit', { max: MAX_STUDIO_TARGETS }));
      return;
    }
    setStudioTargets(prev => [...prev, { kind, id: item.id, name: item.name }]);
  };

  /** 空态技能卡片：把该技能的预制对话模板填进输入框（**不自动发送** —— 模板是给人改的） */
  const fillSkillTemplate = (skill: SlashSkillOption) => {
    const starter = (skill.starter || '').trim();
    // 没配模板的卡片已置灰；这里再兜一层，绝不把空串写进输入框
    if (!starter) return;
    setInput(starter);
    requestAnimationFrame(() => inputRef.current?.focus());
  };

  /** 清单面板的「详情」：只在真有逐条深链时面板才给按钮（没有深链的类型不渲染该按钮） */
  const openStudioDetail = (kind: string, item: StudioPanelItem) => {
    const path = studioDetailPath(kind, item, selectedWorkspaceId);
    if (path) navigate(path);
  };

  /** 清单面板的「编辑」（内容条目）：就地打开内容编辑器，不跳页 */
  const openStudioArticleEditor = (_kind: string, item: StudioPanelItem) => {
    const slug = String(item.slug || '');
    // 没有 slug 就打不开：显式告知，不给一个点了没反应的按钮
    if (!slug) {
      toast.error(t('studioPanels.editNoSlug'));
      return;
    }
    setEditingArticleSlug(slug);
    setArticleEditorOpen(true);
  };

  // `/` 候选清单（技能/定时任务/指令）：服务端按当前生效 AS-BOT 与属主任务解析，
  // 加载失败要可见（否则用户会以为“没有技能可用”而不是“没拉到”）。
  useEffect(() => {
    let cancelled = false;
    setSlashError('');
    client.get('/chat/slash-options', { params: {
      workspace_id: selectedWorkspaceId || 0,
      datasource_id: selectedSiteCode ? 0 : (selectedDsId || 0),
      site_code: selectedSiteCode || '',
      // 候选必须跟着**会话已选 AS-BOT** 走：切到 Studio 后技能/场景要是 Studio 口径，
      // 否则 `/` 面板会列出「选了也不会展开」的假技能（服务端按 key fail-closed 解析）。
      as_bot_key: selectedAsBotKey || '',
    } })
      .then(({ data }) => {
        if (cancelled) return;
        setSlashOptions({
          skills: data?.skills || [], tasks: data?.tasks || [], commands: data?.commands || [],
          // 场景（快速入口）也走服务端同源清单：卡片按钮与 `/` 面板不得两套口径
          modes: data?.modes || [],
          // 场景候选与“因主体无权限被隐去的条数”都来自服务端同源下发：
          // 只下发可见集而不报隐去数，用户会把“没列出来”当成“没配场景”。
          scenes: data?.scenes || [],
          scenes_hidden: data?.scenes_hidden || 0,
          // Studio 用的能力候选：服务端按实时策略裁剪；失败/被裁掉的条数都如实带回，
          // 前端必须显式提示（一个都不列又不说明 = 用户以为"没有能力"）
          capabilities: data?.capabilities || [],
          capabilities_hidden: data?.capabilities_hidden || 0,
          capabilities_error: data?.capabilities_error || '',
          // 可协调智能体候选（委派）：服务端已按 delegates ∩ 角色可达算好生效集；
          // 开关关时就是空数组，面板不长出一个“选了必被拒”的类别。
          agents: data?.agents || [],
          delegation_enabled: !!data?.delegation_enabled,
        });
        // 档位可用性由服务端逐档裁决（与发送时 403 同一个判定）：当前选中档不可用时落到第一个
        // 可用档；一档都不可用就置空（本轮不指定模式）并由输入框显式写原因 —— 不静默降级。
        const modes = (data?.modes || []) as SlashModeOption[];
        if (modes.length) {
          const cur = useChatModeStore.getState().thinkMode;
          const stillOk = modes.some(m => m.key === cur && m.available !== false);
          if (!stillOk) {
            const first = modes.find(m => m.available !== false);
            useChatModeStore.getState().setThinkMode(first ? first.key : '');
          }
        }
      })
      .catch((e: any) => {
        if (cancelled) return;
        setSlashOptions(null);
        setSlashError(e?.response?.data?.detail || t('slash.searchFailed', { hint: slashTriggerHint() }));
      });
    return () => { cancelled = true; };
  }, [selectedWorkspaceId, selectedDsId, selectedSiteCode, selectedAsBotKey]);

  // `/` 面板按模式换类别：Studio 下是「能力 / 技能 / 指令」（场景与定时任务不属 Studio 口径）
  const slashMenu = useSlashMenu(slashOptions, slashQuery, studioMode ? 'studio' : 'query');
  const slashOpen = slashQuery !== null;
  // Esc 的优先级要靠 ref 判：输入框的 keydown 先跑（React 挂在容器上），但同批
  // 里 state 还没提交，全局监听看到的是“面板还开着”——那时只该退出选择，
  // 不该顺手把用户从专注模式里踢出去。
  const slashOpenRef = useRef(slashOpen);
  slashOpenRef.current = slashOpen;

  const mentionMenu = useCloudFileMenu(mentionPayload, mentionQuery, cloudRefs);
  // 两个面板不同时开：`@` 片段命中时不再顶出 `/` 面板（同一光标位只有一个正在输入的片段）
  const mentionOpen = mentionQuery !== null && !slashOpen;

  // Studio 下 `@` 是目标资源面板（两段式：先选类型 → 输入名称关键字搜索，不展开全量）
  const studioOpen = studioMode && studioQuery !== null && !slashOpen;
  // 阶段 1 的类型菜单按已输入的类型名收窄；一个都没命中就退回全量（不显示成“没有可选类型”）
  const studioKindList = useMemo(() => {
    const kw = studioQuery?.kind ? '' : (studioQuery?.keyword || '').trim().toLowerCase();
    if (!kw) return studioKinds;
    const hit = studioKinds.filter(k => k.label.toLowerCase().includes(kw) || k.kind.toLowerCase().includes(kw));
    return hit.length ? hit : studioKinds;
  }, [studioKinds, studioQuery?.kind, studioQuery?.keyword]);
  // 键盘导航只在**可用**类型间走（灰显项不可达，避免高亮停在点不动的行上）
  const studioKindRows = studioKindList.map((k, i) => (k.available ? i : -1)).filter(i => i >= 0);

  // 对话历史折叠偏好按模式读回（两套键各记各的）
  useEffect(() => {
    setConvCollapsed(localStorage.getItem(studioMode ? CONV_COLLAPSED_KEY_STUDIO : CONV_COLLAPSED_KEY_QUERY) === '1');
    // 切模式是上下文变化：移动端抽屉态必须一起收掉。留着的话，折叠偏好一生效
    // （桌面端没有任何 md 覆盖）它就变成 absolute 浮层，直接盖在主区上；浮层底色还是
    // 半透明的（同一元素上 bg-muted/30 在 CSS 里排在 bg-background 之后，会把它盖成 30%），
    // 底下主区的标题与输入框文字会透上来叠字 —— 截图里的“顶栏按钮压标题/输入框两行字”就是它。
    setConversationsOpen(false);
  }, [studioMode]);
  const applyConvCollapsed = (next: boolean) => {
    setConvCollapsed(next);
    try {
      localStorage.setItem(studioMode ? CONV_COLLAPSED_KEY_STUDIO : CONV_COLLAPSED_KEY_QUERY, next ? '1' : '0');
    } catch {
      // 隐私模式/配额写不进去：本次折叠照常生效，只是不跨刷新记住
    }
  };

  // 离开 Studio：清掉目标面板状态（问数下 `@` 是文件引用，不能带着 Studio 的半截状态）
  useEffect(() => {
    if (studioMode) return;
    setStudioQuery(null);
    setStudioTargets([]);
    setStudioKinds([]);
    setStudioKindLabels({});
    setStudioItems([]);
    setStudioError('');
  }, [studioMode]);

  // 类型清单：面板一开就要有，**即使已经直接把类型名打了出来**（`@看板`）也必须拉。
  // 原因：阶段 2 的标题、选中后的 chip 都要用业务 label，缺了清单就会退化成裸 kind key（ui-resource-display）。
  // 服务端按域读权限码裁决，不可用类型如实带原因（不静默少返）。
  useEffect(() => {
    if (!studioOpen) return;
    const phase1 = !studioQuery?.kind;   // 阶段 2 的高亮归首条由行归零 effect 管，别被类型行覆盖
    let cancelled = false;
    setStudioLoading(true);
    setStudioError('');
    client.get('/chat/studio-targets', {
      params: { workspace_id: selectedWorkspaceId || 0, as_bot_key: selectedAsBotKey || '' },
    })
      .then(({ data }) => {
        if (cancelled) return;
        const kinds: StudioTargetKind[] = data?.kinds || [];
        setStudioKinds(kinds);
        setStudioKindLabels(prev => ({ ...prev, ...Object.fromEntries(kinds.map(k => [k.kind, k.label])) }));
        if (phase1) {
          const first = kinds.findIndex(k => k.available);
          setStudioRow(first >= 0 ? first : 0);
        }
      })
      .catch((e: any) => {
        if (cancelled) return;
        setStudioKinds([]);
        // 加载失败必须可见（不能静默成“你没有可选的资源”）
        setStudioError(e?.response?.data?.detail || t('studioTargets.searchFailed', { hint: studioTriggerHint() }));
      })
      .finally(() => { if (!cancelled) setStudioLoading(false); });
    return () => { cancelled = true; };
  }, [studioOpen, studioQuery?.kind, selectedWorkspaceId, selectedAsBotKey]);

  // 阶段 2：按名称关键字搜索。关键字为空**不检索、不列全量**（与服务端 400 契约一致）
  useEffect(() => {
    const kind = studioQuery?.kind || '';
    const keyword = studioQuery?.keyword || '';
    if (!studioOpen || !kind) return;
    if (!keyword) {
      setStudioItems([]); setStudioTotal(0); setStudioTruncated(false); setStudioNotes([]); setStudioError('');
      return;
    }
    let cancelled = false;
    const timer = window.setTimeout(() => {
      setStudioLoading(true);
      setStudioError('');
      client.get('/chat/studio-targets', {
        params: { workspace_id: selectedWorkspaceId || 0, kind, q: keyword, as_bot_key: selectedAsBotKey || '', limit: 20 },
      })
        .then(({ data }) => {
          if (cancelled) return;
          setStudioItems(data?.items || []);
          setStudioTotal(Number(data?.total || 0));
          setStudioTruncated(!!data?.truncated);
          setStudioNotes(data?.notes || []);
        })
        .catch((e: any) => {
          if (cancelled) return;
          setStudioItems([]); setStudioTotal(0); setStudioTruncated(false); setStudioNotes([]);
          // 检索失败必须可见（不能静默成“没有匹配的资源”）
          setStudioError(e?.response?.data?.detail || t('studioTargets.searchFailed', { hint: studioTriggerHint() }));
        })
        .finally(() => { if (!cancelled) setStudioLoading(false); });
    }, 250);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [studioOpen, studioQuery?.kind, studioQuery?.keyword, selectedWorkspaceId, selectedAsBotKey]);

  // 类型/关键字变了 → 高亮归首条
  useEffect(() => { setStudioRow(0); }, [studioQuery?.kind, studioQuery?.keyword]);

  // `@` 检索防抖 250ms：文件名过滤在服务端按 LIKE 做（本地不再实现一套匹配口径），
  // 带上 currentConvId 才能把本会话已有产物也列进候选。
  useEffect(() => {
    if (mentionQuery === null) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      setMentionLoading(true);
      setMentionError('');
      client.get('/chat/mention-files', {
        params: { q: mentionQuery, conversation_id: currentConvId || 0, workspace_id: selectedWorkspaceId || 0 },
      })
        .then(({ data }) => {
          if (cancelled) return;
          setMentionPayload({ assets: data?.assets || [], session_files: data?.session_files || [] });
        })
        .catch((e: any) => {
          if (cancelled) return;
          setMentionPayload(null);
          // 检索失败必须可见（不能静默成"你没有可引用的文件"）
          setMentionError(e?.response?.data?.detail || t('cloudFiles.searchFailed', { hint: mentionTriggerHint() }));
        })
        .finally(() => { if (!cancelled) setMentionLoading(false); });
    }, 250);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [mentionQuery, currentConvId, selectedWorkspaceId]);

  // 首页「试试这样问」/「问数」带入的问题：挂载时消费一次，放进待处理态（不直接碰输入框）
  useEffect(() => {
    const st = consumeStashedQuestion();
    if (st?.question) setPendingAsk(st);
  }, []);

  // 待处理问题落地。两条路口径不同是刻意的：
  // - send（首页回车/「问数」）= 用户在首页已经按下发送，到这边必须直接执行；执行要等取数
  //   上下文定形（工作空间已切到 URL 那个 + 站点/AS-BOT 清单已拉到），否则问题会发进一个还没
  //   解析完的范围（站点未选中 → 拿默认源查错站），也会丢 model_ref 派生。
  // - 预填（阅读页「就本主题提问」递的是半句）只进输入框，等人补全后自己发。
  // sent 标记：已交给 sendMessage 但消息还没落进 store（createConversation 是一个往返），
  // 这一段把 pendingAsk 直接置 null 会让画面闪回欢迎页，因此只标 sent 不清空，
  // 由待发气泡继续占位；标了 sent 就不再重发（否则 loading 一落又发一次）。
  useEffect(() => {
    if (!pendingAsk) return;
    if (!pendingAsk.send) {
      const q = pendingAsk.question;
      setPendingAsk(null);
      setInput(q);
      inputRef.current?.focus();
      return;
    }
    if (pendingAsk.sent) {
      // 本轮已进入 store（用户气泡接管）→ 待发态可以退了
      if (messages.length > 0) setPendingAsk(null);
      return;
    }
    const wsNum = Number(urlWorkspaceId);
    // 上一轮还在流式输出时 sendMessage 会静默 return（问题不能就这么丢），等它空下来
    if (loading) return;
    if ((wsNum && selectedWorkspaceId !== wsNum) || !sitesLoaded || !asBotsLoaded) return;
    const q = pendingAsk.question;
    if (siteError) {
      setPendingAsk(null);
      // 站点清单没拉到：不带着未解析的取数范围自动发，退回预填 + 把原因说出来
      setInput(q);
      inputRef.current?.focus();
      toast.error(t('page.siteNotLoaded', { reason: siteError }));
      return;
    }
    setPendingAsk({ ...pendingAsk, sent: true });
    void sendMessage(q);
  }, [pendingAsk, urlWorkspaceId, selectedWorkspaceId, sitesLoaded, asBotsLoaded, siteError, loading, messages.length, sendMessage]);

  // 兜底：上下文迟迟不定形（站点/AS-BOT 请求挂住、上一轮长时间流式）时不能把问题无限期悬着——
  // 超时就退回预填并把原因说出来（按 Enter 仍可发）。已发出（sent）或已清空时，
  // 本 effect 会重新跑并直接早退，旧计时器在清理函数里被撤掉，不会二次触发。
  useEffect(() => {
    if (!pendingAsk?.send || pendingAsk.sent) return;
    const st = pendingAsk;
    const timer = window.setTimeout(() => {
      setPendingAsk(null);
      setInput(st.question);
      inputRef.current?.focus();
      toast.error(t('page.contextNotReady', { question: st.question }));
    }, PENDING_ASK_FALLBACK_MS);
    return () => window.clearTimeout(timer);
  }, [pendingAsk]);

  // AS-BOT 面板「在工作空间中打开该会话」带入的会话 id:挂载时消费一次并切换到该会话
  useEffect(() => {
    const raw = sessionStorage.getItem('asbot_open_conversation');
    if (!raw) return;
    sessionStorage.removeItem('asbot_open_conversation');
    const convId = Number(raw);
    if (convId) void switchConversation(convId);
  }, []);

  const scrollAreaRef = useRef<HTMLDivElement>(null);
  const getScrollViewport = useCallback(
    () => scrollAreaRef.current?.querySelector('[data-radix-scroll-area-viewport]') as HTMLElement | null,
    []);
  // 首页带问题进来、自动发送还没能发出的这几百毫秒（要等工作空间同步 + 站点/AS-BOT 清单定形，
  // 否则问题会发进一个还没解析完的取数范围）：这段时间按“会话中”版式先把那句摆出来，
  // 不能让画面停在欢迎页上——用户已经按下发送了，画面必须立刻承认收到了。
  // 待发气泡只在本轮还没落进 store 时占位（落进后由 store 里那条用户消息接管，不得两句同文）
  const pendingQuestion = pendingAsk?.send && messages.length === 0 ? pendingAsk.question : '';
  // 消息列/底部输入卡片的版式开关：有历史消息、或有一句待发的提问，都走“会话中”布局。
  // 上移到此处是因为它同时充当贴底 hook 的 rebindKey：ScrollArea 是条件挂载的，
  // 容器出现后必须重绑 scroll 监听，否则判定恒为“贴底”，流式每帧都会把上翻查历史的
  // 用户拽回底部（历史缺陷：监听 effect 依赖为 []，首屏容器不存在就永久没绑上）。
  const hasTurnUI = messages.length > 0 || !!pendingQuestion;
  // 用户是否停留在底部: 上滚查看历史时不打断, 回到底部后恢复自动跟随
  // （判定口径唯一实现处 hooks/useStickToBottom，不在页面里另写一套）。
  const { stickRef, showJumpButton, scrollToBottom, setStick } = useStickToBottom(getScrollViewport, hasTurnUI);

  const prevMsgCountRef = useRef(0);
  const prevConvIdRef = useRef<number | null | undefined>(undefined);
  const [feedbackMap, setFeedbackMap] = useState<Record<number, 'up' | 'down'>>({});
  const [showExpectedInput, setShowExpectedInput] = useState<Record<number, boolean>>({});
  // 踩之后的归因与期望业务名：不再让用户输**物理表名**（旧文案 "期望的表名，
  // 如 t_user_customer" 同时违反 ui-resource-display §2 与护栏 §7，且业务用户根本不知道表名）
  const [feedbackReason, setFeedbackReason] = useState<Record<number, string>>({});
  const [feedbackRef, setFeedbackRef] = useState<Record<number, string>>({});
  const [expectedNoteInput, setExpectedNoteInput] = useState<Record<number, string>>({});
  const [refOptions, setRefOptions] = useState<{ name: string; kind: string }[]>([]);
  const [refLoading, setRefLoading] = useState(false);

  // 反馈的本地瞬时态按下标存：切会话必须清空，否则旧会话的“已反馈/待填面板”
  // 会错标到新会话同下标的另一条消息上（跨会话真值在 msg.feedback 里）。
  useEffect(() => {
    setFeedbackMap({});
    setShowExpectedInput({});
    setFeedbackReason({});
    setFeedbackRef({});
    setExpectedNoteInput({});
  }, [currentConvId]);

  const DISSATISFACTION_REASONS: { key: string; labelKey: 'page.feedback.missing_metric' | 'page.feedback.missing_dimension'
    | 'page.feedback.wrong_answer' | 'page.feedback.not_understood' | 'page.feedback.data_incomplete' }[] = [
    { key: 'missing_metric', labelKey: 'page.feedback.missing_metric' },
    { key: 'missing_dimension', labelKey: 'page.feedback.missing_dimension' },
    { key: 'wrong_answer', labelKey: 'page.feedback.wrong_answer' },
    { key: 'not_understood', labelKey: 'page.feedback.not_understood' },
    { key: 'data_incomplete', labelKey: 'page.feedback.data_incomplete' },
  ];

  // 期望值候选：从真实字典清单来（显示 name，选框选择）。
  // 指标/维度接口只支持 workspace 与模型作用域（无 datasource 过滤项），
  // 这里按当前工作空间取全量清单，不拿数据源去碰不存在的查询参数。
  const loadRefOptions = async () => {
    if (refOptions.length || refLoading) return;
    setRefLoading(true);
    try {
      const [m, d] = await Promise.all([
        client.get('/metrics', { params: { size: 500, workspace_id: selectedWorkspaceId || 0 } }),
        client.get('/metrics/dimensions', { params: {} }),
      ]);
      const mItems = (m.data?.items ?? m.data ?? []) as any[];
      const dItems = (d.data?.items ?? d.data ?? []) as any[];
      const out: { name: string; kind: string }[] = [];
      if (Array.isArray(mItems)) {
        for (const it of mItems) if (it?.name) out.push({ name: String(it.name), kind: 'kindMetric' });
      }
      if (Array.isArray(dItems)) {
        for (const it of dItems) if (it?.name) out.push({ name: String(it.name), kind: 'kindDimension' });
      }
      setRefOptions(out);
    } catch {
      // 候选拉不到时不伪造成可选：显式告知，并保留自由文字渠道
      toast.error(t('page.feedback.refLoadFailed'));
    } finally {
      setRefLoading(false);
    }
  };

  const handleFeedback = async (
    idx: number, satisfied: boolean,
    opts?: { reason?: string; ref?: string; note?: string },
  ) => {
    const msg = messages[idx];
    if (!msg) return;
    // Extract tables_used from warnings
    // 服务端 warnings 里的固定前缀是后端契约文案（功能性解析，不随界面语言变）
    const tablesWarning = msg.warnings?.find((w: string) => w.startsWith(tr('k_6b5a74a8d2')));
    const tablesUsed = tablesWarning ? tablesWarning.replace(tr('k_6b5a74a8d2'), '') : '';
    try {
      const { data } = await client.post('/chat/feedback', {
        question: msg.question || msg.content || '',
        tables_used: tablesUsed,
        datasource_id: selectedDsId,
        satisfied,
        // 期望值一律用**业务名**（来自字典清单选择框），不再收集物理表名
        expected_ref: opts?.ref || '',
        dissatisfaction_reason: opts?.reason || '',
        // 点踩必填的具体内容：服务端按类别分流成「语义待办」或「知识待补」
        reason: opts?.note || '',
        // 可观测关联键:有 trace 时反馈能在 Trace 列表/详情回显
        trace_id: msg.trace_id || '',
        message_uuid: msg.message_uuid || '',
        conversation_id: currentConvId || 0,
        workspace_id: selectedWorkspaceId || 0,
      });
      // Persist feedback in message（message_uuid 一并写回：服务端对旧消息会新生成主键，
      // 不回写的话这次提交的反馈之后无法定位撤回）
      updateMessageFeedback(idx, satisfied ? 'up' : 'down', opts?.ref || opts?.note, data?.message_uuid);
      setFeedbackMap(prev => ({ ...prev, [idx]: satisfied ? 'up' : 'down' }));
      setShowExpectedInput(prev => ({ ...prev, [idx]: false }));
      // 本次输入已提交，清空避免在另一条消息上误提交同一段内容
      setFeedbackReason(prev => ({ ...prev, [idx]: '' }));
      setFeedbackRef(prev => ({ ...prev, [idx]: '' }));
      setExpectedNoteInput(prev => ({ ...prev, [idx]: '' }));
      if (data?.warning) {
        // 反馈已保存但待办未生成：必须让人看到（不静默成“已受理”）
        toast.warning(String(data.warning));
        return;
      }
      const ticket = data?.ticket || {};
      if (satisfied) { toast.success(t('page.feedback.thanksUp')); return; }
      if (ticket.action === 'candidate') toast.success(t('page.feedback.ticketCandidate', { label: ticket.label || '' }));
      else if (ticket.action === 'proposal') toast.success(t('page.feedback.ticketProposal', { label: ticket.label || '' }));
      else if (ticket.action === 'duplicate') toast.info(t('page.feedback.ticketDuplicate'));
      else toast.success(t('page.feedback.ticketNone'));
    } catch (e: any) {
      toast.error(e?.response?.data?.detail || t('page.feedback.submitFailed'));
    }
  };

  /**
   * 撤回已提交的反馈：服务端删行并作废仍待处理的派生待办（已处置的不回滚，会带 warning）。
   * 旧消息可能没有 message_uuid（本次改动前的提交，服务端当时的随机主键前端不知道）——
   * 那种情况只能清本地标记，且必须说清楚服务端那条无法定位，不假装撤回了。
   */
  const clearFeedbackLocal = (idx: number) => {
    updateMessageFeedback(idx, undefined);
    setFeedbackMap(prev => { const next = { ...prev }; delete next[idx]; return next; });
    setShowExpectedInput(prev => ({ ...prev, [idx]: false }));
  };

  const handleWithdrawFeedback = async (idx: number) => {
    const msg = messages[idx];
    if (!msg) return;
    if (!msg.message_uuid) {
      clearFeedbackLocal(idx);
      toast.warning(t('page.feedback.withdrawNoKey'));
      return;
    }
    try {
      const { data } = await client.delete('/chat/feedback', {
        params: { message_uuid: msg.message_uuid },
      });
      clearFeedbackLocal(idx);
      if (data?.warning) {
        // 部分派生待办已被处理：撤回成功但不如实告知就变成了“全撤了”的假承诺
        toast.warning(String(data.warning));
        return;
      }
      toast.success(t('page.feedback.withdrawn'));
    } catch (e: any) {
      toast.error(e?.response?.data?.detail || t('page.feedback.withdrawFailed'));
    }
  };

  // Escape key to exit focus mode
  useEffect(() => {
    if (!focusMode) return;
    const handler = (e: KeyboardEvent) => {
      // `/` 选择面板开着时 Esc 归输入框（退出选择），不叠加“退出专注模式”
      if (e.key === 'Escape' && !slashOpenRef.current) setFocusMode(false);
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [focusMode]);

  // Sync workspaceId from URL to chatStore and reload all data
  useEffect(() => {
    if (urlWorkspaceId) {
      const wsId = Number(urlWorkspaceId);
      if (wsId && wsId !== selectedWorkspaceId) {
        setSelectedWorkspaceId(wsId);
        // Reset selections for new workspace
        setSelectedDsId(0);
        setSelectedModelId(null);
        // Clear current conversation
        useChatStore.setState({ currentConvId: null, messages: [] });
        // Reload all data
        loadDatasources();
        loadAuthorizedSites(wsId);
        loadLLMModels();
        loadSystemConfig();
        loadWorkspaceConfig(wsId);
        setInput(''); setPendingAtts([]); setRenamingId(null); setConversationsOpen(false);
        setHandoff(null);
      }
      if (wsId) void loadConversations();
    }
  }, [urlWorkspaceId]);

  // 执行层与模型候选、AS-BOT 清单:跟随工作空间变化刷新(不依赖 URL 参数,
  // 覆盖同工作空间重新进入 Chat 等场景,避免候选停留在空/旧层)
  useEffect(() => {
    if (selectedWorkspaceId) {
      loadExecutionLayer(selectedWorkspaceId);
      loadAsBots(selectedWorkspaceId);
      loadAuthorizedSites(selectedWorkspaceId);
    }
  }, [selectedWorkspaceId, loadExecutionLayer, loadAsBots, loadAuthorizedSites]);

  // Auto-scroll: 自己发的新提问 → 强制滚到底并恢复跟随；流式内容增长（思考、工具调用、
  // 正文）与助手消息入列 → 只在用户仍贴底时跟随，上翻查看历史时不打断（聊天软件口径）。
  const lastMsg = messages[messages.length - 1];
  const streamSig = lastMsg
    ? `${(lastMsg.thinking || '').length}:${(lastMsg.content || '').length}:${(lastMsg.reply || '').length}:${lastMsg.process?.length || 0}:${lastMsg.tool_calls?.length || 0}`
    : '';
  useEffect(() => {
    const count = messages.length;
    const convChanged = currentConvId !== prevConvIdRef.current;
    const newMessage = count > prevMsgCountRef.current;
    if (convChanged) {
      // 打开/切换历史会话: 整段消息被替换 → 直接瞬时定位到底部, 并恢复自动跟随。
      setStick(true);
      scrollToBottom('auto');
      // 图表/图片异步渲染撑高容器后再补一次瞬时定位, 确保真正贴底。
      requestAnimationFrame(() => scrollToBottom('auto'));
    } else if (newMessage && (lastMsg?.role === 'user' || lastMsg?.role === 'system')) {
      // 新增的是**自己刚发的提问**或**系统事件提示条**（审批结果回灌）→ 强制跟随到底部
      // （即便此刻正停在历史里翻看）。
      // 助手消息入列不再走这一支：以前只看 length 增加就抢跳，生成中途会把上翻的人拽回去。
      setStick(true);
      scrollToBottom('smooth');
    } else if (stickRef.current) {
      // 流式内容增长 / 助手消息入列 → 仅当用户仍停留在底部时跟随(瞬时, 避免 smooth 动画堆积)。
      scrollToBottom('auto');
    }
    prevMsgCountRef.current = count;
    prevConvIdRef.current = currentConvId;
  }, [messages.length, loading, currentConvId, streamSig]);

  // ── 长会话定位（右侧提问节点导航）────────────────────────────────
  // 节点只有已渲染的消息正文可用：不请求接口、不调模型，纯前端从会话消息里取。
  // 锚点用 ref 表而不是 DOM id（同一时刻只挂一个 Chat，但 ref 表跟着消息数组走，
  // 会话切换/清空后不会残留指向已卸载节点的悬空引用）。
  const msgRefs = useRef<Record<number, HTMLDivElement | null>>({});
  const getMsgAnchor = useCallback(
    (idx: number) => msgRefs.current[idx] ?? null, []);
  /**
   * 往前翻一页更早的消息，并补偿滞后的滚动位置。
   *
   * 不补偿的话，prepend 会把原本在顶部的内容往下顶，用户看着像“翻不动”；
   * 贴底跟随的判定也要跟着重置，否则刚拉到的旧消息会被
   * 当成“新内容”又把页面弹回底部。
   */
  const onLoadEarlierMessages = useCallback(async () => {
    const viewport = getScrollViewport();
    const prevHeight = viewport?.scrollHeight ?? 0;
    await loadEarlierMessages();
    requestAnimationFrame(() => {
      const box = getScrollViewport();
      if (!box) return;
      const delta = box.scrollHeight - prevHeight;
      if (delta > 0) box.scrollTop += delta;
      setStick(false);
    });
  }, [getScrollViewport, loadEarlierMessages, setStick]);
  const questionTurns: TurnNavItem[] = useMemo(() => messages
    .map((m, idx) => ({ idx, m }))
    .filter(({ m }) => m.role === 'user')
    .map(({ idx, m }) => {
      const text = String(m.content || '').replace(/\s+/g, ' ').trim();
      // 只带附件的提问不能显示成空白节点（点了不知道跳到哪一问）
      const atts = (m.attachments || []).map(a => a.filename).filter(Boolean);
      return {
        index: idx,
        text: text || (atts.length ? t('page.turnNavAttachments', { files: atts.join(t('page.listSeparator')) }) : t('page.turnNavNoText')),
      };
    }), [messages, t]);

  // 摘掉检索片段用的 stripSlashToken 与 slashQueryOf 同在 SlashCommandMenu（同一触发符集，不两处各写一份）
  const pickSlashItem = (item: SlashItem) => {
    const el = inputRef.current;
    const caret = el?.selectionStart ?? input.length;
    const rest = stripSlashToken(input, caret).replace(/^\s+/, '');
    // 选中是否真落定：超上限被拒的那次不该计入使用度（否则「常用」会被没生效的点刷出来）
    let applied = true;
    if (item.kind === 'task') {
      // 定时任务：复用它的分析问题作为本轮提问起点，用户可继续补充信息
      setInput(`${item.question}${rest ? ` ${rest}` : ''}`);
    } else if (item.kind === 'scene') {
      // 候选没带可用标识 = 服务端契约对不上：显式拒，不能把一个 undefined 挂上 chip
      // 再当“已选中”发出去（选了等于没选，比报错更难查）。
      if (!item.scene) {
        toast.error(t('page.sceneMissingId', { label: item.label }));
        applied = false;
        setSlashQuery(null);
        return;
      }
      // 场景：选中即本轮强制按它的查询方案做（服务端 paths_by_ids，不看触发词）。
      // 上限与技能同口径：多份方案同时注入会相互干扰，选了等于没选就先把话讲清。
      if (!pickedScenes.includes(item.scene)) {
        if (pickedScenes.length >= MAX_PINNED_SCENES) {
          toast.error(t('page.sceneLimit', { max: MAX_PINNED_SCENES }));
          applied = false;
        } else {
          setPickedScenes(prev => [...prev, item.scene]);
        }
      }
      setInput(rest);
    } else if (item.kind === 'agent') {
      if (!item.agent) {
        toast.error(t('page.agentMissingKey', { label: item.label }));
        applied = false;
        setSlashQuery(null);
        return;
      }
      if (!pickedAgents.includes(item.agent)) {
        if (pickedAgents.length >= MAX_PINNED_AGENTS) {
          toast.error(t('page.agentLimit', { max: MAX_PINNED_AGENTS }));
          applied = false;
        } else {
          setPickedAgents(prev => [...prev, item.agent]);
        }
      }
      setInput(rest);
    } else if (item.kind === 'skill') {
      if (!pickedSkills.includes(item.name)) {
        if (pickedSkills.length >= MAX_PINNED_SKILLS) {
          toast.error(t('page.skillLimit', { max: MAX_PINNED_SKILLS }));
          applied = false;
        } else {
          setPickedSkills(prev => [...prev, item.name]);
        }
      }
      setInput(rest);
    } else {
      // kind=action 的指令（如清空当前会话）是客户端会话动作：就地弹确认执行，
      // 不挂成本轮指令也不进请求体（服务端对 action 类上送会 400 拒，那是契约错配）。
      if (item.action) {
        if (item.action === 'clear_conversation') {
          if (messages.length === 0) toast.info(t('page.alreadyEmpty'));
          else setClearConfirm(true);
        }
        // 确认前不算“落定”，不写入最近使用（否则取消的操会把「常用」刷出来）
        applied = false;
        setInput(rest);
      } else {
        setPickedCommand(item.command);
        setInput(rest);
      }
    }
    if (applied) recordSlashUsage(item.id);
    setSlashQuery(null);
    requestAnimationFrame(() => inputRef.current?.focus());
  };

  // `@` 选中一个文件：摘掉 `@xxx` 片段，把引用凭据挂成 chip（正文不留文件名——
  // 文件名不是引用凭据，重名/改名都会引错，凭据随请求体上送由服务端按 ref 取内容）。
  const pickCloudFile = (item: CloudFileItem) => {
    const el = inputRef.current;
    const caret = el?.selectionStart ?? input.length;
    setInput(stripMentionToken(input, caret).replace(/^\s+/, ''));
    if (pendingAtts.length + cloudRefs.length >= ATTACH_MAX_FILES) {
      // 与服务端同口径（上传附件与 @ 引用合计计入单轮上限），超了当场说，不发出去再被拒
      toast.error(t('page.fileLimit', { max: ATTACH_MAX_FILES }));
    } else if (!cloudRefs.some(c => c.source === item.source && c.ref === item.ref)) {
      setCloudRefs(prev => [...prev, item]);
    }
    setMentionQuery(null);
    requestAnimationFrame(() => inputRef.current?.focus());
  };

  // Studio `@` 面板的高亮移动：阶段 1 在可用类型间走，阶段 2 在命中项间走
  const moveStudioRow = (delta: number) => {
    if (!studioQuery?.kind) {
      if (!studioKindRows.length) return;
      const pos = Math.max(0, studioKindRows.indexOf(studioRow));
      setStudioRow(studioKindRows[(pos + delta + studioKindRows.length) % studioKindRows.length]);
      return;
    }
    if (!studioItems.length) return;
    setStudioRow(r => (r + delta + studioItems.length) % studioItems.length);
  };

  // 阶段 1 选定类型：把输入片段改写成 `@<类型> `，光标落在其后等用户打关键字
  const pickStudioKind = (k: StudioTargetKind) => {
    const el = inputRef.current;
    const caret = el?.selectionStart ?? input.length;
    const [next, pos] = applyStudioKind(input, caret, k.kind);
    setInput(next);
    setStudioItems([]); setStudioTotal(0); setStudioTruncated(false); setStudioNotes([]); setStudioError('');
    // 输入框是被程序改写的，不会再触发 onChange → 面板状态必须在这里同步重算
    setStudioQuery(studioQueryOf(next, pos));
    requestAnimationFrame(() => {
      const node = inputRef.current;
      if (!node) return;
      node.focus();
      node.setSelectionRange?.(pos, pos);
    });
  };

  // 阶段 2 选定条目：摘掉 `@类型 关键字` 片段，目标挂成 chip（凭据随请求体上送，正文不留名字）
  const pickStudioItem = (item: StudioTargetItem) => {
    const kind = studioQuery?.kind || '';
    const el = inputRef.current;
    const caret = el?.selectionStart ?? input.length;
    setInput(stripStudioToken(input, caret).replace(/^\s+/, ''));
    if (kind && !studioTargets.some(t => t.kind === kind && String(t.id) === String(item.id))) {
      if (studioTargets.length >= MAX_STUDIO_TARGETS) {
        toast.error(t('page.studioTargetLimit', { max: MAX_STUDIO_TARGETS }));
      } else {
        setStudioTargets(prev => [...prev, { kind, id: item.id, name: item.name }]);
      }
    }
    setStudioQuery(null);
    requestAnimationFrame(() => inputRef.current?.focus());
  };

  const handleSlashInputChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const v = e.target.value;
    const caret = e.target.selectionStart ?? v.length;
    setInput(v);
    // 检索词变了就重算清单，高亮由 useSlashMenu 归回首条
    if (studioMode) {
      // Studio：`@` 是目标资源两段式（不再引用文件）；`/` 是能力面板
      const sq = studioQueryOf(v, caret);
      setStudioQuery(sq);
      setMentionQuery(null);
      setSlashQuery(sq !== null ? null : slashQueryOf(v, caret));
      return;
    }
    const mq = mentionQueryOf(v, caret);
    setMentionQuery(mq);
    // 两个面板不同时开：`@` 片段命中时不再顶出 `/` 面板
    setSlashQuery(mq !== null ? null : slashQueryOf(v, caret));
    setStudioQuery(null);
  };

  const handleSlashInputKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (studioOpen) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        moveStudioRow(e.key === 'ArrowDown' ? 1 : -1);
        return;
      }
      if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
        e.preventDefault();
        // 阶段 1 选类型、阶段 2 选条目；没有可选项时只收面板（不把半截 `@类型 关键字` 当问题发出去）
        if (!studioQuery?.kind) {
          const k = studioKindList[studioRow];
          if (k?.available) pickStudioKind(k); else setStudioQuery(null);
        } else {
          const item = studioItems[studioRow];
          if (item) pickStudioItem(item); else setStudioQuery(null);
        }
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        // 与 `/` 面板同口径：关面板 + 摘掉正在输入的片段（只关面板的话残留的 @ 会把面板顶回来）
        const el = inputRef.current;
        const caret = el?.selectionStart ?? input.length;
        const stripped = stripStudioToken(input, caret);
        if (stripped !== input) setInput(stripped);
        setStudioQuery(null);
        return;
      }
    }
    if (slashOpen) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        slashMenu.moveRow(e.key === 'ArrowDown' ? 1 : -1);
        return;
      }
      // ←→ 切类别：面板开着时光标的左右移动被接管（要改 `/` 前的正文先按 Esc 收起）。
      // 只有一栏时不接管，避免按方向键却什么都没发生的哑键。
      if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && slashMenu.groups.length > 1) {
        e.preventDefault();
        slashMenu.moveTab(e.key === 'ArrowRight' ? 1 : -1);
        return;
      }
      if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
        const item = slashMenu.current();
        if (item) { e.preventDefault(); pickSlashItem(item); return; }
        // 菜单开着却没候选：Enter 先把面板收起，不把半截过滤串（如 `/技能 数`）当问题发出去；
        // 确实想发以 / 开头的正文，再按一次 Enter 即可。
        e.preventDefault();
        setSlashQuery(null);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        // 退出「/」选择：关面板 + 摘掉正在检索的 `/xxx` 片段。只关面板不摘片段的话，
        // 残留的 `/` 会在下一个字符又把面板顶回来，用户看到的是“Esc 按了没反应”。
        const el = inputRef.current;
        const caret = el?.selectionStart ?? input.length;
        const stripped = stripSlashToken(input, caret);
        if (stripped !== input) setInput(stripped);
        setSlashQuery(null);
        return;
      }
    }
    if (mentionOpen) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        mentionMenu.moveRow(e.key === 'ArrowDown' ? 1 : -1);
        return;
      }
      if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && mentionMenu.enabled.length > 1) {
        e.preventDefault();
        mentionMenu.moveTab(e.key === 'ArrowRight' ? 1 : -1);
        return;
      }
      if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
        const item = mentionMenu.current();
        if (item) { e.preventDefault(); pickCloudFile(item); return; }
        // 无候选时 Enter 先收面板：正文里写邮箱（a@b.com）不该被当成引用检索拦下发送
        e.preventDefault();
        setMentionQuery(null);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        const el = inputRef.current;
        const caret = el?.selectionStart ?? input.length;
        const stripped = stripMentionToken(input, caret);
        if (stripped !== input) setInput(stripped);
        setMentionQuery(null);
        return;
      }
    }
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); handleSend(); }
  };

  const handleSend = () => {
    const carried = handoff?.text.trim() || '';
    if ((!input.trim() && pendingAtts.length === 0 && cloudRefs.length === 0 && !carried) || loading) return;
    // 用户已经在框里自己发了 → 首页带入的待发句不再自动补发（否则本轮结束后凭空多出一问）
    if (pendingAsk && !pendingAsk.sent) setPendingAsk(null);

    const attachments = pendingAtts.length > 0 ? pendingAtts : undefined;
    const typed = input.trim()
      || (cloudRefs.length
        ? t('page.analyzeRefsQuestion', { files: cloudRefs.map(c => c.filename).join(t('page.listSeparator')) })
        : (pendingAtts.length ? t('page.analyzeAttachmentsQuestion') : ''));
    // 带入内容与本轮要求拼成同一个问题：换行必须保留（图表围栏靠换行识别）
    const questionText = [carried, typed].filter(Boolean).join('\n\n');

    // 未选技能/场景/指令/引用文件时不传第四个参数（保持与旧调用形同，也不往请求体里塞空字段）
    const opts: NonNullable<Parameters<typeof sendMessage>[3]> = {
      ...(pickedSkills.length ? { skills: pickedSkills } : {}),
      ...(pickedScenes.length ? { scenes: pickedScenes } : {}),
      ...(pickedAgents.length ? { agents: pickedAgents } : {}),
      ...(pickedCommand ? { command: pickedCommand } : {}),
      ...(cloudRefs.length ? { cloudFiles: cloudRefs } : {}),
      ...(studioTargets.length ? { studioTargets } : {}),
    };
    if (Object.keys(opts).length) {
      sendMessage(questionText, undefined, attachments, opts);
    } else {
      sendMessage(questionText, undefined, attachments);
    }

    setInput('');
    setPendingAtts([]);
    setPickedSkills([]);
    // 带入内容随本轮发出去了：带入块一并收掉（不留在卡片上指向已发送的旧文本）
    setHandoff(null);
    setPickedScenes([]);
    setPickedAgents([]);
    setPickedCommand('');
    setSlashQuery(null);
    setCloudRefs([]);
    setMentionQuery(null);
    setStudioTargets([]);
    setStudioQuery(null);
  };

  // 点踩后的提单区：类别必选、内容必填（否则审核人无法行动，也会让垃圾反馈占待办位）；
  // 期望业务名可选（缺指标/缺维度时更精确），一律从字典清单选，不让人手输表名/字段名。
  const renderFeedbackPanel = (idx: number, fb?: string) => {
    const pickedReason = feedbackReason[idx] || '';
    const note = (expectedNoteInput[idx] || '').trim();
    const canSubmit = !!pickedReason && !!note;
    return (
    <>
        {showExpectedInput[idx] && (
          <div className="mt-2 w-full space-y-2 border border-border/60 rounded-md p-2 bg-muted/20">
            {fb && (
              <div className="text-[10px] text-muted-foreground">
                {t('page.feedback.resubmitHint')}
              </div>
            )}
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-xs text-muted-foreground shrink-0">{t('page.feedback.whatWrong')}</span>
              {DISSATISFACTION_REASONS.map(r => (
                <button key={r.key} type="button"
                  onClick={() => setFeedbackReason(prev => ({ ...prev, [idx]: r.key }))}
                  className={`h-6 px-2 rounded-md text-xs border transition-colors ${
                    feedbackReason[idx] === r.key
                      ? 'border-primary bg-primary/10 text-primary'
                      : 'border-border text-muted-foreground hover:bg-muted'}`}
                >{t(r.labelKey)}</button>
              ))}
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-xs text-muted-foreground shrink-0">{t('page.feedback.expectedRef')}</span>
              <Select
                value={feedbackRef[idx] || 'none'}
                onValueChange={(v) => setFeedbackRef(prev => ({ ...prev, [idx]: v === 'none' ? '' : v }))}
                disabled={refLoading && !refOptions.length}
              >
                <SelectTrigger className="w-[240px] h-7 text-xs">
                  <SelectValue placeholder={refLoading ? t('page.feedback.refLoading') : t('page.feedback.refPlaceholder')} />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">{t('page.feedback.refNone')}</SelectItem>
                  {refOptions.map(o => (
                    <SelectItem key={`${o.kind}:${o.name}`} value={o.name}>
                      {o.name}
                      <span className="ml-1 text-[10px] text-muted-foreground">({t(o.kind === 'kindMetric' ? 'page.feedback.kindMetric' : 'page.feedback.kindDimension')})</span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {refOptions.length === 0 && !refLoading && (
                <span className="text-[10px] text-amber-600">
                  {t('page.feedback.refEmpty')}
                </span>
              )}
            </div>
            <div className="space-y-1">
              <span className="text-xs text-muted-foreground">{t('page.feedback.noteLabel')}</span>
              <textarea
                rows={2}
                value={expectedNoteInput[idx] || ''}
                onChange={(e) => setExpectedNoteInput(prev => ({ ...prev, [idx]: e.target.value }))}
                placeholder={t('page.feedback.notePlaceholder')}
                className="w-full rounded-md border border-input bg-background px-2 py-1.5 text-xs resize-y focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
            </div>
            <div className="flex items-center gap-2">
              <span className="text-[10px] text-amber-600">
                {!pickedReason ? t('page.feedback.reasonRequired') : (!note ? t('page.feedback.noteRequired') : '')}
              </span>
              <div className="flex-1" />
              <Button size="sm" variant="default" className="h-7 text-xs"
                disabled={!canSubmit}
                onClick={() => handleFeedback(idx, false, {
                  reason: pickedReason, ref: feedbackRef[idx], note,
                })}>
                {fb ? t('page.feedback.resubmit') : t('common:action.submit')}
              </Button>
              {/* 取消 = 不提交，只收起面板（旧实现用空归因调接口，必被服务端 400）；
                  已反馈时取消修改、不动原反馈 */}
              <Button size="sm" variant="ghost" className="h-7 text-xs"
                onClick={() => setShowExpectedInput(prev => ({ ...prev, [idx]: false }))}>
                {t('common:action.cancel')}
              </Button>
            </div>
          </div>
        )}
    </>
    );
  };

  /**
   * 会话内「存为报告草稿」动作（消息操作行与交付文档卡共用一份）：
   * 入口可以有两处，流程只能有一份 —— 两处各写一套就会有一处漏跟 reportable 判定。
   */
  const reportSaveAction = (idx: number, msg: any) => (msg?.reportable === true ? {
    busy: savingReport !== null || loading,
    // 两段式第一段：先在会话里生成草稿（可反复改），侧栏里点「归档」才进报告中心
    label: msg.reportDraft ? t('messageActions.continueReportDraft') : t('messageActions.saveReportDraft'),
    onSave: () => { void createReportDraftFromTurn(idx, msg); },
  } : undefined);

  // ── 总结为分析场景 ────────────────────────────────────────────────
  // 草稿**不写库**：服务端跑一轮无工具的总结回合，只预填编辑器；
  // 存不存、可见范围选哪档，都由用户自己拍板（AI 不替用户把口径公开出去）。
  const [sceneBusyIdx, setSceneBusyIdx] = useState<number | null>(null);
  const [scenePrefill, setScenePrefill] = useState<ScenarioPrefill | null>(null);
  // 候选清单只在弹窗开着时拉：问数页每进一次都多打两个请求是无谓开销
  const sceneOptions = useScenarioFormOptions('user', scenePrefill !== null);

  const createSceneDraftFromTurn = async (idx: number, msg: any) => {
    if (!currentConvId) {
      toast.error(t('page.sceneNotPersisted'));
      return;
    }
    setSceneBusyIdx(idx);
    try {
      const draft = await createSceneDraft({
        conversation_id: currentConvId, message_index: idx, message_uuid: msg?.message_uuid || '',
      });
      setScenePrefill({
        origin: 'chat',
        title: draft.title, scenario: draft.scenario, content: draft.content,
        triggers: draft.triggers || [], subjects: draft.subjects || [],
        notes: draft.notes || [],
        subjectsAmbiguous: draft.subjects_ambiguous || [],
        subjectsDropped: draft.subjects_dropped || [],
      });
    } catch (e: any) {
      // 服务端给的是可解释原因（会话未落库 / 越权 / 模型没给出合规 JSON），必须原样告知
      toast.error(e?.response?.data?.detail || t('page.sceneDraftFailed'));
    } finally {
      setSceneBusyIdx(null);
    }
  };

  /**
   * 「总结为分析场景」入口：只要这一轮有答案就给。
   * 能不能总结由服务端判（它在服务端读这一轮的提问与回答），前端不预先猜。
   */
  const sceneAction = (idx: number, msg: any) => (answerMarkdownOf(msg).trim() ? {
    busy: sceneBusyIdx === idx || loading,
    onSave: () => { void createSceneDraftFromTurn(idx, msg); },
  } : undefined);

  /**
   * 消息操作行（参照千问）：一条回答只有**一行**操作，全部左靠，不分两端也不另起一行。
   *
   * 不是每轮都有的入口一律收进 `⋯`：存为报告要服务端判定本轮 reportable，
   * 转文档编辑要有正文；主行只留确定会出现的复制与赞踩。
   */
  const renderMessageActions = (idx: number, msg: any) => {
    const fb = msg.feedback || feedbackMap[idx];
    const answer = answerMarkdownOf(msg);
    const hasResultCard = !!msg.result && !msg.result.error;
    // 赞踩的可达范围沿用原口径：有结果卡，或 Agent 纯文本回复（无 SQL 卡、无报错）
    const giveFeedback = hasResultCard
      || (!!msg.reply && !msg.sql && !msg.error && msg.intent === 'agent');
    if (!answer.trim() && !giveFeedback && msg.reportable !== true) return null;
    return (
      <>
        <MessageActions
          markdown={answer}
          allowDoc
          doc={msg.doc}
          docBusy={docBusyIdx === idx}
          disabled={loading && idx === messages.length - 1}
          onCreateDoc={() => { void createDocFromMessage(idx, msg); }}
          onOpenDoc={() => setDocEditorIdx(idx)}
          report={reportSaveAction(idx, msg)}
          scene={sceneAction(idx, msg)}
          feedback={giveFeedback ? {
            value: fb,
            onUp: () => { void handleFeedback(idx, true); },
            onDown: () => {
              // 点踩必填归因：只开面板，不直接提交（直接提交必被服务端 400）。
              // 已反馈时“改判”也走这里，面板带上会话内上次填写的内容。
              setShowExpectedInput(prev => ({ ...prev, [idx]: true }));
              if (!refOptions.length && !refLoading) void loadRefOptions();
            },
            onWithdraw: fb ? () => { void handleWithdrawFeedback(idx); } : undefined,
          } : undefined}
        />
        {renderFeedbackPanel(idx, fb)}
      </>
    );
  };

  // 本地校验 + blob 预览,暂存待发附件;文件随消息以 multipart 上传,服务端落盘到会话工作区
  const addPendingFiles = (files: File[]): number => {
    const next = [...pendingAtts];
    for (const f of files) {
      if (next.length >= ATTACH_MAX_FILES) {
        toast.error(t('page.attachLimit', { max: ATTACH_MAX_FILES }));
        break;
      }
      const v = validateLocalAttachment(f);
      if ('error' in v) {
        toast.error(v.error);
        continue;
      }
      next.push({ file: f, filename: f.name, category: v.category, size: f.size, blobUrl: URL.createObjectURL(f) });
    }
    const added = next.length - pendingAtts.length;
    if (added > 0) setPendingAtts(next);
    return added;
  };

  const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files || []);
    e.target.value = '';
    if (files.length === 0) return;
    addPendingFiles(files);
  };

  // Ctrl+V 粘贴截图/文件 → 直接放入待发附件,随消息一起发给模型;纯文本粘贴走默认行为
  const handlePaste = (e: React.ClipboardEvent<HTMLInputElement>) => {
    const files = filesFromClipboard(e.clipboardData);
    if (files.length === 0) return;
    e.preventDefault();
    const added = addPendingFiles(files);
    if (added > 0) toast.success(t('page.attachAdded', { count: added }));
  };

  const removePendingAtt = (att: PendingAttachment) => {
    URL.revokeObjectURL(att.blobUrl);
    setPendingAtts(prev => prev.filter(a => a.blobUrl !== att.blobUrl));
  };

  // 图上下钻:点击图表元素 → 预填下钻问题到输入框(用户确认后发送)
  const handleDrill = (q: string) => {
    setInput(q);
    inputRef.current?.focus();
  };

  // 结果表保存到会话工作区(落盘 uploads/ 的 xlsx,可在文件面板查看/归档)
  const [savingResult, setSavingResult] = useState(false);
  const saveResultToWorkspace = async (result: any, n: number) => {
    if (!currentConvId || !result?.columns?.length) return;
    setSavingResult(true);
    try {
      const { data } = await client.post('/chat/session-file/table', {
        conversation_id: currentConvId,
        filename: t('page.resultFilename', { n }),
        columns: result.columns,
        rows: result.rows || [],
      });
      toast.success(t('page.savedToWorkspace', { filename: data.filename }));
      setFilesRefreshKey(k => k + 1);
    } catch (e: any) {
      toast.error(e?.response?.data?.detail || t('page.saveFailedRetry'));
    } finally {
      setSavingResult(false);
    }
  };

  // ── 存为报告（两段式）─────────────────────────────────────────
  // 第一段：服务端从该轮回答渲染**草稿初稿** → 挂在消息上随会话落库（只属于本会话、可反复改）。
  // 第二段：点「归档」才进报告中心（服务端读会话里那份草稿建报告，正文仍不信 body）。
  // 为什么不一步入报告中心：报告中心清单不过滤 publication_status，未定稿的东西会混进正式产物。
  const [savingReport, setSavingReport] = useState<number | null>(null);
  const [draftEditorIdx, setDraftEditorIdx] = useState<number | null>(null);

  const createReportDraftFromTurn = async (idx: number, msg: any) => {
    const existing = msg?.reportDraft as ChatReportDraft | undefined;
    if (existing) { setDraftEditorIdx(idx); return; }   // 一条回答只一份：再点就是继续编辑
    if (!currentConvId) {
      toast.error(t('page.reportNotPersisted'));
      return;
    }
    setSavingReport(idx);
    try {
      const draft = await createReportDraft({
        conversation_id: currentConvId, message_index: idx, message_uuid: msg?.message_uuid || '',
      });
      const ok = await saveMessageReportDraft(idx, {
        title: draft.title, markdown: draft.markdown,
        // 正文格式与产物名随草稿带走：HTML 报告产物的草稿不是 markdown，
        // 编辑器得按格式分流（当纯文本改会把整份报告改坏）
        format: draft.format, artifact: draft.artifact || null,
        created_at: draft.created_at, updated_at: draft.updated_at,
        revisions: 0, archived: null,
      });
      if (!ok) {
        toast.error(t('page.reportDraftWriteFailed'));
        return;
      }
      setDraftEditorIdx(idx);
      openSidePanel();
    } catch (e: any) {
      // 服务端给的是可解释原因（“该回合是问答不是分析结果”等），必须原样告知
      toast.error(e?.response?.data?.detail || t('page.reportDraftCreateFailed'));
    } finally {
      setSavingReport(null);
    }
  };

  const archiveReportDraft = async (idx: number) => {
    const msg: any = messages[idx];
    const draft = msg?.reportDraft as ChatReportDraft | undefined;
    if (!currentConvId || !draft) {
      toast.error(t('page.reportDraftNotFound'));
      return;
    }
    setSavingReport(idx);
    try {
      const res = await saveConversationAsReport({
        conversation_id: currentConvId, message_index: idx, message_uuid: msg?.message_uuid || '',
      });
      const archived = {
        report_id: res.report_id, title: res.title,
        archived_at: res.archived_at || new Date().toISOString().replace('T', ' ').slice(0, 19),
      };
      const ok = await saveMessageReportDraft(idx, { ...draft, archived });
      if (!ok) {
        // 报告已落库、会话里的归档标记没写回：如实说出来（服务端幂等，再点不会重复建）
        toast.warning(t('page.archiveMarkFailed', { title: res.title }));
        return;
      }
      toast.success(res.already_archived
        ? t('page.alreadyArchived', { title: res.title })
        : t('page.archivedToCenter', { title: res.title }), {
        // 独立问答页(/ask/)没有工作空间侧栏，只提示结果，不给跳转
        action: independent || !selectedWorkspaceId ? undefined
          : { label: t('sidePanel.goView'), onClick: () => navigate(`/ws/${selectedWorkspaceId}/reports`) },
      });
    } catch (e: any) {
      toast.error(e?.response?.data?.detail || t('page.archiveFailed'));
    } finally {
      setSavingReport(null);
    }
  };

  // ── 转文档编辑（参照千问）────────────────────────────────────
  // 文档正文随会话消息 JSON 落库（与会话同生命周期），不另建资产表；
  // 一条回答只有一份文档：重复点击是继续编辑，不是再建一份。
  const [docBusyIdx, setDocBusyIdx] = useState<number | null>(null);
  const [docEditorIdx, setDocEditorIdx] = useState<number | null>(null);
  const createDocFromMessage = async (idx: number, msg: any) => {
    if (msg?.doc) { setDocEditorIdx(idx); return; }
    if (!currentConvId) {
      toast.error(t('page.docNotPersisted'));
      return;
    }
    if (!answerMarkdownOf(msg).trim()) {
      toast.info(t('page.docNoBody'));
      return;
    }
    setDocBusyIdx(idx);
    try {
      const now = new Date().toISOString();
      // html 留空：打开面板时由与气泡同一渲染器把 markdown 初稿化并落一次库
      const ok = await saveMessageDoc(idx, {
        title: '', html: '', created_at: now, updated_at: now, revisions: 0,
      });
      if (!ok) {
        toast.error(t('page.docCreateFailed'));
        return;
      }
      setDocEditorIdx(idx);
    } finally {
      setDocBusyIdx(null);
    }
  };

  // ── 会话历史批量管理 ──────────────────────────────────────────
  const exitBatch = () => { setBatchMode(false); setSelectedIds([]); setBatchConfirm(false); };
  const toggleConvSelect = (id: number) => setSelectedIds(prev => {
    if (prev.includes(id)) return prev.filter(x => x !== id);
    if (prev.length >= MAX_BATCH_DELETE) {
      toast.error(t('page.batchLimit', { max: MAX_BATCH_DELETE }));
      return prev;
    }
    return [...prev, id];
  });
  const allSelected = conversations.length > 0 && conversations.every(c => selectedIds.includes(c.id));
  const toggleSelectAll = () => {
    if (allSelected) { setSelectedIds([]); return; }
    const ids = conversations.map(c => c.id);
    if (ids.length > MAX_BATCH_DELETE) {
      setSelectedIds(ids.slice(0, MAX_BATCH_DELETE));
      toast.error(t('page.batchLimitSelected', { max: MAX_BATCH_DELETE }));
      return;
    }
    setSelectedIds(ids);
  };
  const pendingDelete = conversations.filter(c => selectedIds.includes(c.id));

  const runBatchDelete = async () => {
    const ids = [...selectedIds];
    if (!ids.length || batchDeleting) return;
    setBatchDeleting(true);
    try {
      const { deleted, failed } = await deleteConversations(ids);
      if (deleted.length) toast.success(t('page.batchDeleted', { count: deleted.length }));
      if (failed.length) {
        // 失败要点名到具体会话（用标题，不是裸 id）并说清原因：正在执行/清理未完/已不存在
        // 的下一步动作不同，把整批笼统说成“部分失败”等于没告知。
        const detail = failed.slice(0, 3)
          .map(f => t('page.batchFailedItem', { title: f.title || t('page.untitledConversation'), reason: f.reason })).join(t('page.itemSeparator'));
        toast.error(t('page.batchFailedSummary', { count: failed.length, detail, more: failed.length > 3 ? t('page.etc') : '' }));
      }
      // 失败的保持勾选便于重试，成功的从勾选里移除；不静默退出批量态
      setSelectedIds(failed.map(f => f.id));
      if (!failed.length) setBatchMode(false);
      void loadConversations();
    } finally {
      setBatchDeleting(false);
      setBatchConfirm(false);
    }
  };

  /** 删除一轮问答（提问 + 其回答）；结果以 store/saveMessages 的返回为准，不发假成功提示 */
  const handleDeleteTurn = async () => {
    if (deleteTurnIdx === null) return;
    const ok = await deleteTurn(deleteTurnIdx);
    if (ok) toast.success(t('page.turnDeleted'));
    setDeleteTurnIdx(null);
  };

  /** 「/ 清空当前会话」：clear() 自己报失败原因，成功才给确认文案 */
  const handleClearConversation = async () => {
    setClearConfirm(false);
    if (await clear()) toast.success(t('page.cleared'));
  };

  // 输入卡片（参考千问起始页）：不横贯全屏，而是收窄居中（与消息列同量级）；
  // 附件/会话文件/发送都收进卡片底行，卡片自身是唯一边框（focus 时高亮）。
  // 新对话空态下这张卡片跟着欢迎语一起居中，有消息后落回底部。
  // 当前会话归属的 AS-BOT（模式切换器 / 助手名 / 模型候选都读这一个，不各取 asBots[0]）。
  const currentAsBot = useMemo(
    () => asBots.find(w => w.as_bot_key === selectedAsBotKey) || null,
    [asBots, selectedAsBotKey],
  );

  // Studio 等额外授权模式整页换成 Studio 外壳（IDEA 式厚重感，不只是顶栏一条色带）：
  // 临时覆盖表面主题，**不改用户保存的主题**；切回 Query 或离开本页即恢复。覆盖收在
  // themeStore 唯一入口（见 setThemeOverride），布局重挂 / 用户在顶栏切主题都不会把它冲掉。
  useEffect(() => {
    setThemeOverride(studioMode ? 'studio' : null);
    return () => setThemeOverride(null);
  }, [studioMode]);

  // 模式共享给最左侧导航（WorkspaceLayout 按模式换一整套侧栏）。判定仍只在这里做，
  // 导航只读不重算 —— 两处各算一遍必然漂移。
  const setChatMode = useChatModeStore(s => s.setMode);
  useEffect(() => {
    const nextKey = studioMode ? (selectedAsBotKey || '') : '';
    const prev = useChatModeStore.getState();
    // 作用域没变就不动（挂载时也一样）：否则会多打一次列表请求。
    if (prev.studioMode === studioMode && prev.asBotKey === nextKey) return;
    setChatMode(studioMode, nextKey);
    // 模式换了 → 会话历史作用域跟着换（Studio 只列当前 AS-BOT 的会话，问数列其余的）。
    // 先清空旧清单：不等新清单回来，列表里不留上一模式的会话。
    if (useChatStore.getState().selectedWorkspaceId) {
      useChatStore.setState({ conversations: [], convTotal: 0, convHasMore: false, convNextOffset: 0 });
      void loadConversations();
    }
  }, [studioMode, selectedAsBotKey, setChatMode, loadConversations]);
  // 离开 Chat 页就退回问数模式：否则在别的页（如看板）侧栏会停在 Studio 那套。
  // 依赖只有稳定的 action，所以只在卸载时跑；不放在上面的 effect 里，否则换 AS-BOT
  // 时 cleanup 会先把模式打回 false 再设回去，侧栏闪一下。
  useEffect(() => () => { setChatMode(false, ''); }, [setChatMode]);

  const assistantName = currentAsBot?.display_name || currentAsBot?.name || t('page.defaultAssistantName');
  const urlWsNum = Number(urlWorkspaceId);
  const pendingAskStage = pendingAsk?.sent
    ? t('page.stageSending')
    : loading
      ? t('page.stageQueued')
      : (urlWsNum && selectedWorkspaceId !== urlWsNum)
        ? t('page.stageSwitchingWs')
        : (!sitesLoaded || !asBotsLoaded)
          ? t('page.stagePreparing')
          : t('page.stageSending');
  // hasTurnUI / pendingQuestion 已上移到贴底 hook 附近（它同时是监听的 rebindKey）
  // 消息列与输入卡片共用**同一根内容列**：用户气泡、AI 回复卡、输入卡片三者右边缘对齐。
  // 宽度口径 = **可用宽度的 75%**（按百分比而不是像素上限）：像素上限在窄窗口（常见
  // 1280~1440 CSS px）等于没约束，看上去“改了等于没改”。再叠一个像素上限，
  // 防止超宽屏把正文拉成一行几百字。
  // 侧栏**真的在页面上渲染**的口径（唯一裁决点）：展开偏好 + 有东西可看。
  // 问数下新会话空态没有产物也没有知识可摘，侧栏不渲染；Studio 是开发态，空态也把面板摊开
  // （用户拍板：Studio 产物面板默认打开），所以空态放宽只对 studioMode 生效。
  // 正文列放开全宽的前提是“右侧那段留白已被侧栏接管”——直接用 sidePanelOpen 判宽度就会出现
  // “点一下文件夹，欢迎页/输入卡片被拉满屏、侧栏却没出现”。
  // 宽度、侧栏渲染、入口按钮三处一律读这一个标志，不得各写各的条件。
  const sidePanelShown = sidePanelOpen && (messages.length > 0 || studioMode);
  const CHAT_COLUMN_W = sidePanelShown
    ? 'w-full min-w-0 max-w-[1400px]'   // 右侧那段留白已被侧栏接管，正文列再守 75% 就是双重留白
    : 'w-[90%] min-w-0 max-w-[1400px]';
  // 锚位按版式分流（用户拍板）：
  // - **会话中**：靠左（ml-0 mr-auto），右侧那 25% 整块留给后续功能（会话产物展示等）；
  //   居中会把这块留白劈成两半，等于两边都放不下东西。
  // - **新会话空态**：居中（mx-auto）——还没有产物，不需要右侧留白，跟着欢迎语走居中版式。
  // focusMode 不参与判定：全屏只是窗口变宽，“会话中要留右侧空白”照样成立。
  const chatAnchor = hasTurnUI ? 'ml-0 mr-auto' : 'mx-auto';
  const CHAT_COLUMN = `${chatAnchor} ${CHAT_COLUMN_W}`;
  // 出现效果（卡片入场）走唯一解析口 useMotion：Chat 面 = 「个人偏好 > 系统默认」（不传 board）。
  // 默认档 mp_default 产出的 class 与改造前的 animate-stage-in 同时长同曲线同位移（观感零变化），
  // 用户调过时长/错峰才换 CSS 变量 —— globals.css 不写死数值，改字模即时生效。
  const { motion, cssVars: motionCss } = useMotion();
  const CHAT_ENTER = enterClass(motion.enter);
  const chatComposer = (
    <div className="w-full min-w-0">
      {/* 排队/重试提示：挂在卡片上方（与 `/` 面板同一锚位），不遮住正在输入的正文 */}
      <CapacityNotice
        state={capacity}
        onCancel={loading || capacity.phase === 'queued' || capacity.phase === 'retrying' ? cancelMessage : undefined}
        onRetry={retryTurn}
        onSwitchModel={openModelPicker}
      />
      <div className={`relative rounded-2xl border bg-card shadow-sm transition-colors focus-within:ring-2 ${
        studioMode
          ? 'border-amber-500/40 focus-within:border-amber-500 focus-within:ring-amber-500/15'
          : 'border-border/70 focus-within:border-primary/50 focus-within:ring-primary/10'
      }`}>
        {/* 从问数带过来的内容：可编辑块（换行必须保留 —— 图表围栏靠换行识别，单行输入框会把它压扁），
            并给出可见的条数/图表数、截断说明与「移除」出口（不静默带着走）。 */}
        {handoff && (
          <div className="mx-3 mt-2 rounded-lg border border-amber-500/40 bg-amber-500/5 px-3 py-2 text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium">
                {t('page.handoff.carried', { turns: handoff.draft.turns.length, charts: handoff.draft.chartCount })}
              </span>
              <button
                type="button"
                className="underline underline-offset-2 text-muted-foreground hover:text-destructive"
                onClick={removeHandoff}
              >
                {t('page.handoff.remove')}
              </button>
            </div>
            {(handoff.draft.droppedTurns > 0 || handoff.draft.truncatedAnswers > 0 || handoff.draft.truncatedCharts > 0) && (
              <p className="mt-1 text-[11px] text-muted-foreground">
                {t('page.handoff.truncatedNote', {
                  dropped: handoff.draft.droppedTurns,
                  answers: handoff.draft.truncatedAnswers,
                  charts: handoff.draft.truncatedCharts,
                })}
              </p>
            )}
            <textarea
              value={handoff.text}
              onChange={e => setHandoff(prev => (prev ? { ...prev, text: e.target.value } : prev))}
              rows={8}
              aria-label={t('page.handoff.editorAria')}
              className="mt-2 w-full max-h-48 resize-y overflow-auto whitespace-pre-wrap break-words rounded bg-muted/50 p-2 font-mono text-[11px] leading-relaxed"
            />
          </div>
        )}

        {/* Pending attachments preview bar */}
        {pendingAtts.length > 0 && (
          <div className="flex items-center gap-2 px-3 pt-3 flex-wrap">
            {pendingAtts.map(att => (
              <div key={att.blobUrl} className="flex items-center gap-1.5 border rounded-lg px-2 py-1 bg-muted/50">
                {att.category === 'image' ? (
                  <img src={attUrl(att)} alt={att.filename} className="h-9 w-9 object-cover rounded" />
                ) : att.category === 'model3d' ? (
                  <Box className="h-5 w-5 text-muted-foreground" />
                ) : (
                  <FileText className="h-5 w-5 text-muted-foreground" />
                )}
                <span className="text-xs max-w-[130px] truncate" title={att.filename}>{att.filename}</span>
                <Badge variant="secondary" className="text-[10px] px-1 py-0">{CATEGORY_LABEL_KEYS[att.category] ? t(CATEGORY_LABEL_KEYS[att.category]) : att.category}</Badge>
                <button
                  className="text-muted-foreground hover:text-destructive"
                  onClick={() => removePendingAtt(att)}
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>
        )}

        {/* 已 @ 引用的文件 chip：引用凭据挂在这里，正文不留文件名（重名/改名不会引错） */}
        {cloudRefs.length > 0 && (
          <div className="flex items-center gap-2 px-3 pt-3 flex-wrap">
            {cloudRefs.map(c => (
              <div key={`${c.source}:${c.ref}`} className="flex items-center gap-1.5 border rounded-lg px-2 py-1 bg-muted/50" title={c.filename}>
                {c.source === 'asset'
                  ? <Archive className="h-4 w-4 shrink-0 text-muted-foreground" />
                  : <FolderOpen className="h-4 w-4 shrink-0 text-muted-foreground" />}
                <span className="text-xs max-w-[150px] truncate">{c.name || c.filename}</span>
                <Badge variant="secondary" className="text-[10px] px-1 py-0">
                  {c.source === 'asset' ? t('cloudFiles.groupAsset') : t('cloudFiles.groupSession')}
                </Badge>
                <span className="text-[10px] text-muted-foreground">{formatSize(c.size)}</span>
                <button
                  className="text-muted-foreground hover:text-destructive"
                  title={t('page.unrefFile')}
                  onClick={() => setCloudRefs(prev => prev.filter(x => !(x.source === c.source && x.ref === c.ref)))}
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>
        )}

        {/* Studio `@` 选中的目标资源 chip：显示业务名与类型展示名（id 只放 title 供排查） */}
        {studioTargets.length > 0 && (
          <div className="flex items-center gap-1.5 px-3 pt-3 flex-wrap">
            {studioTargets.map(tg => (
              <Badge key={`${tg.kind}:${tg.id}`} variant="secondary" className="gap-1 pr-1 text-xs" title={String(tg.id)}>
                <Boxes className="h-3 w-3" />
                {studioKindLabels[tg.kind] || studioKinds.find(k => k.kind === tg.kind)?.label || tg.kind}：{tg.name}
                <button className="hover:text-destructive" title={t('page.removeStudioTargetTitle')}
                  onClick={() => setStudioTargets(prev => prev.filter(x => !(x.kind === tg.kind && String(x.id) === String(tg.id))))}>
                  <X className="h-3 w-3" />
                </button>
              </Badge>
            ))}
          </div>
        )}

        {/* 已选技能 / 场景 / 指令 chip：发送前就能看清本轮要用什么，不对着空输入框猜 */}
        {(pickedSkills.length > 0 || pickedScenes.length > 0 || pickedAgents.length > 0 || pickedCommand) && (
          <div className="flex items-center gap-1.5 px-3 pt-3 flex-wrap">
            {pickedScenes.map(id => (
              <Badge key={id} variant="secondary" className="gap-1 pr-1 text-xs">
                <Workflow className="h-3 w-3" />
                {slashOptions?.scenes?.find(s => s.key === id)?.name || t('page.sceneFallback')}
                <button className="hover:text-destructive" title={t('page.removeSceneTitle')}
                  onClick={() => setPickedScenes(prev => prev.filter(x => x !== id))}>
                  <X className="h-3 w-3" />
                </button>
              </Badge>
            ))}
            {pickedAgents.map(key => (
              <Badge key={key} variant="secondary" className="gap-1 pr-1 text-xs">
                <UsersRound className="h-3 w-3" />
                {slashOptions?.agents?.find(a => a.key === key)?.display_name || key}
                <button className="hover:text-destructive" title={t('page.removeAgentTitle')}
                  onClick={() => setPickedAgents(prev => prev.filter(x => x !== key))}>
                  <X className="h-3 w-3" />
                </button>
              </Badge>
            ))}
            {pickedSkills.map(name => (
              <Badge key={name} variant="secondary" className="gap-1 pr-1 text-xs">
                <Sparkles className="h-3 w-3" />
                {slashOptions?.skills.find(s => s.name === name)?.display_name || name}
                <button className="hover:text-destructive" title={t('page.removeSkillTitle')}
                  onClick={() => setPickedSkills(prev => prev.filter(x => x !== name))}>
                  <X className="h-3 w-3" />
                </button>
              </Badge>
            ))}
            {pickedCommand && (
              <Badge variant="secondary" className="gap-1 pr-1 text-xs">
                {pickedCommand.startsWith(CAPABILITY_KEY_PREFIX) ? <Wrench className="h-3 w-3" /> : <Terminal className="h-3 w-3" />}
                {/* 能力项的 label 在 capabilities 里（不在 commands）：只查 commands 会退化成裸 key */}
                {slashOptions?.commands.find(c => c.key === pickedCommand)?.label
                  || slashOptions?.capabilities?.find(c => c.key === pickedCommand)?.label
                  || pickedCommand}
                <button className="hover:text-destructive" title={t('page.removeCommandTitle')}
                  onClick={() => setPickedCommand('')}>
                  <X className="h-3 w-3" />
                </button>
              </Badge>
            )}
          </div>
        )}

        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="hidden"
          accept=".png,.jpg,.jpeg,.gif,.webp,.csv,.xlsx,.pdf,.md,.txt,.docx,.obj,.glb,.stl"
          onChange={handleFileSelect}
        />
        <div className="px-2 pt-1.5">
          <Input
            ref={inputRef}
            data-tour={TOUR.chatInput}
            value={input}
            onChange={handleSlashInputChange}
            onPaste={handlePaste}
            placeholder={stopping
              ? t('page.inputStopping')
              : studioMode
                ? t('page.inputPlaceholderExtra', { name: activeModeTab?.label || '' })
                : t('page.inputPlaceholder')}
            className="h-11 border-0 bg-transparent px-3 text-[15px] shadow-none focus-visible:ring-0 focus-visible:ring-offset-0"
            disabled={stopping}
            onKeyDown={handleSlashInputKeyDown}
          />
        </div>

        {/* 卡片底行：左侧工具、右侧上下文占用小徽标 + 发送（千问/Qoder 同构） */}
        <div className="flex items-center gap-1 px-2 pb-2">
          {/* 思考模式（自由度 ↔ 准确度三档）：下拉切换，一档一色（深色舱 + 霓虹描边 + 光晕）。
              选项与可用性都来自服务端同源清单；不可用档位置灰并标「不可用」，原因写在 title 里，
              不给“点了会被 403 拒”的假选项。口径说明只在 hover 时给，不占输入区。 */}
          {modeOptions.length > 0 && (
            <Popover open={modeMenuOpen} onOpenChange={setModeMenuOpen}>
              <PopoverTrigger asChild>
                <button
                  type="button"
                  aria-label={t('thinkMode.pickAria')}
                  aria-haspopup="listbox"
                  aria-expanded={modeMenuOpen}
                  disabled={loading}
                  title={selectedMode?.description || ''}
                  className={`flex h-8 shrink-0 items-center gap-1.5 rounded-full border px-2.5 text-xs transition-all duration-300 ${activeVisual.trigger} ${
                    modeFlash ? 'scale-105 ring-2 ring-white/25' : ''
                  }`}
                >
                  <ActiveIcon className={`h-3.5 w-3.5 shrink-0 ${activeVisual.iconColor}`} />
                  <span className="font-medium tracking-wide">
                    {thinkMode ? (selectedMode?.label || thinkMode) : t('thinkMode.none')}
                  </span>
                  <ChevronDown className={`h-3 w-3 opacity-70 transition-transform duration-200 ${modeMenuOpen ? 'rotate-180' : ''}`} />
                </button>
              </PopoverTrigger>
              <PopoverContent
                align="start"
                side="top"
                className="w-56 animate-pop-in border-border bg-popover p-1.5 text-popover-foreground shadow-lg"
              >
                <div role="listbox" aria-label={t('thinkMode.pickAria')} className="space-y-1">
                  {modeOptions.map(m => {
                    const unavailable = m.available === false;
                    const active = m.key === thinkMode;
                    const visual = modeVisual(m.key);
                    const Icon = visual.icon;
                    const tagKey = MODE_TAG_KEYS[m.key as keyof typeof MODE_TAG_KEYS];
                    return (
                      <button
                        key={m.key}
                        type="button"
                        role="option"
                        aria-selected={active}
                        disabled={unavailable}
                        title={unavailable ? t('thinkMode.unavailable', { reason: m.reason || '' }) : m.description}
                        onClick={() => switchMode(m.key)}
                        className={`flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-all duration-200 ${
                          active ? visual.itemActive : 'text-muted-foreground hover:bg-accent hover:text-foreground'
                        } ${unavailable ? 'cursor-not-allowed opacity-45' : ''}`}
                      >
                        <Icon className={`h-3.5 w-3.5 shrink-0 ${visual.iconColor}`} />
                        <span className="flex-1 text-xs font-medium">{m.label}</span>
                        {unavailable ? (
                          <span className="text-[10px] text-destructive">{t('thinkMode.unavailableShort')}</span>
                        ) : tagKey ? (
                          <span className="text-[10px] tracking-wider text-muted-foreground">{t(tagKey)}</span>
                        ) : null}
                        {active && <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${visual.dot}`} />}
                      </button>
                    );
                  })}
                </div>
              </PopoverContent>
            </Popover>
          )}
          {/* SOLO 档的 SQL 审批档位：与模式并排常驻（不进下拉），用户自选、随请求上送、落审计。
              只有带审批档位的模式才渲染 —— 严谨/探索 运行期硬禁 execute_sql，摆个没用的开关是空承诺。 */}
          {selectedModeApproval && (
            <div
              role="group"
              aria-label={t('thinkMode.approvalLabel')}
              className="flex h-8 shrink-0 items-center gap-0.5 rounded-full border border-border bg-muted/40 p-0.5"
            >
              <ShieldCheck className="ml-1.5 h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden />
              {(['auto', 'ask'] as const).map(level => {
                const on = sqlApproval === level;
                return (
                  <button
                    key={level}
                    type="button"
                    aria-pressed={on}
                    disabled={loading}
                    title={level === 'auto' ? t('thinkMode.approvalAutoHint') : t('thinkMode.approvalAskHint')}
                    onClick={() => setSqlApproval(level)}
                    className={`h-7 rounded-full px-2.5 text-xs transition-all duration-200 disabled:cursor-not-allowed ${
                      on ? 'bg-foreground text-background' : 'text-muted-foreground hover:text-foreground'
                    }`}
                  >
                    {level === 'auto' ? t('thinkMode.approvalAuto') : t('thinkMode.approvalAsk')}
                  </button>
                );
              })}
            </div>
          )}
          {modeOptions.length > 0 && thinkMode === '' && (
            <span className="shrink-0 text-xs text-muted-foreground" role="status">
              {t('thinkMode.fallbackNote')}
            </span>
          )}
          <Button variant="ghost" size="icon" className="h-9 w-9 shrink-0 rounded-full text-muted-foreground hover:text-foreground" disabled={loading}
            title={t('page.uploadTitle')}
            onClick={() => fileInputRef.current?.click()}>
            <Paperclip className="h-4 w-4" />
          </Button>
          <Button
            variant={sidePanelShown ? 'secondary' : 'ghost'}
            size="icon" className="h-9 w-9 shrink-0 rounded-full text-muted-foreground hover:text-foreground"
            aria-label={sidePanelShown ? t('page.sidePanelCollapse') : t('page.sidePanelExpand')}
            title={sidePanelShown
              ? t('page.sidePanelCollapseTitle')
              : (messages.length > 0 || studioMode)
                ? t('page.sidePanelExpandTitle')
                : t('page.sidePanelEmptyTitle')}
            // 问数空态没有产物/关键知识可摘，侧栏不渲染：与其给一颗点了只会把正文列拉宽、
            // 画面却什么都不发生的按钮，不如显式禁用并把原因写在 title 里。
            // Studio 空态照样渲染侧栏（产物面板默认打开），所以不禁用。
            disabled={messages.length === 0 && !studioMode}
            onClick={toggleSidePanel}>
            <FolderOpen className="h-4 w-4" />
          </Button>
          <span
            title={slashTriggerNote()}
            className="ml-1 hidden min-w-0 truncate text-xs text-muted-foreground/70 sm:block"
          >
            {studioMode
              ? t('slash.inputHintStudio', { slash: slashTriggerHint(), mention: studioTriggerHint() })
              : t('slash.inputHint', { slash: slashTriggerHint(), mention: mentionTriggerHint() })}
          </span>
          <span className="flex-1" />
          {/* 上下文占用：平时只是右下角一条微进度条（不展示百分比数字），数值/明细与手动压缩收在点击浮层里
              （输入卡片是打字焦点，通栏进度条会把它撑高并抢走视线） */}
          <ContextUsageChip
            usage={contextUsage}
            autoCompacting={contextCompacting}
            compacting={compacting}
            blocked={loading || stopping || !!contextUsage?.busy}
            blockedReason={loading || stopping
              ? t('page.compactBlockedBusy')
              : (contextUsage?.busy ? t('page.compactBlockedExec') : undefined)}
            onCompact={() => compactContext()}
          />
          {/* 运行中：发送位就地换成「停止」方块按钮（点一下即停），不再在旁边另挂一个 ✕停止 文字按钮；
              已点停止但后端尚未释放执行权时转圈并禁用（口径同 chatStore.stopping，此时再点没有意义）。
              配色不抄外部控件的黑底：走 Button 默认变体（bg-primary / text-primary-foreground），
              跟发送钮同一颗主题色，九套主题自动跟随；形状（圆→方）之外再叠主题色 halo，状态不只靠一个视觉线索。 */}
          {loading || stopping ? (
            <Button onClick={cancelMessage} size="icon" aria-label={t('page.stopAria')} title={stopping ? t('page.stoppingTitle') : t('page.stopTitle')}
              className="h-8 w-8 shrink-0 rounded-lg ring-1 ring-primary/35"
              disabled={stopping}>
              {stopping ? <Spinner className="h-4 w-4" /> : <Square className="h-3 w-3 fill-current" />}
            </Button>
          ) : (
            <Button onClick={handleSend} size="icon" aria-label={t('page.send')} title={t('page.send')}
              className="h-8 w-8 rounded-full shrink-0"
              disabled={!input.trim() && pendingAtts.length === 0 && cloudRefs.length === 0 && !handoff?.text.trim()}>
              <Send className="h-4 w-4" />
            </Button>
          )}
        </div>

        {/* `@` 文件引用面板：锚在卡片上方、与卡片同宽（与 `/` 面板同一套键位） */}
        {mentionOpen && (
          <CloudFileMenu
            groups={mentionMenu.groups}
            tab={mentionMenu.tab}
            activeIndex={mentionMenu.row}
            loading={mentionLoading}
            error={mentionError}
            query={mentionQuery || ''}
            onHover={mentionMenu.setRow}
            onTabChange={mentionMenu.gotoTab}
            onPick={pickCloudFile}
          />
        )}

        {/* Studio `@` 目标资源面板：先选类型、再按名称搜索（不展开全量清单） */}
        {studioOpen && (
          <StudioTargetMenu
            kind={studioQuery?.kind || ''}
            kinds={studioKindList}
            items={studioItems}
            total={studioTotal}
            truncated={studioTruncated}
            keyword={studioQuery?.keyword || ''}
            activeIndex={studioRow}
            loading={studioLoading}
            error={studioError}
            notes={studioNotes}
            onHover={setStudioRow}
            onPickKind={pickStudioKind}
            onPickItem={pickStudioItem}
          />
        )}

        {/* `/` 候选面板：锚在卡片上方、与卡片同宽 */}
        {slashOpen && (
          <SlashCommandMenu
            groups={slashMenu.groups}
            tab={slashMenu.tab}
            activeIndex={slashMenu.row}
            error={slashError}
            query={slashQuery || ''}
            sceneNote={(slashOptions?.scenes_hidden || 0) > 0
              ? t('page.scenesHiddenNote', { count: slashOptions?.scenes_hidden })
              : undefined}
            // 能力清单加载失败 / 因权限被裁掉的条数都要说出来（不静默少返）
            capabilityNote={slashOptions?.capabilities_error
              || ((slashOptions?.capabilities_hidden || 0) > 0
                ? t('page.capabilitiesHiddenNote', { count: slashOptions?.capabilities_hidden })
                : undefined)}
            onHover={slashMenu.setRow}
            onTabChange={slashMenu.gotoTab}
            onPick={pickSlashItem}
          />
        )}
      </div>
    </div>
  );

  if (urlWorkspaceId && Number(urlWorkspaceId) !== selectedWorkspaceId) return <div role="status" className="p-6">{t('page.stageSwitchingWs')}</div>;
  return (
    <div className={focusMode ? 'fixed inset-0 z-50 bg-background flex overflow-hidden' : 'relative flex h-full min-w-0 overflow-hidden'}>
      {conversationsOpen && <button className="absolute inset-0 z-20 bg-black/30 md:hidden" aria-label={t('page.closeConvListAria')} onClick={() => setConversationsOpen(false)} />}
      {/* 左侧会话列表在全屏（专注）模式下照样保留：切会话是高频动作，
          全屏要的是“不被外壳干扰”，不是把历史入口藏掉 */}
      {/* 折叠时只加 hidden、不卸载：会话列表的滚动监听与分页续载都绑在同一个 DOM 上 */}
      <div aria-label={t('page.convListAria')} data-tour={TOUR.chatSessions} className={`${conversationsOpen ? 'absolute inset-y-0 left-0 z-30 flex bg-background' : 'hidden'} ${convCollapsed ? 'md:hidden' : 'md:relative md:flex md:z-10'} w-[240px] flex-shrink-0 flex-col border-r md:bg-muted/30`}>
        <div className="flex items-center gap-2 p-3 border-b">
          <Button className="flex-1" size="sm" onClick={() => { startNewConversation(); setConversationsOpen(false); exitBatch(); }}>
            <Plus className="h-4 w-4 mr-2" />
            {t('page.newConversation')}
          </Button>
          <Button variant="ghost" size="icon" className="hidden h-8 w-8 shrink-0 md:inline-flex"
            aria-label={t('page.convCollapseAria')} title={t('page.convCollapseTitle')}
            onClick={() => { applyConvCollapsed(true); setConversationsOpen(false); }}>
            <PanelLeftClose className="h-4 w-4" />
          </Button>
          <Button variant={batchMode ? 'default' : 'outline'} size="icon" className="h-8 w-8 shrink-0"
            aria-pressed={batchMode}
            title={batchMode ? t('page.batchExit') : t('page.batchEnterTitle')}
            onClick={() => (batchMode ? exitBatch() : setBatchMode(true))}>
            <ListChecks className="h-4 w-4" />
          </Button>
        </div>
        {batchMode && (
          <div className="flex items-center gap-2 px-3 py-1.5 border-b bg-muted/20 text-xs">
            <label className="flex items-center gap-1.5 cursor-pointer select-none">
              <input type="checkbox" className="h-3.5 w-3.5 accent-primary"
                checked={allSelected} onChange={toggleSelectAll} disabled={!conversations.length}
                aria-label={t('page.selectAllAria')} />
              {t('common:action.selectAll')}
            </label>
            <span className="text-muted-foreground">{t('page.selectedCount', { selected: selectedIds.length, total: conversations.length })}</span>
          </div>
        )}
        <div className="relative flex-1 min-h-0">
        <ScrollArea ref={convListRef} className="h-full p-2">
          {conversationError && <p role="alert" className="p-2 text-xs text-destructive">{conversationError}<Button variant="link" size="sm" onClick={() => void loadConversations()}>{t('common:action.retry')}</Button></p>}
          {!conversationError && conversations.length === 0 && (
            <div className="text-center py-12 text-muted-foreground">{t('page.noConversations')}</div>
          )}
          {conversations.map(conv => (
            <div
              key={conv.id}
              className={`group flex items-center gap-2 px-3 py-2 rounded-md cursor-pointer mb-1 transition-colors min-w-0 ${
                batchMode
                  ? (selectedIds.includes(conv.id) ? 'bg-primary/10 text-primary' : 'hover:bg-muted')
                  : (currentConvId === conv.id ? 'bg-primary/10 text-primary' : 'hover:bg-muted')
              }`}
              onClick={() => {
                if (batchMode) { toggleConvSelect(conv.id); return; }
                if (renamingId !== conv.id) { void switchConversation(conv.id); setConversationsOpen(false); }
              }}
            >
              {batchMode ? (
                <input type="checkbox" className="h-3.5 w-3.5 accent-primary shrink-0"
                  checked={selectedIds.includes(conv.id)} onChange={() => toggleConvSelect(conv.id)}
                  onClick={(e) => e.stopPropagation()}
                  aria-label={t('page.selectConvAria', { title: conv.title || t('page.untitledConversation') })} />
              ) : (
                <MessageSquare className="h-4 w-4 shrink-0" />
              )}
              {renamingId === conv.id ? (
                <div className="flex items-center gap-1 flex-1 min-w-0">
                  <Input
                    value={renameValue}
                    onChange={(e) => setRenameValue(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        renameConversation(conv.id, renameValue.trim());
                        setRenamingId(null);
                      }
                      if (e.key === 'Escape') setRenamingId(null);
                    }}
                    onClick={(e) => e.stopPropagation()}
                    className="h-7 text-sm flex-1 min-w-0"
                    autoFocus
                  />
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 w-7 p-0 shrink-0"
                    onClick={(e) => {
                      e.stopPropagation();
                      renameConversation(conv.id, renameValue.trim());
                      setRenamingId(null);
                    }}
                  >
                    <Check className="h-3.5 w-3.5" />
                  </Button>
                </div>
              ) : (
                <div className="flex-1 min-w-0">
                  <div className="text-sm truncate">{conv.title}</div>
                  {/* 技能装载事实不进对话列表：一列会话都挂徽标会把清单变成“信息墙”，
                      且同一会话的细则要跟产物/知识一起看。它归右侧「会话侧栏 → 会话技能」。 */}
                  {/* 会话时间：清单按 updated_at 倒序，没时间就看不出“这段是什么时候聊的”。
                      列表只给时间本身（与排序口径同源，不加前缀字样），创建时刻放 title 供核对。 */}
                  <div
                    className="text-[11px] text-muted-foreground truncate"
                    title={t('page.convTimeTitle', {
                      created: formatDateTime(conv.created_at),
                      updated: formatDateTime(conv.updated_at),
                    })}
                  >
                    {formatDateTime(conv.updated_at)}
                  </div>
                </div>
              )}
              {!batchMode && renamingId !== conv.id && (
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="h-7 w-7 p-0 opacity-0 group-hover:opacity-100 transition-opacity shrink-0 relative z-20"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <MoreHorizontal className="h-4 w-4" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end" className="w-36">
                    <DropdownMenuItem
                      onClick={(e) => {
                        e.stopPropagation();
                        setRenamingId(conv.id);
                        setRenameValue(conv.title);
                      }}
                    >
                      <Pencil className="h-4 w-4 mr-2" />
                      {t('page.rename')}
                    </DropdownMenuItem>
                    <DropdownMenuItem
                      className="text-destructive focus:text-destructive"
                      onClick={(e) => {
                        e.stopPropagation();
                        deleteConversation(conv.id);
                      }}
                    >
                      <Trash className="h-4 w-4 mr-2" />
                      {t('common:action.delete')}
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              )}
            </div>
          ))}
          {/* 底部加载区：有下一页给按钮（无滚动条时也点得到），加载中转圈，到底了报实数 */}
          {convHasMore && (
            <div className="px-1 py-1">
              <Button variant="ghost" size="sm" className="h-7 w-full text-xs"
                disabled={loadingMoreConversations}
                onClick={() => void loadMoreConversations()}>
                {loadingMoreConversations
                  ? (<><Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" />{t('page.loadingMoreConversations')}</>)
                  : t('page.loadMoreConversations')}
              </Button>
            </div>
          )}
        </ScrollArea>
        {/* 到底计数沉在列表底边（不随会话一起滚动）：滚动时浮现，停手 1.5s 后隐去；
            静止时不占位也不挡点击（pointer-events-none），不盖住最后一条会话的删除入口 */}
        {!convHasMore && conversations.length > 0 && (
          <div
            aria-hidden={!convScrolling}
            className={`pointer-events-none absolute inset-x-0 bottom-0 z-10 bg-background/90 px-3 py-2 text-center text-xs text-muted-foreground backdrop-blur-sm transition-opacity duration-200 ${convScrolling ? 'opacity-100' : 'opacity-0'}`}
          >
            {t('page.convLoadedCount', { loaded: conversations.length, total: Math.max(convTotal, conversations.length) })}
          </div>
        )}
        </div>
        {batchMode && (
          <div className="flex items-center gap-2 p-2 border-t bg-background">
            <Button variant="outline" size="sm" className="h-8 text-xs" onClick={exitBatch} disabled={batchDeleting}>{t('common:action.cancel')}</Button>
            <Button variant="destructive" size="sm" className="h-8 text-xs ml-auto"
              disabled={!selectedIds.length || batchDeleting} onClick={() => setBatchConfirm(true)}>
              {batchDeleting ? <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" /> : <Trash className="h-3.5 w-3.5 mr-1" />}
              {selectedIds.length ? t('page.deleteSelected', { count: selectedIds.length }) : t('common:action.delete')}
            </Button>
          </div>
        )}
      </div>

      {/* Studio 系统能力清单：最左侧菜单点了某项能力后列在这里（只列条目）。
          与会话历史同层级、各自独立滚动；关掉即回到主区空态的「技能卡片」。 */}
      {studioMode && studioCapability && (
        <StudioCapabilityPanel
          capability={studioCapability}
          workspaceId={selectedWorkspaceId}
          asBotKey={selectedAsBotKey || ''}
          pickedKeys={[
            ...studioTargets.map(x => `${x.kind}:${x.id}`),
            ...pickedSkills.map(name => `skill:${name}`),
          ]}
          onPick={pickStudioPanelItem}
          onOpenDetail={openStudioDetail}
          onEdit={openStudioArticleEditor}
          refreshToken={studioPanelRefresh}
          onClose={() => setStudioCapability('')}
        />
      )}

      {/* 内容条目就地编辑：保存成功后刷新清单当前页（改动要立刻反映在面板上） */}
      {articleEditorOpen && (
        <ArticleEditor
          open={articleEditorOpen}
          slug={editingArticleSlug || undefined}
          onOpenChange={setArticleEditorOpen}
          onSaved={() => setStudioPanelRefresh(k => k + 1)}
        />
      )}

      {/* Main chat area */}
      <div className="min-w-0 flex-1 flex flex-col overflow-hidden">
        {/* 模式色带：仅额外授权模式（Studio 等）铺一条强调色，问数模式不渲染 ——
            顶栏 / 输入卡片 / 欢迎语同走 studioMode 口径，不得各写各的判定。 */}
        {studioMode && (
          <div aria-hidden className="h-0.5 w-full flex-shrink-0 bg-gradient-to-r from-amber-500 via-amber-400/60 to-transparent" />
        )}
        {/* Header */}
        <div className={`flex items-center justify-between gap-3 overflow-x-auto px-3 md:px-6 py-3 border-b flex-shrink-0 transition-colors duration-300 ${studioMode ? 'border-amber-500/30 bg-amber-500/[0.06]' : ''}`}>
          <div className="flex shrink-0 items-center gap-2">
            <Button className={convCollapsed ? '' : 'md:hidden'} variant="ghost" size="icon" aria-label={convCollapsed ? t('page.convExpandAria') : t('page.openConvListAria')} title={convCollapsed ? t('page.convExpandTitle') : undefined} onClick={() => { if (convCollapsed) applyConvCollapsed(false); setConversationsOpen(true); }}><MessageSquare className="h-4 w-4" /></Button>
            <Bot className="h-6 w-6 text-primary" />
            <h1 className="text-lg font-bold">{independent ? t('page.workspaceTitle') : t('menu:workspace.chat')}</h1>
            {/* 当前会话表面徽标：切换器已撤（与 `/` 快捷方式歧义），但"这个会话归谁"必须一眼可辨。 */}
            {activeModeTab && (
              <Badge
                variant="outline"
                data-chat-mode={activeModeTab.kind}
                title={activeModeTab.hint || undefined}
                className={`gap-1.5 px-2 py-0.5 text-xs font-medium ${
                  studioMode
                    ? 'border-amber-500/50 bg-amber-500/10 text-amber-400'
                    : 'border-primary/30 bg-primary/5 text-primary'
                }`}
              >
                {studioMode ? <Wrench className="h-3 w-3" /> : <Search className="h-3 w-3" />}
                {activeModeTab.label}
                <span className="hidden lg:inline text-[11px] opacity-80">
                  · {t(studioMode ? 'page.modeExtraHint' : 'page.modeQueryHint')}
                </span>
              </Badge>
            )}
          </div>
          <div ref={modelPickerRef} className="flex items-center gap-2" data-tour={TOUR.chatModel}>
            {/* Studio 会话表面入口：有顶栏槽位就 portal 过去（与版本公告并排），
                没有槽位（独立外壳 / 测试环境）就原位渲染，不能因为换壳就把入口弄丢。 */}
            {studioEntry && !headerSlot && (
              <StudioSurfaceEntry
                entry={studioEntry}
                active={studioMode}
                onSwitch={toggleStudioSurface}
              />
            )}
            {/* 模型选择器:
                - AS-BOT 清单未拉取完成前**什么都不渲染**：旧写法把「还没加载」当成「确实没配
                  AS-BOT」，先走执行层兜底分支弹出选择框，清单回来又因只 1 个模型而返回 null
                  → 先弹后失（闪烁）。「只有一个模型」本来就不需要选择框，应一上来就不出现。
                - 有 AS-BOT 时: 候选 = **当前选中** AS-BOT 的可用模型; >1 才展示
                  (=1 自动选中 / 留空用执行层默认)
                - 无 AS-BOT 时: 回退执行层模型候选(原行为) */}
            {asBotsLoaded && (() => {
              const asBot = currentAsBot || (asBots.length > 0 ? asBots[0] : null);
              if (asBots.length > 0 && asBot) {
                const wm = asBot.models || [];
                if (wm.length <= 1) return null;
                const cur = selectedModelRef && wm.includes(selectedModelRef) ? selectedModelRef : wm[0];
                return (
                  <Select key={`asBot-model-${asBot.as_bot_key}`} value={cur} onValueChange={(v) => setSelectedModelRef(v)}>
                    <SelectTrigger className="w-[200px] h-8" title={t('page.asBotModelsTitle', { name: asBot.display_name || asBot.name })}>
                      <Cpu className="h-3.5 w-3.5 mr-1.5" />
                      <SelectValue placeholder={t('page.selectModel')} />
                    </SelectTrigger>
                    <SelectContent>
                      {wm.map((ref) => (<SelectItem key={ref} value={ref}>{ref}</SelectItem>))}
                    </SelectContent>
                  </Select>
                );
              }
              // 无 AS-BOT 配置: 回退执行层模型选择
              return (
                <Select
                  key={`exec-model-${selectedWorkspaceId}`}
                  value={selectedModelRef || 'default'}
                  onValueChange={(v) => setSelectedModelRef(v === 'default' ? null : v)}
                >
                  <SelectTrigger className="w-[220px] h-8" title={`Harness: ${executionLayer?.display_name || 'Qoder Harness'}`}>
                    <Cpu className="h-3.5 w-3.5 mr-1.5" />
                    <SelectValue placeholder={t('page.selectModel')} />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="default">{t('page.defaultModel')}</SelectItem>
                    {(executionLayer?.models || []).map((ref) => (
                      <SelectItem key={ref} value={ref}>{ref}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              );
            })()}

            {/* 站点选择器：可查站点 = 角色数据源授权的派生视图（不是第二套授权）。
                会话没任何站点化数据源时不渲染（不放选不出东西的死开关）；
                对话里点名某站（如“查中国站点”）可自然语言覆盖本轮范围。 */}
            {authorizedSites.length > 0 && (
              <Select value={selectedSiteCode} onValueChange={(v) => setSelectedSiteCode(v)}>
                <SelectTrigger
                  className="w-[150px] h-8"
                  title={t('page.siteScopeTitle')}
                >
                  <Globe className="h-3.5 w-3.5 mr-1.5" />
                  <SelectValue placeholder={t('page.selectSite')} />
                </SelectTrigger>
                <SelectContent>
                  {authorizedSites.map((s) => (
                    <SelectItem key={s.site_code} value={s.site_code}>{s.display_name}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
            {siteError && (
              <Button
                variant="ghost"
                size="sm"
                className="h-8 px-2 text-xs text-destructive"
                title={siteError}
                onClick={() => loadAuthorizedSites(selectedWorkspaceId)}
              >
                <AlertTriangle className="h-3.5 w-3.5 mr-1" />
                {t('page.siteLoadFailed')}
              </Button>
            )}

            {/* 「清空对话」入口按产品决策隐藏（保留会话内继续追加）：
                历史回合是分析结论的溯源，误点即丢；需要重来时新建对话即可。
                store 的 clear() 与后端擦历史接口照旧保留，不在这里挂入口。 */}
            <Button
              variant={focusMode ? 'default' : 'outline'}
              size="sm"
              onClick={() => setFocusMode(!focusMode)}
              title={focusMode ? t('page.exitFocus') : t('page.enterFocus')}
            >
              {focusMode ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
            </Button>
          </div>
        </div>

        {/* 新对话起始页（参考千问）：欢迎语 + 输入卡片整体居中（空会话没有产物，
            不需要右侧留白）；一旦有消息，卡片落回底部并改为靠左，消息区接管页面
            （ScrollArea 不能包居中块，否则 viewport 的 overflow 会剪掉锚在卡片上方的候选面板）。
            列内必须自己带 gap：外层那个 gap-8 只作用于外层的子元素，列内两块（欢迎语/
            输入卡片）过去挤在一起就是这个原因。
            示例问题区已删（用户拍板）：原先写死三条与角色无关的问题，而它们的数据源
            （adh_knowledge_items 的场景/分析场景）为空。场景的实质是“一类问题的通用 workflow”，
            不该为凑首页空位把具体问题写成场景；提问引导由输入卡片底行的
            `/` 候选（场景/技能/定时任务/指令）承担。 */}
        {messages.length === 0 && !pendingQuestion && (
          <div className="flex flex-1 min-h-0 flex-col justify-center px-6">
            <div className={`${CHAT_COLUMN} flex flex-col gap-10`} data-chat-column>
            <div className="flex flex-col items-center gap-4">
              <BotAvatar size={52} className={studioMode ? 'rounded-full ring-2 ring-amber-500/40 ring-offset-2 ring-offset-background' : undefined} />
              <p className="text-[26px] font-semibold">{t('page.welcome', { name: assistantName })}</p>
              <p className="text-[15px] text-muted-foreground">
                {studioMode ? t('page.welcomeSubExtra', { name: activeModeTab?.label || assistantName }) : t('page.welcomeSub')}
              </p>
            </div>
            {/* Studio 空态给「技能卡片」：点一张卡把它的预制对话模板填进输入框。
                系统能力清单已由最左侧菜单承担（用户 2026-12-12 口径），主区不再重复铺一遍；
                选中某项能力后由清单列接管，卡片收起（关掉清单列即回到这里）。 */}
            {studioMode && !studioCapability && (
              <StudioSkillCards
                skills={slashOptions?.skills || []}
                loading={!slashOptions && !slashError}
                error={slashError}
                onPick={fillSkillTemplate}
              />
            )}
            {chatComposer}
            </div>
          </div>
        )}

        {/* Messages area */}
        {hasTurnUI && (
        <div className="relative flex-1 min-h-0">
        <ScrollArea ref={scrollAreaRef} className="h-full p-6">
          {/* 分页读：服务端还有更早的消息时给一个可见入口（不静默只展示最近一页） */}
          {hasMoreEarlier && (
            <div className={`${CHAT_COLUMN} mb-4 flex items-center justify-center gap-2`}>
              <button
                type="button"
                onClick={onLoadEarlierMessages}
                disabled={loadingEarlier}
                className="h-7 rounded-md border border-border/70 bg-card px-3 text-[12px] text-muted-foreground hover:bg-accent disabled:opacity-60"
              >
                {loadingEarlier ? t('common:state.loading') : t('page.loadEarlier')}
              </button>
              <span className="text-[11px] text-muted-foreground">
                {t('page.loadedCount', { loaded: messages.length, total: messageTotal || messages.length })}
              </span>
            </div>
          )}
          <div className={CHAT_COLUMN} data-chat-column style={motionCss}>
          {messages.map((msg, idx) => (
            <Fragment key={idx}>
            {/* 档位切换标记：本轮档位与上一轮不同才画线（store 负责判定与落库）。
                档位名取服务端同源清单的 label，不拿内部 key 当文案给用户看。 */}
            {msg.modeSwitch && (
              <div
                className="my-4 flex items-center gap-3 text-[11px] text-muted-foreground"
                data-mode-switch={`${msg.modeSwitch.from}->${msg.modeSwitch.to}`}
                role="separator"
              >
                <span className="h-px flex-1 border-t border-dashed border-border/70" />
                <span className="flex shrink-0 items-center gap-1.5">
                  <Zap className="h-3 w-3" />
                  {t('thinkMode.switchedTo', {
                    mode: modeOptions.find(m => m.key === msg.modeSwitch!.to)?.label || msg.modeSwitch.to,
                  })}
                </span>
                <span className="h-px flex-1 border-t border-dashed border-border/70" />
              </div>
            )}
            <ChatMessageItem
              msg={msg}
              idx={idx}
              isLast={idx === messages.length - 1}
              loading={loading}
              stopping={stopping}
              conversationId={currentConvId}
              containerRef={el => { msgRefs.current[idx] = el; }}
              enterClass={CHAT_ENTER}
              brokenAtts={brokenAtts}
              onAttBroken={key => setBrokenAtts(prev => ({ ...prev, [key]: true }))}
              slashOptions={slashOptions}
              onPreview3d={setPreview3d}
              onDeleteTurn={setDeleteTurnIdx}
              onDrill={handleDrill}
              saveReportOf={reportSaveAction}
              onDeepAnalysis={(i, m) => {
                const q = m.question
                  || messages.slice(0, i).filter(mm => mm.role === 'user').pop()?.content
                  || '';
                if (q) void sendMessage(q, undefined, undefined, { forceAgent: true });
              }}
              onAskRespond={respondToAsk}
              onAskCancel={cancelAsk}
              onSqlApprovalDecide={decideSqlApproval}
              onRetryTurn={retryTurn}
              onContinueTurn={continueTurn}
              onDismissError={dismissTurnError}
              onFillInput={handleDrill}
              onResend={q => { void sendMessage(q); }}
              onSwitchModel={openModelPicker}
              onViewModeChange={setViewMode}
              savingResult={savingResult}
              onSaveResult={saveResultToWorkspace}
              onAnalyze={analyzeData}
              onPredict={predictData}
              onOpenDoc={setDocEditorIdx}
              renderActions={renderMessageActions}
            />
            </Fragment>
          ))}

          {/* 待自动发送的那一句：与真实用户气泡同款（右靠、主色底），下面接一条“在准备什么”的状态。
              它只是待发态的镜像，不进 messages（真发送后由 store 里那条接管，不会出现两句同文）。 */}
          {pendingQuestion && (
            <div className="flex gap-3 mb-5 flex-row-reverse">
              <div className="w-9 h-9 rounded-full flex-shrink-0 flex items-center justify-center bg-primary text-primary-foreground">
                <User className="h-4 w-4" />
              </div>
              <div className="min-w-0 max-w-[78%] overflow-hidden">
                <div className="bg-primary text-primary-foreground rounded-2xl rounded-tr-sm px-4 py-3">
                  {pendingQuestion}
                </div>
              </div>
            </div>
          )}
          {pendingQuestion && (
            <div className="flex gap-3 mb-5">
              <BotAvatar size={36} active />
              <div className="flex-1 max-w-md">
                <div className="bg-muted rounded-2xl rounded-tl-sm px-4 py-3">
                  <WaitingIndicator size="sm" label={pendingAskStage} />
                </div>
              </div>
            </div>
          )}

          {/* Loading indicator (when no assistant message exists yet) */}
          {loading && !(messages.length > 0 && messages[messages.length - 1]?.role === 'assistant' && !messages[messages.length - 1]?.sql && !messages[messages.length - 1]?.intent) && (
            <div className="flex gap-3">
              <BotAvatar size={36} active />
              <div className="flex-1 max-w-md">
                <div className="bg-muted rounded-2xl rounded-tl-sm px-4 py-3">
                  <WaitingIndicator size="sm" />
                </div>
              </div>
            </div>
          )}
          </div>
        </ScrollArea>
        {/* 提问节点导航：挂在 ScrollArea 根层（不随内容滚动），占正文右侧那段留白 */}
        <TurnNavigator turns={questionTurns} getAnchor={getMsgAnchor} getViewport={getScrollViewport} />
        {/* 回到底部：离开底部够远才出现（生成中箭头脉冲），上翻查看历史时不再被自动滚动打断，
            但回程要给用户自己按。 */}
        <BackToBottomButton
          show={showJumpButton}
          loading={loading}
          onScrollToBottom={() => scrollToBottom('smooth')}
          className={CHAT_COLUMN}
        />
        </div>
        )}

        {/* Input area：卡片已在上方定义，有消息时落回底部（新对话空态下它在页面正中）。
            px-6 与消息列的 p-6 同左边缘；列本身靠左（CHAT_COLUMN），两根列才能真的对齐。 */}
        {hasTurnUI && (
          <div className="flex-shrink-0 px-6 pb-4 pt-2 bg-background">
            <div className={CHAT_COLUMN} data-chat-column>{chatComposer}</div>
          </div>
        )}
      </div>

      {/* 会话右侧栏（产物 + 关键知识）：与主区同级、全高，不叠在正文上；
          新会话空态没有产物也没有知识可摘，不渲染（也不给一个永远空的侧栏）。 */}
      {sidePanelShown && (
        <ConversationSidePanel
          open
          onToggle={toggleSidePanel}
          workspaceId={selectedWorkspaceId}
          conversationId={currentConvId}
          messages={messages}
          onJumpToMessage={(idx: number) => { jumpToTurnAnchor(idx, getMsgAnchor, getScrollViewport); }}
          onOpenDoc={(idx: number) => setDocEditorIdx(idx)}
          onEditDraft={(idx: number) => setDraftEditorIdx(idx)}
          onArchiveDraft={(idx: number) => { void archiveReportDraft(idx); }}
          archivingIdx={savingReport}
          filesRefreshKey={filesRefreshKey}
          // 技能名→业务显示名：与列表徽标、`/` 候选同一份清单，侧栏不露技术名
          skillDisplayNames={Object.fromEntries(
            (slashOptions?.skills || []).map(s => [s.name, s.display_name || s.name]))}
        />
      )}

      {/* 删除单轮确认：删的是「这一问 + 它的回答」（只删问题会留下没有上文的回答），
          并把诚实边界写出来：会话记录与后续上送的 history 会变，但执行层 SDK 会话记忆
          不会回退 —— 不声明这一点就是让用户误以为“删了就当没发生过”。 */}
      <Dialog open={deleteTurnIdx !== null} onOpenChange={(open) => { if (!open) setDeleteTurnIdx(null); }}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle>{t('page.deleteTurnDialogTitle')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-2 text-sm">
            <p>{t('page.deleteTurnDialogBody')}</p>
            <p className="text-xs text-muted-foreground">
              {t('page.deleteTurnDialogNote')}
            </p>
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" size="sm" onClick={() => setDeleteTurnIdx(null)}>{t('common:action.cancel')}</Button>
            <Button variant="destructive" size="sm" onClick={() => void handleDeleteTurn()}>{t('page.confirmDelete')}</Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* 「/ 清空当前会话」确认（kind=action 指令，客户端就地执行）：不新开窗口，
          下一轮仍在同一会话以零上下文继续；会话运行中会被服务端拒（toast 说原因）。 */}
      <Dialog open={clearConfirm} onOpenChange={(open) => { if (!open) setClearConfirm(false); }}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle>{t('page.clearDialogTitle')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-2 text-sm">
            <p>{t('page.clearDialogBody')}</p>
            <p className="text-xs text-muted-foreground">
              {t('page.clearDialogNote')}
            </p>
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" size="sm" onClick={() => setClearConfirm(false)}>{t('common:action.cancel')}</Button>
            <Button variant="destructive" size="sm" onClick={() => void handleClearConversation()}>{t('page.confirmClear')}</Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* 批量删除确认：destructive 动作走 Dialog（不用原生 confirm），
          并把名单逐条列出来——用户要能看清“到底删哪几个”而不是只看到一个数字。 */}
      <Dialog open={batchConfirm} onOpenChange={(open) => { if (!open && !batchDeleting) setBatchConfirm(false); }}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle>{t('page.batchDialogTitle')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-2 text-sm">
            <p>{t('page.batchDialogBody', { count: pendingDelete.length })}</p>
            <div className="max-h-40 overflow-y-auto rounded-md border p-2 text-xs space-y-1">
              {pendingDelete.map(c => (
                <div key={c.id} className="truncate" title={c.title}>· {c.title || t('page.untitledConversation')}</div>
              ))}
            </div>
            {selectedIds.length > pendingDelete.length && (
              <p className="text-xs text-muted-foreground">
                {t('page.batchStaleNote', { count: selectedIds.length - pendingDelete.length })}
              </p>
            )}
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" size="sm" onClick={() => setBatchConfirm(false)} disabled={batchDeleting}>{t('common:action.cancel')}</Button>
            <Button variant="destructive" size="sm" onClick={() => void runBatchDelete()}
              disabled={batchDeleting || !pendingDelete.length}>
              {batchDeleting && <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" />}
              {t('page.confirmDelete')}
            </Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* Studio 会话表面入口挂到顶栏公告旁（与页内 fallback 二选一，不会双份）：
          切换走同一个 requestModeSwitch，保留“问数 → Studio 先问要不要带入”的交接确认。 */}
      {studioEntry && headerSlot && createPortal(
        <StudioSurfaceEntry
          entry={studioEntry}
          active={studioMode}
          onSwitch={toggleStudioSurface}
        />,
        headerSlot,
      )}

      {/* 助手切换确认：会话与助手一一绑定，切换会**新开会话**（后端对中途换 bot 恒 409）。
          不提醒就会让用户以为“当前会话换了个人回答”，实际历史已被切走。 */}
      <Dialog open={!!switchAsk} onOpenChange={(open) => { if (!open) setSwitchAsk(null); }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('page.modeSwitch.dialogTitle', { name: switchAsk?.label || '' })}</DialogTitle>
          </DialogHeader>
          <div className="space-y-2 text-sm">
            <p>{t('page.modeSwitch.dialogBody', { turns: switchAsk?.turns || 0 })}</p>
            <p className="text-xs text-muted-foreground">{t('page.modeSwitch.dialogNote')}</p>
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" size="sm" onClick={() => setSwitchAsk(null)}>{t('common:action.cancel')}</Button>
            <Button size="sm" onClick={applyQuerySwitch}>{t('page.modeSwitch.confirm')}</Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* 问数 → Studio 交接确认：切换即新开会话并清空当前消息，先问要不要把问过的问题与
          生成的图表带过去。带入 = 内容落到输入卡片上方的可编辑块，用户确认后才发
          （Studio 有写工具，绝不自动开跑）；不带入 = 只切换；取消 = 什么都不发生。 */}
      <Dialog open={!!handoffAsk} onOpenChange={(open) => { if (!open) setHandoffAsk(null); }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('page.handoff.dialogTitle', { name: handoffAsk?.label || '' })}</DialogTitle>
          </DialogHeader>
          <div className="space-y-2 text-sm">
            <p>
              {t('page.handoff.dialogBody', {
                turns: handoffAsk?.draft.turns.length || 0,
                charts: handoffAsk?.draft.chartCount || 0,
              })}
            </p>
            <p className="text-xs text-muted-foreground">{t('page.handoff.dialogNote')}</p>
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" size="sm" onClick={() => setHandoffAsk(null)}>{t('common:action.cancel')}</Button>
            <Button variant="ghost" size="sm" onClick={() => applyModeSwitch(false)}>{t('page.handoff.skip')}</Button>
            <Button size="sm" onClick={() => applyModeSwitch(true)}>{t('page.handoff.carry')}</Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* 3D model preview dialog */}
      <Dialog open={!!preview3d} onOpenChange={(open) => { if (!open) setPreview3d(null); }}>
        <DialogContent className="max-w-3xl">
          <DialogHeader>
            <DialogTitle>{preview3d?.filename}</DialogTitle>
          </DialogHeader>
          {preview3d && <Model3DViewer url={attUrl(preview3d, currentConvId)} filename={preview3d.filename} />}
        </DialogContent>
      </Dialog>

      {/* 报告草稿编辑面板（两段式第一段）：只在目标消息仍带草稿时挂载，
          会话切换/消息被删后自然收口，不指向一份已不存在的草稿 */}
      {draftEditorIdx !== null && (messages[draftEditorIdx] as any)?.reportDraft && (
        <ReportDraftEditor
          draft={(messages[draftEditorIdx] as any).reportDraft}
          busy={savingReport === draftEditorIdx}
          onSave={patch => saveMessageReportDraft(draftEditorIdx, patch)}
          onArchive={() => { setDraftEditorIdx(null); void archiveReportDraft(draftEditorIdx); }}
          onClose={() => setDraftEditorIdx(null)}
        />
      )}

      {/* 总结为分析场景：草稿只预填，保存与可见范围由用户确认（AI 不写库） */}
      {scenePrefill !== null && (
        <ScenarioEditorDialog
          open
          onOpenChange={open => { if (!open) setScenePrefill(null); }}
          options={sceneOptions}
          surface="user"
          prefill={scenePrefill}
          onSaved={() => {
            setScenePrefill(null);
            toast.success(t('page.sceneSaved'), {
              action: { label: t('page.sceneViewList'), onClick: () => navigate('/data/scenario') },
            });
          }}
        />
      )}

      {/* 文档编辑面板（转文档编辑）：只在目标消息仍带文档时挂载，
          会话切换/消息被清后自然收口，不留一个指向不存在文档的空面板 */}
      {docEditorIdx !== null && messages[docEditorIdx]?.doc && (
        <DocEditorPanel
          doc={messages[docEditorIdx].doc}
          sourceMarkdown={answerMarkdownOf(messages[docEditorIdx])}
          onSave={patch => saveMessageDoc(docEditorIdx, patch)}
          onClose={() => setDocEditorIdx(null)}
        />
      )}
    </div>
  );
}
