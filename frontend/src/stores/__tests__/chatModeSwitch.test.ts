/**
 * Studio / Quest 双模式 —— Chat 端授权口径回归。
 *
 * 锁死的三条边界：
 * 1. **默认选中只能是角色绑定(role)**：额外授权(extra / Studio)项不得参与默认选中 ——
 *    否则用户不任何操作就落到系统能力面 = 权限放大（后端默认解析路径同样不读授权表）。
 * 2. **as_bot_key 必须上送**：这是本次修复的断点 —— 旧实现只派生 model_ref，
 *    切换 Tab 只换模型不换能力面。
 * 3. **切换即新开会话**：会话与 AS-BOT 一一绑定（后端对中途换 bot 恒 409）。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { useChatStore, type ChatAsBot } from '../chatStore';

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() } }));
vi.mock('../../api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

import client from '../../api/client';
const mockClient = vi.mocked(client);

const QUEST: ChatAsBot = {
  id: 1, as_bot_key: 'analyst', name: 'analyst', display_name: '数据分析师',
  description: '问数', models: ['m1'], is_default: false, available: true, grant_source: 'role',
};
const STUDIO: ChatAsBot = {
  id: 99, as_bot_key: 'studio', name: 'studio', display_name: 'Studio',
  description: '系统能力', models: ['m1'], is_default: false, available: true, grant_source: 'extra',
};

/** 截获 SSE fetch 的请求体（只关心 payload，不跑流）。 */
function captureFetch() {
  const bodies: any[] = [];
  vi.stubGlobal('fetch', vi.fn(async (_url: any, init: any) => {
    bodies.push(JSON.parse(init?.body ?? '{}'));
    return {
      ok: true, status: 200,
      body: { getReader: () => ({ read: async () => ({ done: true, value: undefined }), releaseLock: () => {} }) },
    };
  }));
  return bodies;
}

beforeEach(() => {
  useChatStore.getState().reset();
  vi.clearAllMocks();
  // loadAsBots 有「响应回来时工作空间仍是同一个」的护栏，测试里必须先把工作空间定住
  useChatStore.setState({ selectedWorkspaceId: 301 } as any);
});
afterEach(() => { vi.unstubAllGlobals(); });

describe('loadAsBots — 默认选中只认角色绑定', () => {
  it('有 extra 项时默认仍选 role 项（不落到系统能力面）', async () => {
    mockClient.get.mockResolvedValue({ data: [QUEST, STUDIO] } as never);
    await useChatStore.getState().loadAsBots(301);
    const s = useChatStore.getState();
    expect(s.asBots.map(w => w.as_bot_key)).toEqual(['analyst', 'studio']);
    expect(s.selectedAsBotKey).toBe('analyst');
  });

  it('extra 项即使标了 is_default 也不参与默认选中', async () => {
    mockClient.get.mockResolvedValue({
      data: [QUEST, { ...STUDIO, is_default: true }],
    } as never);
    await useChatStore.getState().loadAsBots(301);
    expect(useChatStore.getState().selectedAsBotKey).toBe('analyst');
  });

  it('只有 extra 项时默认不选中任何 bot（不得凭空获得系统能力）', async () => {
    mockClient.get.mockResolvedValue({ data: [STUDIO] } as never);
    await useChatStore.getState().loadAsBots(301);
    expect(useChatStore.getState().selectedAsBotKey).toBeNull();
  });

  it('不可用项不参与默认选中', async () => {
    mockClient.get.mockResolvedValue({
      data: [{ ...QUEST, available: false, unavailable_reason: '配置错误' }, STUDIO],
    } as never);
    await useChatStore.getState().loadAsBots(301);
    expect(useChatStore.getState().selectedAsBotKey).toBeNull();
  });
});

describe('sendMessage — as_bot_key 必须上送', () => {
  it('选中 Studio 时 payload 带 studio key', async () => {
    const bodies = captureFetch();
    useChatStore.setState({
      currentConvId: 41, messages: [], loading: false, stopping: false, abortController: null,
      pipelineMode: 'agent', selectedWorkspaceId: 301, asBots: [QUEST, STUDIO], selectedAsBotKey: 'studio',
    } as any);
    await useChatStore.getState().sendMessage('建一个本体草案');
    expect(bodies).toHaveLength(1);
    expect(bodies[0].as_bot_key).toBe('studio');
  });

  it('选中 Quest 时 payload 带 quest key', async () => {
    const bodies = captureFetch();
    useChatStore.setState({
      currentConvId: 41, messages: [], loading: false, stopping: false, abortController: null,
      pipelineMode: 'agent', selectedWorkspaceId: 301, asBots: [QUEST, STUDIO], selectedAsBotKey: 'analyst',
    } as any);
    await useChatStore.getState().sendMessage('近一年订单量');
    expect(bodies[0].as_bot_key).toBe('analyst');
  });

  it('未选定时上送空串（后端按角色取默认问数 bot，不静默带上 extra）', async () => {
    const bodies = captureFetch();
    useChatStore.setState({
      currentConvId: 41, messages: [], loading: false, stopping: false, abortController: null,
      pipelineMode: 'agent', selectedWorkspaceId: 301, asBots: [STUDIO], selectedAsBotKey: null,
    } as any);
    await useChatStore.getState().sendMessage('你好');
    expect(bodies[0].as_bot_key).toBe('');
  });
});

describe('setSelectedAsBotKey — 切换即新开会话', () => {
  it('从已绑定 AS-BOT 切到另一个 → 清空会话与消息', () => {
    useChatStore.setState({
      currentConvId: 41, messages: [{ role: 'user', content: 'x' }] as any,
      selectedAsBotKey: 'analyst', asBots: [QUEST, STUDIO], executorSessionId: 'sess-1',
    } as any);
    useChatStore.getState().setSelectedAsBotKey('studio');
    const s = useChatStore.getState();
    expect(s.selectedAsBotKey).toBe('studio');
    expect(s.currentConvId).toBeNull();
    expect(s.messages).toEqual([]);
    expect(s.executorSessionId).toBeNull();
  });

  it('选同一个 key 什么都不做（不清会话）', () => {
    useChatStore.setState({
      currentConvId: 41, messages: [{ role: 'user', content: 'x' }] as any,
      selectedAsBotKey: 'analyst', asBots: [QUEST, STUDIO],
    } as any);
    useChatStore.getState().setSelectedAsBotKey('analyst');
    expect(useChatStore.getState().currentConvId).toBe(41);
  });
});

describe('switchConversation — 未绑定 AS-BOT 的历史会话兜底只认角色绑定', () => {
  const conv = (asBotKey: string) => ({
    data: { messages: [], workspace_id: 301, as_bot_key: asBotKey, datasource_id: 0, site_code: '' },
  });

  it('会话未带 as_bot_key 时兜底选 role 项，不落到 extra（Studio）', async () => {
    mockClient.get.mockResolvedValue(conv('') as never);
    // 故意把 extra 排在前面：兜底不能靠「列表顺序」碰运气
    useChatStore.setState({ asBots: [STUDIO, QUEST], selectedWorkspaceId: 301 } as any);
    await useChatStore.getState().switchConversation(77);
    expect(useChatStore.getState().selectedAsBotKey).toBe('analyst');
  });

  it('会话已绑定 Studio 时保持 Studio（历史会话的模式不被兜底覆盖）', async () => {
    mockClient.get.mockResolvedValue(conv('studio') as never);
    useChatStore.setState({ asBots: [QUEST, STUDIO], selectedWorkspaceId: 301 } as any);
    await useChatStore.getState().switchConversation(78);
    expect(useChatStore.getState().selectedAsBotKey).toBe('studio');
  });

  it('只有 extra 项时兜底不选中任何 bot（不得凭空获得系统能力）', async () => {
    mockClient.get.mockResolvedValue(conv('') as never);
    useChatStore.setState({ asBots: [STUDIO], selectedWorkspaceId: 301 } as any);
    await useChatStore.getState().switchConversation(79);
    expect(useChatStore.getState().selectedAsBotKey).toBeNull();
  });
});
