import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import client from '@/api/client';
import { studioSurfaceKeyOf, useAsBotStore } from '../asBotStore';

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
 * 判据是后端下发的 `chat_surface === 'studio'`（显式表面），**不是** key 等于 'studio'、
 * 也不是 grant_source === 'extra'（那是可达性）。两条都有用例锁住：改名不能失联，
 * 被额外授权的问数助手不能错穿 Studio 外壳。
 *
 * 背景：侧边 bot 就是为系统能力而用的。不传 key 的默认解析路径只读角色绑定
 * （永不读授权表），拿到的是问数 bot —— 所以建会话与每轮发流都必须**显式点名 Studio**，
 * 未授权时后端按显式 key fail-closed 拒绝，前端入口同时不渲染。
 * 任何一处回退成“不传 key”都会静默变成问数 bot，用户以为在用系统能力。
 */

const bot = (over: any = {}) => ({
  as_bot_key: 'studio', name: 'studio', available: true, chat_surface: 'studio', ...over,
});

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
    studioAccess: null, studioAccessError: '', studioAsBotKey: '',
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

  it('Studio 表面改了 key（不再叫 studio）→ 入口仍可用且点名新 key', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: [
      { as_bot_key: 'sales', available: true },
      { as_bot_key: 'dataAgent', name: 'dataAgent', available: true, chat_surface: 'studio' },
    ] } as any);
    await useAsBotStore.getState().loadStudioAccess();
    const st = useAsBotStore.getState();
    expect(st.studioAccess).toBe(true);
    expect(st.studioAsBotKey).toBe('dataAgent');
  });

  it('只是被额外授权的问数助手（chat_surface=chat）→ 不算 Studio，入口不渲染', async () => {
    // 历史缺陷：拿 grant_source==='extra' 当 Studio 判据，任何域助手一授权就错穿外壳
    vi.mocked(client.get).mockResolvedValue({ data: [
      { as_bot_key: 'sales', available: true },
      { as_bot_key: 'chatbi', name: 'chatbi', available: true, grant_source: 'extra', chat_surface: 'chat' },
    ] } as any);
    await useAsBotStore.getState().loadStudioAccess();
    expect(useAsBotStore.getState().studioAccess).toBe(false);
    expect(useAsBotStore.getState().studioAsBotKey).toBe('');
  });

  it('key 叫 studio 但表面是 chat → 同样不算 Studio（表面由字段说话，不由命名说话）', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: [bot({ chat_surface: 'chat' })] } as any);
    await useAsBotStore.getState().loadStudioAccess();
    expect(useAsBotStore.getState().studioAccess).toBe(false);
  });

  it('studioSurfaceKeyOf 跳过不可用项（配置坏了就当场没有入口，不给半可用状态）', () => {
    expect(studioSurfaceKeyOf([{ as_bot_key: 'x', chat_surface: 'studio', available: false }])).toBe('');
    expect(studioSurfaceKeyOf(null)).toBe('');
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
  it('只列 Studio 表面的会话（侧边 bot 只服务系统能力）', async () => {
    useAsBotStore.setState({ studioAsBotKey: 'studio' });
    vi.mocked(client.get).mockResolvedValue({ data: [{ id: 1 }] } as any);
    await useAsBotStore.getState().loadConversations();
    expect(client.get).toHaveBeenCalledWith('/chat/conversations',
      { params: { workspace_id: 0, as_bot_key: 'studio' } });
    expect(useAsBotStore.getState().conversations.map((c) => c.id)).toEqual([1]);
  });

  it('没有 Studio 表面时不拿空 key 去列（空 key 会把问数会话混进系统能力清单）', async () => {
    // 补判据时服务端仍只给问数助手 → 解析不到 Studio 表面，就绝不发起会话查询
    vi.mocked(client.get).mockResolvedValue({ data: [{ as_bot_key: 'sales', available: true }] } as any);
    await useAsBotStore.getState().loadConversations();
    const urls = vi.mocked(client.get).mock.calls.map(c => c[0]);
    expect(urls).not.toContain('/chat/conversations');
    expect(useAsBotStore.getState().conversations).toEqual([]);
  });
});

describe('sendMessage', () => {
  it('建会话与发流都显式点名 Studio（不落成角色默认问数 bot）', async () => {
    useAsBotStore.setState({ studioAsBotKey: 'studio' });
    vi.mocked(client.post).mockResolvedValue({ data: {
      id: 11, title: '生成本体', workspace_id: 5, as_bot_key: 'studio',
      created_at: '2026-12-15T00:00:00',
    } } as any);
    vi.mocked(client.put).mockResolvedValue({ data: {} } as any);
    const fetchMock = vi.fn(async () => sseResponse('event: done\ndata: {"reply":"ok"}\n\n'));
    vi.stubGlobal('fetch', fetchMock);

    await useAsBotStore.getState().sendMessage('生成本体');

    const [, createBody] = vi.mocked(client.post).mock.calls[0];
    expect(createBody).toMatchObject({ as_bot_key: 'studio' });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0] as any;
    expect(JSON.parse(init.body).as_bot_key).toBe('studio');
  });

  it('解析不到 Studio 表面时本轮显式停手（绝不悄悄按角色默认 bot 发出去）', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    await useAsBotStore.getState().sendMessage('生成本体');
    expect(client.post).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    const st = useAsBotStore.getState();
    expect(st.loading).toBe(false);
    expect(st.messages[st.messages.length - 1].error).toBeTruthy();
  });

  it('建会话被拒（未授权 Studio）时显式报错，不静默发出本轮提问', async () => {
    useAsBotStore.setState({ studioAsBotKey: 'studio' });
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
