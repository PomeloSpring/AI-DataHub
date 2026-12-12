/**
 * AS-BOT 配置页按「绑定方式」分两列：
 *   左列 = 角色绑定（role_id 非空，随角色自动创建、问数模式默认生效）；
 *   右列 = 模式型（role_id 为空，靠角色级额外授权，如 Studio 开发模式；未来其他 agent 也落这里）。
 *
 * 为什么值得单测：两类 AS-BOT 的授权通道完全不同（1:1 角色绑定 vs 额外授权），
 * 混在一列里看不出「这个 bot 谁能用」，配错了症状是「切换器里根本不出现」，
 * 原因藏在列表里。分列 + 显示业务名（不裸显 id）是这条口径的可见证据。
 */
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AsBotManager from '../AsBotManager';
import client from '@/api/client';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

const base = {
  description: '', category: 'custom', system_prompt: '', persona: {},
  tools: { groups: [], standard: [], mcp: {}, external: {}, functions: { disabled: [] } },
  mcp_server_ids: [], knowledge_base_ids: [], skills: [], models: [],
  chart_enabled: true, execution_layer_id: 0, permission_mode: 'inherit',
  is_active: true, is_builtin: 0,
};

const ROLE_BOT = {
  ...base, id: 3, as_bot_key: 'analyst', name: 'analyst', display_name: '数据分析师', role_id: 2,
};
const MODE_BOT = {
  ...base, id: 8, as_bot_key: 'studio', name: 'studio', display_name: 'Studio 开发模式', role_id: null,
};

const ROLES = [
  { id: 1, name: 'admin', display_name: '管理员' },
  { id: 2, name: 'analyst', display_name: '分析师' },
];

const GRANT = {
  id: 9, role_id: 1, as_bot_key: 'studio',
  role_name: 'admin', role_display_name: '管理员',
  as_bot_name: 'studio', as_bot_display_name: 'Studio 开发模式',
};

const mockLists = (grants: any[], bots: any[] = [ROLE_BOT, MODE_BOT]) =>
  vi.mocked(client.get).mockImplementation(async (url: string) => {
    if (url === '/admin/as-bots/') return { data: bots } as any;
    if (url === '/admin/as-bots/roles') return { data: ROLES } as any;
    if (url === '/admin/as-bots/role-grants') return { data: { grants, grantable: [] } } as any;
    if (url === '/admin/as-bots/tools/catalog') {
      return { data: { groups: [], standard: [], functions: { items: [] } } } as any;
    }
    return { data: [] } as any;
  });

/** 取某一列的容器：标题 → 所在 section。 */
async function column(title: string): Promise<HTMLElement> {
  const heading = await screen.findByText(title);
  return heading.closest('section') as HTMLElement;
}

beforeEach(() => { vi.clearAllMocks(); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('AS-BOT 定义分两列（角色绑定 / 模式型）', () => {
  it('角色绑定 bot 落左列并显示绑定角色业务名（不裸显 id）', async () => {
    mockLists([]);
    render(<AsBotManager />);
    const left = await column('角色绑定 AS-BOT');

    expect(left.textContent).toContain('数据分析师');
    expect(left.textContent).toContain('已绑定角色：分析师');
    expect(left.textContent).not.toContain('Studio 开发模式');
  });

  it('模式型 bot 落右列并显示已授权角色业务名', async () => {
    mockLists([GRANT]);
    render(<AsBotManager />);
    const right = await column('模式型 AS-BOT');

    expect(right.textContent).toContain('Studio 开发模式');
    expect(right.textContent).toContain('已授权角色：管理员');
    expect(right.textContent).not.toContain('数据分析师');
  });

  it('模式型 bot 未授权时显式提示去哪授权（不得静默显示成「已就绪」）', async () => {
    mockLists([]);
    render(<AsBotManager />);
    const right = await column('模式型 AS-BOT');

    expect(right.textContent).toContain('尚未授权给任何角色');
  });

  it('绑定角色查不到时给可读标注，不回退成裸 id', async () => {
    mockLists([], [{ ...ROLE_BOT, role_id: 999 }]);
    render(<AsBotManager />);
    const left = await column('角色绑定 AS-BOT');

    expect(left.textContent).toContain('角色已删除或不可见（#999）');
  });

  it('右列提供新建入口（模式型 AS-BOT 只能走产品入口创建，role_id 天然为 NULL）', async () => {
    mockLists([]);
    render(<AsBotManager />);
    const right = await column('模式型 AS-BOT');

    expect(right.textContent).toContain('新建模式型 AS-BOT');
  });

  it('两列都为空时各自给空态，不共用一句「请先创建角色」', async () => {
    mockLists([], []);
    render(<AsBotManager />);
    const left = await column('角色绑定 AS-BOT');
    const right = await column('模式型 AS-BOT');

    expect(left.textContent).toContain('暂无角色绑定 AS-BOT');
    expect(right.textContent).toContain('暂无模式型 AS-BOT');
  });
});
