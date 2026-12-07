// 分析场景页（用户面）的硬口径：
//  1. 入口按 `chat:use` 派生，走 `/chat/scenarios*` 用户面端点，**不碰管理面** `/admin/knowledge*`
//     —— 用户 2026-12-07 拍板「能问数的人就能看分析场景、并建自己的私有场景」，不新增权限码；
//  2. 分页表格，**触发词与查询步骤正文不进清单**（两三条场景的正文平铺就把清单撑成整屏）；
//  3. 筛选项全部走服务端（q/scope/subject_key/is_active/owner_id/sort），前端不做二次过滤
//     —— 前端再滤一遍就等于两套口径，服务端换了可见性算法这里会静默给出旧结果；
//  4. 可见范围列必须给出档位与属主；他人创建的场景只读（can_edit=false 时连启用开关都点不动）；
//  5. 场景必须显式声明主体范围：要么选主体，要么勾「不限主体」——没声明的场景对所有角色都
//     不会命中，所以保存前先拦一层，并把服务端的不可见原因当场显示出来；
//  6. 主体从清单选（显示业务名），不让人手输 object_key（ui-resource-display §2）；
//  7. 报告模板同样只从本域候选选、只存业务名：候选拉不到就显式报错重试，绑过的模板不在候选里
//     也要当场看得见 —— 静默当成"没绑"会把配置缺口推到问答里才暴露。
// 历史缺陷：旧版把三条写死的示例问句当"场景"候选铺在首页，且清单把正文全铺出来。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

// mock 句柄必须走 vi.hoisted：vi.mock 工厂会被提到文件顶部，直接引用
// 下面声明的 `const mockClient` 会报 "Cannot access before initialization"。
const { mockClient } = vi.hoisted(() => ({
  mockClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}))
vi.mock('@/api/client', () => ({ default: mockClient }))
vi.mock('@/lib/toast', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn() } }))

import AnalysisScenarios from '../AnalysisScenarios'
import { toast } from '@/lib/toast'

const CONTENT = '## 适用问题（官网 / H5 的 Web 端体验与流量）\n这段正文只该在编辑弹窗里看到。';

const ROW = {
  id: 1001, workspace_id: 0, datasource_id: 0, knowledge_type: 'quick_path',
  title: '官网 Web 端体验与流量分析', content: CONTENT,
  metadata: { triggers: ['官网', 'UV'], scenario: '官网流量', subjects: ['rum_event'], subject_all: false },
  related_tables: 'rum_event', priority: 60, usage_count: 3, positive_count: 0, negative_count: 0,
  is_active: 1, created_at: '2026-11-06 10:00:00', updated_at: '2026-11-06 10:54:33',
  subject_keys: ['rum_event'], subject_names: ['Web 端 RUM 观测事件（官网/H5）'],
  subject_all: false, visible_to_me: true, visibility_note: '',
  visibility: 'public', owner_id: 7, owner_name: '张三', can_edit: true,
};

// 用户面主体清单带 can_use_subject_all：普通用户为 false（服务端按 knowledge:manage/admin 裁决）
const SUBJECTS = {
  can_use_subject_all: true,
  items: [
    { key: 'rum_event', name: 'Web 端 RUM 观测事件（官网/H5）', model_name: 'ARMS RUM 观测本体', kind: 'business' },
    { key: 'case', name: 'Case', model_name: '联耀业务本体', kind: 'business' },
  ],
};

// 报告模板候选：本域接口只回名字与形状（字模 id 不下发，递过去就等于让人手填它）
const TEMPLATES = { items: [
  { name: '周报模板', format: 'markdown', usable: true, sections: 4 },
  { name: '地域分布版式', format: 'markdown', usable: true, sections: 3 },
  { name: '空白模板', format: 'markdown', usable: false, sections: 0 },
] };

// 创建者候选只回业务名（不让人手输 user id）
const OWNERS = { items: [{ id: 7, name: '张三', count: 1 }] };

const listOf = (items: any[]) => ({ items, total: items.length, page: 1, size: 20 });

/** 按端点分流；未特化的 url 一律当清单返回（避免某个新端点把测试变成"什么都没加载"）。 */
function mockGets(overrides: Record<string, () => any> = {}) {
  mockClient.get.mockImplementation((url: string) => {
    const u = String(url);
    if (overrides[u]) return overrides[u]();
    if (u.endsWith('/scenarios/subjects')) return Promise.resolve({ data: SUBJECTS });
    if (u.endsWith('/scenarios/report-templates')) return Promise.resolve({ data: TEMPLATES });
    if (u.endsWith('/scenarios/owners')) return Promise.resolve({ data: OWNERS });
    return Promise.resolve({ data: listOf([ROW]) });
  });
}

/** 最近一次清单请求带的查询参数（筛选项是否真的到了服务端，就看它）。 */
function listParams(): Record<string, any> {
  const calls = mockClient.get.mock.calls.filter(c => c[0] === '/chat/scenarios');
  return (calls[calls.length - 1]?.[1] as any)?.params || {};
}

beforeEach(() => {
  vi.clearAllMocks();
  mockGets();
});

afterEach(() => cleanup());

describe('分析场景清单（用户面端点 + 分页表格）', () => {
  it('走 /chat/scenarios* 用户面端点，不碰管理面 /admin/knowledge*', async () => {
    render(<AnalysisScenarios />);
    expect(await screen.findByText('官网 Web 端体验与流量分析')).toBeInTheDocument();

    expect(mockClient.get).toHaveBeenCalledWith('/chat/scenarios/subjects');
    expect(mockClient.get).toHaveBeenCalledWith('/chat/scenarios/report-templates');
    expect(mockClient.get).toHaveBeenCalledWith('/chat/scenarios/owners');
    expect(mockClient.get).not.toHaveBeenCalledWith(expect.stringContaining('/admin/knowledge'));
  });

  it('清单是表格：有「可见范围」「主体」列，且不铺正文与触发词清单', async () => {
    render(<AnalysisScenarios />);
    expect(await screen.findByText('官网 Web 端体验与流量分析')).toBeInTheDocument();

    expect(screen.getByRole('columnheader', { name: '可见范围' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '主体' })).toBeInTheDocument();
    expect(screen.getByText('Web 端 RUM 观测事件（官网/H5）')).toBeInTheDocument();
    // 正文属于配置详情，只在编辑弹窗里出现，不进清单
    expect(screen.queryByText(/这段正文只该在编辑弹窗里看到/)).not.toBeInTheDocument();
    expect(screen.queryByText('触发词:')).not.toBeInTheDocument();
  });

  it('可见范围列给出档位与属主（不让人猜这条是谁的、能不能改）', async () => {
    render(<AnalysisScenarios />);
    const row = await screen.findByText('官网 Web 端体验与流量分析');
    const tr = row.closest('tr')!;
    expect(within(tr).getByText('公开')).toBeInTheDocument();
    expect(within(tr).getByText('由 张三 创建')).toBeInTheDocument();
  });

  it('他人创建的场景只读：没有编辑/删除入口，启用开关也点不动', async () => {
    mockGets({ '/chat/scenarios': () => Promise.resolve({ data: listOf([{ ...ROW, can_edit: false }]) }) });
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');

    expect(screen.queryByTitle('编辑（含触发词与查询步骤正文）')).not.toBeInTheDocument();
    expect(screen.queryByTitle('删除该场景')).not.toBeInTheDocument();
    expect(screen.getByText('只读')).toBeInTheDocument();
    expect(screen.getByRole('switch')).toBeDisabled();
  });

  it('分页条常显：单页也看得到总数与每页档位（隐藏会让人误判没有分页机制）', async () => {
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');
    expect(screen.getByText(/共 1 条/)).toBeInTheDocument();
  });
});

describe('筛选（全部走服务端，不在前端二次过滤）', () => {
  it('选「我创建的」把 scope=mine 带到服务端，并出现「重置筛选」', async () => {
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');
    expect(listParams().scope).toBeUndefined();

    await userEvent.click(screen.getByRole('combobox', { name: '可见范围' }));
    fireEvent.click(await screen.findByRole('option', { name: '我创建的' }));

    await waitFor(() => expect(listParams().scope).toBe('mine'));
    const reset = screen.getByRole('button', { name: /重置筛选/ });
    fireEvent.click(reset);
    await waitFor(() => expect(listParams().scope).toBeUndefined());
  });

  it('关键词筛选带 q，且回到第 1 页（否则筛完还停在第 3 页会看到空清单）', async () => {
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');

    fireEvent.change(screen.getByPlaceholderText('搜索场景名称或步骤...'), { target: { value: '官网' } });
    await waitFor(() => expect(listParams().q).toBe('官网'));
    expect(listParams().page).toBe(1);
  });

  it('创建者候选来自 /chat/scenarios/owners（显示业务名）；拉不到显式报错 + 重试', async () => {
    mockGets({ '/chat/scenarios/owners': () => Promise.reject({ response: { data: { detail: '创建者清单读取失败' } } }) });
    render(<AnalysisScenarios />);
    expect(await screen.findByText('创建者清单读取失败')).toBeInTheDocument();
    expect(screen.queryByRole('combobox', { name: '创建者' })).not.toBeInTheDocument();

    mockGets();
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByRole('combobox', { name: '创建者' })).toBeInTheDocument();
  });
});

describe('主体授权（沿用原口径）', () => {
  it('主体从服务端清单选（显示业务名，不让人手输 object_key）', async () => {
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');
    expect(mockClient.get).toHaveBeenCalledWith('/chat/scenarios/subjects');

    fireEvent.click(screen.getByRole('button', { name: /新增分析场景/ }));
    expect(await screen.findByText('主体范围 *')).toBeInTheDocument();
    // 选项是业务名；内部 key 只进 title 供排查，不当主展示
    // （清单行里也出现了同一个主体名，所以用 getAllByText 不区分具体位置）
    expect(screen.getAllByText('Web 端 RUM 观测事件（官网/H5）').length).toBeGreaterThan(0);
    expect(screen.getByText('Case')).toBeInTheDocument();
    expect(screen.queryByPlaceholderText(/输入 object_key/)).not.toBeInTheDocument();
  });

  it('未声明主体就保存会被拦下，且不发请求（配了没生效不如当场报错）', async () => {
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');
    fireEvent.click(screen.getByRole('button', { name: /新增分析场景/ }));
    // 只填名称/触发词/正文，不选主体也不勾「不限主体」
    fireEvent.change(screen.getByPlaceholderText('如: 按月统计销售额'), { target: { value: '新场景' } });
    fireEvent.change(screen.getByPlaceholderText('如: 销售额, GMV, 成交金额'), { target: { value: '销售额' } });
    fireEvent.change(screen.getByPlaceholderText(/告诉 AI 该如何查询/), { target: { value: '步骤正文' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(
      expect.stringContaining('请至少选择一个主体')));
    expect(mockClient.post).not.toHaveBeenCalled();
  });

  it('勾了「不限主体」就合法，且提交体带上 subject_all 与默认私有的可见范围', async () => {
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');
    fireEvent.click(screen.getByRole('button', { name: /新增分析场景/ }));
    fireEvent.change(screen.getByPlaceholderText('如: 按月统计销售额'), { target: { value: '新场景' } });
    fireEvent.change(screen.getByPlaceholderText('如: 销售额, GMV, 成交金额'), { target: { value: '销售额' } });
    fireEvent.change(screen.getByPlaceholderText(/告诉 AI 该如何查询/), { target: { value: '步骤正文' } });
    // 点「不限主体」开关本身（它在 Label 前面，两者同属一个 flex 容器）
    const note = screen.getAllByText('不限主体（所有角色都能命中该场景）')[0];
    const sw = note.parentElement!.querySelector('button[role="switch"]')!;
    fireEvent.click(sw);
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => expect(mockClient.post).toHaveBeenCalled());
    const [url, payload] = mockClient.post.mock.calls[0] as [string, any];
    expect(url).toBe('/chat/scenarios');
    expect(payload.metadata.subject_all).toBe(true);
    expect(payload.metadata.subjects).toEqual([]);
    // 可见范围不选就是最严档 private（fail-closed），不靠服务端猜默认
    expect(payload.visibility).toBe('private');
  });

  it('主体无权限而不可见的场景，原因当场写在清单里（不让人到问答里才发现没生效）', async () => {
    mockGets({ '/chat/scenarios': () => Promise.resolve({ data: listOf([{ ...ROW, visible_to_me: false,
      visibility_note: '所绑主体当前身份无权限（主体：rum_event）' }]) }) });
    render(<AnalysisScenarios />);
    expect(await screen.findByText(/所绑主体当前身份无权限/)).toBeInTheDocument();
  });
});

// 填完必需项（名称/触发词/正文 + 不限主体），专门用于“选模板后保存”这类用例
const fillRequired = () => {
  fireEvent.change(screen.getByPlaceholderText('如: 按月统计销售额'), { target: { value: '新场景' } });
  fireEvent.change(screen.getByPlaceholderText('如: 销售额, GMV, 成交金额'), { target: { value: '销售额' } });
  fireEvent.change(screen.getByPlaceholderText(/告诉 AI 该如何查询/), { target: { value: '步骤正文' } });
  const note = screen.getAllByText('不限主体（所有角色都能命中该场景）')[0];
  fireEvent.click(note.parentElement!.querySelector('button[role="switch"]')!);
};

describe('场景绑定的报告模板（只认业务名 · 读不到要看得见）', () => {
  it('候选走本域接口、只列业务名；未登记版式的模板标出来', async () => {
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');
    expect(mockClient.get).toHaveBeenCalledWith('/chat/scenarios/report-templates');
    // 不走 /reports/templates：那要「报告模板」菜单权限，配场景的人不一定有
    expect(mockClient.get).not.toHaveBeenCalledWith(expect.stringContaining('/reports/templates'));

    fireEvent.click(screen.getByRole('button', { name: /新增分析场景/ }));
    const trigger = screen.getByRole('combobox', { name: '报告模板' });
    await userEvent.click(trigger);
    await screen.findByRole('option', { name: '周报模板' });
    expect(screen.getByRole('option', { name: '空白模板（未登记版式，只有示例正文）' })).toBeInTheDocument();
    // 名字之外不得出现可手填的输入口（id 与手填名字都不是合法入口）
    expect(screen.queryByPlaceholderText(/模板/)).not.toBeInTheDocument();
  });

  it('选定模板后存的是业务名（metadata.report_template），不存 id', async () => {
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');
    fireEvent.click(screen.getByRole('button', { name: /新增分析场景/ }));
    fillRequired();
    await userEvent.click(screen.getByRole('combobox', { name: '报告模板' }));
    fireEvent.click(await screen.findByRole('option', { name: '周报模板' }));
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => expect(mockClient.post).toHaveBeenCalled());
    const payload = mockClient.post.mock.calls[0][1] as any;
    expect(payload.metadata.report_template).toBe('周报模板');
  });

  it('不绑定就不往 metadata 里写一个空键', async () => {
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');
    fireEvent.click(screen.getByRole('button', { name: /新增分析场景/ }));
    fillRequired();
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => expect(mockClient.post).toHaveBeenCalled());
    const payload = mockClient.post.mock.calls[0][1] as any;
    expect(payload.metadata.report_template).toBeUndefined();
  });

  it('候选拉不到：显式报错 + 重试，不给一个空下拉让人当“没模板”', async () => {
    mockGets({ '/chat/scenarios/report-templates': () => Promise.reject({ response: { data: { detail: '报告模板清单读取失败' } } }) });
    render(<AnalysisScenarios />);
    await screen.findByText('官网 Web 端体验与流量分析');
    fireEvent.click(screen.getByRole('button', { name: /新增分析场景/ }));
    expect(await screen.findByText('报告模板清单读取失败')).toBeInTheDocument();
    expect(screen.queryByRole('combobox', { name: '报告模板' })).not.toBeInTheDocument();

    // 重试后拿到候选就回到正常选择路径（错误态不是终态）
    mockGets();
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    await waitFor(() => expect(screen.getByRole('combobox', { name: '报告模板' })).toBeInTheDocument());
  });

  it('绑过的模板已从候选里消失（下架/改名）：当场写明，不从下拉里静默消失', async () => {
    mockGets({ '/chat/scenarios': () => Promise.resolve({ data: listOf([{ ...ROW,
      metadata: { ...ROW.metadata, report_template: '幽灵模板' } }]) }) });
    render(<AnalysisScenarios />);
    fireEvent.click(await screen.findByTitle('编辑（含触发词与查询步骤正文）'));
    expect(await screen.findByText(/不在可用模板清单里/)).toBeInTheDocument();
    expect(screen.getByText(/当前绑定的「幽灵模板」/)).toBeInTheDocument();
  });

  it('清单里能扫到绑了哪个模板（配置事实不该逐条开弹窗看）', async () => {
    mockGets({ '/chat/scenarios': () => Promise.resolve({ data: listOf([{ ...ROW,
      metadata: { ...ROW.metadata, report_template: '周报模板' } }]) }) });
    render(<AnalysisScenarios />);
    const row = await screen.findByText('官网 Web 端体验与流量分析');
    expect(within(row.closest('td')!).getByText('报告模板：周报模板')).toBeInTheDocument();
  });
});
