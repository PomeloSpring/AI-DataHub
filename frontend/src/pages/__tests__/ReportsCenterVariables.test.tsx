// 「用最新数据重新生成」前必须与属主对齐可变量：
// 真机缺陷是把「2026-01-01 至 2026-11-17」原样固化，重跑就永远停在那一天。
//
// 锁的是这几条：
//   1. 服务端说有必选项 → 先弹确认，不发起流；
//   2. 没选完确认键置灰，选完才把选择带给服务端；
//   3. 清单拉不到 → 报错并停住，不静默继续（缺了必选项直接重跑只会拿到必拒的 409）；
//   4. 服务端 409 → 用服务端那份清单重新摆出来，而不是一句“失败请重试”；
//   5. 没有必选项 → 行为与改动前一致（直接开播）。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import ReportsCenter from '../ReportsCenter';
import type { ReportVariable } from '@/api/report';

const v1 = {
  id: 843, task_id: null, log_id: null, title: '2026 年案例数量分析报告', format: 'markdown',
  access_mode: 'private', view_count: 3, created_at: '2026-11-17T16:49:19',
  generation_status: 'ready', source_type: 'conversation', workspace_id: 3,
  series_key: 'report:843',
  origin: { channel: 'chat', question: '2026 年案例数量' },
  refresh: { available: true, channel: 'report', action_label: '用最新数据重新生成', hint: '' },
};

const h = vi.hoisted(() => ({ calls: [] as any[], list: [] as any[] }));

vi.mock('@/api/report', () => ({
  listReports: vi.fn(() => Promise.resolve(h.list)),
  getReportDetail: vi.fn((id: number) => Promise.resolve(
    { ...v1, content_url: `/c/${id}`, content_size: 12 })),
  fetchReportContent: vi.fn(() => Promise.resolve('## 核心发现')),
  updateReport: vi.fn(), deleteReport: vi.fn(), saveReportAsTemplate: vi.fn(),
  createTaskFromReport: vi.fn(),
  getReportVariables: vi.fn(),
  VariablesNeedConfirmError: class extends Error {
    variables: any[];
    constructor(message: string, variables: any[]) { super(message); this.variables = variables; }
  },
  refreshReportStream: vi.fn(async (id: number, handlers: any) => { h.calls.push([id, handlers]); }),
  isEditableReport: (r: any) => ['manual', 'conversation'].includes(r.source_type),
  isDeletableReport: (r: any) => ['manual', 'conversation', 'legacy', 'analysis', 'scheduled'].includes(r.source_type),
}));
vi.mock('@/api/scheduledTask', () => ({ triggerScheduledTask: vi.fn() }));
vi.mock('@/lib/toast', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));
vi.mock('@/components/ReportContent', () => ({
  default: ({ content }: { content: string }) => <div data-testid="body">{content}</div>,
}));
vi.mock('@/components/ReportTaskDialog', () => ({ default: () => null }));

import { getReportVariables, refreshReportStream, VariablesNeedConfirmError } from '@/api/report';
import { toast } from '@/lib/toast';

const timeVar: ReportVariable = {
  id: 'time:step1', kind: 'time_range', label: '时间区间', scope: 'intent', step: 1,
  current: '2026-01-01 至 2026-11-17',
  current_start: '2026-01-01', current_end: '2026-11-17',
  auto: '321d', auto_label: '近 321 天',
  options: [
    { value: '7d', label: '近 7 天' },
    { value: '3M', label: '近 3 个月' },
    { value: '321d', label: '近 321 天' },
  ],
  must_confirm: true, why: '写死了绝对区间',
};

const resultWith = (variables: ReportVariable[]) => ({
  report_id: 843, workspace_id: 3, question: '2026 年案例数量', process_fixed: true,
  variables, must_confirm: variables.filter(v => v.must_confirm).map(v => v.id),
});

const clickRefresh = async () => {
  fireEvent.click(await screen.findByRole('button', { name: /用最新数据重新生成/ }));
};

beforeEach(() => {
  vi.clearAllMocks();
  h.calls = [];
  h.list = [v1];
});
afterEach(() => cleanup());

describe('重跑前的可变量确认', () => {
  it('有必选项：先弹确认，不发起流', async () => {
    vi.mocked(getReportVariables).mockResolvedValue(resultWith([timeVar]) as any);
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    await clickRefresh();

    expect(await screen.findByText('确认执行口径')).toBeInTheDocument();
    expect(refreshReportStream).not.toHaveBeenCalled();
    expect(screen.getByTestId('variables-confirm')).toBeDisabled();
  });

  it('选完确认才发起流，并把选择带给服务端', async () => {
    vi.mocked(getReportVariables).mockResolvedValue(resultWith([timeVar]) as any);
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    await clickRefresh();

    fireEvent.click(await screen.findByTestId('select-time:step1'));
    fireEvent.click(await screen.findByRole('option', { name: '近 3 个月' }));
    await waitFor(() => expect(screen.getByTestId('variables-confirm')).not.toBeDisabled());
    fireEvent.click(screen.getByTestId('variables-confirm'));

    await waitFor(() => expect(refreshReportStream).toHaveBeenCalled());
    const [id, handlers] = h.calls[0];
    expect(id).toBe(843);
    expect(handlers.variables).toEqual({ 'time:step1': { mode: 'relative', value: '3M' } });
  });

  it('清单拉不到：报错并停住，不静默继续', async () => {
    vi.mocked(getReportVariables).mockRejectedValue({ response: { data: { detail: '报告不存在' } } } as any);
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    await clickRefresh();

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('报告不存在'));
    expect(refreshReportStream).not.toHaveBeenCalled();
  });

  it('服务端 409：用服务端那份清单重新摆出来，不压成一句“失败请重试”', async () => {
    vi.mocked(getReportVariables).mockResolvedValue(resultWith([]) as any);
    vi.mocked(refreshReportStream).mockRejectedValueOnce(
      new VariablesNeedConfirmError('还有参数需要确认', [timeVar]) as any);
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    await clickRefresh();

    expect(await screen.findByText('确认执行口径')).toBeInTheDocument();
    expect(await screen.findByTestId('select-time:step1')).toBeInTheDocument();
  });

  it('没有必选项：直接开播（与改动前一致）', async () => {
    vi.mocked(getReportVariables).mockResolvedValue(resultWith([]) as any);
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    await clickRefresh();

    await waitFor(() => expect(refreshReportStream).toHaveBeenCalled());
    expect(screen.queryByText('确认执行口径')).toBeNull();
  });
});
