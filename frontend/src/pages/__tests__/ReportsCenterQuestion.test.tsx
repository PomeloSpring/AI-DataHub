// 任务描述（这份报告「用最新数据重新生成 / 创建为定时任务」时 AI 实际拿到的那句话）必须看得见、改得动。
//
// 真机缺陷：登记值是「再帮我生成一个html版式的报告吧」这种与数据无关的话，重跑永远按它跑，
// 而界面上只能改正文、看不见也改不了它。
//
// 锁的是这几条：
//   1. 详情区在正文之前就把登记值摆出来（正文取不到时也得能看见并改）；
//   2. 定时任务产出的报告不给「修改」按钮，改了不生效必须指路而不是让人以为改好了；
//   3. 保存把新描述交给服务端；既定执行过程不随描述改动这件事必须如实告知（process_kept）；
//   4. 服务端拒写（空描述 / 命中基础设施信息）时原文上屏，不静默吞掉；
//   5. 保存成功后重拉详情，头部与版本里都要能看到新口径。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import ReportsCenter from '../ReportsCenter';

const base = {
  id: 843, task_id: null, log_id: null, title: '2026 年案例数量分析报告', format: 'markdown',
  access_mode: 'private', view_count: 3, created_at: '2026-11-17T16:49:19',
  generation_status: 'ready', source_type: 'conversation', workspace_id: 3,
  series_key: 'report:843',
  refresh: { available: true, channel: 'report', action_label: '用最新数据重新生成', hint: '' },
};

const h = vi.hoisted(() => ({ list: [] as any[], detail: null as any }));

vi.mock('@/api/report', () => ({
  listReports: vi.fn(() => Promise.resolve(h.list)),
  getReportDetail: vi.fn((id: number) => Promise.resolve({ ...(h.detail as any), id, content_url: `/c/${id}`, content_size: 12 })),
  fetchReportContent: vi.fn(() => Promise.resolve('## 核心发现')),
  updateReport: vi.fn(), deleteReport: vi.fn(), saveReportAsTemplate: vi.fn(),
  createTaskFromReport: vi.fn(), getReportVariables: vi.fn(), updateReportQuestion: vi.fn(),
  VariablesNeedConfirmError: class extends Error {
    variables: any[];
    constructor(message: string, variables: any[]) { super(message); this.variables = variables; }
  },
  refreshReportStream: vi.fn(async () => {}),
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

import { getReportDetail, updateReportQuestion } from '@/api/report';

const openEditor = async () => {
  fireEvent.click(await screen.findByTestId('report-question-edit'));
  return (await screen.findByTestId('report-question-input')) as HTMLTextAreaElement;
};

beforeEach(() => {
  vi.clearAllMocks();
  h.detail = { ...base, origin: { channel: 'chat', question: '再帮我生成一个html版式的报告吧' } };
  h.list = [h.detail];
});
afterEach(() => cleanup());

describe('报告任务描述的查看与编辑', () => {
  it('详情区在正文之前摆出登记的任务描述', async () => {
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    expect(await screen.findByTestId('report-question-text'))
      .toHaveTextContent('再帮我生成一个html版式的报告吧');
    expect(screen.getByTestId('report-question-edit')).toBeInTheDocument();
  });

  it('归位说明如实展示：登记值不是本轮原话这件事不能藏', async () => {
    h.detail = { ...base, origin: { channel: 'chat', question: '2026 年案例数量', question_note: '本轮只换了交付形态，按取数事实归位' } };
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    expect(await screen.findByTestId('report-question-note')).toHaveTextContent('按取数事实归位');
  });

  it('没有登记值时说明为什么不能重新生成，而不是留一块空白', async () => {
    h.detail = { ...base, source_type: 'manual', origin: {} };
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    expect(await screen.findByTestId('report-question-text')).toHaveTextContent('没有登记任务描述');
  });

  it('定时任务产出的报告不给「修改」，改这里不生效必须指路', async () => {
    h.detail = { ...base, task_id: 77, source_type: 'scheduled', origin: { channel: 'scheduled', question: '每周案例数量' } };
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    expect(await screen.findByTestId('report-question-from-task')).toHaveTextContent('任务调度');
    expect(screen.queryByTestId('report-question-edit')).toBeNull();
  });

  it('保存把新描述交给服务端，并如实告知既定执行过程没有跟着变', async () => {
    vi.mocked(updateReportQuestion).mockResolvedValue(
      { report_id: 843, question: '统计近 3 个月的案例数量', updated: true, process_kept: true } as any);
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    const input = await openEditor();
    fireEvent.change(input, { target: { value: '统计近 3 个月的案例数量' } });
    fireEvent.click(screen.getByTestId('report-question-save'));

    await waitFor(() => expect(updateReportQuestion).toHaveBeenCalledWith(843, '统计近 3 个月的案例数量'));
    const done = await screen.findByTestId('report-question-done');
    expect(done).toHaveTextContent('任务描述已保存');
    expect(done).toHaveTextContent('执行过程仍按原描述执行');

    // 保存后必须重拉：头部与版本里都要能看到新口径，不能停在旧详情上
    const before = vi.mocked(getReportDetail).mock.calls.length;
    fireEvent.click(screen.getByTestId('report-question-finish'));
    await waitFor(() => expect(vi.mocked(getReportDetail).mock.calls.length).toBeGreaterThan(before));
  });

  it('空描述不发请求，先在界面上说清为什么', async () => {
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    const input = await openEditor();
    fireEvent.change(input, { target: { value: '   ' } });
    fireEvent.click(screen.getByTestId('report-question-save'));

    expect(await screen.findByTestId('report-question-error')).toHaveTextContent('不能为空');
    expect(updateReportQuestion).not.toHaveBeenCalled();
  });

  it('服务端拒写时原文上屏，不压成一句“保存失败”', async () => {
    vi.mocked(updateReportQuestion).mockRejectedValue(
      { response: { data: { detail: '任务描述包含不应写进分析口径的基础设施信息（命中: sql）' } } } as any);
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>);
    const input = await openEditor();
    fireEvent.change(input, { target: { value: 'select * from adh_cases' } });
    fireEvent.click(screen.getByTestId('report-question-save'));

    expect(await screen.findByTestId('report-question-error')).toHaveTextContent('基础设施信息');
    expect(screen.queryByTestId('report-question-done')).toBeNull();
  });
});
