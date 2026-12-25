import { cleanup, render, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import client from '@/api/client';
import { TooltipProvider } from '@/components/ui/tooltip';
import { hasPerm } from '@/stores/permissionStore';
import { useAsBotStore } from '@/stores/asBotStore';
import AsBotButton from '@/components/AsBotButton';
import AsBotPanel from '@/components/asbot/AsBotPanel';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/api/ontology', () => ({ listOntologyGenerateTasks: vi.fn(async () => []) }));
vi.mock('@/lib/toast', () => ({
  toast: Object.assign(vi.fn(), {
    success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn(),
  }),
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (k: string) => k }) }));
vi.mock('react-router-dom', () => ({ useNavigate: () => vi.fn() }));
vi.mock('@/stores/permissionStore', () => ({ hasPerm: vi.fn(() => true) }));
vi.mock('@/stores/themeStore', () => ({
  useThemeStore: () => ({ theme: 'light' }), applyTheme: vi.fn(),
}));
// 面板只做门禁断言：消息渲染与滚动跟随不是本用例的对象，替换成空实现避免拖入整套聊天依赖
vi.mock('@/hooks/useStickToBottom', () => ({
  useStickToBottom: () => ({
    stickRef: { current: true }, showJumpButton: false, scrollToBottom: vi.fn(), setStick: vi.fn(),
  }),
}));
vi.mock('@/components/chat/ChatMessageItem', () => ({ default: () => null }));
vi.mock('@/components/chat/MessageActions', () => ({ default: () => null }));
vi.mock('@/components/chat/CapacityNotice', () => ({ CapacityNotice: () => null }));
vi.mock('@/components/chat/WaitingIndicator', () => ({ default: () => null }));
vi.mock('@/components/chat/BackToBottomButton', () => ({ default: () => null }));

const chatState = vi.hoisted(() => ({
  sitesLoaded: true, selectedSiteCode: 'cn', selectedWorkspaceId: 5,
  loadAuthorizedSites: vi.fn(),
}));
vi.mock('@/stores/chatStore', () => ({
  IDLE_CAPACITY: { phase: 'idle', reason: '', position: 0, retry: 0 },
  useChatStore: { getState: () => chatState },
}));

/**
 * 侧边 bot 的 Studio 授权门禁回归。
 *
 * 侧边 bot 只服务系统能力（Studio）：未授权者**入口不渲染、面板不渲染**，
 * 全屏标签页即使持有 asbot:use 权限码也要再过 Studio 授权这一关 ——
 * 不存在「没有 Studio 却还能从旁路打开一个问数 bot 面板」的状态。
 */

let asBots: any[] = [];

beforeEach(() => {
  vi.clearAllMocks();
  asBots = [];
  vi.mocked(client.get).mockImplementation(async (url: any) => {
    if (String(url) === '/chat/as-bots') return { data: asBots } as any;
    return { data: [] } as any;
  });
  vi.mocked(hasPerm).mockReturnValue(true);
  useAsBotStore.setState({
    panelOpen: false, messages: [], loading: false, loadingStep: '', abortController: null,
    stopping: false, conversationId: null, conversations: [], executorSessionId: null,
    backgroundTasks: [], tasksError: '', studioAccess: null, studioAccessError: '',
  });
});
afterEach(() => { cleanup(); });

const grantStudio = () => { asBots = [{ as_bot_key: 'studio', name: 'studio', available: true,
  chat_surface: 'studio' }]; };
// 反例（本批修的缺陷）：只是被额外授权的问数助手，不得被当成 Studio 授权
const grantExtraQueryBot = () => { asBots = [{ as_bot_key: 'chatbi', name: 'chatbi', available: true,
  grant_source: 'extra', chat_surface: 'chat' }]; };
const grantOnlySales = () => { asBots = [{ as_bot_key: 'sales', name: 'sales', available: true }]; };

// 入口与面板都用 Radix Tooltip（应用层由 TooltipProvider 供给），单测必须自备上下文
const renderUI = (ui: ReactElement) => render(<TooltipProvider>{ui}</TooltipProvider>);

describe('AsBotButton（顶部入口）', () => {
  it('未授权 Studio 的用户看不到入口', async () => {
    grantOnlySales();
    const { container } = renderUI(<AsBotButton />);
    await waitFor(() => expect(useAsBotStore.getState().studioAccess).toBe(false));
    expect(container.querySelector('button')).toBeNull();
  });

  it('只是被额外授权的问数助手 → 不算 Studio 授权，入口仍不渲染', async () => {
    grantExtraQueryBot();
    const { container } = renderUI(<AsBotButton />);
    await waitFor(() => expect(useAsBotStore.getState().studioAccess).toBe(false));
    expect(container.querySelector('button')).toBeNull();
  });

  it('被授权 Studio 的用户才看到入口', async () => {
    grantStudio();
    renderUI(<AsBotButton />);
    await waitFor(() => expect(useAsBotStore.getState().studioAccess).toBe(true));
    expect(await screen.findByRole('button')).toBeInTheDocument();
  });
});

describe('AsBotPanel（抽屉）', () => {
  it('未授权 Studio 时面板不渲染（即使被 openTaskConversation 之类旁路置为打开）', async () => {
    grantOnlySales();
    useAsBotStore.setState({ panelOpen: true });
    const { container } = renderUI(<AsBotPanel />);
    await waitFor(() => expect(useAsBotStore.getState().studioAccess).toBe(false));
    expect(container.firstChild).toBeNull();
  });

  it('被授权 Studio 时面板正常渲染', async () => {
    grantStudio();
    useAsBotStore.setState({ panelOpen: true });
    const { container } = renderUI(<AsBotPanel />);
    await waitFor(() => expect(useAsBotStore.getState().studioAccess).toBe(true));
    expect(container.firstChild).not.toBeNull();
    expect(container.querySelector('input')).not.toBeNull();
  });
});

describe('AsBotPanel（全屏独立标签页）', () => {
  it('持有 asbot:use 但没有 Studio 授权 → 显式提示无权访问，不暴露会话能力', async () => {
    grantOnlySales();
    renderUI(<AsBotPanel fullscreen />);
    await waitFor(() => expect(useAsBotStore.getState().studioAccess).toBe(false));
    expect(screen.getByText('k_00c914423d')).toBeInTheDocument();
    expect(document.querySelector('input')).toBeNull();
  });

  it('有码且被授权 Studio → 正常渲染会话能力', async () => {
    grantStudio();
    const { container } = renderUI(<AsBotPanel fullscreen />);
    await waitFor(() => expect(useAsBotStore.getState().studioAccess).toBe(true));
    expect(screen.queryByText('k_00c914423d')).not.toBeInTheDocument();
    expect(container.querySelector('input')).not.toBeNull();
  });
});
