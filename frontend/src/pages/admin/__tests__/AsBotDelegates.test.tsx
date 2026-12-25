/**
 * AS-BOT「可协调智能体（子智能体）」的配置入口契约。
 *
 * 为什么值得单测：委派能力（后端 `tools.delegates` → AgentDefinition → PreToolUse 强制）
 * 早已落地，但管理页**没有录入入口** —— 管理员只能在角色页看到"这个助手能用哪些子智能体"
 * 的空承诺，实际要改 JSON 才能配。补了入口还必须锁三件事，否则照样是缺陷：
 * 1. 选项显示业务名（UI 规范：name 为主），不要求手输内部 key；
 * 2. `delegates` 必须随存随取（normalizeAsBot 漏一行 = 保存一轮就把配置丢了）；
 * 3. 上限 3 是 E2BIG 的硬约束，超限必须显式拒绝，不能静默截断（no-silent-degradation）。
 */
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AsBotManager from '../AsBotManager';
import client from '@/api/client';
import { toast } from '@/lib/toast';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/lib/toast', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() } }));

const base = {
  description: '', category: 'custom', system_prompt: '', persona: {},
  mcp_server_ids: [], knowledge_base_ids: [], skills: [], models: [],
  chart_enabled: true, execution_layer_id: 0, permission_mode: 'inherit',
  is_active: true, is_builtin: 0,
};
const tools = (extra: Record<string, unknown> = {}) => ({
  groups: [], standard: [], mcp: {}, external: {}, functions: { disabled: [] }, delegates: [], ...extra,
});

const ANALYST = { ...base, id: 3, as_bot_key: 'analyst', name: 'analyst', display_name: '数据分析师', role_id: 2, tools: tools() };
const OPS = { ...base, id: 5, as_bot_key: 'ops', name: 'ops', display_name: '运营管理', role_id: 3, tools: tools() };
const SALES = { ...base, id: 6, as_bot_key: 'sales2', name: 'sales2', display_name: '销售', role_id: 4, tools: tools() };
const FINANCE = { ...base, id: 7, as_bot_key: 'fin', name: 'fin', display_name: '财务', role_id: 5, tools: tools() };
const HR = { ...base, id: 9, as_bot_key: 'hr', name: 'hr', display_name: '人力', role_id: 6, tools: tools() };
const BOTS = [ANALYST, OPS, SALES, FINANCE];

const mockLists = (bots: any[] = BOTS) =>
  vi.mocked(client.get).mockImplementation(async (url: string) => {
    if (url === '/admin/as-bots/') return { data: bots } as any;
    if (url === '/admin/as-bots/roles') return { data: [] } as any;
    if (url === '/admin/as-bots/role-grants') return { data: { grants: [], grantable: [] } } as any;
    if (url === '/admin/as-bots/tools/catalog') {
      return { data: { groups: [], standard: [], functions: { items: [] } } } as any;
    }
    return { data: [] } as any;
  });

/** 打开某个 bot 的编辑弹窗（行内铅笔按钮，只有图标没有文案 → 按图标类名定位）。 */
async function openEdit(key: string) {
  mockLists();
  render(<AsBotManager />);
  const heading = await screen.findByText(BOTS.find(b => b.as_bot_key === key)!.display_name);
  const row = heading.closest('div.p-3') as HTMLElement;
  const pencil = row.querySelector('.lucide-pencil')?.closest('button') as HTMLButtonElement;
  fireEvent.click(pencil);
  return screen.findByRole('dialog');
}

beforeEach(() => { vi.clearAllMocks(); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('AS-BOT 可协调智能体配置入口', () => {
  it('编辑弹窗列出可协调智能体选择框，选项显示业务名且不把自己列进去', async () => {
    const dialog = await openEdit('analyst');

    expect(within(dialog).getByText('可协调智能体（子智能体）')).toBeInTheDocument();
    // 口径说明必须写在界面上（只能收窄 / 需角色可达 / 上限 3），否则管理员不知道为什么不生效
    expect(within(dialog).getByText(/只能收窄，不能扩权/)).toBeInTheDocument();

    const picker = within(dialog).getByText('可协调智能体（子智能体）')
      .parentElement as HTMLElement;
    expect(picker.textContent).toContain('运营管理');
    expect(picker.textContent).toContain('销售');
    expect(picker.textContent).toContain('财务');
    // 自己不候选：主助手永远是会话归属者
    expect(picker.textContent).not.toContain('数据分析师');
    // 内部 key 不得当展示内容（UI 规范：name 为主）
    expect(picker.textContent).not.toContain('sales2');
  });

  it('勾选后保存载荷带 as_bot_key 到 tools.delegates（展示用业务名，提交用 key）', async () => {
    const dialog = await openEdit('analyst');
    const picker = within(dialog).getByText('可协调智能体（子智能体）')
      .parentElement as HTMLElement;

    fireEvent.click(within(picker).getByText('销售'));
    fireEvent.click(within(picker).getByText('运营管理'));
    fireEvent.click(within(dialog).getByRole('button', { name: /保存|确定|提交/ }));

    await waitForPut();
    const [url, payload] = vi.mocked(client.put).mock.calls[0] as [string, any];
    expect(url).toBe('/admin/as-bots/3');
    expect(payload.tools.delegates).toEqual(['sales2', 'ops']);
    // 其余工具面字段不得被 delegates 的写入挤掉
    expect(payload.tools).toHaveProperty('functions');
  });

  it('已有配置回读不丢：打开带 delegates 的 bot，选择框就是选中态', async () => {
    const withDelegates = { ...ANALYST, tools: tools({ delegates: ['sales2'] }) };
    mockLists([withDelegates, SALES, OPS]);
    render(<AsBotManager />);
    const heading = await screen.findByText('数据分析师');
    const row = heading.closest('div.p-3') as HTMLElement;
    // 能力标签默认不平铺（避免刷屏），点开「能力详情」才展开
    fireEvent.click(within(row).getByText(/能力详情/));
    // 列表卡片上显示业务名（不裸显 key）
    expect(row.textContent).toContain('可协调：销售');
    expect(row.textContent).not.toContain('可协调：sales2');

    const pencil = row.querySelector('.lucide-pencil')?.closest('button') as HTMLButtonElement;
    fireEvent.click(pencil);
    const dialog = await screen.findByRole('dialog');
    const picker = within(dialog).getByText('可协调智能体（子智能体）').parentElement as HTMLElement;
    const chip = within(picker).getByText('销售');
    const unselected = within(picker).getByText('运营管理');
    // 选中态 = default 变体（主色底），未选 = outline（描边）：两者必须可区分
    expect(chip.className).toContain('bg-primary');
    expect(unselected.className).not.toContain('bg-primary');
  });

  it('配满 3 个后再点第 4 个：显式拒绝并写原因，不静默截断也不顶掉已选项', async () => {
    const seeded = { ...ANALYST, tools: tools({ delegates: ['ops', 'sales2', 'fin'] }) };
    mockLists([seeded, SALES, OPS, FINANCE, HR]);
    render(<AsBotManager />);
    const heading = await screen.findByText('数据分析师');
    const row = heading.closest('div.p-3') as HTMLElement;
    fireEvent.click(row.querySelector('.lucide-pencil')!.closest('button')!);
    const dialog = await screen.findByRole('dialog');
    const picker = within(dialog).getByText('可协调智能体（子智能体）').parentElement as HTMLElement;

    // 已配满：未选中的候选项置灰（cursor-not-allowed）并写明原因
    const fourth = within(picker).getByText('人力') ;
    expect(fourth.className).toContain('cursor-not-allowed');
    expect(fourth.getAttribute('title')).toContain('最多只能协调 3 个');

    fireEvent.click(fourth);
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('最多只能协调 3 个'));
    // 已配的三项不得被顶掉（静默替换比拒选更难发现）
    expect(within(picker).getByText('销售').className).not.toMatch(/cursor-not-allowed/);
  });
});

/** PUT 是异步提交：等它真的发生再断言载荷（不用固定 sleep）。 */
async function waitForPut() {
  for (let i = 0; i < 50 && !vi.mocked(client.put).mock.calls.length; i++) {
    await new Promise(r => setTimeout(r, 10));
  }
}
