import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import client from '@/api/client';
import { STUDIO_AS_BOT_KEY, useAsBotStore } from '../asBotStore';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/api/ontology', () => ({ listOntologyGenerateTasks: vi.fn(async () => []) }));
vi.mock('@/lib/toast', () => ({
  toast: Object.assign(vi.fn(), {
    success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn(),
  }),
}));

// 站点范围与 Chat 同源（resolveSiteCode 读 chatStore）：这里只固定一个已加载态，
// 避免用例去拉真实站点清单。
const chatState = vi.hoisted(() => ({
  sitesLoaded: true, selectedSiteCode: 'cn', loadAuthorizedSites: vi.fn(),
}));
vi.mock('@/stores/chatStore', () => ({
  IDLE_CAPACITY: { phase: 'idle', reason: '', position: 0, retry: 0 },
  useChatStore: { getState: () => chatState },
}));

/**
 * 侧边 bot 固定 Studio（系统能力）AS-BOT 的契约回归。
 *
 * 背景：侧边 bot 就是为系统能力而用的。不传 key 的默认解析路径只读角色绑定
 * （永不读授权表），拿到的是问数 bot —— 所以建会话与每轮发流都必须**显式点名 Studio**，
 * 未授权时后端按显式 key fail-closed 拒绝，前端入口同时不渲染。
 * 任何一处回退成“不传 key”都会静默变成问数 bot，用户以为在用系统能力。
 */

const bot = (over: any = {}) => ({ as_bot_key: 'studio', name: 'studio', available: true, ...over });

/** 一次性吐完一段 SSE 文本后收流的假响应。 */
const sseResponse = (text: string) => {
  const enc = new TextEncoder();
  let sent = false;
  return {
    ok: true,
    body: {
      getReader: () => ({
        read: async () => {
          if (sent) return { done: true, value: undefined };
          sent = true;
          return { done: false, value: enc.encode(text) };
        },
        cancel: async () => {},
      }),
      cancel: async () => {},
    },
  };
};

beforeEach(() => {
  vi.clearAllMocks();
  useAsBotStore.setState({
    panelOpen: false, messages: [], loading: false, loadingStep: '', abortController: null,
    stopping: false, conversationId: null, conversations: [], executorSessionId: null,
    studioAccess: null, studioAccessError: '',
  });
});
afterEach(() => { vi.unstubAllGlobals(); });

describe('loadStudioAccess（侧边 bot 入口的显隐判据）', () => {
  it('清单里有可用的 Studio → 入口可用', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: [{ as_bot_key: 'sales', available: true }, bot()] } as any);
    await useAsBotStore.getState().loadStudioAccess();
    // workspace_id=0：侧边 bot 是全局入口，服务端解析为用户默认工作空间（与建会话同口径）
    expect(client.get).toHaveBeenCalledWith('/chat/as-bots', { params: { workspace_id: 0 } });
    const st = useAsBotStore.getState();
    expect(st.studioAccess).toBe(true);
    expect(st.studioAccessError).toBe('');
  });

  it('清单里没有 Studio（只有角色默认问数 bot）→ 入口不可用，不得回退', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: [{ as_bot_key: 'sales', available: true }] } as any);
    await useAsBotStore.getState().loadStudioAccess();
    expect(useAsBotStore.getState().studioAccess).toBe(false);
  });

  it('Studio 在清单里但 available=false → 入口不可用', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: [bot({ available: false })] } as any);
    await useAsBotStore.getState().loadStudioAccess();
    expect(useAsBotStore.getState().studioAccess).toBe(false);
  });

  it('判据加载失败 → 不可用 + 原因可见 + 提示用户（不得静默当成“没权限”）', async () => {
    const { toast } = await import('@/lib/toast');
    vi.mocked(client.get).mockRejectedValue({ response: { data: { detail: '工作空间不可用' } } } as any);
    await useAsBotStore.getState().loadStudioAccess();
    const st = useAsBotStore.getState();
    expect(st.studioAccess).toBe(false);
    expect(st.studioAccessError).toContain('工作空间不可用');
    expect(toast.error).toHaveBeenCalled();
  });
});

describe('loadConversations', () => {
  it('只列 Studio 的会话（侧边 bot 只服务系统能力）', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: [{ id: 1 }] } as any);
    await useAsBotStore.getState().loadConversations();
    expect(client.get).toHaveBeenCalledWith('/chat/conversations',
      { params: { workspace_id: 0, as_bot_key: STUDIO_AS_BOT_KEY } });
    expect(useAsBotStore.getState().conversations.map((c) => c.id)).toEqual([1]);
  });
});

describe('sendMessage', () => {
  it('建会话与发流都显式点名 Studio（不落成角色默认问数 bot）', async () => {
    vi.mocked(client.post).mockResolvedValue({ data: {
      id: 11, title: '生成本体', workspace_id: 5, as_bot_key: STUDIO_AS_BOT_KEY,
      created_at: '2026-12-15T00:00:00',
    } } as any);
    vi.mocked(client.put).mockResolvedValue({ data: {} } as any);
    const fetchMock = vi.fn(async () => sseResponse('event: done\ndata: {"reply":"ok"}\n\n'));
    vi.stubGlobal('fetch', fetchMock);

    await useAsBotStore.getState().sendMessage('生成本体');

    const [, createBody] = vi.mocked(client.post).mock.calls[0];
    expect(createBody).toMatchObject({ as_bot_key: STUDIO_AS_BOT_KEY });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0] as any;
    expect(JSON.parse(init.body).as_bot_key).toBe(STUDIO_AS_BOT_KEY);
  });

  it('建会话被拒（未授权 Studio）时显式报错，不静默发出本轮提问', async () => {
    vi.mocked(client.post).mockRejectedValue({ response: { data: { detail: '未授权使用所选 AS-BOT' } } } as any);
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    await useAsBotStore.getState().sendMessage('生成本体');

    expect(fetchMock).not.toHaveBeenCalled();
    const st = useAsBotStore.getState();
    expect(st.loading).toBe(false);
    expect(st.messages[st.messages.length - 1].error).toBeTruthy();
  });
});
